"""Increment 9: legacy finance + CRM routes (customers, projects, products, finance entries) on the IAM permission engine
and the RLS-scoped session, plus RLS (migration 0034) on `customers`, `projects`, `products` and `finance_entries`.

Every test runs on in-memory SQLite and, with TEST_DATABASE_URL, on PostgreSQL (`env` fixture of test_enterprise_core).
The role test additionally wires get_db to a NOSUPERUSER NOBYPASSRLS role. Fixtures `sw` / `sw_role` come from the
increment-7 test module (same users plus an `operator_a`).
"""
import pytest
from sqlalchemy import text
from sqlalchemy.exc import DBAPIError

from app.enterprise_core import RLS_PROTECTED_TABLES, enforce_rls_role, rls_policy_problems, rls_role_problems, set_rls_org
from app.iam import effective_permissions
from app.models import EnterpriseAuditEvent
from tests.test_enterprise_core import env  # noqa: F401  (fixture used by sw)
from tests.test_legacy_software_rls_increment7 import sw, sw_role  # noqa: F401  (fixtures)

C = "/api/companies/{c}"
DENIED = "ليست لديك الصلاحية المطلوبة"
NOT_FOUND = "الشركة غير موجودة"
CUSTOMER_NF, PROJECT_NF, PRODUCT_NF = "العميل غير موجود", "المشروع غير موجود", "المنتج غير موجود"
NEW_TABLES = ("customers", "projects", "products", "finance_entries")
ROLE_HEADER = {"owner": "owner_a", "admin": "admin_a", "manager": "manager_a", "operator": "operator_a", "viewer": "viewer_a"}
ALL = ("owner", "admin", "manager", "operator", "viewer")
OP4 = ("owner", "admin", "manager", "operator")
OAM = ("owner", "admin", "manager")
OA = ("owner", "admin")
CUSTOMER_KEYS = {"id", "name", "email", "phone", "stage", "source", "notes", "created_at"}
PROJECT_KEYS = {"id", "name", "description", "status", "owner_user_id", "start_at", "due_at"}
PRODUCT_CREATE_KEYS = {"id", "name", "product_type", "status", "description", "monthly_price"}
FINANCE_KEYS = {"id", "entry_type", "category", "description", "amount_minor", "currency", "entry_date"}


def call(client, method, url, hdrs, body=None):
    fn = getattr(client, method)
    return fn(url, json=body, headers=hdrs) if body is not None else fn(url, headers=hdrs)


def audit_actions(Session, org):
    db = Session()
    try:
        return [e.action for e in db.query(EnterpriseAuditEvent).filter_by(organization_id=org).order_by(EnterpriseAuditEvent.seq)]
    finally:
        db.close()


def seed(client, org, hdrs, tag):
    """One customer, project, product and finance entry through the real HTTP API; returns their ids."""
    b = C.format(c=org)
    r = client.post(f"{b}/customers", json={"name": f"Cust {tag}", "stage": "qualified"}, headers=hdrs); assert r.status_code == 200, r.text
    c = r.json()["id"]
    r = client.post(f"{b}/projects", json={"name": f"Proj {tag}"}, headers=hdrs); assert r.status_code == 200, r.text
    p = r.json()["id"]
    r = client.post(f"{b}/products", json={"name": f"Prod {tag}", "monthly_price": "9"}, headers=hdrs); assert r.status_code == 200, r.text
    d = r.json()["id"]
    r = client.post(f"{b}/finance", json={"entry_type": "income", "description": f"Sale {tag}", "amount_minor": 1000}, headers=hdrs)
    assert r.status_code == 200, r.text
    return c, p, d, r.json()["id"]


