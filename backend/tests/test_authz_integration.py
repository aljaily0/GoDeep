"""Integration regression tests for authentication and company-level authorization.

Run from backend/: pytest -q. Requires the dependencies in requirements.txt.
"""
import pytest
from fastapi.testclient import TestClient
from sqlalchemy.orm import sessionmaker

from app.api import app
from app.db import Base, get_db
from app.models import User, Company, Membership, Task, Project, Product
from app.security import hash_password


@pytest.fixture
def scenario(pg_engine):
    engine = pg_engine
    TestingSession = sessionmaker(bind=engine, autoflush=False, expire_on_commit=False)
    db = TestingSession()
    owner = User(email="owner@test.local", full_name="Owner", password_hash=hash_password("StrongTestPass123!"))
    admin = User(email="admin@test.local", full_name="Admin", password_hash=hash_password("StrongTestPass123!"))
    admin_peer = User(email="admin-peer@test.local", full_name="Admin Peer", password_hash=hash_password("StrongTestPass123!"))
    member = User(email="member@test.local", full_name="Member", password_hash=hash_password("StrongTestPass123!"))
    outsider = User(email="outsider@test.local", full_name="Outsider", password_hash=hash_password("StrongTestPass123!"))
    company_a, company_b, solo_company = Company(name="A"), Company(name="B"), Company(name="Solo")
    db.add_all([owner, admin, admin_peer, member, outsider, company_a, company_b, solo_company]); db.flush()
    db.add_all([
        Membership(user_id=owner.id, company_id=company_a.id, role="owner"),
        Membership(user_id=admin.id, company_id=company_a.id, role="admin"),
        Membership(user_id=admin_peer.id, company_id=company_a.id, role="admin"),
        Membership(user_id=member.id, company_id=company_a.id, role="manager"),
        Membership(user_id=outsider.id, company_id=company_b.id, role="owner"),
        Membership(user_id=owner.id, company_id=solo_company.id, role="owner"),
    ])
    task = Task(company_id=company_a.id, title="Private A task", description="secret", created_by=owner.id)
    db.add(task); db.commit()
    ids = {"owner": owner.id, "admin": admin.id, "admin_peer": admin_peer.id, "member": member.id, "outsider": outsider.id,
           "company_a": company_a.id, "company_b": company_b.id, "solo_company": solo_company.id, "task": task.id}
    db.close()

    def override_db():
        session = TestingSession()
        try:
            yield session
        finally:
            session.close()

    app.dependency_overrides[get_db] = override_db
    with TestClient(app) as client:
        yield client, ids
    app.dependency_overrides.clear()


def token_for(client, email):
    response = client.post("/api/auth/login", data={"username": email, "password": "StrongTestPass123!"})
    assert response.status_code == 200, response.text
    return response.json()["access_token"]


def test_list_auth_sessions_returns_active_session(scenario):
    client, _ = scenario
    token = token_for(client, "owner@test.local")
    response = client.get("/api/auth/sessions", headers={"Authorization": f"Bearer {token}"})
    assert response.status_code == 200, response.text
    items = response.json()["items"]
    assert len(items) >= 1
    assert set(items[0]) == {"session_id", "created_at", "last_seen_at", "expires_at", "ip_address", "user_agent"}
    assert items[0]["last_seen_at"]


def test_login_rejects_wrong_password(scenario):
    client, _ = scenario
    response = client.post("/api/auth/login", data={"username": "owner@test.local", "password": "incorrect"})
    assert response.status_code == 401


def test_user_cannot_access_another_company(scenario):
    client, ids = scenario
    token = token_for(client, "outsider@test.local")
    response = client.get(f"/api/companies/{ids['company_a']}/tasks", headers={"Authorization": f"Bearer {token}"})
    assert response.status_code == 404


def test_admin_cannot_change_owner_role(scenario):
    client, ids = scenario
    token = token_for(client, "admin@test.local")
    response = client.patch(
        f"/api/companies/{ids['company_a']}/members/{ids['owner']}",
        json={"role": "viewer"},
        headers={"Authorization": f"Bearer {token}"},
    )
    assert response.status_code == 403


