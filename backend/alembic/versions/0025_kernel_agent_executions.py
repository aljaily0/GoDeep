"""Governed aurora-kernel agent executions (ADR-0008) with tenant RLS.

Migrations 0001-0003 call Base.metadata.create_all(), so on a fresh database the table may already exist.
"""
import sqlalchemy as sa
from alembic import op

revision = "0025_kernel_agent_executions"
down_revision = "0024_row_level_security"
branch_labels = None
depends_on = None

_ORG = "NULLIF(current_setting('app.current_org_id', true), '')"


def upgrade():
    bind = op.get_bind()
    if "kernel_agent_executions" not in sa.inspect(bind).get_table_names():
        op.create_table(
            "kernel_agent_executions",
            sa.Column("id", sa.Integer, primary_key=True),
            sa.Column("organization_id", sa.Integer, sa.ForeignKey("companies.id", ondelete="RESTRICT"), nullable=False),
            sa.Column("task_id", sa.Integer, sa.ForeignKey("tasks.id", ondelete="RESTRICT"), nullable=False),
            sa.Column("agent_id", sa.String(100), nullable=False),
            sa.Column("agent_version", sa.String(40), nullable=False, server_default=""),
            sa.Column("status", sa.String(20), nullable=False),
            sa.Column("error", sa.Text, nullable=True),
            sa.Column("output_refs", sa.Text, nullable=False, server_default="[]"),
            sa.Column("result_digest", sa.String(80), nullable=True),
            sa.Column("trace_id", sa.String(100), nullable=False, server_default=""),
            sa.Column("requested_by_kind", sa.String(20), nullable=False),
            sa.Column("requested_by_id", sa.String(200), nullable=False),
            sa.Column("approved_by_user_id", sa.Integer, sa.ForeignKey("users.id"), nullable=True),
            sa.Column("approval_id", sa.String(36), nullable=True),
            sa.Column("approved_at", sa.DateTime(timezone=True), nullable=True),
            sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
            sa.Column("completed_at", sa.DateTime(timezone=True), nullable=True),
        )
        op.create_index("ix_kernel_exec_org_id", "kernel_agent_executions", ["organization_id", "id"])
    if bind.dialect.name == "postgresql":
        pred = f"({_ORG} IS NULL OR organization_id = {_ORG}::integer)"
        op.execute("ALTER TABLE kernel_agent_executions ENABLE ROW LEVEL SECURITY")
        op.execute("ALTER TABLE kernel_agent_executions FORCE ROW LEVEL SECURITY")
        op.execute("DROP POLICY IF EXISTS tenant_isolation ON kernel_agent_executions")
        op.execute(f"CREATE POLICY tenant_isolation ON kernel_agent_executions USING {pred} WITH CHECK {pred}")


def downgrade():
    op.execute("DROP TABLE IF EXISTS kernel_agent_executions")
