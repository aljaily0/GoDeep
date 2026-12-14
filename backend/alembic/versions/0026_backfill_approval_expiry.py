"""I2B-3: increment-1 approvals had NULL expires_at (= never expired). Backfill created_at + 24h.

The application additionally treats a NULL expires_at as expired, so rows can no longer be used indefinitely.
"""
from alembic import op

revision = "0026_backfill_approval_expiry"
down_revision = "0025_kernel_agent_executions"
branch_labels = None
depends_on = None


def upgrade():
    if op.get_bind().dialect.name == "postgresql":
        op.execute("UPDATE enterprise_approvals SET expires_at = created_at + interval '24 hours' "
                   "WHERE expires_at IS NULL")
    else:
        op.execute("UPDATE enterprise_approvals SET expires_at = datetime(created_at, '+24 hours') "
                   "WHERE expires_at IS NULL")


def downgrade():
    pass  # data backfill; nothing to undo
