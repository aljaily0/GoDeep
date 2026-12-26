"""Increments 10d + 10e: per-organization member suspension and the invitation system.

SQLite always; PostgreSQL too when TEST_DATABASE_URL is set (`env` fixture). Fixture users: owner_a, admin_a, manager_a,
viewer_a (company A), owner_b (company B); `add_user` adds extra users (password PW) with valid sessions.
"""
from datetime import timedelta

import pytest
from sqlalchemy import text
from sqlalchemy.exc import DBAPIError

from app.enterprise_core import RLS_PROTECTED_TABLES, rls_policy_problems, set_rls_org
from app.models import AuditLog, EnterpriseAuditEvent, Membership, MembershipInvitation, User, now_utc
from tests.test_enterprise_core import env  # noqa: F401
from tests.test_legacy_members_rls_increment10 import C, DENIED, add_user, role_of, uid_of  # noqa: F401
from tests.test_legacy_software_rls_increment7 import sw, sw_role  # noqa: F401

INV = "/api/companies/{c}/invitations"
ACCEPT = "/api/invitations/accept"


def chain(Session, org):
    db = Session()
    try:
        return [e.action for e in db.query(EnterpriseAuditEvent).filter_by(organization_id=org).order_by(EnterpriseAuditEvent.seq)]
    finally:
        db.close()


def status_of(Session, org, uid):
    db = Session()
    try:
        return db.query(Membership).filter_by(company_id=org, user_id=uid).one().status
    finally:
        db.close()


def suspend(client, org, hdr, uid, active=False):
    return client.patch(f"{C.format(c=org)}/members/{uid}/status", json={"is_active": active}, headers=hdr)


# ------------------------------------------------------------------------------------------------ 10d suspension
def test_suspension_is_per_organization_and_fail_closed(sw):
    client, ids, h, Session = sw
    a, b = ids["a"], ids["b"]
    both, hb = add_user(Session, "both", {a: "manager", b: "manager"})
    r = suspend(client, a, h["owner_a"], both)
    assert r.status_code == 200 and r.json()["status"] == "suspended" and r.json()["is_active"] is False
    # denied in A on every kind of route (legacy IAM routes, legacy get_membership route, /api/v1 tenant route), allowed in B
    assert client.get(f"{C.format(c=a)}/members", headers=hb).status_code == 403
    assert client.get(f"{C.format(c=a)}/members", headers=hb).json() == {"detail": DENIED}
    assert client.get(f"{C.format(c=a)}/iam/permissions", headers=hb).status_code == 403
    assert client.get(f"/api/v1/organizations/{a}/audit-events", headers=hb).status_code == 403
    assert client.get(f"{C.format(c=b)}/members", headers=hb).status_code == 200
    assert client.get("/api/me", headers=hb).status_code == 200      # identity, token and sessions are untouched
    me = {c["id"]: c["status"] for c in client.get("/api/me", headers=hb).json()["companies"]}
    assert me == {a: "suspended", b: "active"}
    db = Session(); u = db.get(User, both); assert u.is_active and u.token_version == 0; db.close()
    # the denial is chained
    assert "authz.deny" in chain(Session, a)
    # list shows per-company status
    rows = {m["user_id"]: m for m in client.get(f"{C.format(c=a)}/members", headers=h["owner_a"]).json()}
    assert rows[both]["status"] == "suspended" and rows[both]["is_active"] is False
    # reactivate: access returns immediately
    assert suspend(client, a, h["owner_a"], both, True).json()["status"] == "active"
    assert client.get(f"{C.format(c=a)}/members", headers=hb).status_code == 200


