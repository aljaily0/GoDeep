"""Row-Level Security for `notifications` (Phase 7, work package 1).

The event consumer (app/event_consumer_worker.py) now writes in-app notifications from a tenant-scoped transaction, so the table gets the
same strict policy as the other tenant tables (0041 style):

    company_id = app.current_org_id::integer   OR   app.rls_system = 'on'     (unset org => no rows, writes rejected)

ENABLE + FORCE ROW LEVEL SECURITY (the table owner is subject to it too). PostgreSQL only; SQLite has no RLS. Idempotent: the policy is
dropped and recreated, ENABLE/FORCE are repeatable, and a missing table is skipped (fresh databases get it from the create_all baseline).
Every existing code path already runs under a scope: the notification routes set the tenant scope after the membership check
(app/api.py), the `notify_admin` automation runs inside the tenant-scoped task route, and the overdue sweep uses the
`overdue_notifications` system scope.

Downgrade removes exactly what upgrade adds (policy, FORCE, ENABLE): the table returns to its pre-0051 state (no RLS).
"""
import sqlalchemy as sa
from alembic import op

revision = "0051_notifications_rls"
down_revision = "0050_event_inbox"
branch_labels = None
depends_on = None

_ORG = "NULLIF(current_setting('app.current_org_id', true), '')"
_SYS = "COALESCE(current_setting('app.rls_system', true), '') = 'on'"
TABLE = "notifications"


def _applies() -> bool:
    bind = op.get_bind()
    return bind.dialect.name == "postgresql" and TABLE in sa.inspect(bind).get_table_names()


def upgrade():
    if not _applies():
        return
    using = f"{_SYS} OR company_id = {_ORG}::integer"
    op.execute(f"ALTER TABLE {TABLE} ENABLE ROW LEVEL SECURITY")
    op.execute(f"ALTER TABLE {TABLE} FORCE ROW LEVEL SECURITY")
    op.execute(f"DROP POLICY IF EXISTS tenant_isolation ON {TABLE}")
    op.execute(f"CREATE POLICY tenant_isolation ON {TABLE} USING ({using}) WITH CHECK ({using})")


def downgrade():
    if not _applies():
        return
    op.execute(f"DROP POLICY IF EXISTS tenant_isolation ON {TABLE}")
    op.execute(f"ALTER TABLE {TABLE} NO FORCE ROW LEVEL SECURITY")
    op.execute(f"ALTER TABLE {TABLE} DISABLE ROW LEVEL SECURITY")