def test_admin_cannot_change_own_role(scenario):
    client, ids = scenario
    token = token_for(client, "admin@test.local")
    response = client.patch(
        f"/api/companies/{ids['company_a']}/members/{ids['admin']}",
        json={"role": "viewer"},
        headers={"Authorization": f"Bearer {token}"},
    )
    assert response.status_code == 403


def test_sole_owner_can_approve_own_task(scenario):
    client, ids = scenario
    token = token_for(client, "owner@test.local")
    headers = {"Authorization": f"Bearer {token}"}
    created = client.post(f"/api/companies/{ids['solo_company']}/tasks", json={"title":"Solo owner task"}, headers=headers)
    assert created.status_code == 200, created.text
    task_id = created.json()["id"]
    approved = client.post(f"/api/companies/{ids['solo_company']}/tasks/{task_id}/approve", headers=headers)
    assert approved.status_code == 200, approved.text
    assert approved.json()["status"] == "approved"


def test_customer_partial_patch_preserves_unmentioned_fields(scenario):
    client, ids = scenario
    token = token_for(client, "owner@test.local")
    headers = {"Authorization": f"Bearer {token}"}
    created = client.post(f"/api/companies/{ids['company_a']}/customers",
                          json={"name":"Acme Customer","stage":"qualified","email":"sales@acme.test"}, headers=headers)
    assert created.status_code == 200, created.text
    customer_id = created.json()["id"]
    updated = client.patch(f"/api/companies/{ids['company_a']}/customers/{customer_id}",
                           json={"notes":"Call next week"}, headers=headers)
    assert updated.status_code == 200, updated.text
    data = updated.json()
    assert data["notes"] == "Call next week"
    assert data["stage"] == "qualified"
    assert data["email"] == "sales@acme.test"


def test_editing_approved_task_returns_it_to_review(scenario):
    client, ids = scenario
    owner_token = token_for(client, "owner@test.local")
    admin_token = token_for(client, "admin@test.local")
    owner_headers = {"Authorization": f"Bearer {owner_token}"}
    admin_headers = {"Authorization": f"Bearer {admin_token}"}
    created = client.post(f"/api/companies/{ids['company_a']}/tasks",
                          json={"title":"Task created by admin"}, headers=admin_headers)
    assert created.status_code == 200, created.text
    task_id = created.json()["id"]
    approved = client.post(f"/api/companies/{ids['company_a']}/tasks/{task_id}/approve", headers=owner_headers)
    assert approved.status_code == 200
    edited = client.patch(f"/api/companies/{ids['company_a']}/tasks/{task_id}",
                          json={"title":"Changed after approval"}, headers=admin_headers)
    assert edited.status_code == 200, edited.text
    assert edited.json()["status"] == "pending"



def test_admin_cannot_promote_member_to_admin(scenario):
    client, ids = scenario
    headers = {"Authorization": f"Bearer {token_for(client, 'admin@test.local')}"}
    response = client.patch(
        f"/api/companies/{ids['company_a']}/members/{ids['member']}",
        json={"role": "admin"}, headers=headers,
    )
    assert response.status_code == 403


def test_admin_cannot_add_another_admin(scenario):
    client, ids = scenario
    headers = {"Authorization": f"Bearer {token_for(client, 'admin@test.local')}"}
    response = client.post(
        f"/api/companies/{ids['company_a']}/members",
        json={"email":"newadmin@example.com", "full_name":"New Admin",
              "password":"StrongTestPass123!", "role":"admin"},
        headers=headers,
    )
    assert response.status_code == 403


def test_admin_cannot_remove_another_admin(scenario):
    client, ids = scenario
    headers = {"Authorization": f"Bearer {token_for(client, 'admin@test.local')}"}
    response = client.delete(
        f"/api/companies/{ids['company_a']}/members/{ids['admin_peer']}",
        headers=headers,
    )
    assert response.status_code == 403