def test_suspend_rules_owner_only_no_owner_no_self_audit_and_idempotent(sw):
    client, ids, h, Session = sw
    a = ids["a"]
    owner, admin, viewer = uid_of(Session, "owner_a"), uid_of(Session, "admin_a"), uid_of(Session, "viewer_a")
    for who in ("admin_a", "manager_a", "viewer_a"):
        assert suspend(client, a, h[who], viewer).status_code == 403
    assert status_of(Session, a, viewer) == "active"
    assert suspend(client, a, h["owner_a"], owner).status_code == 403                       # self
    assert suspend(client, a, h["owner_a"], 999999).status_code == 404                      # unknown
    assert suspend(client, a, h["owner_a"], uid_of(Session, "owner_b")).status_code == 404  # other tenant's user: uniform 404
    assert suspend(client, a, h["owner_b"], viewer).status_code == 404                      # non-member caller
    assert suspend(client, a, h["owner_a"], admin).status_code == 200                       # admin may be suspended by the owner
    assert suspend(client, a, h["owner_a"], admin).status_code == 200                       # idempotent
    assert chain(Session, a).count("member.suspended") == 1
    db = Session(); acts = [x.action for x in db.query(AuditLog).filter_by(company_id=a)]; db.close()
    assert acts.count("member.status_changed") == 1
    assert suspend(client, a, h["owner_a"], admin, True).status_code == 200
    assert "member.reactivated" in chain(Session, a)
    # an owner can never become suspended through a direct role/ownership path either
    assert role_of(Session, a, owner) == "owner" and status_of(Session, a, owner) == "active"


def test_suspended_member_cannot_receive_ownership_but_can_be_removed_and_roled(sw):
    client, ids, h, Session = sw
    a = ids["a"]
    admin = uid_of(Session, "admin_a")
    db = Session(); db.execute(text("UPDATE companies SET name='Alpha Co' WHERE id=:i"), {"i": a}); db.commit(); db.close()
    suspend(client, a, h["owner_a"], admin)
    r = client.post(f"{C.format(c=a)}/ownership/transfer", json={"target_user_id": admin, "confirm_company_name": "Alpha Co"}, headers=h["owner_a"])
    assert r.status_code == 404
    assert role_of(Session, a, admin) == "admin"
    # suspended admin cannot act as admin while suspended (denied), but the owner can still change/remove it
    assert client.get(f"{C.format(c=a)}/members", headers=h["admin_a"]).status_code == 403
    assert client.patch(f"{C.format(c=a)}/members/{admin}", json={"role": "viewer"}, headers=h["owner_a"]).status_code == 200
    assert client.delete(f"{C.format(c=a)}/members/{admin}", headers=h["owner_a"]).status_code == 200


# ------------------------------------------------------------------------------------------------ 10e invitations
def invite(client, org, hdr, email, role="viewer", **kw):
    return client.post(INV.format(c=org), json={"email": email, "role": role, **kw}, headers=hdr)


def test_invitation_create_list_revoke_and_permissions(sw):
    client, ids, h, Session = sw
    a = ids["a"]
    r = invite(client, a, h["admin_a"], "Invitee@Example.com", "manager")
    assert r.status_code == 201, r.text
    body = r.json()
    assert body["email"] == "invitee@example.com" and body["role"] == "manager" and body["status"] == "pending" and len(body["token"]) >= 32
    # only the hash is stored
    db = Session(); row = db.query(MembershipInvitation).one(); db.close()
    assert row.token_hash != body["token"] and len(row.token_hash) == 64 and body["token"] not in str(row.__dict__)
    # role gates: owner role impossible (422), admin invites need the owner, viewers/operators denied, manager may only list
    assert invite(client, a, h["owner_a"], "x1@example.com", "owner").status_code == 422
    assert invite(client, a, h["admin_a"], "x2@example.com", "admin").status_code == 403
    assert invite(client, a, h["owner_a"], "x2@example.com", "admin").status_code == 201
    assert invite(client, a, h["manager_a"], "x3@example.com").status_code == 403
    assert invite(client, a, h["viewer_a"], "x3@example.com").status_code == 403
    assert invite(client, a, h["owner_b"], "x3@example.com").status_code == 404
    # duplicate pending and existing member -> 409
    assert invite(client, a, h["owner_a"], "invitee@example.com").status_code == 409
    add_user(Session, "existing", {a: "viewer"})
    assert invite(client, a, h["owner_a"], "existing@example.com").status_code == 409
    lst = client.get(INV.format(c=a), headers=h["manager_a"])
    assert lst.status_code == 200 and {i["email"] for i in lst.json()} == {"invitee@example.com", "x2@example.com"}
    assert all("token" not in i and "token_hash" not in i for i in lst.json())
    assert client.get(INV.format(c=a), headers=h["viewer_a"]).status_code == 403
    assert client.get(INV.format(c=a), headers=h["owner_b"]).status_code == 404
    # revoke: admin cannot revoke an admin invitation; owner can; second revoke 409; unknown 404; other tenant 404
    admin_inv = [i for i in lst.json() if i["role"] == "admin"][0]["id"]
    mgr_inv = [i for i in lst.json() if i["role"] == "manager"][0]["id"]
    assert client.delete(f"{INV.format(c=a)}/{admin_inv}", headers=h["admin_a"]).status_code == 403
    assert client.delete(f"{INV.format(c=a)}/{mgr_inv}", headers=h["owner_b"]).status_code == 404
    assert client.delete(f"{INV.format(c=a)}/{mgr_inv}", headers=h["admin_a"]).status_code == 200
    assert client.delete(f"{INV.format(c=a)}/{mgr_inv}", headers=h["admin_a"]).status_code == 409
    assert client.delete(f"{INV.format(c=a)}/999999", headers=h["admin_a"]).status_code == 404
    assert [i["id"] for i in client.get(INV.format(c=a), headers=h["owner_a"]).json()] == [admin_inv]
    # after revoke a fresh invitation for the same e-mail is allowed
    assert invite(client, a, h["owner_a"], "invitee@example.com").status_code == 201
    ch = chain(Session, a)
    assert ch.count("member.invited") == 3 and ch.count("member.invitation_revoked") == 1


