"""Increment 10a + 10b: legacy members routes (add, list, change role, transfer ownership, change status, remove) on the IAM
permission engine and the RLS-scoped session, plus RLS (migration 0035) on `memberships`.

Behaviour is intentionally UNCHANGED (status codes, Arabic details, global effects of status/transfer); the known threats of
the design (docs/02-roadmap/increments/backend/LEGACY_MEMBERS_DESIGN_INCREMENT_10.md) are still open and are NOT asserted away here.
Every test runs on in-memory SQLite and, with TEST_DATABASE_URL, on PostgreSQL (`env` fixture of test_enterprise_core).
"""
from datetime import timedelta

import jwt
import pytest
from sqlalchemy import text
from sqlalchemy.exc import DBAPIError

from app.config import settings
from app.enterprise_core import RLS_PROTECTED_TABLES, enforce_rls_role, rls_policy_problems, rls_role_problems, set_rls_org
from app.iam import effective_permissions
from app.models import AuditLog, AuthSession, EnterpriseAuditEvent, Membership, User, now_utc
from app.security import hash_password, make_token
from tests.test_enterprise_core import env  # noqa: F401  (fixture used by sw)
from tests.test_legacy_software_rls_increment7 import sw, sw_role  # noqa: F401  (fixtures)

C = "/api/companies/{c}"
DENIED = "ليست لديك الصلاحية المطلوبة"
NOT_FOUND = "الشركة غير موجودة"
MEMBER_NF = "العضو غير موجود"
ROLE_HEADER = {"owner": "owner_a", "admin": "admin_a", "manager": "manager_a", "operator": "operator_a", "viewer": "viewer_a"}
ALL = ("owner", "admin", "manager", "operator", "viewer")
OA = ("owner", "admin")
OAM = ("owner", "admin", "manager")
O = ("owner",)
PW = "x" * 14


def add_user(Session, name, memberships):
    """Create a user (password PW) with {org: role} memberships and a valid session; returns (user_id, headers)."""
    db = Session()
    u = User(email=f"{name}@example.com", full_name=name, password_hash=hash_password(PW))
    db.add(u); db.flush()
    for org, role in memberships.items():
        db.add(Membership(user_id=u.id, company_id=org, role=role))
    tok = make_token(u.id, u.token_version)
    sid = jwt.decode(tok, settings.jwt_secret, algorithms=[settings.jwt_algorithm])["sid"]
    db.add(AuthSession(session_id=sid, user_id=u.id, expires_at=now_utc() + timedelta(hours=1)))
    db.commit(); uid = u.id; db.close()
    return uid, {"Authorization": f"Bearer {tok}"}


def uid_of(Session, name):
    db = Session()
    try:
        return db.query(User).filter_by(email=f"{name}@t.local").one().id
    finally:
        db.close()


def audit_actions(Session, org):
    db = Session()
    try:
        return [e.action for e in db.query(EnterpriseAuditEvent).filter_by(organization_id=org).order_by(EnterpriseAuditEvent.seq)]
    finally:
        db.close()


def state(Session, org):
    """Members/roles of `org` plus global flags of every user: must be identical after denied calls."""
    db = Session()
    try:
        members = sorted((m.user_id, m.role) for m in db.query(Membership).filter_by(company_id=org))
        users = sorted((u.id, u.is_active, u.token_version) for u in db.query(User))
        return members, users
    finally:
        db.close()


def rename(Session, org, name):
    """Fixture companies are called 'A'/'B' (1 char) but the transfer confirmation needs >= 2 characters."""
    db = Session()
    db.execute(text("UPDATE companies SET name = :n WHERE id = :i"), {"n": name, "i": org}); db.commit(); db.close()
    return name


def call(client, method, url, hdrs, body=None):
    fn = getattr(client, method)
    return fn(url, json=body, headers=hdrs) if body is not None else fn(url, headers=hdrs)


def role_of(Session, org, uid):
    db = Session()
    try:
        m = db.query(Membership).filter_by(company_id=org, user_id=uid).first()
        return m.role if m else None
    finally:
        db.close()


def new_member(email, role="viewer"):
    return {"email": email, "full_name": "New Member", "password": "p" * 14, "role": role}


