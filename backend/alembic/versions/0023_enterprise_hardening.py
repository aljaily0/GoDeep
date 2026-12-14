"""Increment 2 hardening: audit chain heads, TRUNCATE guard, approval expiry/single-use columns."""
from alembic import op
import sqlalchemy as sa

revision = "0023_enterprise_hardening"
down_revision = "0022_enterprise_core"
branch_labels = None
depends_on = None

_TS = sa.DateTime(timezone=True)


def _cols(table):
    return {c["name"] for c in sa.inspect(op.get_bind()).get_columns(table)}


def upgrade():
    insp = sa.inspect(op.get_bind())
    # A fresh database already has these (0001-0003 run Base.metadata.create_all with current models).
    if not insp.has_table("enterprise_audit_heads"):
        op.create_table(
            "enterprise_audit_heads",
            sa.Column("organization_id", sa.Integer(), sa.ForeignKey("companies.id", ondelete="RESTRICT"), primary_key=True),
            sa.Column("seq", sa.Integer(), nullable=False),
            sa.Column("event_hash", sa.String(64), nullable=False),
            sa.Column("updated_at", _TS, nullable=False, server_default=sa.func.now()),
        )
    existing = _cols("enterprise_approvals")
    if "expires_at" not in existing:
        op.add_column("enterprise_approvals", sa.Column("expires_at", _TS, nullable=True))
    if "consumed_at" not in existing:
        op.add_column("enterprise_approvals", sa.Column("consumed_at", _TS, nullable=True))
    if "consumed_by" not in existing:
        op.add_column("enterprise_approvals", sa.Column("consumed_by", sa.Integer(), sa.ForeignKey("users.id"), nullable=True))
    # Backfill heads for chains written by increment 1.
    op.execute("""
        INSERT INTO enterprise_audit_heads (organization_id, seq, event_hash)
        SELECT e.organization_id, e.seq, e.event_hash FROM enterprise_audit_events e
        WHERE e.seq = (SELECT MAX(x.seq) FROM enterprise_audit_events x WHERE x.organization_id = e.organization_id)
          AND NOT EXISTS (SELECT 1 FROM enterprise_audit_heads h WHERE h.organization_id = e.organization_id)
    """)
    if op.get_bind().dialect.name == "postgresql":
        op.execute("DROP TRIGGER IF EXISTS trg_enterprise_audit_events_no_truncate ON enterprise_audit_events")
        op.execute("""
            CREATE TRIGGER trg_enterprise_audit_events_no_truncate
            BEFORE TRUNCATE ON enterprise_audit_events
            FOR EACH STATEMENT EXECUTE FUNCTION enterprise_audit_events_immutable()
        """)


def downgrade():
    if op.get_bind().dialect.name == "postgresql":
        op.execute("DROP TRIGGER IF EXISTS trg_enterprise_audit_events_no_truncate ON enterprise_audit_events")
    for col in ("consumed_by", "consumed_at", "expires_at"):
        op.drop_column("enterprise_approvals", col)
    op.drop_table("enterprise_audit_heads")