def route_table(org, c, p, d):
    """(name, method, url, body, roles that were allowed by the legacy `require_company` gate)."""
    b = C.format(c=org)
    return [
        ("customers list", "get", f"{b}/customers", None, ALL),
        ("customers create", "post", f"{b}/customers", {"name": "Matrix customer"}, OP4),
        ("customers patch", "patch", f"{b}/customers/{c}", {"notes": "matrix"}, OP4),
        ("customers delete", "delete", f"{b}/customers/{c}", None, OAM),
        ("projects list", "get", f"{b}/projects", None, ALL),
        ("projects create", "post", f"{b}/projects", {"name": "Matrix project"}, OAM),
        ("projects patch", "patch", f"{b}/projects/{p}", {"description": "matrix"}, OAM),
        ("projects delete", "delete", f"{b}/projects/{p}", None, OAM),
        ("products list", "get", f"{b}/products", None, ALL),
        ("products create", "post", f"{b}/products", {"name": "Matrix product"}, OAM),
        ("products patch", "patch", f"{b}/products/{d}", {"description": "matrix"}, OAM),
        ("products delete", "delete", f"{b}/products/{d}", None, OAM),
        ("finance list", "get", f"{b}/finance", None, OAM),
        ("finance create", "post", f"{b}/finance", {"entry_type": "expense", "description": "Matrix", "amount_minor": 5}, OA),
    ]


def snapshot(client, org, hdrs):
    b = C.format(c=org)
    return {k: client.get(f"{b}/{k}?limit=100", headers=hdrs).json() for k in ("customers", "projects", "products", "finance")}


