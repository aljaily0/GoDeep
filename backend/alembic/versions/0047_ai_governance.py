"""AI Governance persistence (see docs/01-architecture/ai-architecture/AI_GOVERNANCE_API.md).

Creates, only when missing (a fresh database already has the current models from the create_all() baseline migrations):

  * ai_model_approvals  UNIQUE(organization_id, provider_id, model_id)   per-tenant model activation; no row = not approved.
  * ai_egress_policies  (organization_id PK)                             Egress Firewall + public retrieval policy; no row = disabled.
  * ai_egress_audit     (id)                                             egress / retrieval evidence; APPEND-ONLY; never the private original.
  * PostgreSQL only: ENABLE + FORCE ROW LEVEL SECURITY with the strict 0041-style `tenant_isolation` policy on all three,
    and an append-only trigger on ai_egress_audit.

Downgrade never silently destroys data: every non-empty table is COPIED to `<name>__0047_archive` (RLS enabled with no policy,
i.e. unreadable to the application role) before it is dropped.
"""
import sqlalchemy as sa
from alembic import op

revision = "0047_ai_governance"
down_revision = "0046_engineering_execution"
branch_labels = None
depends_on = None

_ORG = "NULLIF(current_setting('app.current_org_id', true), '')"
_SYS = "COALESCE(current_setting('app.rls_system', true), '') = 'on'"
TABLES = ("ai_model_approvals", "ai_egress_policies", "ai_egress_audit")
COMMENTS = {
    "ai_model_approvals": "classification=internal; retention=life of organization; tenant-isolated by RLS",
    "ai_egress_policies": "classification=internal; retention=life of organization; tenant-isolated by RLS",
    "ai_egress_audit": "classification=internal (never the private original request); retention=permanent; append-only",
}


def _ts():
    return sa.DateTime(timezone=True)


def _have():
    return set(sa.inspect(op.get_bind()).get_table_names())


def _pg():
    return op.get_bind().dialect.name == "postgresql"


