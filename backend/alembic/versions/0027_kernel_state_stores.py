"""Persistent aurora-kernel state (increment 4): manifests, autonomy grants, kill switches, tool pins, tenant
tool allow-lists. Kill switches and allow-lists are tenant-scoped with Row-Level Security (same unset = unrestricted
convention as 0024); manifests/grants/pins are platform-wide (the aurora ports carry no tenant).

Tables are created here only (the app's Base.metadata does not contain them), guarded for re-runs.
"""
import sqlalchemy as sa
from alembic import op

revision = "0027_kernel_state_stores"
down_revision = "0026_backfill_approval_expiry"
branch_labels = None
depends_on = None

_ORG = "NULLIF(current_setting('app.current_org_id', true), '')"
TABLES = ("kernel_manifests", "kernel_autonomy_grants", "kernel_kill_switches", "kernel_tool_pins",
          "kernel_tenant_allowlists")


def _ts():
    return sa.DateTime(timezone=True)


def upgrade():
    bind = op.get_bind()
    have = set(sa.inspect(bind).get_table_names())
    if "kernel_manifests" not in have:
        op.create_table(
            "kernel_manifests",
            sa.Column("agent_id", sa.String(200), nullable=False), sa.Column("agent_version", sa.String(80), nullable=False),
            sa.Column("manifest_json", sa.Text, nullable=False), sa.Column("state", sa.String(20), nullable=False),
            sa.Column("registered_by", sa.String(200), nullable=False),
            sa.Column("approved_digest", sa.String(200), nullable=True),
            sa.Column("history_json", sa.Text, nullable=False, server_default="[]"),
            sa.Column("row_version", sa.Integer, nullable=False, server_default="1"),
            sa.Column("updated_at", _ts(), nullable=False),
            sa.PrimaryKeyConstraint("agent_id", "agent_version"))
    if "kernel_autonomy_grants" not in have:
        op.create_table(
            "kernel_autonomy_grants",
            sa.Column("agent_id", sa.String(200), nullable=False), sa.Column("agent_version", sa.String(80), nullable=False),
            sa.Column("level", sa.String(10), nullable=False), sa.Column("granted_by", sa.String(200), nullable=False),
            sa.Column("granted_at", _ts(), nullable=False), sa.Column("expires_at", _ts(), nullable=True),
            sa.Column("revoked_at", _ts(), nullable=True), sa.Column("revoked_by", sa.String(200), nullable=True),
            sa.Column("revoke_reason", sa.Text, nullable=False, server_default=""),
            sa.Column("row_version", sa.Integer, nullable=False, server_default="1"),
            sa.PrimaryKeyConstraint("agent_id", "agent_version"))
    if "kernel_kill_switches" not in have:
        op.create_table(
            "kernel_kill_switches",
            sa.Column("scope", sa.String(10), nullable=False), sa.Column("tenant_id", sa.String(100), nullable=False),
            sa.Column("active", sa.Boolean, nullable=False), sa.Column("updated_at", _ts(), nullable=False),
            sa.PrimaryKeyConstraint("scope", "tenant_id"),
            sa.CheckConstraint("scope IN ('global','tenant')", name="ck_kernel_kill_scope"))
    if "kernel_tool_pins" not in have:
        op.create_table(
            "kernel_tool_pins",
            sa.Column("tool_name", sa.String(200), primary_key=True),
            sa.Column("definition_hash", sa.String(200), nullable=False), sa.Column("pinned_at", _ts(), nullable=False))
    if "kernel_tenant_allowlists" not in have:
        op.create_table(
            "kernel_tenant_allowlists",
            sa.Column("tenant_id", sa.String(100), primary_key=True), sa.Column("tools_json", sa.Text, nullable=False),
            sa.Column("row_version", sa.Integer, nullable=False, server_default="1"),
            sa.Column("updated_at", _ts(), nullable=False))
    if bind.dialect.name != "postgresql":
        return
    pol = {
        "kernel_tenant_allowlists": (f"({_ORG} IS NULL OR tenant_id = {_ORG})",) * 2,
        # global rows readable by every tenant-scoped session, writable only when no tenant scope is set
        "kernel_kill_switches": (f"(scope = 'global' OR {_ORG} IS NULL OR tenant_id = {_ORG})",
                                 f"({_ORG} IS NULL OR (scope = 'tenant' AND tenant_id = {_ORG}))"),
    }
    for table, (using, check) in pol.items():
        op.execute(f"ALTER TABLE {table} ENABLE ROW LEVEL SECURITY")
        op.execute(f"ALTER TABLE {table} FORCE ROW LEVEL SECURITY")
        op.execute(f"DROP POLICY IF EXISTS tenant_isolation ON {table}")
        op.execute(f"CREATE POLICY tenant_isolation ON {table} USING {using} WITH CHECK {check}")


def downgrade():
    for table in reversed(TABLES):
        op.execute(f"DROP TABLE IF EXISTS {table}")
