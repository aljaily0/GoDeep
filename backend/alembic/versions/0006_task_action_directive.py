"""Separate executable task directives from descriptive/AI-generated prose."""
from alembic import op
import sqlalchemy as sa

revision = "0006_task_action_directive"
down_revision = "0005_agent_execution_idempotency"
branch_labels = None
depends_on = None


def upgrade():
    bind = op.get_bind()
    columns = {column["name"] for column in sa.inspect(bind).get_columns("tasks")}
    if "action_directive" not in columns:
        op.add_column("tasks", sa.Column("action_directive", sa.Text(), nullable=True))


def downgrade():
    bind = op.get_bind()
    columns = {column["name"] for column in sa.inspect(bind).get_columns("tasks")}
    if "action_directive" in columns:
        op.drop_column("tasks", "action_directive")