# ----------------------------------------------------------------------------- (a) behaviour unchanged, authorized
def test_authorized_flow_unchanged_shapes_and_status_codes(sw):
    client, ids, h, Session = sw
    a = ids["a"]
    b = C.format(c=a)
    # add (new user)
    r = client.post(f"{b}/members", json=new_member("n1@example.com", "manager"), headers=h["admin_a"])
    assert r.status_code == 200 and set(r.json()) == {"user_id", "email", "role", "message"}
    assert r.json()["role"] == "manager" and r.json()["email"] == "n1@example.com"
    assert r.json()["message"] == "تمت إضافة العضو. سلّمه بيانات الدخول عبر قناة آمنة."
    n1 = r.json()["user_id"]
    r = client.post(f"{b}/members", json=new_member("n1@example.com"), headers=h["owner_a"])
    assert r.status_code == 409 and r.json() == {"detail": "المستخدم عضو بالفعل"}
    assert client.post(f"{b}/members", json={**new_member("n2@example.com"), "role": "owner"}, headers=h["owner_a"]).status_code == 422
    assert client.post(f"{b}/members", json={"email": "bad"}, headers=h["owner_a"]).status_code == 422
    # existing global user (member of B) is attached with NO consent: legacy behaviour, threat X2 still open (10e)
    ext, _ = add_user(Session, "ext", {ids["b"]: "viewer"})
    r = client.post(f"{b}/members", json=new_member("ext@example.com", "viewer"), headers=h["owner_a"])
    assert r.status_code == 200 and r.json()["user_id"] == ext
    # list: shape, global is_active
    for who in ("owner_a", "admin_a", "manager_a"):
        r = client.get(f"{b}/members", headers=h[who])
        assert r.status_code == 200, who
        assert all(set(x) == {"user_id", "email", "full_name", "role", "is_active", "status"} for x in r.json())
        assert len(r.json()) == 7                       # 5 fixture members (incl. operator) + n1 + owner_b
    # change role
    r = client.patch(f"{b}/members/{n1}", json={"role": "operator"}, headers=h["admin_a"])
    assert r.status_code == 200 and r.json() == {"user_id": n1, "role": "operator"}
    assert role_of(Session, a, n1) == "operator"
    assert client.patch(f"{b}/members/{n1}", json={"role": "owner"}, headers=h["owner_a"]).status_code == 422
    assert client.patch(f"{b}/members/999999", json={"role": "viewer"}, headers=h["owner_a"]).json() == {"detail": MEMBER_NF}
    # status (10d): PER-ORGANIZATION suspension; users.is_active / token_version are NOT touched; idempotent no-op second call
    db = Session(); tv0 = db.get(User, n1).token_version; db.close()
    r = client.patch(f"{b}/members/{n1}/status", json={"is_active": False}, headers=h["owner_a"])
    assert r.status_code == 200 and r.json() == {"user_id": n1, "is_active": False, "status": "suspended", "message": "تم تحديث حالة العضو في هذه الشركة فقط"}
    db = Session(); u = db.get(User, n1); assert (u.is_active, u.token_version) == (True, tv0); db.close()
    r = client.patch(f"{b}/members/{n1}/status", json={"is_active": False}, headers=h["owner_a"])
    assert r.status_code == 200 and r.json()["is_active"] is False
    r = client.get(f"{b}/members", headers=h["owner_a"])
    assert [x["is_active"] for x in r.json() if x["user_id"] == n1] == [False]
    r = client.patch(f"{b}/members/{n1}/status", json={"is_active": True}, headers=h["owner_a"])
    assert r.status_code == 200 and r.json()["is_active"] is True
    db = Session(); assert (db.get(User, n1).is_active, db.get(User, n1).token_version) == (True, tv0); db.close()
    # remove
    r = client.delete(f"{b}/members/{n1}", headers=h["admin_a"])
    assert r.status_code == 200 and r.json() == {"ok": True}
    assert role_of(Session, a, n1) is None
    assert client.delete(f"{b}/members/{n1}", headers=h["admin_a"]).json() == {"detail": MEMBER_NF}
    # legacy audit_logs rows
    actions = [x["action"] for x in client.get(f"{b}/audit?limit=100", headers=h["owner_a"]).json()["items"]]
    for name in ("member.added", "member.role_changed", "member.status_changed", "member.removed"):
        assert name in actions, name
    # unauthenticated: still 401
    assert client.get(f"{b}/members").status_code == 401