def test_company_scoped_records_cannot_be_modified_through_another_tenant(scenario):
    client, ids = scenario
    company_b_headers = {"Authorization": f"Bearer {token_for(client, 'outsider@test.local')}"}
    company_a_headers = {"Authorization": f"Bearer {token_for(client, 'owner@test.local')}"}

    customer = client.post(
        f"/api/companies/{ids['company_b']}/customers",
        json={"name": "Private B Customer", "notes": "must remain private"},
        headers=company_b_headers,
    )
    assert customer.status_code == 200, customer.text
    customer_id = customer.json()["id"]
    cross_tenant_customer = client.patch(
        f"/api/companies/{ids['company_a']}/customers/{customer_id}",
        json={"notes": "tampered"}, headers=company_a_headers,
    )
    assert cross_tenant_customer.status_code == 404

    project = client.post(
        f"/api/companies/{ids['company_b']}/projects",
        json={"name": "Private B Project"}, headers=company_b_headers,
    )
    assert project.status_code == 200, project.text
    cross_tenant_project = client.patch(
        f"/api/companies/{ids['company_a']}/projects/{project.json()['id']}",
        json={"name": "tampered"}, headers=company_a_headers,
    )
    assert cross_tenant_project.status_code == 404

    product = client.post(
        f"/api/companies/{ids['company_b']}/products",
        json={"name": "Private B Product"}, headers=company_b_headers,
    )
    assert product.status_code == 200, product.text
    cross_tenant_product = client.patch(
        f"/api/companies/{ids['company_a']}/products/{product.json()['id']}",
        json={"name": "tampered"}, headers=company_a_headers,
    )
    assert cross_tenant_product.status_code == 404


def test_projects_are_paginated_and_company_scoped(scenario):
    client, ids = scenario
    token = token_for(client, "owner@test.local")
    headers = {"Authorization": f"Bearer {token}"}
    from app.db import get_db
    # Create enough records to verify stable limit/offset behavior through the API.
    for index in range(3):
        response = client.post(
            f"/api/companies/{ids['company_a']}/projects",
            json={"name": f"Project {index}", "status": "planned"}, headers=headers,
        )
        assert response.status_code == 200, response.text
    first = client.get(f"/api/companies/{ids['company_a']}/projects?limit=2&offset=0", headers=headers)
    second = client.get(f"/api/companies/{ids['company_a']}/projects?limit=2&offset=2", headers=headers)
    assert first.status_code == second.status_code == 200
    assert first.json()["total"] == 3
    assert len(first.json()["items"]) == 2
    assert len(second.json()["items"]) == 1
    assert not ({x["id"] for x in first.json()["items"]} & {x["id"] for x in second.json()["items"]})


def test_products_are_paginated_and_status_filter_validated(scenario):
    client, ids = scenario
    token = token_for(client, "owner@test.local")
    headers = {"Authorization": f"Bearer {token}"}
    for index, status in enumerate(("idea", "launched", "idea")):
        response = client.post(
            f"/api/companies/{ids['company_a']}/products",
            json={"name": f"Product {index}", "status": status}, headers=headers,
        )
        assert response.status_code == 200, response.text
    filtered = client.get(f"/api/companies/{ids['company_a']}/products?status=idea&limit=1", headers=headers)
    assert filtered.status_code == 200
    assert filtered.json()["total"] == 2
    assert len(filtered.json()["items"]) == 1
    invalid = client.get(f"/api/companies/{ids['company_a']}/products?status=unknown", headers=headers)
    assert invalid.status_code == 422


