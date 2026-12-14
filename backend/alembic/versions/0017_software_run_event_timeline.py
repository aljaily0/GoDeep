"""Merge existing migration heads and add Software Factory run timeline events."""
from alembic import op
import sqlalchemy as sa

revision = "0017_software_run_event_timeline"
down_revision = ("0003_ai_ceo_plan_idempotency", "0016_software_worker_artifacts")
branch_labels = None
depends_on = None


def upgrade():
    inspector = sa.inspect(op.get_bind())
    if "software_task_run_events" not in set(inspector.get_table_names()):
        op.create_table(
        "software_task_run_events",
        sa.Column("id", sa.Integer(), primary_key=True),
        sa.Column("company_id", sa.Integer(), sa.ForeignKey("companies.id", ondelete="CASCADE"), nullable=False),
        sa.Column("project_id", sa.Integer(), sa.ForeignKey("software_projects.id", ondelete="CASCADE"), nullable=False),
        sa.Column("run_id", sa.Integer(), sa.ForeignKey("software_task_runs.id", ondelete="CASCADE"), nullable=False),
        sa.Column("actor_user_id", sa.Integer(), sa.ForeignKey("users.id", ondelete="SET NULL"), nullable=True),
        sa.Column("event_type", sa.String(length=80), nullable=False),
        sa.Column("from_status", sa.String(length=30), nullable=True),
        sa.Column("to_status", sa.String(length=30), nullable=True),
        sa.Column("details_json", sa.Text(), nullable=False, server_default="{}"),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
    )
    indexes = {i["name"] for i in sa.inspect(op.get_bind()).get_indexes("software_task_run_events")}
    for name, columns in (
        ("ix_software_task_run_events_company_id", ["company_id"]),
        ("ix_software_task_run_events_project_id", ["project_id"]),
        ("ix_software_task_run_events_run_id", ["run_id"]),
        ("ix_software_run_events_run_created", ["run_id", "created_at", "id"]),
    ):
        if name not in indexes:
            op.create_index(name, "software_task_run_events", columns)


def downgrade():
    op.drop_index("ix_software_run_events_run_created", table_name="software_task_run_events")
    op.drop_index("ix_software_task_run_events_run_id", table_name="software_task_run_events")
    op.drop_index("ix_software_task_run_events_project_id", table_name="software_task_run_events")
    op.drop_index("ix_software_task_run_events_company_id", table_name="software_task_run_events")
    op.drop_table("software_task_run_events")