def test_transfer_ownership_flow_and_global_effects(sw):
    client, ids, h, Session = sw
    a = ids["a"]
    b = C.format(c=a)
    owner, admin = uid_of(Session, "owner_a"), uid_of(Session, "admin_a")
    inactive, _ = add_user(Session, "inactive_a", {a: "viewer"})
    outsider = uid_of(Session, "owner_b")
    name = rename(Session, a, "Alpha Co")
    assert client.post(f"{b}/ownership/transfer", json={"target_user_id": admin, "confirm_company_name": "wrong"}, headers=h["owner_a"]).json() == {"detail": "اسم الشركة غير مطابق؛ لم يتم نقل الملكية"}
    assert client.post(f"{b}/ownership/transfer", json={"target_user_id": owner, "confirm_company_name": name}, headers=h["owner_a"]).json() == {"detail": "اختر عضوًا آخر لنقل الملكية إليه"}
    assert client.post(f"{b}/ownership/transfer", json={"target_user_id": 999999, "confirm_company_name": name}, headers=h["owner_a"]).json() == {"detail": "المستخدم المستهدف غير موجود أو غير نشط"}
    r = client.post(f"{b}/ownership/transfer", json={"target_user_id": outsider, "confirm_company_name": name}, headers=h["owner_a"])
    assert r.status_code == 400 and r.json() == {"detail": "يجب أن يكون المستخدم عضوًا في الشركة قبل نقل الملكية"}
    assert client.patch(f"{b}/members/{inactive}/status", json={"is_active": False}, headers=h["owner_a"]).status_code == 200
    r = client.post(f"{b}/ownership/transfer", json={"target_user_id": inactive, "confirm_company_name": name}, headers=h["owner_a"])
    assert r.status_code == 404 and r.json() == {"detail": "المستخدم المستهدف غير موجود أو غير نشط"}
    assert client.post(f"{b}/ownership/transfer", json={"target_user_id": 0, "confirm_company_name": name}, headers=h["owner_a"]).status_code == 422
    db = Session(); tv = {u: db.get(User, u).token_version for u in (owner, admin)}; db.close()
    r = client.post(f"{b}/ownership/transfer", json={"target_user_id": admin, "confirm_company_name": f" {name} "}, headers=h["owner_a"])
    assert r.status_code == 200
    assert r.json() == {"company_id": a, "previous_owner_user_id": owner, "previous_owner_role": "admin", "new_owner_user_id": admin,
                        "new_owner_role": "owner", "message": "تم نقل الملكية. سيحتاج الطرفان إلى تسجيل الدخول مجددًا."}
    assert role_of(Session, a, owner) == "admin" and role_of(Session, a, admin) == "owner"
    db = Session(); assert {u: db.get(User, u).token_version for u in (owner, admin)} == {u: v + 1 for u, v in tv.items()}; db.close()
    # both old tokens are dead (global token bump, unchanged)
    assert client.get(f"{b}/members", headers=h["owner_a"]).status_code == 401
    assert client.get(f"{b}/members", headers=h["admin_a"]).status_code == 401
    assert "company.ownership_transferred" in [x.action for x in Session().query(AuditLog).filter_by(company_id=a)]


# ----------------------------------------------------------------------------- (b) role matrix
def matrix(a, target, other):
    b = C.format(c=a)
    return [
        ("add", "post", f"{b}/members", lambda i: new_member(f"m{i}@example.com"), OA),
        ("list", "get", f"{b}/members", lambda i: None, OAM),
        ("role", "patch", f"{b}/members/{target}", lambda i: {"role": "operator" if i % 2 else "viewer"}, OA),
        ("status", "patch", f"{b}/members/{target}/status", lambda i: {"is_active": bool(i % 2)}, O),
        ("transfer", "post", f"{b}/ownership/transfer", lambda i: {"target_user_id": other, "confirm_company_name": "WRONG"}, O),
        ("remove", "delete", f"{b}/members/{{rm}}", lambda i: None, OA),
    ]


