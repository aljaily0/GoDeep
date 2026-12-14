"""Persist company-scoped software repair attempts."""
from alembic import op
import sqlalchemy as sa

revision = "0018_software_repair_attempts"
down_revision = "0017_software_run_event_timeline"
branch_labels = None
depends_on = None


def upgrade():
    # Earlier historical revisions use Base.metadata.create_all(), which can
    # materialize newer model tables on a fresh DB. Make this revision safe in
    # both fresh and incrementally upgraded databases.
    bind = op.get_bind()
    inspector = sa.inspect(bind)
    if "software_repair_attempts" not in set(inspector.get_table_names()):
        op.create_table(
            "software_repair_attempts",
            sa.Column("id", sa.Integer(), primary_key=True),
            sa.Column("company_id", sa.Integer(), sa.ForeignKey("companies.id", ondelete="CASCADE"), nullable=False),
            sa.Column("project_id", sa.Integer(), sa.ForeignKey("software_projects.id", ondelete="CASCADE"), nullable=False),
            sa.Column("run_id", sa.String(100), nullable=False),
            sa.Column("attempt", sa.Integer(), nullable=False),
            sa.Column("outcome", sa.String(30), nullable=False, server_default="unverified"),
            sa.Column("before_fingerprint", sa.String(128)),
            sa.Column("after_fingerprint", sa.String(128)),
            sa.Column("estimated_cost_usd", sa.Float()),
            sa.Column("evidence_json", sa.Text(), nullable=False, server_default="{}"),
            sa.Column("created_by", sa.Integer(), sa.ForeignKey("users.id"), nullable=False),
            sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
            sa.UniqueConstraint("company_id", "project_id", "run_id", "attempt", name="uq_repair_attempt_run"),
        )
    indexes = {i["name"] for i in sa.inspect(bind).get_indexes("software_repair_attempts")}
    for name, columns in (
        ("ix_software_repair_attempts_company_id", ["company_id"]),
        ("ix_software_repair_attempts_project_id", ["project_id"]),
        ("ix_repair_attempt_project_created", ["company_id", "project_id", "created_at", "id"]),
    ):
        if name not in indexes:
            op.create_index(name, "software_repair_attempts", columns)


def downgrade():
    inspector = sa.inspect(op.get_bind())
    if "software_repair_attempts" not in set(inspector.get_table_names()):
        return
    indexes = {i["name"] for i in inspector.get_indexes("software_repair_attempts")}
    for name in ("ix_repair_attempt_project_created", "ix_software_repair_attempts_project_id", "ix_software_repair_attempts_company_id"):
        if name in indexes:
            op.drop_index(name, table_name="software_repair_attempts")
    op.drop_table("software_repair_attempts")