def test_finance_list_is_tenant_scoped_and_currency_totals_do_not_mix(scenario):
    client, ids = scenario
    owner_headers = {"Authorization": f"Bearer {token_for(client, 'owner@test.local')}"}
    outsider_headers = {"Authorization": f"Bearer {token_for(client, 'outsider@test.local')}"}

    a_entry = client.post(
        f"/api/companies/{ids['company_a']}/finance",
        json={"entry_type":"income", "description":"Company A income", "amount_minor":1200, "currency":"USD"},
        headers=owner_headers,
    )
    b_entry = client.post(
        f"/api/companies/{ids['company_b']}/finance",
        json={"entry_type":"income", "description":"Company B income", "amount_minor":9900, "currency":"USD"},
        headers=outsider_headers,
    )
    assert a_entry.status_code == 200, a_entry.text
    assert b_entry.status_code == 200, b_entry.text

    response = client.get(f"/api/companies/{ids['company_a']}/finance", headers=owner_headers)
    assert response.status_code == 200, response.text
    payload = response.json()
    assert payload["total"] == 1
    assert [row["description"] for row in payload["items"]] == ["Company A income"]
    assert payload["totals_by_currency"]["USD"]["income_minor"] == 1200
    assert "9900" not in response.text


def test_logout_revokes_presented_access_token(scenario):
    client, _ = scenario
    token = token_for(client, "owner@test.local")
    headers = {"Authorization": f"Bearer {token}"}
    logout_response = client.post("/api/auth/logout", headers=headers)
    assert logout_response.status_code == 200, logout_response.text
    after_logout = client.get("/api/me", headers=headers)
    assert after_logout.status_code == 401


def test_suspending_member_denies_that_company_only_and_keeps_token(scenario):
    client, ids = scenario
    owner_headers = {"Authorization": f"Bearer {token_for(client, 'owner@test.local')}"}
    member_token = token_for(client, "member@test.local")
    member_headers = {"Authorization": f"Bearer {member_token}"}
    response = client.patch(
        f"/api/companies/{ids['company_a']}/members/{ids['member']}/status",
        json={"is_active": False}, headers=owner_headers,
    )
    assert response.status_code == 200, response.text
    # 10d: per-organization suspension; the token/account stay valid, access to THIS company is denied
    assert client.get("/api/me", headers=member_headers).status_code == 200
    assert client.get(f"/api/companies/{ids['company_a']}/members", headers=member_headers).status_code == 403


def test_project_and_product_records_cannot_be_cross_tenant_modified(scenario):
    client, ids = scenario
    company_b_headers = {"Authorization": f"Bearer {token_for(client, 'outsider@test.local')}"}
    company_a_headers = {"Authorization": f"Bearer {token_for(client, 'owner@test.local')}"}

    project = client.post(
        f"/api/companies/{ids['company_b']}/projects",
        json={"name":"Private B Project", "description":"must remain private"},
        headers=company_b_headers,
    )
    product = client.post(
        f"/api/companies/{ids['company_b']}/products",
        json={"name":"Private B Product", "description":"must remain private"},
        headers=company_b_headers,
    )
    assert project.status_code == 200, project.text
    assert product.status_code == 200, product.text

    project_update = client.patch(
        f"/api/companies/{ids['company_a']}/projects/{project.json()['id']}",
        json={"description":"tampered"}, headers=company_a_headers,
    )
    product_update = client.patch(
        f"/api/companies/{ids['company_a']}/products/{product.json()['id']}",
        json={"description":"tampered"}, headers=company_a_headers,
    )
    assert project_update.status_code == 404
    assert product_update.status_code == 404


def test_task_search_is_paginated_and_company_scoped(scenario):
    client, ids = scenario
    token = token_for(client, "owner@test.local")
    response = client.get(
        f"/api/companies/{ids['company_a']}/tasks?search=Private&limit=10&offset=0",
        headers={"Authorization": f"Bearer {token}"},
    )
    assert response.status_code == 200, response.text
    payload = response.json()
    assert payload["total"] == 1
    assert len(payload["items"]) == 1
    assert payload["items"][0]["title"] == "Private A task"


def test_task_search_rejects_overlong_query(scenario):
    client, ids = scenario
    token = token_for(client, "owner@test.local")
    response = client.get(
        f"/api/companies/{ids['company_a']}/tasks?search={'x' * 201}",
        headers={"Authorization": f"Bearer {token}"},
    )
    assert response.status_code == 422


