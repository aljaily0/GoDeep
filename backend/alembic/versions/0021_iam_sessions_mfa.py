"""Add persistent authentication sessions and encrypted TOTP MFA fields."""
from alembic import op
import sqlalchemy as sa

revision = "0021_iam_sessions_mfa"
down_revision = "0020_distributed_runtime"
branch_labels = None
depends_on = None


def upgrade():
    bind = op.get_bind()
    inspector = sa.inspect(bind)
    tables = set(inspector.get_table_names())

    if "users" in tables:
        columns = {column["name"] for column in inspector.get_columns("users")}
        if "mfa_enabled" not in columns:
            op.add_column("users", sa.Column("mfa_enabled", sa.Boolean(), nullable=False, server_default=sa.false()))
        if "mfa_secret_encrypted" not in columns:
            op.add_column("users", sa.Column("mfa_secret_encrypted", sa.String(length=512), nullable=True))

    if "auth_sessions" not in tables:
        op.create_table(
            "auth_sessions",
            sa.Column("session_id", sa.String(length=128), primary_key=True),
            sa.Column("user_id", sa.Integer(), sa.ForeignKey("users.id", ondelete="CASCADE"), nullable=False),
            sa.Column("created_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()),
            sa.Column("expires_at", sa.DateTime(timezone=True), nullable=False),
            sa.Column("last_authenticated_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()),
            sa.Column("revoked_at", sa.DateTime(timezone=True), nullable=True),
            sa.Column("ip_address", sa.String(length=64), nullable=False, server_default=""),
            sa.Column("user_agent", sa.String(length=512), nullable=False, server_default=""),
        )
        op.create_index("ix_auth_sessions_user_id", "auth_sessions", ["user_id"])
        op.create_index("ix_auth_sessions_expires_at", "auth_sessions", ["expires_at"])
        op.create_index("ix_auth_sessions_user_created", "auth_sessions", ["user_id", "created_at"])


def downgrade():
    bind = op.get_bind()
    tables = set(sa.inspect(bind).get_table_names())
    if "auth_sessions" in tables:
        op.drop_table("auth_sessions")
    if "users" in tables:
        columns = {column["name"] for column in sa.inspect(bind).get_columns("users")}
        if "mfa_secret_encrypted" in columns:
            op.drop_column("users", "mfa_secret_encrypted")
        if "mfa_enabled" in columns:
            op.drop_column("users", "mfa_enabled")