# ----------------------------------------------------------------------------- (a) behaviour unchanged, authorized
def test_authorized_flow_unchanged_shapes_and_status_codes(sw):
    client, ids, h, Session = sw
    a = ids["a"]
    b = C.format(c=a)
    # customers
    r = client.post(f"{b}/customers", json={"name": "Acme", "email": "x@acme.io", "stage": "lead"}, headers=h["operator_a"])
    assert r.status_code == 200 and set(r.json()) == CUSTOMER_KEYS and r.json()["stage"] == "lead"
    cid = r.json()["id"]
    assert client.post(f"{b}/customers", json={"name": "x"}, headers=h["owner_a"]).status_code == 422
    assert client.post(f"{b}/customers", json={"name": "Okay", "stage": "bogus"}, headers=h["owner_a"]).status_code == 422
    for who in ("owner_a", "admin_a", "manager_a", "operator_a", "viewer_a"):
        r = client.get(f"{b}/customers", headers=h[who])
        assert r.status_code == 200 and set(r.json()) == {"items", "total", "limit", "offset"} and r.json()["total"] == 1, who
    assert client.get(f"{b}/customers?stage=lead", headers=h["viewer_a"]).json()["total"] == 1
    assert client.get(f"{b}/customers?stage=lost", headers=h["viewer_a"]).json()["total"] == 0
    assert client.get(f"{b}/customers?search=acme", headers=h["viewer_a"]).json()["total"] == 1
    r = client.get(f"{b}/customers?stage=bogus", headers=h["owner_a"])
    assert r.status_code == 422 and r.json() == {"detail": "مرحلة العميل غير صحيحة"}
    r = client.patch(f"{b}/customers/{cid}", json={"stage": "customer"}, headers=h["operator_a"])
    assert r.status_code == 200 and r.json()["stage"] == "customer" and r.json()["name"] == "Acme"
    r = client.patch(f"{b}/customers/999999", json={"stage": "lost"}, headers=h["owner_a"])
    assert r.status_code == 404 and r.json() == {"detail": CUSTOMER_NF}
    # projects
    r = client.post(f"{b}/projects", json={"name": "Apollo", "status": "active"}, headers=h["manager_a"])
    assert r.status_code == 200 and set(r.json()) == PROJECT_KEYS and r.json()["status"] == "active"
    pid = r.json()["id"]
    r = client.post(f"{b}/projects", json={"name": "Owned", "owner_user_id": 999999}, headers=h["owner_a"])
    assert r.status_code == 422 and r.json() == {"detail": "المستخدم المحدد ليس عضوًا في هذه الشركة"}
    for who in ("owner_a", "viewer_a", "operator_a"):
        assert client.get(f"{b}/projects", headers=h[who]).json()["total"] == 1
    r = client.get(f"{b}/projects?status=bogus", headers=h["owner_a"])
    assert r.status_code == 422 and r.json() == {"detail": "حالة المشروع غير صحيحة"}
    r = client.patch(f"{b}/projects/{pid}", json={"status": "completed"}, headers=h["admin_a"])
    assert r.status_code == 200 and r.json()["status"] == "completed"
    assert client.patch(f"{b}/projects/999999", json={"status": "active"}, headers=h["admin_a"]).json() == {"detail": PROJECT_NF}
    # products
    r = client.post(f"{b}/products", json={"name": "Widget", "monthly_price": "19"}, headers=h["admin_a"])
    assert r.status_code == 200 and set(r.json()) == PRODUCT_CREATE_KEYS and r.json()["product_type"] == "digital"
    did = r.json()["id"]
    r = client.get(f"{b}/products", headers=h["viewer_a"])
    assert r.status_code == 200 and r.json()["total"] == 1 and "created_at" in r.json()["items"][0]
    r = client.get(f"{b}/products?status=bogus", headers=h["owner_a"])
    assert r.status_code == 422 and r.json() == {"detail": "حالة المنتج غير صحيحة"}
    r = client.patch(f"{b}/products/{did}", json={"status": "launched"}, headers=h["manager_a"])
    assert r.status_code == 200 and r.json()["status"] == "launched"
    assert client.patch(f"{b}/products/999999", json={"status": "beta"}, headers=h["manager_a"]).json() == {"detail": PRODUCT_NF}
    # finance (owner/admin write, owner/admin/manager read), totals per currency
    r = client.post(f"{b}/finance", json={"entry_type": "income", "description": "Sale", "amount_minor": 1500, "currency": "usd"}, headers=h["admin_a"])
    assert r.status_code == 200 and set(r.json()) == FINANCE_KEYS and r.json()["currency"] == "USD"
    assert client.post(f"{b}/finance", json={"entry_type": "expense", "description": "Rent", "amount_minor": 500, "currency": "USD"}, headers=h["owner_a"]).status_code == 200
    assert client.post(f"{b}/finance", json={"entry_type": "expense", "description": "Bad", "amount_minor": 5, "currency": "U1D"}, headers=h["owner_a"]).json() == {"detail": "رمز العملة غير صالح"}
    assert client.post(f"{b}/finance", json={"entry_type": "expense", "description": "Zero", "amount_minor": 0}, headers=h["owner_a"]).status_code == 422
    for who in ("owner_a", "admin_a", "manager_a"):
        r = client.get(f"{b}/finance", headers=h[who])
        assert r.status_code == 200 and r.json()["total"] == 2, who
        assert set(r.json()) == {"items", "total", "limit", "offset", "totals", "totals_by_currency"}
        assert r.json()["totals"] == {"income_minor": 1500, "expense_minor": 500, "net_minor": 1000}
        assert r.json()["totals_by_currency"] == {"USD": {"income_minor": 1500, "expense_minor": 500, "net_minor": 1000}}
    r = client.get(f"{b}/finance?start_date=2030-01-02T00:00:00Z&end_date=2030-01-01T00:00:00Z", headers=h["owner_a"])
    assert r.status_code == 422 and r.json() == {"detail": "تاريخ البداية يجب ألا يتجاوز تاريخ النهاية"}
    assert client.get(f"{b}/finance?currency=EU", headers=h["owner_a"]).json() == {"detail": "رمز العملة غير صالح"}
    # deletes (owner/admin/manager) and audit trail rows
    for kind, ident, nf in (("customers", cid, CUSTOMER_NF), ("projects", pid, PROJECT_NF), ("products", did, PRODUCT_NF)):
        r = client.delete(f"{b}/{kind}/{ident}", headers=h["manager_a"])
        assert r.status_code == 200 and r.json() == {"ok": True}, kind
        r = client.delete(f"{b}/{kind}/{ident}", headers=h["owner_a"])
        assert r.status_code == 404 and r.json() == {"detail": nf}, kind
        assert client.get(f"{b}/{kind}", headers=h["owner_a"]).json()["total"] == 0
    actions = [x["action"] for x in client.get(f"{b}/audit?limit=100", headers=h["owner_a"]).json()["items"]]
    for name in ("customer.created", "customer.updated", "customer.deleted", "project.created", "project.updated", "project.deleted",
                 "product.created", "product.updated", "product.deleted", "finance.created"):
        assert name in actions, name
    # the dashboard (already on the IAM engine) still sees the same tables
    assert client.get(f"{b}/dashboard", headers=h["owner_a"]).status_code == 200


