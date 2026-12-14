"""Add priorities and task dependencies to software factory tasks."""
from alembic import op
import sqlalchemy as sa

revision = "0014_software_task_dependencies"
down_revision = "0013_ai_software_factory"
branch_labels = None
depends_on = None


def upgrade():
    columns = {c["name"] for c in sa.inspect(op.get_bind()).get_columns("software_tasks")}
    if "priority" not in columns:
        op.add_column("software_tasks", sa.Column("priority", sa.String(length=20), nullable=False, server_default="medium"))
    if "dependencies_json" not in columns:
        op.add_column("software_tasks", sa.Column("dependencies_json", sa.Text(), nullable=False, server_default="[]"))


def downgrade():
    op.drop_column("software_tasks", "dependencies_json")
    op.drop_column("software_tasks", "priority")
