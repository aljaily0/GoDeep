"""Increment 10c: one owner per company enforced by the DB (migration 0036) + row locks/re-checks + IntegrityError -> 409.

(d) one-owner invariants (SQLite + PostgreSQL), migration pre-flight (PostgreSQL scratch DB),
(g) concurrency on PostgreSQL with real parallel requests (threads sharing the TestClient; every request gets its own
SQLAlchemy session/connection via the `env` override, handlers run in the Starlette threadpool). Every wait has a timeout so
a deadlock FAILS the test instead of hanging.
"""
import os
import threading
from concurrent.futures import ThreadPoolExecutor

import jwt
import pytest
from sqlalchemy import create_engine, text
from sqlalchemy.exc import IntegrityError

from app.config import settings
from app.models import AuthSession, Company, Membership, User, now_utc
from app.security import hash_password, make_token
from tests.test_enterprise_core import env  # noqa: F401
from tests.test_legacy_members_rls_increment10 import (  # noqa: F401
    C, PW, add_user, new_member, rename, role_of, uid_of)
from tests.test_legacy_software_rls_increment7 import sw  # noqa: F401
from datetime import timedelta

TIMEOUT = 90
OWNER_CONFLICT = "تعذر إتمام العملية بسبب تعارض متزامن؛ يجب أن يكون للشركة مالك واحد فقط. أعد المحاولة"


def is_pg(Session):
    return Session.kw["bind"].dialect.name == "postgresql"


def need_pg(Session):
    if not is_pg(Session):
        pytest.skip("concurrency tests need PostgreSQL (row locks are a no-op on SQLite)")
    # A stuck lock wait must FAIL fast (error -> 5xx -> assertion), never hang the run: database-level lock/idle-in-transaction timeouts for every
    # NEW connection of this scratch DB (the pool is disposed so no old connection without them survives).
    engine = Session.kw["bind"]
    name = engine.url.database
    with engine.connect().execution_options(isolation_level="AUTOCOMMIT") as conn:
        conn.execute(text(f'ALTER DATABASE "{name}" SET lock_timeout = \'30s\''))
        conn.execute(text(f'ALTER DATABASE "{name}" SET idle_in_transaction_session_timeout = \'120s\''))
    engine.dispose()


def login(Session, uid):
    """Fresh header for uid after a transfer bumped token_version."""
    db = Session()
    u = db.get(User, uid)
    tok = make_token(u.id, u.token_version)
    sid = jwt.decode(tok, settings.jwt_secret, algorithms=[settings.jwt_algorithm])["sid"]
    db.add(AuthSession(session_id=sid, user_id=uid, expires_at=now_utc() + timedelta(hours=1)))
    db.commit(); db.close()
    return {"Authorization": f"Bearer {tok}"}


def owners(Session, org):
    db = Session()
    try:
        return [(m.user_id, db.get(User, m.user_id).is_active)
                for m in db.query(Membership).filter_by(company_id=org, role="owner")]
    finally:
        db.close()


def transfer(client, org, name, hdr, target):
    return client.post(f"{C.format(c=org)}/ownership/transfer", json={"confirm_company_name": name, "target_user_id": target}, headers=hdr)


def run_parallel(*fns):
    """Run callables simultaneously (barrier) and return their results; a hang fails the test."""
    barrier = threading.Barrier(len(fns))

    def wrap(fn):
        barrier.wait(timeout=30)
        return fn()

    pool = ThreadPoolExecutor(max_workers=len(fns))
    try:
        futures = [pool.submit(wrap, fn) for fn in fns]
        return [f.result(timeout=TIMEOUT) for f in futures]
    finally:
        pool.shutdown(wait=False, cancel_futures=True)


# ----------------------------------------------------------------------------- (d) invariants
def test_owner_cannot_be_demoted_removed_or_suspended_unchanged(sw):
    client, ids, h, Session = sw
    a = ids["a"]; b = C.format(c=a); oid = uid_of(Session, "owner_a")
    assert client.patch(f"{b}/members/{oid}", json={"role": "admin"}, headers=h["admin_a"]).status_code == 403
    assert client.delete(f"{b}/members/{oid}", headers=h["admin_a"]).status_code == 403
    assert client.patch(f"{b}/members/{oid}/status", json={"is_active": False}, headers=h["admin_a"]).status_code == 403
    assert owners(Session, a) == [(oid, True)]


