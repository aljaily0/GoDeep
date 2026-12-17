"""Per-organization member suspension (increment 10d): `memberships.status` ('active'|'suspended', default 'active').

Existing rows are backfilled to 'active' by the server default. Fresh databases already get the column from 0001
(create_all of the current models), so the column add is guarded. Fail closed in code: anything other than 'active' is denied.
Reversible (drops the column; suspended members silently become active again on downgrade - documented).
"""
import sqlalchemy as sa
from alembic import op

revision = "0038_membership_status"
down_revision = "0037_audit_key_boundaries"
branch_labels = None
depends_on = None


def _has_column(bind):
    return any(c["name"] == "status" for c in sa.inspect(bind).get_columns("memberships"))


def upgrade():
    bind = op.get_bind()
    if not _has_column(bind):
        with op.batch_alter_table("memberships") as batch:
            batch.add_column(sa.Column("status", sa.String(20), nullable=False, server_default="active"))
    op.execute("UPDATE memberships SET status = 'active' WHERE status IS NULL OR status = ''")


def downgrade():
    if _has_column(op.get_bind()):
        with op.batch_alter_table("memberships") as batch:
            batch.drop_column("status")