def _create(have):
    if "ai_model_approvals" not in have:
        op.create_table(
            "ai_model_approvals",
            sa.Column("id", sa.Integer, primary_key=True, autoincrement=True),
            sa.Column("organization_id", sa.Integer, sa.ForeignKey("companies.id", ondelete="CASCADE"), nullable=False),
            sa.Column("provider_id", sa.String(60), nullable=False),
            sa.Column("model_id", sa.String(120), nullable=False),
            sa.Column("status", sa.String(10), nullable=False),
            sa.Column("capabilities_verified", sa.Text, nullable=True),
            sa.Column("verified_at", _ts(), nullable=True),
            sa.Column("decided_by", sa.Integer, sa.ForeignKey("users.id"), nullable=True),
            sa.Column("decided_at", _ts(), nullable=False),
            sa.Column("note", sa.String(500), nullable=False, server_default=""),
            sa.UniqueConstraint("organization_id", "provider_id", "model_id", name="uq_ai_model_approvals_org_model"),
            sa.CheckConstraint("status IN ('approved','disabled')", name="ck_ai_model_approvals_status"))
        op.create_index("ix_ai_model_approvals_organization_id", "ai_model_approvals", ["organization_id"])
    if "ai_egress_policies" not in have:
        op.create_table(
            "ai_egress_policies",
            sa.Column("organization_id", sa.Integer, sa.ForeignKey("companies.id", ondelete="CASCADE"), primary_key=True),
            sa.Column("enabled", sa.Boolean, nullable=False, server_default=sa.false()),
            sa.Column("allowed_categories", sa.Text, nullable=False),
            sa.Column("max_query_chars", sa.Integer, nullable=False, server_default="200"),
            sa.Column("allowed_providers", sa.Text, nullable=False),
            sa.Column("allowed_url_hosts", sa.Text, nullable=False),
            sa.Column("private_terms", sa.Text, nullable=False),
            sa.Column("retrieval_enabled", sa.Boolean, nullable=False, server_default=sa.false()),
            sa.Column("retrieval_sources", sa.Text, nullable=False),
            sa.Column("version", sa.Integer, nullable=False, server_default="1"),
            sa.Column("updated_by", sa.Integer, sa.ForeignKey("users.id"), nullable=True),
            sa.Column("updated_at", _ts(), nullable=False))
    if "ai_egress_audit" not in have:
        op.create_table(
            "ai_egress_audit",
            sa.Column("id", sa.Integer, primary_key=True, autoincrement=True),
            sa.Column("organization_id", sa.Integer, sa.ForeignKey("companies.id", ondelete="RESTRICT"), nullable=False),
            sa.Column("kind", sa.String(10), nullable=False),
            sa.Column("request_id", sa.String(64), nullable=True),
            sa.Column("decision", sa.String(30), nullable=False),
            sa.Column("category", sa.String(40), nullable=True),
            sa.Column("normalized_query", sa.Text, nullable=True),
            sa.Column("query_sha256", sa.String(64), nullable=True),
            sa.Column("query_chars", sa.Integer, nullable=True),
            sa.Column("reasons", sa.Text, nullable=False),
            sa.Column("detections", sa.Text, nullable=False),
            sa.Column("provider", sa.String(60), nullable=True),
            sa.Column("host", sa.String(255), nullable=True),
            sa.Column("url", sa.Text, nullable=True),
            sa.Column("final_url", sa.Text, nullable=True),
            sa.Column("resolved_ip", sa.String(64), nullable=True),
            sa.Column("content_sha256", sa.String(64), nullable=True),
            sa.Column("license", sa.Text, nullable=True),
            sa.Column("policy_version", sa.String(20), nullable=True),
            sa.Column("actor_user_id", sa.Integer, sa.ForeignKey("users.id"), nullable=True),
            sa.Column("created_at", _ts(), nullable=False),
            sa.CheckConstraint("kind IN ('query','retrieval')", name="ck_ai_egress_audit_kind"))
        op.create_index("ix_ai_egress_audit_org_created", "ai_egress_audit", ["organization_id", "created_at"])


def _pg_security():
    op.execute("""
        CREATE OR REPLACE FUNCTION ai_egress_audit_append_only() RETURNS trigger AS $$
        BEGIN RAISE EXCEPTION '% is append-only (% rejected)', TG_TABLE_NAME, TG_OP; END;
        $$ LANGUAGE plpgsql
    """)
    for table in TABLES:
        using = f"{_SYS} OR organization_id = {_ORG}::integer"
        op.execute(f"ALTER TABLE {table} ENABLE ROW LEVEL SECURITY")
        op.execute(f"ALTER TABLE {table} FORCE ROW LEVEL SECURITY")
        op.execute(f"DROP POLICY IF EXISTS tenant_isolation ON {table}")
        op.execute(f"CREATE POLICY tenant_isolation ON {table} USING ({using}) WITH CHECK ({using})")
    op.execute("DROP TRIGGER IF EXISTS trg_ai_egress_audit_append_only ON ai_egress_audit")
    op.execute("CREATE TRIGGER trg_ai_egress_audit_append_only BEFORE UPDATE OR DELETE ON ai_egress_audit "
               "FOR EACH ROW EXECUTE FUNCTION ai_egress_audit_append_only()")
    for table, text in COMMENTS.items():
        op.execute(f"COMMENT ON TABLE {table} IS '{text}'")


def upgrade():
    _create(_have())
    if _pg():
        _pg_security()


def _archive_name(base, have):
    name, n = f"{base}__0047_archive", 1
    while name in have:
        n += 1
        name = f"{base}__0047_archive_{n}"
    return name


def downgrade():
    bind = op.get_bind()
    pg = _pg()
    have = _have()
    if pg:
        op.execute("SELECT set_config('app.rls_system', 'on', true)")
        op.execute("DROP TRIGGER IF EXISTS trg_ai_egress_audit_append_only ON ai_egress_audit")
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
        op.execute("DROP FUNCTION IF EXISTS ai_egress_audit_append_only()")
