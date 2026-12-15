"""Row-Level Security for the legacy software-factory tables (increment 7).

The `/api/companies/{company_id}/software-projects/...` routes now resolve the tenant through the IAM permission
engine and call `set_rls_org()` (app.enterprise_core.build_company_permission), so these tables get the same
`tenant_isolation` policy as migration 0024: rows are visible/writable only for the organization in the
transaction-local `app.current_org_id`; when the setting is UNSET (software worker, repair persistence, migrations)
the policy does not restrict. FORCE ROW LEVEL SECURITY applies it to the table owner too. PostgreSQL only; tables
that do not exist are skipped. Reversible.
"""
import sqlalchemy as sa
from alembic import op

revision = "0030_software_factory_rls"
down_revision = "0029_audit_keyed_hash"
branch_labels = None
depends_on = None

TABLES = ("software_projects", "software_tasks", "software_task_runs", "software_task_run_events",
          "software_repair_attempts", "software_repair_cycle_reports")
COLUMN = "company_id"
_ORG = "NULLIF(current_setting('app.current_org_id', true), '')"


def _existing():
    have = set(sa.inspect(op.get_bind()).get_table_names())
    return [t for t in TABLES if t in have]


def upgrade():
    if op.get_bind().dialect.name != "postgresql":
        return
    pred = f"({_ORG} IS NULL OR {COLUMN} = {_ORG}::integer)"
    for table in _existing():
        op.execute(f"ALTER TABLE {table} ENABLE ROW LEVEL SECURITY")
        op.execute(f"ALTER TABLE {table} FORCE ROW LEVEL SECURITY")
        op.execute(f"DROP POLICY IF EXISTS tenant_isolation ON {table}")
        op.execute(f"CREATE POLICY tenant_isolation ON {table} USING {pred} WITH CHECK {pred}")


def downgrade():
    if op.get_bind().dialect.name != "postgresql":
        return
    for table in _existing():
        op.execute(f"DROP POLICY IF EXISTS tenant_isolation ON {table}")
        op.execute(f"ALTER TABLE {table} NO FORCE ROW LEVEL SECURITY")
        op.execute(f"ALTER TABLE {table} DISABLE ROW LEVEL SECURITY")