# ----------------------------------------------------------------------------- (b) role matrix
def test_role_matrix_every_route_every_role_matches_legacy_gate(sw):
    client, ids, h, Session = sw
    a = ids["a"]
    c, p, d, f = seed(client, a, h["owner_a"], "m")
    table = route_table(a, c, p, d)
    before = snapshot(client, a, h["owner_a"])
    denied_total = 0
    # pass 1: every role that the legacy gate denied gets 403 + the legacy body, and nothing changes
    for name, method, url, body, allowed in table:
        for role in ALL:
            if role in allowed:
                continue
            denied_total += 1
            r = call(client, method, url, h[ROLE_HEADER[role]], body)
            assert r.status_code == 403 and r.json() == {"detail": DENIED}, (name, role, r.status_code, r.text)
    assert snapshot(client, a, h["owner_a"]) == before          # denials happen before any handler ran
    assert audit_actions(Session, a).count("authz.deny") == denied_total > 0
    # pass 2: every role that the legacy gate allowed is never 403 / company-404
    for name, method, url, body, allowed in table:
        for role in allowed:
            r = call(client, method, url, h[ROLE_HEADER[role]], body)
            assert r.status_code != 403, (name, role, r.status_code, r.text)
            assert r.status_code != 404 or r.json().get("detail") != NOT_FOUND, (name, role)
            if method == "delete":      # first allowed role deletes, the next ones see the entity-specific 404 (as legacy)
                assert r.status_code in (200, 404), (name, role, r.status_code)


def test_permissions_in_iam_policy():
    perms = {r: set(effective_permissions(r)) for r in ALL}
    # delete: the legacy gate is owner/admin/manager (operator was denied although it has crm.write) -> exactly that set
    for perm in ("crm.delete", "projects.delete", "products.delete"):
        assert [r for r in ALL if perm in perms[r]] == list(OAM), perm
    assert [r for r in ALL if "crm.write" in perms[r]] == list(OP4)
    assert [r for r in ALL if "projects.write" in perms[r]] == list(OAM) and [r for r in ALL if "products.write" in perms[r]] == list(OAM)
    for perm in ("crm.read", "projects.read", "products.read"):
        assert all(perm in perms[r] for r in ALL), perm
    assert [r for r in ALL if "finance.read" in perms[r]] == list(OAM) and [r for r in ALL if "finance.write" in perms[r]] == list(OA)
    assert not any("finance.delete" in p for p in perms.values())          # there is no finance delete route
    assert effective_permissions("custom-role") == ()


# ----------------------------------------------------------------------------- (c) cross-tenant isolation
def test_cross_tenant_access_is_404_and_returns_zero_rows(sw):
    client, ids, h, Session = sw
    a, b = ids["a"], ids["b"]
    c, p, d, f = seed(client, a, h["owner_a"], "a")
    cb, pb, db_, fb = seed(client, b, h["owner_b"], "b")
    # B's owner is not a member of A: every route answers 404 (existence not disclosed) with the legacy body
    for name, method, url, body, _ in route_table(a, c, p, d):
        r = call(client, method, url, h["owner_b"], body)
        assert r.status_code == 404 and r.json() == {"detail": NOT_FOUND}, (name, r.status_code, r.text)
    # B's company with A's ids: entity-specific 404, A's rows are neither visible nor changed
    bb = C.format(c=b)
    for kind, ident, nf in (("customers", c, CUSTOMER_NF), ("projects", p, PROJECT_NF), ("products", d, PRODUCT_NF)):
        for method, body in (("patch", {"name": "hijacked"}), ("delete", None)):
            r = call(client, method, f"{bb}/{kind}/{ident}", h["owner_b"], body)
            assert r.status_code == 404 and r.json() == {"detail": nf}, (kind, method, r.text)
    for kind, own in (("customers", "Cust b"), ("projects", "Proj b"), ("products", "Prod b")):
        items = client.get(f"{bb}/{kind}", headers=h["owner_b"]).json()
        assert items["total"] == 1 and items["items"][0]["name"] == own, kind
    fin = client.get(f"{bb}/finance", headers=h["owner_b"]).json()
    assert fin["total"] == 1 and fin["items"][0]["description"] == "Sale b" and fin["totals"]["income_minor"] == 1000
    ba = C.format(c=a)
    for kind, own in (("customers", "Cust a"), ("projects", "Proj a"), ("products", "Prod a")):
        items = client.get(f"{ba}/{kind}", headers=h["owner_a"]).json()
        assert items["total"] == 1 and items["items"][0]["name"] == own, kind
    assert client.get(f"{ba}/finance", headers=h["owner_a"]).json()["items"][0]["description"] == "Sale a"
    assert client.get(f"{bb}/dashboard", headers=h["owner_b"]).json()["customers_total"] == 1
    # no authz event was written into the chain of the organization the outsider probed
    assert "authz.deny" not in audit_actions(Session, a)


