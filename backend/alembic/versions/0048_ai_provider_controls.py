"""AI provider controls and public-query confirmations (see docs/01-architecture/ai-architecture/AI_GOVERNANCE_API.md).

Creates, only when missing (a fresh database already has the current models from the create_all() baseline migrations):

  * ai_provider_tenant_controls  PK(organization_id, provider_id)  tenant-scope provider switch (never affects another tenant).
  * ai_provider_global_controls  PK(provider_id)                    platform-scope provider switch. PLATFORM-WIDE: no tenant column, no RLS.
  * ai_platform_provider_events  (id)                               append-only evidence of platform-scope provider control attempts.
  * ai_public_query_confirmations (id)                              single-use confirmation bound to tenant, user, exact query, provider, model.
  * PostgreSQL only: ENABLE + FORCE ROW LEVEL SECURITY with the strict 0041-style `tenant_isolation` policy on the two
    tenant tables, and an append-only trigger on ai_platform_provider_events.

Downgrade never silently destroys data: every non-empty table is COPIED to `<name>__0048_archive` (RLS enabled with no policy,
i.e. unreadable to the application role) before it is dropped.
"""
import sqlalchemy as sa
from alembic import op

revision = "0048_ai_provider_controls"
down_revision = "0047_ai_governance"
branch_labels = None
depends_on = None

_ORG = "NULLIF(current_setting('app.current_org_id', true), '')"
_SYS = "COALESCE(current_setting('app.rls_system', true), '') = 'on'"
TENANT_TABLES = ("ai_provider_tenant_controls", "ai_public_query_confirmations")
TABLES = ("ai_provider_tenant_controls", "ai_provider_global_controls", "ai_platform_provider_events",
          "ai_public_query_confirmations")
COMMENTS = {
    "ai_provider_tenant_controls": "classification=internal; retention=life of organization; tenant-isolated by RLS",
    "ai_provider_global_controls": "classification=internal; platform-wide (no tenant); written only by Platform Operators",
    "ai_platform_provider_events": "classification=internal; retention=permanent; append-only; platform-wide (no tenant)",
    "ai_public_query_confirmations": "classification=internal (public, firewall-approved query only); short-lived; tenant-isolated by RLS",
}


def _ts():
    return sa.DateTime(timezone=True)


def _have():
    return set(sa.inspect(op.get_bind()).get_table_names())


def _pg():
    return op.get_bind().dialect.name == "postgresql"


def _create(have):
    if "ai_provider_tenant_controls" not in have:
        op.create_table(
            "ai_provider_tenant_controls",
            sa.Column("organization_id", sa.Integer, sa.ForeignKey("companies.id", ondelete="CASCADE"), primary_key=True),
            sa.Column("provider_id", sa.String(60), primary_key=True),
            sa.Column("disabled", sa.Boolean, nullable=False, server_default=sa.false()),
            sa.Column("reason", sa.String(500), nullable=False, server_default=""),
            sa.Column("updated_by", sa.Integer, sa.ForeignKey("users.id"), nullable=True),
            sa.Column("updated_at", _ts(), nullable=False))
    if "ai_provider_global_controls" not in have:
        op.create_table(
            "ai_provider_global_controls",
            sa.Column("provider_id", sa.String(60), primary_key=True),
            sa.Column("disabled", sa.Boolean, nullable=False, server_default=sa.false()),
            sa.Column("reason", sa.String(500), nullable=False, server_default=""),
            sa.Column("updated_by", sa.Integer, sa.ForeignKey("users.id"), nullable=True),
            sa.Column("updated_at", _ts(), nullable=False))
    if "ai_platform_provider_events" not in have:
        op.create_table(
            "ai_platform_provider_events",
            sa.Column("id", sa.Integer, primary_key=True, autoincrement=True),
            sa.Column("provider_id", sa.String(60), nullable=False),
            sa.Column("scope", sa.String(10), nullable=False),
            sa.Column("outcome", sa.String(10), nullable=False),
            sa.Column("actor_user_id", sa.Integer, sa.ForeignKey("users.id"), nullable=True),
            sa.Column("actor_role", sa.String(30), nullable=False),
            sa.Column("previous_state", sa.String(20), nullable=True),
            sa.Column("new_state", sa.String(20), nullable=True),
            sa.Column("reason", sa.String(500), nullable=False, server_default=""),
            sa.Column("correlation_id", sa.String(100), nullable=True),
            sa.Column("created_at", _ts(), nullable=False),
            sa.CheckConstraint("outcome IN ('applied','denied')", name="ck_ai_platform_provider_events_outcome"))
    if "ai_public_query_confirmations" not in have:
        op.create_table(
            "ai_public_query_confirmations",
            sa.Column("id", sa.String(36), primary_key=True),
            sa.Column("organization_id", sa.Integer, sa.ForeignKey("companies.id", ondelete="CASCADE"), nullable=False),
            sa.Column("user_id", sa.Integer, sa.ForeignKey("users.id"), nullable=False),
            sa.Column("query_sha256", sa.String(64), nullable=False),
            sa.Column("normalized_query", sa.Text, nullable=False),
            sa.Column("category", sa.String(40), nullable=False),
            sa.Column("provider_id", sa.String(60), nullable=False),
            sa.Column("model_id", sa.String(120), nullable=False),
            sa.Column("created_at", _ts(), nullable=False),
            sa.Column("expires_at", _ts(), nullable=False),
            sa.Column("used_at", _ts(), nullable=True),
            sa.Column("outcome", sa.String(60), nullable=True))
        op.create_index("ix_ai_public_query_confirmations_organization_id", "ai_public_query_confirmations", ["organization_id"])


