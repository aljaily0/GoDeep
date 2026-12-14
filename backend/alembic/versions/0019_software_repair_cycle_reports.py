"""Persist sanitized repair-cycle reports per Software Factory run."""
from alembic import op
import sqlalchemy as sa

revision = "0019_software_repair_cycle_reports"
down_revision = "0018_software_repair_attempts"
branch_labels = None
depends_on = None


def upgrade():
    bind = op.get_bind()
    inspector = sa.inspect(bind)
    tables = set(inspector.get_table_names())
    if "software_repair_cycle_reports" not in tables:
        op.create_table(
            "software_repair_cycle_reports",
            sa.Column("id", sa.Integer(), primary_key=True),
            sa.Column("company_id", sa.Integer(), sa.ForeignKey("companies.id", ondelete="CASCADE"), nullable=False),
            sa.Column("project_id", sa.Integer(), sa.ForeignKey("software_projects.id", ondelete="CASCADE"), nullable=False),
            sa.Column("run_id", sa.Integer(), sa.ForeignKey("software_task_runs.id", ondelete="CASCADE"), nullable=False),
            sa.Column("report_json", sa.Text(), nullable=False),
            sa.Column("created_by", sa.Integer(), sa.ForeignKey("users.id"), nullable=False),
            sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
            sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False),
            sa.UniqueConstraint("company_id", "project_id", "run_id", name="uq_repair_cycle_report_run"),
        )
    inspector = sa.inspect(bind)
    indexes = {i["name"] for i in inspector.get_indexes("software_repair_cycle_reports")}
    for name, columns in (
        ("ix_software_repair_cycle_reports_company_id", ["company_id"]),
        ("ix_software_repair_cycle_reports_project_id", ["project_id"]),
        ("ix_repair_cycle_report_project_created", ["company_id", "project_id", "created_at", "id"]),
    ):
        if name not in indexes:
            op.create_index(name, "software_repair_cycle_reports", columns, unique=False)


def downgrade():
    bind = op.get_bind()
    if "software_repair_cycle_reports" in set(sa.inspect(bind).get_table_names()):
        indexes = {i["name"] for i in sa.inspect(bind).get_indexes("software_repair_cycle_reports")}
        for name in ("ix_repair_cycle_report_project_created", "ix_software_repair_cycle_reports_project_id", "ix_software_repair_cycle_reports_company_id"):
            if name in indexes:
                op.drop_index(name, table_name="software_repair_cycle_reports")
        op.drop_table("software_repair_cycle_reports")