# ----------------------------------------------------------------------------- (d) PostgreSQL, NOBYPASSRLS role
def test_pg_finance_crm_routes_as_nosuperuser_role_and_db_enforced_isolation(sw_role):
    client, ids, h, OwnerSession, AppSession, app_engine, owner_engine, role, set_config_calls = sw_role
    a, b = ids["a"], ids["b"]
    with app_engine.connect() as c:
        assert c.execute(text("SELECT rolsuper, rolbypassrls FROM pg_roles WHERE rolname = current_user")).one() == (False, False)
        assert rls_role_problems(c) == []
        assert set(NEW_TABLES) <= set(RLS_PROTECTED_TABLES)
        assert rls_policy_problems(c) == []
    assert enforce_rls_role(app_engine, "production") == []

    # --- routes work for both tenants through the app role (inserts pass WITH CHECK) -------------------------------
    ca, pa, da, fa = seed(client, a, h["owner_a"], "a")
    cb, pb, db_, fb = seed(client, b, h["owner_b"], "b")
    ba, bb = C.format(c=a), C.format(c=b)
    assert client.patch(f"{ba}/customers/{ca}", json={"notes": "n"}, headers=h["operator_a"]).status_code == 200
    assert client.patch(f"{ba}/projects/{pa}", json={"status": "active"}, headers=h["manager_a"]).status_code == 200
    assert client.patch(f"{ba}/products/{da}", json={"status": "beta"}, headers=h["admin_a"]).status_code == 200
    assert client.get(f"{ba}/finance", headers=h["manager_a"]).json()["total"] == 1
    assert client.get(f"{bb}/finance", headers=h["owner_b"]).json()["total"] == 1
    assert client.get(f"{ba}/dashboard", headers=h["owner_a"]).status_code == 200
    # authorization and cross-tenant behaviour hold under the role as well
    assert client.post(f"{ba}/customers", json={"name": "nope nope"}, headers=h["viewer_a"]).status_code == 403
    assert client.delete(f"{ba}/customers/{ca}", headers=h["operator_a"]).status_code == 403
    assert client.get(f"{ba}/customers", headers=h["owner_b"]).status_code == 404
    assert client.delete(f"{bb}/customers/{ca}", headers=h["owner_b"]).json() == {"detail": CUSTOMER_NF}
    for kind, ident in (("customers", cb), ("projects", pb), ("products", db_)):          # deletes work under the role
        assert client.delete(f"{bb}/{kind}/{ident}", headers=h["owner_b"]).json() == {"ok": True}, kind
    cb, pb, db_, fb = seed(client, b, h["owner_b"], "b2")
    # request sessions really set the org context for the tenant they serve
    assert {str(a), str(b)} <= set(set_config_calls)

    # --- the DATABASE blocks cross-tenant access with the application filter removed ------------------------------
    owner = OwnerSession()
    for table in NEW_TABLES:
        for org in (a, b):
            assert owner.execute(text(f"SELECT count(*) FROM {table} WHERE company_id = :o"), {"o": org}).scalar() > 0, (table, org)
    b_user = owner.execute(text("SELECT user_id FROM memberships WHERE company_id = :o LIMIT 1"), {"o": b}).scalar()
    owner.close()
    db = AppSession()
    set_rls_org(db, a)                       # request scoped to A, "forgot" the company filter
    for table in NEW_TABLES:
        assert db.execute(text(f"SELECT count(*) FROM {table} WHERE company_id = :o"), {"o": b}).scalar() == 0, table
        total = db.execute(text(f"SELECT count(*) FROM {table}")).scalar()
        assert total == db.execute(text(f"SELECT count(*) FROM {table} WHERE company_id = :o"), {"o": a}).scalar() > 0, table
    # cross-tenant UPDATE / DELETE touch nothing, own-tenant UPDATE works
    updates = {"customers": "name = 'hijack'", "projects": "name = 'hijack'", "products": "name = 'hijack'", "finance_entries": "description = 'hijack'"}
    for table, setter in updates.items():
        assert db.execute(text(f"UPDATE {table} SET {setter} WHERE company_id = :o"), {"o": b}).rowcount == 0, table
        assert db.execute(text(f"DELETE FROM {table} WHERE company_id = :o"), {"o": b}).rowcount == 0, table
        assert db.execute(text(f"UPDATE {table} SET {setter.replace('hijack', 'mine')} WHERE company_id = :o"), {"o": a}).rowcount > 0, table
    db.rollback()
    # cross-tenant INSERT is rejected by the policy (WITH CHECK), for each table
    inserts = {
        "customers": ("INSERT INTO customers (company_id, name, email, phone, stage, source, notes, created_at, updated_at) "
                      "VALUES (:b, 'planted', '', '', 'lead', '', '', now(), now())", {"b": b}),
        "projects": ("INSERT INTO projects (company_id, name, description, status, created_at) VALUES (:b, 'planted', '', 'planned', now())", {"b": b}),
        "products": ("INSERT INTO products (company_id, name, product_type, status, description, monthly_price, created_at) "
                     "VALUES (:b, 'planted', 'digital', 'idea', '', '0', now())", {"b": b}),
        "finance_entries": ("INSERT INTO finance_entries (company_id, entry_type, category, description, amount_minor, currency, entry_date, created_by, created_at) "
                            "VALUES (:b, 'income', 'general', 'planted', 1, 'USD', now(), :u, now())", {"b": b, "u": b_user}),
    }
    for table, (sql, params) in inserts.items():
        set_rls_org(db, a)
        with pytest.raises(DBAPIError, match="row-level security"):
            db.execute(text(sql), params)
        db.rollback()
    db.close()
    owner = OwnerSession()
    for table, setter in updates.items():
        col = setter.split(" ")[0]
        assert owner.execute(text(f"SELECT count(*) FROM {table} WHERE {col} IN ('hijack','planted')")).scalar() == 0, table
    owner.close()
    # an unscoped session is STRICT since 0041 (no rows); only the explicit system scope sees all
    from app.rls_system import system_scope
    db = AppSession()
    for table in NEW_TABLES:
        assert db.execute(text(f"SELECT count(DISTINCT company_id) FROM {table}")).scalar() == 0, table
    db.rollback()
    with system_scope(db, "system_test"):
        for table in NEW_TABLES:
            assert db.execute(text(f"SELECT count(DISTINCT company_id) FROM {table}")).scalar() == 2, table
    db.rollback(); db.close()


def test_pg_migration_0034_policies_present(sw):
    client, ids, h, Session = sw
    engine = Session.kw["bind"]
    if engine.dialect.name != "postgresql":
        pytest.skip("requires PostgreSQL (TEST_DATABASE_URL)")
    with engine.connect() as c:
        rows = {r[0]: (r[1], r[2]) for r in c.execute(text(
            "SELECT relname, relrowsecurity, relforcerowsecurity FROM pg_class WHERE relname = ANY(:t)"), {"t": list(NEW_TABLES)})}
        pols = {r[0]: (r[1], r[2]) for r in c.execute(text(
            "SELECT tablename, qual, with_check FROM pg_policies WHERE policyname = 'tenant_isolation' AND tablename = ANY(:t)"), {"t": list(NEW_TABLES)})}
    assert rows == {t: (True, True) for t in NEW_TABLES} and set(pols) == set(NEW_TABLES)
    for qual, check in pols.values():           # same predicate on every table (0041: strict, unset org = no rows)
        assert "app.current_org_id" in qual and "company_id" in qual and qual == check
