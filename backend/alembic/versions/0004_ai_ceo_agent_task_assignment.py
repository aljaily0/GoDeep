"""Add optional AI agent assignment to tasks."""
from alembic import op
import sqlalchemy as sa

revision = "0004_ai_ceo_agent_task_assignment"
down_revision = "0003_ai_ceo_plan_idempotency"
branch_labels = None
depends_on = None


def upgrade():
    bind = op.get_bind()
    inspector = sa.inspect(bind)
    columns = {column["name"] for column in inspector.get_columns("tasks")}
    # Earlier migrations call Base.metadata.create_all(), so a fresh database may
    # already contain this column and index before this revision is reached.
    if "assigned_agent_id" not in columns:
        op.add_column("tasks", sa.Column("assigned_agent_id", sa.Integer(), nullable=True))
    indexes = {index["name"] for index in sa.inspect(bind).get_indexes("tasks")}
    if "ix_tasks_assigned_agent_id" not in indexes:
        op.create_index("ix_tasks_assigned_agent_id", "tasks", ["assigned_agent_id"], unique=False)
    foreign_keys = {fk.get("name") for fk in sa.inspect(bind).get_foreign_keys("tasks")}
    if "fk_tasks_assigned_agent_id_agents" not in foreign_keys:
        op.create_foreign_key(
            "fk_tasks_assigned_agent_id_agents", "tasks", "agents",
            ["assigned_agent_id"], ["id"], ondelete="SET NULL"
        )


def downgrade():
    op.drop_index("ix_tasks_assigned_agent_id", table_name="tasks")
    op.drop_constraint("fk_tasks_assigned_agent_id_agents", "tasks", type_="foreignkey")
    op.drop_column("tasks", "assigned_agent_id")
