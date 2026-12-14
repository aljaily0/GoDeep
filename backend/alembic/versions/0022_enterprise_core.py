"""Enterprise core: hash-chained audit events, approvals, transactional outbox, idempotency records."""
from alembic import op
import sqlalchemy as sa

revision = "0022_enterprise_core"
down_revision = "0021_iam_sessions_mfa"
branch_labels = None
depends_on = None

_TS = sa.DateTime(timezone=True)


def _exists(name):
    return sa.inspect(op.get_bind()).has_table(name)


def upgrade():
    # Migrations 0001-0003 call Base.metadata.create_all(), so a FRESH database already has these tables
    # (from current model metadata); only create what is missing.
    if not _exists("enterprise_audit_events"):
        _create_tables()
    _create_pg_guards()


def _create_tables():
    op.create_table(
        "enterprise_audit_events",
        sa.Column("id", sa.String(36), primary_key=True),
        sa.Column("organization_id", sa.Integer(), sa.ForeignKey("companies.id", ondelete="RESTRICT"), nullable=False),
        sa.Column("seq", sa.Integer(), nullable=False),
        sa.Column("actor_user_id", sa.Integer(), sa.ForeignKey("users.id"), nullable=True),
        sa.Column("action", sa.String(120), nullable=False),
        sa.Column("target_type", sa.String(80), nullable=False),
        sa.Column("target_id", sa.String(80), nullable=False),
        sa.Column("details", sa.Text(), nullable=False, server_default="{}"),
        sa.Column("correlation_id", sa.String(100), nullable=False, server_default=""),
        sa.Column("occurred_at", _TS, nullable=False, server_default=sa.func.now()),
        sa.Column("prev_hash", sa.String(64), nullable=False),
        sa.Column("event_hash", sa.String(64), nullable=False),
        sa.UniqueConstraint("organization_id", "seq", name="uq_enterprise_audit_org_seq"),
    )
    op.create_index("ix_enterprise_audit_events_organization_id", "enterprise_audit_events", ["organization_id"])

    op.create_table(
        "enterprise_approvals",
        sa.Column("id", sa.String(36), primary_key=True),
        sa.Column("organization_id", sa.Integer(), sa.ForeignKey("companies.id", ondelete="RESTRICT"), nullable=False),
        sa.Column("operation", sa.String(120), nullable=False),
        sa.Column("target_type", sa.String(80), nullable=False),
        sa.Column("target_id", sa.String(80), nullable=False),
        sa.Column("artifact_digest", sa.String(128), nullable=False),
        sa.Column("policy_version", sa.String(40), nullable=False),
        sa.Column("status", sa.String(20), nullable=False, server_default="pending"),
        sa.Column("requested_by", sa.Integer(), sa.ForeignKey("users.id"), nullable=False),
        sa.Column("decided_by", sa.Integer(), sa.ForeignKey("users.id"), nullable=True),
        sa.Column("decision_reason", sa.String(1000), nullable=False, server_default=""),
        sa.Column("created_at", _TS, nullable=False, server_default=sa.func.now()),
        sa.Column("decided_at", _TS, nullable=True),
    )
    op.create_index("ix_enterprise_approvals_organization_id", "enterprise_approvals", ["organization_id"])
    op.create_index("ix_enterprise_approvals_org_status", "enterprise_approvals", ["organization_id", "status"])

    op.create_table(
        "outbox_events",
        sa.Column("id", sa.String(36), primary_key=True),
        sa.Column("organization_id", sa.Integer(), sa.ForeignKey("companies.id", ondelete="RESTRICT"), nullable=False),
        sa.Column("event_type", sa.String(120), nullable=False),
        sa.Column("aggregate_type", sa.String(80), nullable=False),
        sa.Column("aggregate_id", sa.String(80), nullable=False),
        sa.Column("payload", sa.Text(), nullable=False, server_default="{}"),
        sa.Column("correlation_id", sa.String(100), nullable=False, server_default=""),
        sa.Column("created_at", _TS, nullable=False, server_default=sa.func.now()),
        sa.Column("published_at", _TS, nullable=True),
    )
    op.create_index("ix_outbox_events_organization_id", "outbox_events", ["organization_id"])
    op.create_index("ix_outbox_unpublished", "outbox_events", ["published_at", "created_at"])

    op.create_table(
        "idempotency_records",
        sa.Column("id", sa.Integer(), primary_key=True),
        sa.Column("organization_id", sa.Integer(), sa.ForeignKey("companies.id", ondelete="CASCADE"), nullable=False),
        sa.Column("user_id", sa.Integer(), sa.ForeignKey("users.id", ondelete="CASCADE"), nullable=False),
        sa.Column("scope", sa.String(80), nullable=False),
        sa.Column("key", sa.String(200), nullable=False),
        sa.Column("request_hash", sa.String(64), nullable=False),
        sa.Column("response_status", sa.Integer(), nullable=False),
        sa.Column("response_body", sa.Text(), nullable=False),
        sa.Column("created_at", _TS, nullable=False, server_default=sa.func.now()),
        sa.UniqueConstraint("organization_id", "user_id", "scope", "key", name="uq_idempotency_key"),
    )
    op.create_index("ix_idempotency_records_organization_id", "idempotency_records", ["organization_id"])



def _create_pg_guards():
    # Defence in depth: the database itself rejects UPDATE/DELETE on audit events.
    if op.get_bind().dialect.name == "postgresql":
        op.execute("DROP TRIGGER IF EXISTS trg_enterprise_audit_events_immutable ON enterprise_audit_events")
        op.execute("""
            CREATE OR REPLACE FUNCTION enterprise_audit_events_immutable() RETURNS trigger AS $$
            BEGIN RAISE EXCEPTION 'enterprise_audit_events is append-only'; END;
            $$ LANGUAGE plpgsql
        """)
        op.execute("""
            CREATE TRIGGER trg_enterprise_audit_events_immutable
            BEFORE UPDATE OR DELETE ON enterprise_audit_events
            FOR EACH ROW EXECUTE FUNCTION enterprise_audit_events_immutable()
        """)


def downgrade():
    if op.get_bind().dialect.name == "postgresql":
        op.execute("DROP TRIGGER IF EXISTS trg_enterprise_audit_events_immutable ON enterprise_audit_events")
        op.execute("DROP FUNCTION IF EXISTS enterprise_audit_events_immutable()")
    op.drop_table("idempotency_records")
    op.drop_table("outbox_events")
    op.drop_table("enterprise_approvals")
    op.drop_table("enterprise_audit_events")
