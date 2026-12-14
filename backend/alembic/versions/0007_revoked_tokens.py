"""Add persistent access-token revocation for logout."""
from alembic import op
import sqlalchemy as sa

revision = "0007_revoked_tokens"
down_revision = "0006_task_action_directive"
branch_labels = None
depends_on = None


def upgrade():
    bind = op.get_bind()
    if "revoked_tokens" not in sa.inspect(bind).get_table_names():
        op.create_table(
            "revoked_tokens",
            sa.Column("jti", sa.String(length=128), primary_key=True),
            sa.Column("user_id", sa.Integer(), sa.ForeignKey("users.id", ondelete="CASCADE"), nullable=False),
            sa.Column("expires_at", sa.DateTime(timezone=True), nullable=False),
            sa.Column("revoked_at", sa.DateTime(timezone=True), nullable=False),
        )
        op.create_index("ix_revoked_tokens_user_id", "revoked_tokens", ["user_id"])
        op.create_index("ix_revoked_tokens_expires_at", "revoked_tokens", ["expires_at"])


def downgrade():
    bind = op.get_bind()
    if "revoked_tokens" in sa.inspect(bind).get_table_names():
        op.drop_table("revoked_tokens")