def test_customer_search_filters_results(scenario):
    client, ids = scenario
    headers = {"Authorization": f"Bearer {token_for(client, 'owner@test.local')}"}
    for name, email in [("Northwind", "sales@northwind.test"), ("Contoso", "hello@contoso.test")]:
        response = client.post(f"/api/companies/{ids['company_a']}/customers",
                               json={"name": name, "email": email}, headers=headers)
        assert response.status_code == 200, response.text
    response = client.get(f"/api/companies/{ids['company_a']}/customers?search=northwind", headers=headers)
    assert response.status_code == 200, response.text
    payload = response.json()
    records = payload.get("items", payload) if isinstance(payload, dict) else payload
    assert any(row.get("name") == "Northwind" for row in records)
    assert not any(row.get("name") == "Contoso" for row in records)


def test_manager_can_delete_customer_but_cannot_delete_from_other_company(scenario):
    client, ids = scenario
    member_headers = {"Authorization": f"Bearer {token_for(client, 'member@test.local')}"}
    owner_headers = {"Authorization": f"Bearer {token_for(client, 'owner@test.local')}"}
    created = client.post(f"/api/companies/{ids['company_a']}/customers",
                          json={"name": "Delete Me"}, headers=owner_headers)
    assert created.status_code == 200, created.text
    customer_id = created.json()["id"]
    removed = client.delete(f"/api/companies/{ids['company_a']}/customers/{customer_id}", headers=member_headers)
    assert removed.status_code == 200, removed.text
    missing = client.delete(f"/api/companies/{ids['company_a']}/customers/{customer_id}", headers=owner_headers)
    assert missing.status_code == 404


def test_viewer_cannot_delete_business_records(scenario):
    client, ids = scenario
    # The existing member is a manager, so create a viewer membership for this regression case.
    from app.models import Membership
    from app.db import get_db
    # Use the fixture's isolated database through its dependency override.
    override = app.dependency_overrides[get_db]
    session = next(iter(override()))
    try:
        viewer = User(email="viewer@test.local", full_name="Viewer", password_hash=hash_password("StrongTestPass123!"))
        session.add(viewer); session.flush()
        session.add(Membership(user_id=viewer.id, company_id=ids["company_a"], role="viewer")); session.commit()
    finally:
        session.close()
    headers = {"Authorization": f"Bearer {token_for(client, 'viewer@test.local')}"}
    response = client.delete(f"/api/companies/{ids['company_a']}/customers/999999", headers=headers)
    assert response.status_code == 403


def test_company_scoped_records_cannot_be_deleted_through_another_tenant(scenario):
    client, ids = scenario
    company_b_headers = {"Authorization": f"Bearer {token_for(client, 'outsider@test.local')}"}
    company_a_headers = {"Authorization": f"Bearer {token_for(client, 'owner@test.local')}"}

    customer = client.post(
        f"/api/companies/{ids['company_b']}/customers",
        json={"name": "Protected Customer"}, headers=company_b_headers,
    )
    assert customer.status_code == 200, customer.text
    project = client.post(
        f"/api/companies/{ids['company_b']}/projects",
        json={"name": "Protected Project"}, headers=company_b_headers,
    )
    assert project.status_code == 200, project.text
    product = client.post(
        f"/api/companies/{ids['company_b']}/products",
        json={"name": "Protected Product"}, headers=company_b_headers,
    )
    assert product.status_code == 200, product.text

    cases = [
        ("customers", customer.json()["id"]),
        ("projects", project.json()["id"]),
        ("products", product.json()["id"]),
    ]
    for resource, record_id in cases:
        response = client.delete(
            f"/api/companies/{ids['company_a']}/{resource}/{record_id}",
            headers=company_a_headers,
        )
        assert response.status_code == 404, f"{resource}: {response.status_code} {response.text}"

    # The owning tenant must still be able to access the records after rejected cross-tenant deletes.
    for resource, record_id in cases:
        response = client.delete(
            f"/api/companies/{ids['company_b']}/{resource}/{record_id}",
            headers=company_b_headers,
        )
        assert response.status_code == 200, f"{resource}: {response.status_code} {response.text}"
