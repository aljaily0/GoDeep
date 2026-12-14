"""Add single-use password reset token storage."""
from alembic import op
import sqlalchemy as sa

revision = "0009_password_reset_tokens"
down_revision = "0008_user_token_version"
branch_labels = None
depends_on = None


def upgrade():
    bind = op.get_bind()
    inspector = sa.inspect(bind)
    tables = set(inspector.get_table_names())
    if "password_reset_tokens" not in tables:
        op.create_table(
            "password_reset_tokens",
            sa.Column("token_hash", sa.String(length=64), primary_key=True),
            sa.Column("user_id", sa.Integer(), sa.ForeignKey("users.id", ondelete="CASCADE"), nullable=False),
            sa.Column("expires_at", sa.DateTime(timezone=True), nullable=False),
            sa.Column("used_at", sa.DateTime(timezone=True), nullable=True),
            sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        )
    indexes = {index.get("name") for index in sa.inspect(bind).get_indexes("password_reset_tokens")}
    if "ix_password_reset_tokens_user_id" not in indexes:
        op.create_index("ix_password_reset_tokens_user_id", "password_reset_tokens", ["user_id"])
    if "ix_password_reset_tokens_expires_at" not in indexes:
        op.create_index("ix_password_reset_tokens_expires_at", "password_reset_tokens", ["expires_at"])


def downgrade():
    bind = op.get_bind()
    tables = set(sa.inspect(bind).get_table_names())
    if "password_reset_tokens" not in tables:
        return
    indexes = {index.get("name") for index in sa.inspect(bind).get_indexes("password_reset_tokens")}
    if "ix_password_reset_tokens_expires_at" in indexes:
        op.drop_index("ix_password_reset_tokens_expires_at", table_name="password_reset_tokens")
    if "ix_password_reset_tokens_user_id" in indexes:
        op.drop_index("ix_password_reset_tokens_user_id", table_name="password_reset_tokens")
    op.drop_table("password_reset_tokens")
