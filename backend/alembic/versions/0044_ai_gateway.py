"""AI Gateway persistence (AURORA Phase 2, see docs/01-architecture/ai-architecture/AI_GATEWAY_INTEGRATION.md).

Adds, creating only what is missing (migrations 0001-0003 call Base.metadata.create_all(), so a fresh database already
has the current models; an upgraded 0043 database gets them here):

  * ai_tenant_policies  (organization_id PK)           per-organization AI policy (JSON), optimistic `version`.
  * ai_usage_records    (request_id PK)                one metadata-only row per gateway request; APPEND-ONLY.
                                                       Tenant-aware composite FK (organization_id, task_id) -> tasks.
  * ai_budget_counters  (org, scope, scope_key, period) reserved/used tokens and cost; updated under row locks.
  * ai_prompt_versions  (name, version)                governed prompt versions. PLATFORM-WIDE (no tenant column, no RLS,
                                                       like kernel_manifests: prompts are platform assets). Approved
                                                       rows are immutable except approved -> retired; retired is frozen.
  * PostgreSQL only: FORCE ROW LEVEL SECURITY + strict 0041-style `tenant_isolation` policy on the three tenant tables,
    row triggers (ai_usage_records append-only, ai_prompt_versions immutability), COMMENT ON TABLE retention notes.

Downgrade never silently destroys data: every non-empty new table is COPIED to `<name>__0044_archive` (RLS enabled
without a policy, i.e. unreadable to the application role) before it is dropped. Empty tables are dropped. Archive
tables are never removed by this migration (an operator drops them deliberately).
"""
import sqlalchemy as sa
from alembic import op

revision = "0044_ai_gateway"
down_revision = "0043_audit_logs_rls"
branch_labels = None
depends_on = None

_ORG = "NULLIF(current_setting('app.current_org_id', true), '')"
_SYS = "COALESCE(current_setting('app.rls_system', true), '') = 'on'"

TENANT_TABLES = ("ai_tenant_policies", "ai_usage_records", "ai_budget_counters")
ALL_TABLES = ("ai_tenant_policies", "ai_usage_records", "ai_budget_counters", "ai_prompt_versions")
COMMENTS = {
    "ai_tenant_policies": "classification=internal; retention=life of organization; tenant-isolated by RLS",
    "ai_usage_records": "classification=internal (metadata only, never prompt/response text); retention=permanent "
                        "(metering and audit evidence); append-only",
    "ai_budget_counters": "classification=internal; retention=life of organization; mutated only by the AI gateway ledger",
    "ai_prompt_versions": "classification=internal; platform-wide (no tenant); approved rows immutable",
}


def _ts():
    return sa.DateTime(timezone=True)


def _have():
    return set(sa.inspect(op.get_bind()).get_table_names())


def _pg():
    return op.get_bind().dialect.name == "postgresql"


def _system_scope():
    if _pg():
        op.execute("SELECT set_config('app.rls_system', 'on', true)")


def _create_tables(have):
    if "ai_tenant_policies" not in have:
        op.create_table(
            "ai_tenant_policies",
            sa.Column("organization_id", sa.Integer, sa.ForeignKey("companies.id", ondelete="CASCADE"), primary_key=True),
            sa.Column("policy_json", sa.Text, nullable=False),
            sa.Column("version", sa.Integer, nullable=False, server_default="1"),
            sa.Column("updated_by", sa.Integer, sa.ForeignKey("users.id"), nullable=True),
            sa.Column("updated_at", _ts(), nullable=False))
    if "ai_usage_records" not in have:
        op.create_table(
            "ai_usage_records",
            sa.Column("request_id", sa.String(64), primary_key=True),
            sa.Column("organization_id", sa.Integer, sa.ForeignKey("companies.id", ondelete="RESTRICT"), nullable=False),
            sa.Column("task_id", sa.Integer, nullable=True),
            sa.Column("execution_id", sa.String(100), nullable=True),
            sa.Column("agent_id", sa.String(200), nullable=True),
            sa.Column("principal", sa.String(250), nullable=False),
            sa.Column("purpose", sa.String(60), nullable=False),
            sa.Column("provider", sa.String(60), nullable=True),
            sa.Column("model", sa.String(120), nullable=True),
            sa.Column("location", sa.String(10), nullable=True),
            sa.Column("classification_declared", sa.String(20), nullable=False),
            sa.Column("classification_effective", sa.String(20), nullable=False),
            sa.Column("decision", sa.String(10), nullable=False),
            sa.Column("outcome", sa.String(10), nullable=False),
            sa.Column("error_category", sa.String(60), nullable=True),
            sa.Column("input_tokens", sa.BigInteger, nullable=True),
            sa.Column("output_tokens", sa.BigInteger, nullable=True),
            sa.Column("total_tokens", sa.BigInteger, nullable=True),
            sa.Column("cached_tokens", sa.BigInteger, nullable=True),
            sa.Column("usage_source", sa.String(10), nullable=False),
            sa.Column("cost_estimated", sa.Float(53), nullable=True),
            sa.Column("cost_reported", sa.Float(53), nullable=True),
            sa.Column("currency", sa.String(8), nullable=True),
            sa.Column("latency_ms", sa.Float(53), nullable=True),
            sa.Column("attempts", sa.Integer, nullable=False, server_default="0"),
            sa.Column("trace_id", sa.String(100), nullable=False, server_default=""),
            sa.Column("created_at", _ts(), nullable=False),
            sa.ForeignKeyConstraint(["organization_id", "task_id"], ["tasks.company_id", "tasks.id"],
                                    name="fk_ai_usage_records_task", ondelete="RESTRICT"))
        op.create_index("ix_ai_usage_records_org_created", "ai_usage_records", ["organization_id", "created_at"])
    if "ai_budget_counters" not in have:
        op.create_table(
            "ai_budget_counters",
            sa.Column("organization_id", sa.Integer, sa.ForeignKey("companies.id", ondelete="CASCADE"), nullable=False),
            sa.Column("scope", sa.String(10), nullable=False),
            sa.Column("scope_key", sa.String(100), nullable=False),
            sa.Column("period", sa.String(10), nullable=False),
            sa.Column("reserved_tokens", sa.BigInteger, nullable=False, server_default="0"),
            sa.Column("used_tokens", sa.BigInteger, nullable=False, server_default="0"),
            sa.Column("reserved_cost", sa.Float(53), nullable=False, server_default="0"),
            sa.Column("used_cost", sa.Float(53), nullable=False, server_default="0"),
            sa.Column("updated_at", _ts(), nullable=False),
            sa.PrimaryKeyConstraint("organization_id", "scope", "scope_key", "period"))
    if "ai_prompt_versions" not in have:
        op.create_table(
            "ai_prompt_versions",
            sa.Column("name", sa.String(200), nullable=False),
            sa.Column("version", sa.Integer, nullable=False, autoincrement=False),
            sa.Column("text", sa.Text, nullable=False),
            sa.Column("model_id", sa.String(200), nullable=False),
            sa.Column("owner", sa.String(200), nullable=False),
            sa.Column("digest", sa.String(100), nullable=False),
            sa.Column("registered_by", sa.String(200), nullable=False),
            sa.Column("agent_id", sa.String(200), nullable=True),
            sa.Column("model_requirements_json", sa.Text, nullable=False, server_default="[]"),
            sa.Column("input_schema_json", sa.Text, nullable=True),
            sa.Column("output_schema_json", sa.Text, nullable=True),
            sa.Column("classification_floor", sa.String(20), nullable=False, server_default="public"),
            sa.Column("injection_notes", sa.Text, nullable=False, server_default=""),
            sa.Column("status", sa.String(10), nullable=False, server_default="draft"),
            sa.Column("approved_by", sa.String(200), nullable=True),
            sa.Column("approved_at", sa.String(64), nullable=True),
            sa.Column("eval_score", sa.Float(53), nullable=True),
            sa.Column("eval_dataset_digest", sa.String(100), nullable=True),
            sa.Column("created_at", _ts(), nullable=False),
            sa.PrimaryKeyConstraint("name", "version"))