def test_role_matrix_every_route_every_role_matches_legacy_gate(sw):
    client, ids, h, Session = sw
    a = ids["a"]
    target, _ = add_user(Session, "target_a", {a: "viewer"})
    other = uid_of(Session, "admin_a")
    table = matrix(a, target, other)
    before = state(Session, a)
    denied_total, i = 0, 0
    for name, method, url, body, allowed in table:       # pass 1: denials -> 403 + legacy body, nothing mutated
        for role in ALL:
            if role in allowed:
                continue
            i += 1; denied_total += 1
            r = call(client, method, url.format(rm=target), h[ROLE_HEADER[role]], body(i))
            assert r.status_code == 403 and r.json() == {"detail": DENIED}, (name, role, r.status_code, r.text)
    assert state(Session, a) == before
    assert audit_actions(Session, a).count("authz.deny") == denied_total > 0
    for name, method, url, body, allowed in table:       # pass 2: allowed roles are never 403 / company-404
        for role in allowed:
            i += 1
            victim = add_user(Session, f"rm{i}", {a: "viewer"})[0] if name == "remove" else target
            r = call(client, method, url.format(rm=victim), h[ROLE_HEADER[role]], body(i))
            assert r.status_code != 403, (name, role, r.text)
            assert r.status_code != 404 or r.json().get("detail") != NOT_FOUND, (name, role)
            if name != "transfer":
                assert r.status_code == 200, (name, role, r.status_code, r.text)
            else:
                assert r.status_code == 400 and r.json() == {"detail": "اسم الشركة غير مطابق؛ لم يتم نقل الملكية"}


def test_handler_internal_admin_and_owner_checks_unchanged(sw):
    client, ids, h, Session = sw
    a = ids["a"]
    b = C.format(c=a)
    admin2, _ = add_user(Session, "admin2_a", {a: "admin"})
    viewer = uid_of(Session, "viewer_a")
    admin = uid_of(Session, "admin_a")
    owner = uid_of(Session, "owner_a")
    GRANT, ALTER = "منح صلاحية admin متاح لمالك الشركة فقط", "تعديل صلاحيات admin متاح لمالك الشركة فقط"
    REMOVE = "إزالة مسؤول admin متاحة لمالك الشركة فقط"
    before = state(Session, a)
    denies0 = audit_actions(Session, a).count("authz.deny")
    # admin cannot grant / alter / remove admin
    r = client.post(f"{b}/members", json=new_member("g@example.com", "admin"), headers=h["admin_a"])
    assert r.status_code == 403 and r.json() == {"detail": GRANT}
    r = client.patch(f"{b}/members/{viewer}", json={"role": "admin"}, headers=h["admin_a"])
    assert r.status_code == 403 and r.json() == {"detail": ALTER}
    r = client.patch(f"{b}/members/{admin2}", json={"role": "viewer"}, headers=h["admin_a"])
    assert r.status_code == 403 and r.json() == {"detail": ALTER}
    r = client.delete(f"{b}/members/{admin2}", headers=h["admin_a"])
    assert r.status_code == 403 and r.json() == {"detail": REMOVE}
    assert state(Session, a) == before
    assert audit_actions(Session, a).count("authz.deny") == denies0 + 4        # handler-level denials are chained too
    # owner target / self: 403 for admin and owner alike, legacy messages
    OWN_ROLE = "لا يمكن تغيير دور المالك من خلال تعديل الأدوار؛ استخدم نقل ملكية محميًا"
    r = client.patch(f"{b}/members/{owner}", json={"role": "viewer"}, headers=h["admin_a"])
    assert r.status_code == 403 and r.json() == {"detail": OWN_ROLE}
    assert client.patch(f"{b}/members/{admin}", json={"role": "viewer"}, headers=h["admin_a"]).json() == {"detail": "لا يمكنك تغيير دور حسابك بنفسك"}
    assert client.patch(f"{b}/members/{owner}", json={"role": "viewer"}, headers=h["owner_a"]).json() == {"detail": "لا يمكنك تغيير دور حسابك بنفسك"}
    assert client.delete(f"{b}/members/{owner}", headers=h["admin_a"]).json() == {"detail": "لا يمكن حذف مالك الشركة؛ انقل الملكية عبر إجراء إداري مخصص"}
    assert client.delete(f"{b}/members/{admin}", headers=h["admin_a"]).json() == {"detail": "لا يمكنك إزالة عضويتك بنفسك"}
    assert client.patch(f"{b}/members/{owner}/status", json={"is_active": False}, headers=h["owner_a"]).json() == {"detail": "لا يمكنك تعطيل حسابك بنفسك"}
    assert client.patch(f"{b}/members/999999/status", json={"is_active": False}, headers=h["owner_a"]).json() == {"detail": "العضو غير موجود في هذه الشركة"}
    assert client.patch(f"{b}/members/{uid_of(Session, 'owner_b')}/status", json={"is_active": False}, headers=h["owner_a"]).json() == {"detail": "العضو غير موجود في هذه الشركة"}
    assert state(Session, a) == before
    # owner may grant / alter / remove admin
    assert client.post(f"{b}/members", json=new_member("g@example.com", "admin"), headers=h["owner_a"]).status_code == 200
    assert client.patch(f"{b}/members/{viewer}", json={"role": "admin"}, headers=h["owner_a"]).status_code == 200
    assert client.patch(f"{b}/members/{viewer}", json={"role": "viewer"}, headers=h["owner_a"]).status_code == 200
    assert client.delete(f"{b}/members/{admin2}", headers=h["owner_a"]).json() == {"ok": True}
    # admin may still manage operational roles
    assert client.patch(f"{b}/members/{viewer}", json={"role": "manager"}, headers=h["admin_a"]).status_code == 200


