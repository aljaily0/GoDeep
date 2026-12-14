"""Add auditable software task execution requests."""
from alembic import op
import sqlalchemy as sa
revision = "0015_software_task_runs"
down_revision = "0014_software_task_dependencies"
branch_labels = None
depends_on = None
def upgrade():
    if "software_task_runs" not in set(sa.inspect(op.get_bind()).get_table_names()):
        op.create_table("software_task_runs",
        sa.Column("id", sa.Integer(), primary_key=True),
        sa.Column("company_id", sa.Integer(), sa.ForeignKey("companies.id", ondelete="CASCADE"), nullable=False),
        sa.Column("project_id", sa.Integer(), sa.ForeignKey("software_projects.id", ondelete="CASCADE"), nullable=False),
        sa.Column("task_id", sa.Integer(), sa.ForeignKey("software_tasks.id", ondelete="CASCADE"), nullable=False),
        sa.Column("request_id", sa.String(100), nullable=False),
        sa.Column("requested_by", sa.Integer(), sa.ForeignKey("users.id"), nullable=False),
        sa.Column("status", sa.String(30), nullable=False, server_default="awaiting_approval"),
        sa.Column("execution_mode", sa.String(40), nullable=False, server_default="isolated_worker_required"),
        sa.Column("approval_note", sa.Text(), nullable=False, server_default=""),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False),
        sa.UniqueConstraint("company_id", "request_id", name="uq_software_run_request"))
    indexes = {i["name"] for i in sa.inspect(op.get_bind()).get_indexes("software_task_runs")}
    for name, columns in (
        ("ix_software_task_runs_company_id", ["company_id"]),
        ("ix_software_task_runs_project_id", ["project_id"]),
        ("ix_software_task_runs_task_id", ["task_id"]),
        ("ix_software_runs_company_project", ["company_id", "project_id", "created_at"]),
    ):
        if name not in indexes:
            op.create_index(name, "software_task_runs", columns)
def downgrade():
    op.drop_index("ix_software_runs_company_project", table_name="software_task_runs")
    op.drop_index("ix_software_task_runs_task_id", table_name="software_task_runs")
    op.drop_index("ix_software_task_runs_project_id", table_name="software_task_runs")
    op.drop_index("ix_software_task_runs_company_id", table_name="software_task_runs")
    op.drop_table("software_task_runs")
