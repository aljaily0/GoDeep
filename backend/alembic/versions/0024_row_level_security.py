"""PostgreSQL Row-Level Security for enterprise tables and tasks (ADR-0002).

Policy: rows are visible/writable only for the organization in the transaction-local setting
`app.current_org_id` (set by the /api/v1 tenant dependency). When the setting is UNSET (legacy routes that still
enforce tenancy in application code, workers, the outbox relay, migrations) the policy does not restrict, so
existing behaviour is unchanged. FORCE ROW LEVEL SECURITY makes the policy apply to the table owner too; only
superusers and roles with BYPASSRLS skip it. See docs/02-roadmap/increments/backend/ENTERPRISE_CORE_INCREMENT_2.md.
"""
from alembic import op

revision = "0024_row_level_security"
down_revision = "0023_enterprise_hardening"
branch_labels = None
depends_on = None

# table -> tenant column
TABLES = {
    "enterprise_audit_events": "organization_id",
    "enterprise_audit_heads": "organization_id",
    "enterprise_approvals": "organization_id",
    "outbox_events": "organization_id",
    "idempotency_records": "organization_id",
    "tasks": "company_id",
}
_ORG = "NULLIF(current_setting('app.current_org_id', true), '')"


def upgrade():
    if op.get_bind().dialect.name != "postgresql":
        return
    for table, col in TABLES.items():
        pred = f"({_ORG} IS NULL OR {col} = {_ORG}::integer)"
        op.execute(f"ALTER TABLE {table} ENABLE ROW LEVEL SECURITY")
        op.execute(f"ALTER TABLE {table} FORCE ROW LEVEL SECURITY")
        op.execute(f"DROP POLICY IF EXISTS tenant_isolation ON {table}")
        op.execute(f"CREATE POLICY tenant_isolation ON {table} USING {pred} WITH CHECK {pred}")


def downgrade():
    if op.get_bind().dialect.name != "postgresql":
        return
    for table in TABLES:
        op.execute(f"DROP POLICY IF EXISTS tenant_isolation ON {table}")
        op.execute(f"ALTER TABLE {table} NO FORCE ROW LEVEL SECURITY")
        op.execute(f"ALTER TABLE {table} DISABLE ROW LEVEL SECURITY")