def test_transfer_sequences_keep_exactly_one_active_owner(sw):
    client, ids, h, Session = sw
    a = ids["a"]; name = rename(Session, a, "Alpha Co")
    o, ad, mg = uid_of(Session, "owner_a"), uid_of(Session, "admin_a"), uid_of(Session, "manager_a")   # 5 members (>2)
    assert transfer(client, a, name, h["owner_a"], ad).status_code == 200
    assert owners(Session, a) == [(ad, True)] and role_of(Session, a, o) == "admin"
    # back and forth: the new owner hands it back, then to a third member
    assert transfer(client, a, name, login(Session, ad), o).status_code == 200
    assert owners(Session, a) == [(o, True)] and role_of(Session, a, ad) == "admin"
    assert transfer(client, a, name, login(Session, o), mg).status_code == 200
    assert owners(Session, a) == [(mg, True)]
    # old owner no longer owner: 403 and nothing changes
    assert transfer(client, a, name, login(Session, o), ad).status_code == 403
    assert owners(Session, a) == [(mg, True)]


def test_member_counts_one_two_and_more(sw):
    client, ids, h, Session = sw
    b = ids["b"]; name = rename(Session, b, "Beta Co"); ob = uid_of(Session, "owner_b")
    # count == 1: only the owner; transferring to self/non-member is refused, still one owner
    assert transfer(client, b, name, h["owner_b"], ob).status_code == 400
    assert owners(Session, b) == [(ob, True)]
    # count == 2
    m1, _ = add_user(Session, "m1", {b: "manager"})
    assert transfer(client, b, name, h["owner_b"], m1).status_code == 200
    assert owners(Session, b) == [(m1, True)]
    # count > 2 (mixed roles)
    m2, _ = add_user(Session, "m2", {b: "viewer"}); m3, _ = add_user(Session, "m3", {b: "operator"})
    assert transfer(client, b, name, login(Session, m1), m3).status_code == 200
    assert owners(Session, b) == [(m3, True)]
    assert sorted(role_of(Session, b, u) for u in (ob, m1, m2, m3)) == ["admin", "admin", "owner", "viewer"]


def test_direct_sql_second_owner_rejected(sw):
    client, ids, h, Session = sw
    a = ids["a"]; viewer = uid_of(Session, "viewer_a")
    db = Session()
    with pytest.raises(IntegrityError):
        db.execute(text("UPDATE memberships SET role='owner' WHERE company_id=:c AND user_id=:u"), {"c": a, "u": viewer})
        db.commit()
    db.rollback(); db.close()
    db = Session()
    db.add(Membership(user_id=viewer, company_id=ids["b"], role="owner"))
    with pytest.raises(IntegrityError):
        db.commit()
    db.rollback(); db.close()
    assert len(owners(Session, a)) == 1 and len(owners(Session, ids["b"])) == 1


def test_integrity_error_on_role_commit_is_409_not_500(sw, monkeypatch):
    """Defence in depth: if the DB ever rejects a role write (unique-owner), the route answers 409 with the documented text."""
    client, ids, h, Session = sw
    a = ids["a"]; viewer = uid_of(Session, "viewer_a")
    from sqlalchemy.orm import Session as SASession
    real = SASession.commit
    calls = {"n": 0}

    def boom(self):
        if not any(isinstance(o, Membership) for o in self.dirty):      # let the authz/audit commits through
            return real(self)
        calls["n"] += 1
        raise IntegrityError("stmt", {}, Exception("uq_memberships_one_owner"))
    monkeypatch.setattr(SASession, "commit", boom)
    r = client.patch(f"{C.format(c=a)}/members/{viewer}", json={"role": "manager"}, headers=h["owner_a"])
    monkeypatch.setattr(SASession, "commit", real)
    assert calls["n"] == 1 and r.status_code == 409 and r.json() == {"detail": OWNER_CONFLICT}
    assert role_of(Session, a, viewer) == "viewer"


def test_add_member_duplicate_still_409_text(sw):
    client, ids, h, Session = sw
    b = C.format(c=ids["a"])
    assert client.post(f"{b}/members", json=new_member("dup@example.com"), headers=h["owner_a"]).status_code == 200
    r = client.post(f"{b}/members", json=new_member("dup@example.com"), headers=h["admin_a"])
    assert r.status_code == 409 and r.json() == {"detail": "المستخدم عضو بالفعل"}


