"""Keyed (HMAC-SHA256) audit hash: per-event algorithm and key id (increment 6).

Adds nullable `hash_alg` and `hash_key_id` to enterprise_audit_events. NULL/NULL means the legacy unkeyed SHA-256
(every existing row stays valid and is NOT rewritten - the table is append-only). New events written while
AUDIT_HMAC_KEY is configured carry 'hmac-sha256' + the key id. Guarded: legacy create_all() databases may already
have the columns. The columns are plain ADD COLUMN, which the append-only trigger (UPDATE/DELETE/TRUNCATE) allows.

Downgrade refuses while any keyed event exists: dropping the columns would make those events verify as unkeyed
legacy rows and fail. Remove nothing; downgrade only a database that never wrote keyed events.
"""
import sqlalchemy as sa
from alembic import op

revision = "0029_audit_keyed_hash"
down_revision = "0028_outbox_sequence_deadletter"
branch_labels = None
depends_on = None

TABLE = "enterprise_audit_events"


def _columns():
    return {c["name"] for c in sa.inspect(op.get_bind()).get_columns(TABLE)}


def upgrade():
    have = _columns()
    if "hash_alg" not in have:
        op.add_column(TABLE, sa.Column("hash_alg", sa.String(20), nullable=True))
    if "hash_key_id" not in have:
        op.add_column(TABLE, sa.Column("hash_key_id", sa.String(64), nullable=True))


def downgrade():
    have = _columns()
    if "hash_alg" in have:
        keyed = op.get_bind().execute(sa.text(f"SELECT count(*) FROM {TABLE} WHERE hash_alg IS NOT NULL")).scalar()
        if keyed:
            raise RuntimeError("Refusing to downgrade 0029: keyed audit events exist and would stop verifying")
    for col in ("hash_key_id", "hash_alg"):
        if col in have:
            op.drop_column(TABLE, col)
