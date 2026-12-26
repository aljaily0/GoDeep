"""Row-Level Security for `memberships` (increment 10b).

The legacy `/api/companies/{company_id}/members|ownership/transfer` routes now resolve the tenant through the IAM
permission engine and call `set_rls_org()` (app.enterprise_core.build_company_permission). This adds the same
`tenant_isolation` policy as 0024/0030/0033/0034 to `memberships` (direct `company_id` column, FK companies ON DELETE
CASCADE): rows are visible/writable only for the organization in the transaction-local `app.current_org_id`; when the
setting is UNSET (login-adjacent user-scoped reads such as /api/me and the user-security audit fan-out, the overdue
sweep, bootstrap, create_company, workers, backups, migrations) the policy does not restrict (0024 convention, loose
predicate, unchanged). FORCE ROW LEVEL SECURITY applies it to the table owner too. PostgreSQL only; reversible.

A STRICT policy (unset = no rows) is deliberately NOT introduced here (see docs/02-roadmap/increments/backend/LEGACY_MEMBERS_DESIGN_INCREMENT_10.md 4.4).
"""
import sqlalchemy as sa
from alembic import op

revision = "0035_memberships_rls"
down_revision = "0034_finance_crm_rls"
branch_labels = None
depends_on = None

TABLES = ("memberships",)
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
