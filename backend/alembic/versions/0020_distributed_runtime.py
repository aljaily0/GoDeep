"""Add PostgreSQL durable job ledger and transactional Redis outbox."""
from alembic import op
import sqlalchemy as sa
from sqlalchemy.dialects import postgresql

revision = "0020_distributed_runtime"
down_revision = "0019_software_repair_cycle_reports"
branch_labels = None
depends_on = None

def upgrade():
    bind = op.get_bind()
    tables = set(sa.inspect(bind).get_table_names())
    if "distributed_jobs" not in tables:
        op.create_table(
            "distributed_jobs",
            sa.Column("job_id", postgresql.UUID(as_uuid=True), primary_key=True,
                      server_default=sa.text("gen_random_uuid()")),
            sa.Column("kind", sa.String(120), nullable=False),
            sa.Column("payload", postgresql.JSONB(), nullable=False),
            sa.Column("idempotency_key", sa.String(240), nullable=False, unique=True),
            sa.Column("status", sa.String(20), nullable=False, server_default="pending"),
            sa.Column("attempts", sa.Integer(), nullable=False, server_default="0"),
            sa.Column("max_attempts", sa.Integer(), nullable=False, server_default="5"),
            sa.Column("available_at", sa.DateTime(timezone=True), nullable=False,
                      server_default=sa.func.now()),
            sa.Column("lease_owner", sa.String(200)),
            sa.Column("lease_until", sa.DateTime(timezone=True)),
            sa.Column("last_error", sa.Text()),
            sa.Column("created_at", sa.DateTime(timezone=True), nullable=False,
                      server_default=sa.func.now()),
            sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False,
                      server_default=sa.func.now()),
            sa.CheckConstraint("status IN ('pending','running','succeeded','dead')",
                               name="ck_distributed_jobs_status"),
        )
        op.create_index("ix_distributed_jobs_ready",
                        "distributed_jobs", ["status", "available_at", "created_at"])
    if "distributed_outbox" not in set(sa.inspect(bind).get_table_names()):
        op.create_table(
            "distributed_outbox",
            sa.Column("id", sa.BigInteger(), primary_key=True, autoincrement=True),
            sa.Column("job_id", postgresql.UUID(as_uuid=True),
                      sa.ForeignKey("distributed_jobs.job_id", ondelete="CASCADE"),
                      nullable=False),
            sa.Column("stream_name", sa.String(200), nullable=False),
            sa.Column("payload", postgresql.JSONB(), nullable=False),
            sa.Column("created_at", sa.DateTime(timezone=True), nullable=False,
                      server_default=sa.func.now()),
            sa.Column("published_at", sa.DateTime(timezone=True)),
        )
        op.create_index("ix_distributed_outbox_pending",
                        "distributed_outbox", ["published_at", "id"])

def downgrade():
    op.drop_index("ix_distributed_outbox_pending", table_name="distributed_outbox")
    op.drop_table("distributed_outbox")
    op.drop_index("ix_distributed_jobs_ready", table_name="distributed_jobs")
    op.drop_table("distributed_jobs")
