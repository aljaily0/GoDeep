"""Row-Level Security for the legacy tasks-family tables (increment 8).

The legacy `/api/companies/{company_id}/tasks...`, comments, AI-CEO and agent routes now resolve the tenant through the
IAM permission engine and call `set_rls_org()` (app.enterprise_core.build_company_permission). `tasks` already has the
policy (0024); this adds the same `tenant_isolation` policy to the remaining tables of the family: `task_comments`,
`agent_executions` and `ai_ceo_plan_approvals`. Rows are visible/writable only for the organization in the
transaction-local `app.current_org_id`; when the setting is UNSET (overdue-notification sweep, workers, backups,
migrations) the policy does not restrict (0024 convention, unchanged). FORCE ROW LEVEL SECURITY applies it to the table
owner too. PostgreSQL only; tables that do not exist are skipped. Reversible.

`/api/v1` agent executions use `kernel_agent_executions` (0025, already protected), not `agent_executions`.
"""
import sqlalchemy as sa
from alembic import op

revision = "0033_tasks_family_rls"
down_revision = "0032_kill_switch_policy_split"
branch_labels = None
depends_on = None

TABLES = ("task_comments", "agent_executions", "ai_ceo_plan_approvals")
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