def test_accept_flow_single_use_and_email_binding(sw):
    client, ids, h, Session = sw
    a, b = ids["a"], ids["b"]
    uid, hu = add_user(Session, "invitee", {b: "viewer"})        # member of B only; address invitee@example.com
    _, hw = add_user(Session, "wrong", {b: "viewer"})
    token = invite(client, a, h["admin_a"], "invitee@example.com", "operator").json()["token"]
    assert client.post(ACCEPT, json={"token": token}).status_code == 401                         # authentication required
    assert client.post(ACCEPT, json={"token": token}, headers=hw).status_code == 404            # wrong user == unknown token
    assert client.post(ACCEPT, json={"token": "z" * 43}, headers=hu).status_code == 404         # unknown token
    assert client.post(ACCEPT, json={"token": "short"}, headers=hu).status_code == 422
    assert role_of(Session, a, uid) is None
    r = client.post(ACCEPT, json={"token": token}, headers=hu)
    assert r.status_code == 200 and r.json() == {"company_id": a, "role": "operator", "status": "accepted"}
    assert role_of(Session, a, uid) == "operator" and role_of(Session, b, uid) == "viewer"
    assert client.get(f"/api/companies/{a}/tasks", headers=hu).status_code == 200
    # single use
    assert client.post(ACCEPT, json={"token": token}, headers=hu).status_code == 410
    assert client.get(INV.format(c=a), headers=h["owner_a"]).json() == []
    ch = chain(Session, a)
    assert "member.invitation_accepted" in ch
    db = Session(); i = db.query(MembershipInvitation).one(); assert i.status == "accepted" and i.accepted_user_id == uid; db.close()


def test_accept_expired_revoked_and_owner_not_grantable(sw):
    client, ids, h, Session = sw
    a = ids["a"]
    _, hu = add_user(Session, "invitee", {})
    tok = invite(client, a, h["owner_a"], "invitee@example.com", expires_in_hours=1).json()["token"]
    db = Session(); i = db.query(MembershipInvitation).one(); i.expires_at = now_utc() - timedelta(minutes=1); db.commit(); db.close()
    assert client.post(ACCEPT, json={"token": tok}, headers=hu).status_code == 410
    assert client.get(INV.format(c=a), headers=h["owner_a"]).json()[0]["status"] == "expired"
    # an expired pending invitation is replaced by a new one for the same e-mail
    r = invite(client, a, h["owner_a"], "invitee@example.com")
    assert r.status_code == 201
    new_tok, new_id = r.json()["token"], r.json()["id"]
    assert client.post(ACCEPT, json={"token": tok}, headers=hu).status_code == 410
    assert client.delete(f"{INV.format(c=a)}/{new_id}", headers=h["owner_a"]).status_code == 200
    assert client.post(ACCEPT, json={"token": new_tok}, headers=hu).status_code == 410           # revoked
    # even a tampered role cannot become owner: DB value 'owner' would hit the one-owner index, API never produces it
    assert invite(client, a, h["owner_a"], "o@example.com", "owner").status_code == 422
    db = Session(); assert db.query(Membership).filter_by(company_id=a, role="owner").count() == 1; db.close()


