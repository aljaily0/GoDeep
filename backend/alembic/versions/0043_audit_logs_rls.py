"""Tenant isolation for the legacy `audit_logs` table (AURORA Phase 1; see docs/01-architecture/data-architecture/TASK_LIFECYCLE_PERSISTENCE.md).

`audit_logs` (legacy audit stream, still read by execution-history / lifecycle-summary and the /audit route) was the one
tenant-keyed legacy table without Row-Level Security. This migration gives it the strict 0041 pattern:

    FORCE ROW LEVEL SECURITY + policy tenant_isolation:
        app.rls_system = 'on'  OR  company_id = NULLIF(current_setting('app.current_org_id', true), '')::integer

Every application writer/reader runs in an organization-scoped session (api.audit() scopes the insert to its own company)
or in an explicit system scope (software_worker / software_test_service). PostgreSQL only; the table is skipped when absent.
Downgrade only removes the policy and the RLS flags (no data is touched).
"""
import sqlalchemy as sa
from alembic import op

revision = "0043_audit_logs_rls"
down_revision = "0042_task_journey_persistence"
branch_labels = None
depends_on = None

_ORG = "NULLIF(current_setting('app.current_org_id', true), '')"
_SYS = "COALESCE(current_setting('app.rls_system', true), '') = 'on'"


def upgrade():
    bind = op.get_bind()
    if bind.dialect.name != "postgresql" or "audit_logs" not in sa.inspect(bind).get_table_names():
        return
    using = f"{_SYS} OR company_id = {_ORG}::integer"
    op.execute("ALTER TABLE audit_logs ENABLE ROW LEVEL SECURITY")
    op.execute("ALTER TABLE audit_logs FORCE ROW LEVEL SECURITY")
    op.execute("DROP POLICY IF EXISTS tenant_isolation ON audit_logs")
    op.execute(f"CREATE POLICY tenant_isolation ON audit_logs USING ({using}) WITH CHECK ({using})")
    op.execute("COMMENT ON TABLE audit_logs IS 'classification=internal; retention=permanent (legacy audit stream); tenant-isolated by RLS (0043)'")


def downgrade():
    bind = op.get_bind()
    if bind.dialect.name != "postgresql" or "audit_logs" not in sa.inspect(bind).get_table_names():
        return
    op.execute("DROP POLICY IF EXISTS tenant_isolation ON audit_logs")
    op.execute("ALTER TABLE audit_logs NO FORCE ROW LEVEL SECURITY")
    op.execute("ALTER TABLE audit_logs DISABLE ROW LEVEL SECURITY")
