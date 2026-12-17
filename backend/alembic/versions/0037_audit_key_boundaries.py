"""Audit key rotation boundaries (V6-13).

Creates `enterprise_audit_key_boundaries(organization_id, key_id, from_seq, mac, created_at)`: the seq at which each key
first signed an event of an organization's chain, authenticated by a MAC under that key. Verification rejects keyed rows
that use a key retired before their position and chains whose recorded boundaries do not match the rows (truncation
followed by re-signing with a retired key). Existing chains get no rows here (they stay valid); backfill them with
`python -m app.audit_seal` after the upgrade. Adds the same tenant_isolation RLS policy as 0024 (PostgreSQL only).
Guarded for create_all() databases (0001 creates the table from the current models). Reversible (drops the table).
"""
import sqlalchemy as sa
from alembic import op

revision = "0037_audit_key_boundaries"
down_revision = "0036_memberships_one_owner"
branch_labels = None
depends_on = None

TABLE = "enterprise_audit_key_boundaries"
_ORG = "NULLIF(current_setting('app.current_org_id', true), '')"


def upgrade():
    bind = op.get_bind()
    if not sa.inspect(bind).has_table(TABLE):
        op.create_table(
            TABLE,
            sa.Column("organization_id", sa.Integer(), sa.ForeignKey("companies.id", ondelete="RESTRICT"), primary_key=True),
            sa.Column("key_id", sa.String(64), primary_key=True),
            sa.Column("from_seq", sa.Integer(), nullable=False),
            sa.Column("mac", sa.String(64), nullable=False),
            sa.Column("created_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False),
        )
    if bind.dialect.name == "postgresql":
        pred = f"({_ORG} IS NULL OR organization_id = {_ORG}::integer)"
        op.execute(f"ALTER TABLE {TABLE} ENABLE ROW LEVEL SECURITY")
        op.execute(f"ALTER TABLE {TABLE} FORCE ROW LEVEL SECURITY")
        op.execute(f"DROP POLICY IF EXISTS tenant_isolation ON {TABLE}")
        op.execute(f"CREATE POLICY tenant_isolation ON {TABLE} USING {pred} WITH CHECK {pred}")


def downgrade():
    if sa.inspect(op.get_bind()).has_table(TABLE):
        op.drop_table(TABLE)