def test_accept_into_company_where_already_member_and_suspended_state(sw):
    client, ids, h, Session = sw
    a = ids["a"]
    uid, hu = add_user(Session, "invitee", {a: "viewer"})
    # invitation created before the user became a member (inserted directly), accept -> 409
    import hashlib
    db = Session()
    db.add(MembershipInvitation(company_id=a, email="invitee@example.com", role="manager", token_hash=hashlib.sha256(b"t" * 40).hexdigest(),
                                expires_at=now_utc() + timedelta(days=1)))
    db.commit(); db.close()
    assert client.post(ACCEPT, json={"token": "t" * 40}, headers=hu).status_code == 409
    assert role_of(Session, a, uid) == "viewer"
    # suspended members cannot use an invitation to reset their state either (already a member -> 409)
    suspend(client, a, h["owner_a"], uid)
    assert client.post(ACCEPT, json={"token": "t" * 40}, headers=hu).status_code == 409
    assert status_of(Session, a, uid) == "suspended"


def test_legacy_direct_add_route_is_kept(sw):
    """Decision recorded in docs/02-roadmap/increments/backend/LEGACY_MEMBERS_INCREMENT_10D_10E.md: the direct add route keeps its legacy behaviour."""
    client, ids, h, Session = sw
    r = client.post(f"{C.format(c=ids['a'])}/members", json={"email": "d@example.com", "full_name": "Direct", "password": "p" * 14, "role": "viewer"},
                    headers=h["owner_a"])
    assert r.status_code == 200 and r.json()["role"] == "viewer"


# ------------------------------------------------------------------------------------------------ PostgreSQL RLS (NOBYPASSRLS role)
def test_pg_invitations_and_suspension_under_nobypassrls_role(sw_role):
    client, ids, h, OwnerSession, AppSession, app_engine, owner_engine, role, _calls = sw_role
    a, b = ids["a"], ids["b"]
    with app_engine.connect() as c:
        assert c.execute(text("SELECT rolsuper, rolbypassrls FROM pg_roles WHERE rolname = current_user")).one() == (False, False)
        assert rls_policy_problems(c) == [] and "membership_invitations" in RLS_PROTECTED_TABLES
    invitee, hi = add_user(OwnerSession, "invitee", {b: "viewer"})
    tok = invite(client, a, h["owner_a"], "invitee@example.com", "operator").json()["token"]
    invite(client, b, h["owner_b"], "p2@example.com")
    # accept works for a non-member under the restricted role (lookup unscoped, writes scoped to the invitation's org)
    assert client.post(ACCEPT, json={"token": tok}, headers=hi).status_code == 200
    assert role_of(OwnerSession, a, invitee) == "operator"
    assert client.post(ACCEPT, json={"token": tok}, headers=hi).status_code == 410
    # suspension is enforced under RLS too
    assert suspend(client, a, h["owner_a"], invitee).status_code == 200
    assert client.get(f"{C.format(c=a)}/members", headers=hi).status_code == 403
    assert client.get(f"{C.format(c=b)}/tasks", headers=hi).status_code == 200      # still a viewer in B
    # DB-level isolation with the application filter removed
    invite(client, a, h["owner_a"], "p1@example.com")
    db = AppSession(); set_rls_org(db, a)
    assert {i.email for i in db.query(MembershipInvitation)} <= {"invitee@example.com", "p1@example.com"}
    assert db.execute(text("SELECT count(*) FROM membership_invitations WHERE company_id = :b"), {"b": b}).scalar() == 0
    assert db.execute(text("UPDATE membership_invitations SET status='revoked' WHERE company_id = :b"), {"b": b}).rowcount == 0
    with pytest.raises(DBAPIError, match="row-level security"):
        db.execute(text("INSERT INTO membership_invitations (company_id,email,role,token_hash,status,expires_at,created_at) "
                        "VALUES (:b,'z@example.com','viewer',:h,'pending',now(),now())"), {"b": b, "h": "f" * 64})
    db.rollback(); db.close()
