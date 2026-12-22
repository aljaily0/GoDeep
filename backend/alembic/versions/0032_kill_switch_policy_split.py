"""Tighten kernel RLS policies (V6-06, V6-07 partial).

kernel_kill_switches: the 0027 policy let a tenant-scoped session DELETE the GLOBAL row (DELETE only evaluates USING,
and USING admitted scope='global') or UPDATE it to scope='tenant' (WITH CHECK passed). Policies are now split per command:
  * SELECT  tenant_isolation: global rows readable by every session; tenant rows only for their own tenant (or unscoped).
  * INSERT/UPDATE/DELETE: unscoped sessions (system: relay, migrations, set_global) unchanged; a tenant-scoped session
    may only touch scope='tenant' rows of ITS tenant, and cannot change scope/tenant_id.
kernel_tenant_allowlists: strict variant (V6-07): unset org => no rows (fail closed). Safe because every access in
app.kernel_stores is already scoped to the tenant. Other tables keep the "unset = unrestricted" convention (legacy
routes and workers still rely on it; see docs/03-validation/increment-reviews/REVIEW_4_6_FIXES_BACKEND.md for the staged plan). PostgreSQL only. Reversible.
"""
import sqlalchemy as sa
from alembic import op

revision = "0032_kill_switch_policy_split"
down_revision = "0031_audit_head_seal"
branch_labels = None
depends_on = None

_ORG = "NULLIF(current_setting('app.current_org_id', true), '')"
_WRITE = f"({_ORG} IS NULL OR (scope = 'tenant' AND tenant_id = {_ORG}))"
_ALLOW = f"tenant_id = {_ORG}"


def _tables():
    have = set(sa.inspect(op.get_bind()).get_table_names())
    return "kernel_kill_switches" in have, "kernel_tenant_allowlists" in have


def upgrade():
    if op.get_bind().dialect.name != "postgresql":
        return
    kill, allow = _tables()
    if kill:
        for name in ("tenant_isolation", "tenant_write_insert", "tenant_write_update", "tenant_write_delete"):
            op.execute(f"DROP POLICY IF EXISTS {name} ON kernel_kill_switches")
        op.execute(f"CREATE POLICY tenant_isolation ON kernel_kill_switches FOR SELECT "
                   f"USING (scope = 'global' OR {_ORG} IS NULL OR tenant_id = {_ORG})")
        op.execute(f"CREATE POLICY tenant_write_insert ON kernel_kill_switches FOR INSERT WITH CHECK {_WRITE}")
        op.execute(f"CREATE POLICY tenant_write_update ON kernel_kill_switches FOR UPDATE "
                   f"USING {_WRITE} WITH CHECK {_WRITE}")
        op.execute(f"CREATE POLICY tenant_write_delete ON kernel_kill_switches FOR DELETE USING {_WRITE}")
    if allow:
        op.execute("DROP POLICY IF EXISTS tenant_isolation ON kernel_tenant_allowlists")
        op.execute(f"CREATE POLICY tenant_isolation ON kernel_tenant_allowlists USING ({_ALLOW}) WITH CHECK ({_ALLOW})")


def downgrade():
    if op.get_bind().dialect.name != "postgresql":
        return
    kill, allow = _tables()
    if kill:
        for name in ("tenant_isolation", "tenant_write_insert", "tenant_write_update", "tenant_write_delete"):
            op.execute(f"DROP POLICY IF EXISTS {name} ON kernel_kill_switches")
        op.execute(f"CREATE POLICY tenant_isolation ON kernel_kill_switches "
                   f"USING (scope = 'global' OR {_ORG} IS NULL OR tenant_id = {_ORG}) "
                   f"WITH CHECK ({_ORG} IS NULL OR (scope = 'tenant' AND tenant_id = {_ORG}))")
    if allow:
        op.execute("DROP POLICY IF EXISTS tenant_isolation ON kernel_tenant_allowlists")
        op.execute(f"CREATE POLICY tenant_isolation ON kernel_tenant_allowlists "
                   f"USING ({_ORG} IS NULL OR tenant_id = {_ORG}) WITH CHECK ({_ORG} IS NULL OR tenant_id = {_ORG})")
