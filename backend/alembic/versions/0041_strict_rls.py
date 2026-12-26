"""Strict (fail-closed) Row-Level Security: unset org => no rows, no writes (see docs/01-architecture/data-architecture/STRICT_RLS.md).

Until 0040 every `tenant_isolation` policy was "loose": `current_setting('app.current_org_id') IS NULL OR <col> = <org>`,
so a code path that forgot to scope its session saw (and could write) every tenant. This migration replaces every such
policy with a strict one:

    <col> = <org>::integer                       -- org setting unset/empty => NULL => no rows, writes rejected
    OR app.rls_system = 'on'                     -- explicit, transaction-local system flag (app/rls_system.py only)

Special cases, all PostgreSQL only and reversible (downgrade restores the loose policies of 0024..0039):
  * memberships: additionally `user_id = app.current_user_id` so an AUTHENTICATED user can read/create its OWN rows
    (login, /api/me, company resolution happen before any organization is chosen).
  * kernel_kill_switches: SELECT keeps `scope = 'global'` readable by every session (the global row has tenant_id '');
    INSERT/UPDATE/DELETE need the tenant's own org (scope 'tenant') or the system flag (the global row).
  * kernel_tenant_allowlists: was already strict; gains only the system flag.
Tables are skipped when absent (fresh databases get them from 0001/create_all and the later migrations are no-ops there).
"""
import sqlalchemy as sa
from alembic import op

revision = "0041_strict_rls"
down_revision = "0040_oidc_sso"
branch_labels = None
depends_on = None

_ORG = "NULLIF(current_setting('app.current_org_id', true), '')"
_USER = "NULLIF(current_setting('app.current_user_id', true), '')"
_SYS = "COALESCE(current_setting('app.rls_system', true), '') = 'on'"

# table -> tenant column (integer organization/company id). Special tables are handled separately below.
TENANT_COLUMN = {
    "enterprise_audit_events": "organization_id", "enterprise_audit_heads": "organization_id",
    "enterprise_audit_key_boundaries": "organization_id", "enterprise_approvals": "organization_id",
    "outbox_events": "organization_id", "idempotency_records": "organization_id", "tasks": "company_id",
    "kernel_agent_executions": "organization_id",
    "software_projects": "company_id", "software_tasks": "company_id", "software_task_runs": "company_id",
    "software_task_run_events": "company_id", "software_repair_attempts": "company_id",
    "software_repair_cycle_reports": "company_id",
    "task_comments": "company_id", "agent_executions": "company_id", "ai_ceo_plan_approvals": "company_id",
    "customers": "company_id", "projects": "company_id", "products": "company_id", "finance_entries": "company_id",
    "membership_invitations": "company_id",
}
MEMBERSHIPS = "memberships"
KILL = "kernel_kill_switches"
ALLOW = "kernel_tenant_allowlists"


def _have():
    return set(sa.inspect(op.get_bind()).get_table_names())


def _replace(table, predicate_using, predicate_check=None):
    op.execute(f"DROP POLICY IF EXISTS tenant_isolation ON {table}")
    check = predicate_using if predicate_check is None else predicate_check
    op.execute(f"CREATE POLICY tenant_isolation ON {table} USING ({predicate_using}) WITH CHECK ({check})")


def upgrade():
    if op.get_bind().dialect.name != "postgresql":
        return
    have = _have()
    for table, col in TENANT_COLUMN.items():
        if table in have:
            _replace(table, f"{_SYS} OR {col} = {_ORG}::integer")
    if MEMBERSHIPS in have:
        _replace(MEMBERSHIPS, f"{_SYS} OR company_id = {_ORG}::integer OR user_id = {_USER}::integer")
    if ALLOW in have:
        _replace(ALLOW, f"{_SYS} OR tenant_id = {_ORG}")
    if KILL in have:
        write = f"{_SYS} OR (scope = 'tenant' AND tenant_id = {_ORG})"
        for name in ("tenant_isolation", "tenant_write_insert", "tenant_write_update", "tenant_write_delete"):
            op.execute(f"DROP POLICY IF EXISTS {name} ON {KILL}")
        op.execute(f"CREATE POLICY tenant_isolation ON {KILL} FOR SELECT "
                   f"USING (scope = 'global' OR {_SYS} OR tenant_id = {_ORG})")
        op.execute(f"CREATE POLICY tenant_write_insert ON {KILL} FOR INSERT WITH CHECK ({write})")
        op.execute(f"CREATE POLICY tenant_write_update ON {KILL} FOR UPDATE USING ({write}) WITH CHECK ({write})")
        op.execute(f"CREATE POLICY tenant_write_delete ON {KILL} FOR DELETE USING ({write})")


def downgrade():
    """Back to the loose policies of 0024..0039 (unset org = unrestricted). Rollback needs no code change: the system
    scopes of app/rls_system.py are harmless under loose policies."""
    if op.get_bind().dialect.name != "postgresql":
        return
    have = _have()
    for table, col in {**TENANT_COLUMN, MEMBERSHIPS: "company_id"}.items():
        if table in have:
            _replace(table, f"{_ORG} IS NULL OR {col} = {_ORG}::integer")
    if ALLOW in have:
        _replace(ALLOW, f"tenant_id = {_ORG}")                   # 0032 made it strict; keep that
    if KILL in have:
        write = f"{_ORG} IS NULL OR (scope = 'tenant' AND tenant_id = {_ORG})"
        for name in ("tenant_isolation", "tenant_write_insert", "tenant_write_update", "tenant_write_delete"):
            op.execute(f"DROP POLICY IF EXISTS {name} ON {KILL}")
        op.execute(f"CREATE POLICY tenant_isolation ON {KILL} FOR SELECT "
                   f"USING (scope = 'global' OR {_ORG} IS NULL OR tenant_id = {_ORG})")
        op.execute(f"CREATE POLICY tenant_write_insert ON {KILL} FOR INSERT WITH CHECK ({write})")
        op.execute(f"CREATE POLICY tenant_write_update ON {KILL} FOR UPDATE USING ({write}) WITH CHECK ({write})")
        op.execute(f"CREATE POLICY tenant_write_delete ON {KILL} FOR DELETE USING ({write})")