def _pg_security():
    op.execute("""
        CREATE OR REPLACE FUNCTION ai_platform_provider_events_append_only() RETURNS trigger AS $$
        BEGIN RAISE EXCEPTION '% is append-only (% rejected)', TG_TABLE_NAME, TG_OP; END;
        $$ LANGUAGE plpgsql
    """)
    for table in TENANT_TABLES:
        using = f"{_SYS} OR organization_id = {_ORG}::integer"
        op.execute(f"ALTER TABLE {table} ENABLE ROW LEVEL SECURITY")
        op.execute(f"ALTER TABLE {table} FORCE ROW LEVEL SECURITY")
        op.execute(f"DROP POLICY IF EXISTS tenant_isolation ON {table}")
        op.execute(f"CREATE POLICY tenant_isolation ON {table} USING ({using}) WITH CHECK ({using})")
    op.execute("DROP TRIGGER IF EXISTS trg_ai_platform_provider_events_append_only ON ai_platform_provider_events")
    op.execute("CREATE TRIGGER trg_ai_platform_provider_events_append_only BEFORE UPDATE OR DELETE ON ai_platform_provider_events "
               "FOR EACH ROW EXECUTE FUNCTION ai_platform_provider_events_append_only()")
    for table, text in COMMENTS.items():
        op.execute(f"COMMENT ON TABLE {table} IS '{text}'")


def upgrade():
    _create(_have())
    if _pg():
        _pg_security()


def _archive_name(base, have):
    name, n = f"{base}__0048_archive", 1
    while name in have:
        n += 1
        name = f"{base}__0048_archive_{n}"
    return name


def downgrade():
    bind = op.get_bind()
    pg = _pg()
    have = _have()
    if pg:
        op.execute("SELECT set_config('app.rls_system', 'on', true)")
        op.execute("DROP TRIGGER IF EXISTS trg_ai_platform_provider_events_append_only ON ai_platform_provider_events")
    for table in reversed(TABLES):
        if table not in have:
            continue
        if bind.execute(sa.text(f"SELECT count(*) FROM {table}")).scalar():
            archive = _archive_name(table, have)
            op.execute(f"CREATE TABLE {archive} AS SELECT * FROM {table}")
            have.add(archive)
            if pg:
                op.execute(f"ALTER TABLE {archive} ENABLE ROW LEVEL SECURITY")   # no policy: unreadable to the app role
        op.drop_table(table)
        have.discard(table)
    if pg:
        op.execute("DROP FUNCTION IF EXISTS ai_platform_provider_events_append_only()")