def _pg_security():
    op.execute("""
        CREATE OR REPLACE FUNCTION ai_usage_append_only() RETURNS trigger AS $$
        BEGIN RAISE EXCEPTION '% is append-only (% rejected)', TG_TABLE_NAME, TG_OP; END;
        $$ LANGUAGE plpgsql
    """)
    op.execute("""
        CREATE OR REPLACE FUNCTION ai_prompt_versions_guard() RETURNS trigger AS $$
        DECLARE n ai_prompt_versions%ROWTYPE;
        BEGIN
            IF TG_OP = 'DELETE' THEN
                IF OLD.status <> 'draft' THEN
                    RAISE EXCEPTION 'ai_prompt_versions: % prompt versions cannot be deleted', OLD.status;
                END IF;
                RETURN OLD;
            END IF;
            IF OLD.status = 'draft' THEN
                RETURN NEW;
            END IF;
            IF OLD.status = 'approved' AND NEW.status = 'retired' THEN
                n := NEW;
                n.status := OLD.status;
                IF n IS DISTINCT FROM OLD THEN
                    RAISE EXCEPTION 'ai_prompt_versions: an approved version may only change status to retired';
                END IF;
                RETURN NEW;
            END IF;
            RAISE EXCEPTION 'ai_prompt_versions: % versions are immutable (register a new version)', OLD.status;
        END;
        $$ LANGUAGE plpgsql
    """)
    for table in TENANT_TABLES:
        using = f"{_SYS} OR organization_id = {_ORG}::integer"
        op.execute(f"ALTER TABLE {table} ENABLE ROW LEVEL SECURITY")
        op.execute(f"ALTER TABLE {table} FORCE ROW LEVEL SECURITY")
        op.execute(f"DROP POLICY IF EXISTS tenant_isolation ON {table}")
        op.execute(f"CREATE POLICY tenant_isolation ON {table} USING ({using}) WITH CHECK ({using})")
    op.execute("DROP TRIGGER IF EXISTS trg_ai_usage_records_append_only ON ai_usage_records")
    op.execute("CREATE TRIGGER trg_ai_usage_records_append_only BEFORE UPDATE OR DELETE ON ai_usage_records "
               "FOR EACH ROW EXECUTE FUNCTION ai_usage_append_only()")
    op.execute("DROP TRIGGER IF EXISTS trg_ai_prompt_versions_guard ON ai_prompt_versions")
    op.execute("CREATE TRIGGER trg_ai_prompt_versions_guard BEFORE UPDATE OR DELETE ON ai_prompt_versions "
               "FOR EACH ROW EXECUTE FUNCTION ai_prompt_versions_guard()")
    for table, text in COMMENTS.items():
        op.execute(f"COMMENT ON TABLE {table} IS '{text}'")


def upgrade():
    _create_tables(_have())
    if _pg():
        _pg_security()


def _archive_name(base, have):
    name, n = f"{base}__0044_archive", 1
    while name in have:
        n += 1
        name = f"{base}__0044_archive_{n}"
    return name


def downgrade():
    bind = op.get_bind()
    pg = _pg()
    have = _have()
    _system_scope()
    for table in reversed(ALL_TABLES):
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
        op.execute("DROP FUNCTION IF EXISTS ai_usage_append_only()")
        op.execute("DROP FUNCTION IF EXISTS ai_prompt_versions_guard()")