# ----------------------------------------------------------------------------- migration pre-flight (PostgreSQL)
def _seed_company(engine, owners_n, tag):
    with engine.begin() as conn:
        cid = conn.execute(text("INSERT INTO companies (name, created_at) VALUES (:n, now()) RETURNING id"), {"n": f"Co {tag}"}).scalar()
        for i in range(owners_n):
            uid = conn.execute(text(
                "INSERT INTO users (email, full_name, password_hash, is_active, token_version, created_at, mfa_enabled) "
                "VALUES (:e, 'u', 'x', true, 0, now(), false) RETURNING id"), {"e": f"{tag}{i}@x.local"}).scalar()
            conn.execute(text("INSERT INTO memberships (user_id, company_id, role) VALUES (:u, :c, 'owner')"), {"u": uid, "c": cid})
        return cid


def test_migration_0036_preflight_and_index_pg():
    from tests.conftest import make_scratch_database, run_alembic
    base_url = os.getenv("TEST_DATABASE_URL")
    if not base_url:
        pytest.skip("requires disposable PostgreSQL TEST_DATABASE_URL")
    url, drop = make_scratch_database(base_url)
    try:
        assert run_alembic(url, "upgrade", "0035_memberships_rls").returncode == 0
        engine = create_engine(url)
        with engine.begin() as conn:   # 0001 builds the schema from the current models (index included): simulate a legacy DB
            conn.execute(text("DROP INDEX IF EXISTS uq_memberships_one_owner"))
        zero = _seed_company(engine, 0, "zero")
        two = _seed_company(engine, 2, "two")
        r = run_alembic(url, "upgrade", "0036_memberships_one_owner")
        out = r.stdout + r.stderr
        assert r.returncode != 0 and f"company_id={zero} (owners=0)" in out and f"company_id={two} (owners=2)" in out
        with engine.connect() as conn:       # nothing applied, nothing auto-fixed
            assert conn.execute(text("SELECT COUNT(*) FROM pg_indexes WHERE indexname='uq_memberships_one_owner'")).scalar() == 0
            assert conn.execute(text("SELECT COUNT(*) FROM memberships WHERE company_id=:c AND role='owner'"), {"c": two}).scalar() == 2
        with engine.begin() as conn:         # clean the data by hand: 0 owners -> 1 owner, 2 owners -> 1 owner
            conn.execute(text("UPDATE memberships SET role='admin' WHERE id IN (SELECT MAX(id) FROM memberships WHERE company_id=:c)"), {"c": two})
        _seed_company(engine, 1, "one")
        with engine.begin() as conn:
            conn.execute(text("DELETE FROM companies WHERE id=:c"), {"c": zero})
        r = run_alembic(url, "upgrade", "0036_memberships_one_owner")
        assert r.returncode == 0, r.stdout + r.stderr
        with engine.connect() as conn:
            assert conn.execute(text("SELECT indexdef FROM pg_indexes WHERE indexname='uq_memberships_one_owner'")).scalar().count("UNIQUE") == 1
        with pytest.raises(IntegrityError):
            with engine.begin() as conn:
                conn.execute(text("INSERT INTO memberships (user_id, company_id, role) "
                                  "SELECT user_id, company_id, 'owner' FROM memberships WHERE company_id=:c AND role='admin' LIMIT 1"), {"c": two})
        assert run_alembic(url, "downgrade", "0035_memberships_rls").returncode == 0
        with engine.connect() as conn:
            assert conn.execute(text("SELECT COUNT(*) FROM pg_indexes WHERE indexname='uq_memberships_one_owner'")).scalar() == 0
        assert run_alembic(url, "upgrade", "head").returncode == 0
        engine.dispose()
    finally:
        drop()


def test_migration_0036_clean_empty_database_pg():
    from tests.conftest import make_scratch_database, run_alembic
    base_url = os.getenv("TEST_DATABASE_URL")
    if not base_url:
        pytest.skip("requires disposable PostgreSQL TEST_DATABASE_URL")
    url, drop = make_scratch_database(base_url)
    try:
        assert run_alembic(url, "upgrade", "head").returncode == 0
    finally:
        drop()


