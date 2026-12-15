"""Keyed seal on the audit chain head (V6-01 / V6-02).

Adds nullable `head_key_id`, `head_mac`, `keyed_since_seq` to enterprise_audit_heads. When an audit key is configured
every append writes head_mac = HMAC(key, canonical(org, seq, event_hash, head_key_id, keyed_since_seq)) and keeps
keyed_since_seq (the seq of the first keyed event, set once). Verification then (a) rejects a head whose MAC is
missing/invalid and (b) rejects any legacy (unkeyed) event at or after keyed_since_seq, so a DB-only attacker can neither
rewrite the head nor downgrade the chain to legacy rows. Existing heads stay NULL (unsealed) until the next keyed append
or `python -m app.audit_seal`. Guarded for create_all() databases. Plain ADD COLUMN; no row is rewritten.
Downgrade drops the three columns (seals are lost; the chain itself is untouched).
"""
import sqlalchemy as sa
from alembic import op

revision = "0031_audit_head_seal"
down_revision = "0030_software_factory_rls"
branch_labels = None
depends_on = None

TABLE = "enterprise_audit_heads"
COLUMNS = (("head_key_id", sa.String(64)), ("head_mac", sa.String(64)), ("keyed_since_seq", sa.Integer()))


def _have():
    return {c["name"] for c in sa.inspect(op.get_bind()).get_columns(TABLE)}


def upgrade():
    have = _have()
    for name, typ in COLUMNS:
        if name not in have:
            op.add_column(TABLE, sa.Column(name, typ, nullable=True))


def downgrade():
    have = _have()
    for name, _ in reversed(COLUMNS):
        if name in have:
            op.drop_column(TABLE, name)