def test_permissions_in_iam_policy():
    perms = {r: set(effective_permissions(r)) for r in ALL}
    assert [r for r in ALL if "members.read" in perms[r]] == list(OAM)
    assert [r for r in ALL if "members.manage" in perms[r]] == list(OA)
    for perm in ("members.manage_admin", "members.suspend", "company.transfer_ownership"):
        assert [r for r in ALL if perm in perms[r]] == list(O), perm


def test_new_permissions_listed_in_iam_permissions_route(sw):
    client, ids, h, Session = sw
    r = client.get(f"{C.format(c=ids['a'])}/iam/permissions", headers=h["owner_a"])
    assert r.status_code == 200
    assert {"members.suspend", "company.transfer_ownership"} <= set(r.json()["permissions"])
    r = client.get(f"{C.format(c=ids['a'])}/iam/permissions", headers=h["admin_a"])
    assert not {"members.suspend", "company.transfer_ownership"} & set(r.json()["permissions"])


# ----------------------------------------------------------------------------- (c) cross-tenant isolation
def test_cross_tenant_access_is_404_and_leaks_nothing(sw):
    client, ids, h, Session = sw
    a, b = ids["a"], ids["b"]
    ba, bb = C.format(c=a), C.format(c=b)
    rename(Session, a, "Alpha Co"); rename(Session, b, "Beta Co")
    va = uid_of(Session, "viewer_a")
    before = state(Session, a)
    probes = [("post", f"{ba}/members", new_member("evil@example.com")), ("get", f"{ba}/members", None),
              ("patch", f"{ba}/members/{va}", {"role": "admin"}), ("patch", f"{ba}/members/{va}/status", {"is_active": False}),
              ("post", f"{ba}/ownership/transfer", {"target_user_id": uid_of(Session, "owner_b"), "confirm_company_name": "Alpha Co"}),
              ("delete", f"{ba}/members/{va}", None)]
    for method, url, body in probes:
        r = call(client, method, url, h["owner_b"], body)
        assert r.status_code == 404 and r.json() == {"detail": NOT_FOUND}, (method, url, r.status_code, r.text)
    assert state(Session, a) == before
    assert "authz.deny" not in audit_actions(Session, a) and "authz.allow" not in audit_actions(Session, a)
    # B's own company with A's user id: not a member there (legacy messages), A untouched
    assert client.patch(f"{bb}/members/{va}", json={"role": "admin"}, headers=h["owner_b"]).json() == {"detail": MEMBER_NF}
    assert client.delete(f"{bb}/members/{va}", headers=h["owner_b"]).json() == {"detail": MEMBER_NF}
    assert client.patch(f"{bb}/members/{va}/status", json={"is_active": False}, headers=h["owner_b"]).json() == {"detail": "العضو غير موجود في هذه الشركة"}
    r = client.post(f"{bb}/ownership/transfer", json={"target_user_id": va, "confirm_company_name": "Beta Co"}, headers=h["owner_b"])
    assert r.status_code == 400
    assert state(Session, a) == before
    # lists contain only own rows; a member of A cannot reach B
    assert [x["email"] for x in client.get(f"{bb}/members", headers=h["owner_b"]).json()] == ["owner_b@t.local"]
    assert {x["email"] for x in client.get(f"{ba}/members", headers=h["owner_a"]).json()} >= {"owner_a@t.local", "admin_a@t.local"}
    assert "owner_b@t.local" not in {x["email"] for x in client.get(f"{ba}/members", headers=h["owner_a"]).json()}
    assert client.get(f"{bb}/members", headers=h["admin_a"]).status_code == 404


