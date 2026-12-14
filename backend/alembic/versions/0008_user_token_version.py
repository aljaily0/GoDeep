"""Add token version for global session invalidation."""
from alembic import op
import sqlalchemy as sa

revision = "0008_user_token_version"
down_revision = "0007_revoked_tokens"
branch_labels = None
depends_on = None


def upgrade():
    bind = op.get_bind()
    columns = {column["name"] for column in sa.inspect(bind).get_columns("users")}
    # Initial migrations use current SQLAlchemy metadata to create missing tables,
    # so a fresh database can already have this column.
    if "token_version" not in columns:
        with op.batch_alter_table("users") as batch_op:
            batch_op.add_column(sa.Column("token_version", sa.Integer(), nullable=False, server_default="0"))


def downgrade():
    bind = op.get_bind()
    columns = {column["name"] for column in sa.inspect(bind).get_columns("users")}
    if "token_version" in columns:
        with op.batch_alter_table("users") as batch_op:
            batch_op.drop_column("token_version")
