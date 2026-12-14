from app.iam import authorize, effective_permissions


def test_owner_has_security_management_and_viewer_does_not():
    assert "security.manage" in effective_permissions("owner")
    assert "security.manage" not in effective_permissions("viewer")


def test_unknown_role_is_deny_by_default():
    assert effective_permissions("custom-role") == ()
    decision = authorize(
        role="custom-role", permission="tasks.read",
        membership_company_id=7, requested_company_id=7,
    )
    assert decision.allowed is False
    assert decision.reason == "permission_denied"


def test_membership_scope_mismatch_denies_access():
    decision = authorize(
        role="owner", permission="tasks.read",
        membership_company_id=7, requested_company_id=8,
    )
    assert decision.allowed is False
    assert decision.reason == "membership_scope_mismatch"


def test_resource_scope_mismatch_denies_cross_tenant_access():
    decision = authorize(
        role="owner", permission="tasks.read",
        membership_company_id=7, requested_company_id=7,
        resource_company_id=8,
    )
    assert decision.allowed is False
    assert decision.reason == "resource_scope_mismatch"


def test_valid_permission_and_scope_are_allowed():
    decision = authorize(
        role="manager", permission="tasks.create",
        membership_company_id=7, requested_company_id=7,
        resource_company_id=7,
    )
    assert decision.allowed is True