# ----------------------------------------------------------------------------- (d) PostgreSQL, NOBYPASSRLS role
def test_pg_members_routes_as_nosuperuser_role_and_db_enforced_isolation(sw_role):
    client, ids, h, OwnerSession, AppSession, app_engine, owner_engine, role, set_config_calls = sw_role
    a, b = ids["a"], ids["b"]
    with app_engine.connect() as c:
        assert c.execute(text("SELECT rolsuper, rolbypassrls FROM pg_roles WHERE rolname = current_user")).one() == (False, False)
        assert rls_role_problems(c) == []
        assert "memberships" in RLS_PROTECTED_TABLES
        assert rls_policy_problems(c) == []
    assert enforce_rls_role(app_engine, "production") == []
    rename(OwnerSession, a, "Alpha Co"); rename(OwnerSession, b, "Beta Co")
    ba, bb = C.format(c=a), C.format(c=b)
    multi, mh = add_user(OwnerSession, "multi", {a: "viewer", b: "viewer"})

    # --- all six routes work under the role for both tenants (inserts pass WITH CHECK) -----------------------------
    r = client.post(f"{ba}/members", json=new_member("pg1@example.com", "manager"), headers=h["owner_a"]); assert r.status_code == 200, r.text
    pg1 = r.json()["user_id"]
    r = client.post(f"{bb}/members", json=new_member("pgb@example.com", "viewer"), headers=h["owner_b"]); assert r.status_code == 200, r.text
    pgb = r.json()["user_id"]
    assert len(client.get(f"{ba}/members", headers=h["manager_a"]).json()) == 7          # 5 fixture members + multi + pg1
    assert client.patch(f"{ba}/members/{pg1}", json={"role": "operator"}, headers=h["admin_a"]).status_code == 200
    assert client.patch(f"{ba}/members/{pg1}/status", json={"is_active": False}, headers=h["owner_a"]).status_code == 200
    assert client.patch(f"{ba}/members/{pg1}/status", json={"is_active": True}, headers=h["owner_a"]).status_code == 200
    assert client.delete(f"{ba}/members/{pg1}", headers=h["admin_a"]).json() == {"ok": True}
    assert client.patch(f"{bb}/members/{pgb}", json={"role": "operator"}, headers=h["owner_b"]).status_code == 200
    assert client.delete(f"{bb}/members/{pgb}", headers=h["owner_b"]).json() == {"ok": True}
    # authorization and cross-tenant behaviour hold under the role too
    assert client.post(f"{ba}/members", json=new_member("pg2@example.com"), headers=h["viewer_a"]).status_code == 403
    assert client.get(f"{ba}/members", headers=h["owner_b"]).status_code == 404
    assert client.patch(f"{bb}/members/{uid_of(OwnerSession, 'viewer_a')}", json={"role": "admin"}, headers=h["owner_b"]).json() == {"detail": MEMBER_NF}
    # transfer under the role
    admin = uid_of(OwnerSession, "admin_a")
    r = client.post(f"{ba}/ownership/transfer", json={"target_user_id": admin, "confirm_company_name": "Alpha Co"}, headers=h["owner_a"])
    assert r.status_code == 200, r.text
    assert {str(a), str(b)} <= set(set_config_calls)

    # --- login and /api/me keep working (unscoped sessions); multi-company user still sees ALL their companies --------
    r = client.post("/api/auth/login", data={"username": "multi@example.com", "password": PW})
    assert r.status_code == 200, r.text
    me = client.get("/api/me", headers={"Authorization": f"Bearer {r.json()['access_token']}"})
    assert me.status_code == 200 and sorted(c["id"] for c in me.json()["companies"]) == sorted([a, b])
    me = client.get("/api/me", headers=mh)
    assert sorted(c["id"] for c in me.json()["companies"]) == sorted([a, b])
    # security-audit fan-out (user-scoped, unset org) still reaches every org of the user
    assert client.post("/api/auth/logout", headers=mh).status_code == 200
    owner = OwnerSession()
    for org in (a, b):
        assert owner.execute(text("SELECT count(*) FROM audit_logs WHERE company_id = :o AND action = 'auth.session.logout' AND actor_user_id = :u"),
                             {"o": org, "u": multi}).scalar() == 1, org
    # --- the DATABASE blocks cross-tenant access with the application filter removed ---------------------------------
    for org in (a, b):
        assert owner.execute(text("SELECT count(*) FROM memberships WHERE company_id = :o"), {"o": org}).scalar() > 0
    b_user = owner.execute(text("SELECT user_id FROM memberships WHERE company_id = :o LIMIT 1"), {"o": b}).scalar()
    owner.close()
    db = AppSession()
    set_rls_org(db, a)
    assert db.execute(text("SELECT count(*) FROM memberships WHERE company_id = :o"), {"o": b}).scalar() == 0
    total = db.execute(text("SELECT count(*) FROM memberships")).scalar()
    assert total == db.execute(text("SELECT count(*) FROM memberships WHERE company_id = :o"), {"o": a}).scalar() > 0
    assert db.execute(text("UPDATE memberships SET role = 'viewer' WHERE company_id = :o"), {"o": b}).rowcount == 0
    assert db.execute(text("DELETE FROM memberships WHERE company_id = :o"), {"o": b}).rowcount == 0
    assert db.execute(text("UPDATE memberships SET role = role WHERE company_id = :o"), {"o": a}).rowcount > 0
    db.rollback()
    set_rls_org(db, a)
    with pytest.raises(DBAPIError, match="row-level security"):
        db.execute(text("INSERT INTO memberships (user_id, company_id, role) VALUES (:u, :b, 'viewer')"), {"u": uid_of(OwnerSession, "viewer_a"), "b": b})
    db.rollback(); db.close()
    owner = OwnerSession()
    assert owner.execute(text("SELECT count(*) FROM memberships WHERE company_id = :o AND user_id = :u"), {"o": b, "u": uid_of(OwnerSession, "viewer_a")}).scalar() == 0
    owner.close()
    from app.rls_system import system_scope
    db = AppSession()      # unscoped session is STRICT since 0041 (no rows); only the explicit system scope sees all
    assert db.execute(text("SELECT count(DISTINCT company_id) FROM memberships")).scalar() == 0
    db.rollback()
    with system_scope(db, "system_test"):
        assert db.execute(text("SELECT count(DISTINCT company_id) FROM memberships")).scalar() == 2
    db.rollback(); db.close()


def test_pg_migration_0035_policy_present(sw):
    client, ids, h, Session = sw
    engine = Session.kw["bind"]
    if engine.dialect.name != "postgresql":
        pytest.skip("requires PostgreSQL (TEST_DATABASE_URL)")
    with engine.connect() as c:
        rows = {r[0]: (r[1], r[2]) for r in c.execute(text(
            "SELECT relname, relrowsecurity, relforcerowsecurity FROM pg_class WHERE relname = 'memberships'"))}
        pols = c.execute(text("SELECT qual, with_check FROM pg_policies WHERE policyname = 'tenant_isolation' AND tablename = 'memberships'")).all()
    assert rows == {"memberships": (True, True)} and len(pols) == 1
    qual, check = pols[0]
    assert "app.current_org_id" in qual and "company_id" in qual and qual == check
