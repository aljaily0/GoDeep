"""Add request-level idempotency to agent task execution."""
from alembic import op
import sqlalchemy as sa

revision = "0005_agent_execution_idempotency"
down_revision = "0004_ai_ceo_agent_task_assignment"
branch_labels = None
depends_on = None


def upgrade():
    bind = op.get_bind()
    columns = {c["name"] for c in sa.inspect(bind).get_columns("agent_executions")}
    if "request_id" not in columns:
        op.add_column("agent_executions", sa.Column("request_id", sa.String(length=100), nullable=True))
    if "request_fingerprint" not in columns:
        op.add_column("agent_executions", sa.Column("request_fingerprint", sa.String(length=64), nullable=True))
    indexes = {i.get("name") for i in sa.inspect(bind).get_indexes("agent_executions")}
    if "uq_agent_execution_request" not in indexes:
        op.create_index("uq_agent_execution_request", "agent_executions", ["company_id", "request_id"], unique=True)


def downgrade():
    bind = op.get_bind()
    if "uq_agent_execution_request" in {i.get("name") for i in sa.inspect(bind).get_indexes("agent_executions")}:
        op.drop_index("uq_agent_execution_request", table_name="agent_executions")
    op.drop_column("agent_executions", "request_fingerprint")
    op.drop_column("agent_executions", "request_id")