# ----------------------------------------------------------------------------- (g) concurrency (PostgreSQL only)
def test_concurrent_transfers_by_same_owner_yield_one_owner(sw):
    client, ids, h, Session = sw
    need_pg(Session)
    a = ids["a"]; name = rename(Session, a, "Alpha Co")
    ad, mg = uid_of(Session, "admin_a"), uid_of(Session, "manager_a")
    for _ in range(3):   # repeat to hit the window; the invariant must hold on every attempt
        o = owners(Session, a)[0][0]
        hdr = login(Session, o)
        t1, t2 = [x for x in (ad, mg, uid_of(Session, "viewer_a"), o) if x != o][:2]
        r1, r2 = run_parallel(lambda: transfer(client, a, name, hdr, t1), lambda: transfer(client, a, name, hdr, t2))
        codes = sorted([r1.status_code, r2.status_code])
        assert codes[0] == 200 and codes[1] in (401, 403, 409), codes
        assert len(owners(Session, a)) == 1 and owners(Session, a)[0][1] is True


@pytest.mark.parametrize("op", ["role", "remove", "status"])
def test_transfer_vs_other_ops_on_same_target(sw, op):
    client, ids, h, Session = sw
    need_pg(Session)
    a = ids["a"]; name = rename(Session, a, "Alpha Co")
    o, mg = uid_of(Session, "owner_a"), uid_of(Session, "manager_a")
    b = C.format(c=a)
    other = {"role": lambda: client.patch(f"{b}/members/{mg}", json={"role": "viewer"}, headers=h["owner_a"]),
             "remove": lambda: client.delete(f"{b}/members/{mg}", headers=h["owner_a"]),
             "status": lambda: client.patch(f"{b}/members/{mg}/status", json={"is_active": False}, headers=h["owner_a"])}[op]
    rt, rx = run_parallel(lambda: transfer(client, a, name, h["owner_a"], mg), other)
    own = owners(Session, a)
    assert len(own) == 1 and own[0][1] is True, (rt.status_code, rx.status_code, own)   # exactly one ACTIVE owner
    assert rx.status_code < 500 and rt.status_code < 500
    if rt.status_code == 200:      # transfer won: manager is the owner and was not demoted/removed/disabled by the loser
        assert own[0][0] == mg and role_of(Session, a, mg) == "owner"
    else:                          # the other op won first: owner unchanged
        assert own[0][0] == o and rx.status_code == 200


def test_concurrent_add_member_same_email_one_wins(sw):
    client, ids, h, Session = sw
    need_pg(Session)
    b = C.format(c=ids["a"])
    for i in range(3):
        email = f"race{i}@example.com"
        r1, r2 = run_parallel(lambda: client.post(f"{b}/members", json=new_member(email), headers=h["owner_a"]),
                              lambda: client.post(f"{b}/members", json=new_member(email), headers=h["admin_a"]))
        assert sorted([r1.status_code, r2.status_code]) == [200, 409], (r1.text, r2.text)
        loser = r1 if r1.status_code == 409 else r2
        assert loser.json() == {"detail": "المستخدم عضو بالفعل"}
        db = Session()
        assert db.query(User).filter_by(email=email).count() == 1
        uid = db.query(User).filter_by(email=email).one().id
        assert db.query(Membership).filter_by(company_id=ids["a"], user_id=uid).count() == 1
        db.close()


def test_opposite_direction_transfers_and_status_do_not_deadlock(sw):
    client, ids, h, Session = sw
    need_pg(Session)
    a, bb = ids["a"], ids["b"]
    na, nb = rename(Session, a, "Alpha Co"), rename(Session, bb, "Beta Co")
    x, _ = add_user(Session, "xx", {a: "admin", bb: "admin"})   # placeholder to make both companies share users below
    oa, ob = uid_of(Session, "owner_a"), uid_of(Session, "owner_b")
    # cross-membership: owner_a is admin of B, owner_b is admin of A (each is the owner of the other company)
    db = Session()
    db.add_all([Membership(user_id=oa, company_id=bb, role="admin"), Membership(user_id=ob, company_id=a, role="admin")])
    db.commit(); db.close()
    ha, hb = h["owner_a"], h["owner_b"]
    r1, r2, r3 = run_parallel(lambda: transfer(client, a, na, ha, ob),      # A: owner_a -> owner_b
                              lambda: transfer(client, bb, nb, hb, oa),     # B: owner_b -> owner_a (opposite direction)
                              lambda: client.patch(f"{C.format(c=a)}/members/{x}/status", json={"is_active": False}, headers=ha))
    assert {r1.status_code, r2.status_code} <= {200, 401, 403, 409}, (r1.text, r2.text)
    assert r3.status_code in (200, 401, 403)
    assert len(owners(Session, a)) == 1 and len(owners(Session, bb)) == 1
