"""Software Product Manufacturing Center foundation (Increment B; docs/05-development/software-factory/).

Adds, creating only what is missing (migrations 0001-0003 call Base.metadata.create_all(), so a fresh database already has the
current models; an upgraded 0051 database gets them here). Additive only: no existing table or column is changed.

  * factory_products          software products (distinct from the commercial `products` row, which may be linked)
  * factory_product_versions  product versions
  * factory_jobs              one station run per product, station and workflow revision
  * factory_trace_links       traceability graph edges                       (APPEND-ONLY)
  * factory_events            manufacturing event history / timeline          (APPEND-ONLY)
  * PostgreSQL only: ENABLE + FORCE ROW LEVEL SECURITY with the strict 0041-style `tenant_isolation` policy on all five tables,
    append-only (UPDATE/DELETE row + TRUNCATE statement) triggers on factory_trace_links and
    factory_events, COMMENT ON TABLE retention notes.

Downgrade never silently destroys data: each non-empty table is COPIED to `__0052_archive_<table>` (RLS enabled without a
policy, i.e. unreadable to the application role) before it is dropped. Archive tables are never removed by this migration.
"""
import sqlalchemy as sa
from alembic import op

revision = "0052_factory_foundation"
down_revision = "0051_notifications_rls"
branch_labels = None
depends_on = None

_ORG = "NULLIF(current_setting('app.current_org_id', true), '')"
_SYS = "COALESCE(current_setting('app.rls_system', true), '') = 'on'"
TABLES = ("factory_products", "factory_product_versions", "factory_jobs", "factory_trace_links", "factory_events")
APPEND_ONLY = ("factory_trace_links", "factory_events")
COMMENT = "classification=internal; retention=life of organization; tenant-isolated by RLS"


def _have():
    return set(sa.inspect(op.get_bind()).get_table_names())


def _pg():
    return op.get_bind().dialect.name == "postgresql"


def _ts(name, nullable=False):
    return sa.Column(name, sa.DateTime(timezone=True), nullable=nullable)


def _org():
    return sa.Column("organization_id", sa.Integer, sa.ForeignKey("companies.id", ondelete="RESTRICT"), nullable=False)


def _product_fk(table):
    return sa.ForeignKeyConstraint(["organization_id", "product_id"], ["factory_products.organization_id", "factory_products.id"],
                                   name=f"fk_{table}_product", ondelete="RESTRICT")


def _create(have):
    if "factory_products" not in have:
        op.create_table(
            "factory_products",
            sa.Column("id", sa.Integer, primary_key=True), _org(),
            sa.Column("key", sa.String(60), nullable=False),
            sa.Column("name", sa.String(160), nullable=False),
            sa.Column("description", sa.Text, nullable=False, server_default=""),
            sa.Column("family", sa.String(40), nullable=False),
            sa.Column("workflow_template", sa.String(40), nullable=False),
            sa.Column("workflow_revision", sa.Integer, nullable=False, server_default="0"),
            sa.Column("status", sa.String(20), nullable=False, server_default="draft"),
            sa.Column("classification", sa.String(20), nullable=False, server_default="internal"),
            sa.Column("business_product_id", sa.Integer, sa.ForeignKey("products.id", ondelete="SET NULL"), nullable=True),
            sa.Column("legacy_software_project_id", sa.Integer, sa.ForeignKey("software_projects.id", ondelete="SET NULL"),
                      nullable=True),
            sa.Column("repository_id", sa.Integer, nullable=True),
            sa.Column("created_by", sa.Integer, sa.ForeignKey("users.id"), nullable=True),
            _ts("created_at"), _ts("updated_at"),
            sa.UniqueConstraint("organization_id", "key", name="uq_factory_products_org_key"),
            sa.UniqueConstraint("organization_id", "id", name="uq_factory_products_org_id"),
            sa.ForeignKeyConstraint(["organization_id", "repository_id"],
                                    ["engineering_repositories.organization_id", "engineering_repositories.id"],
                                    name="fk_factory_products_repository", ondelete="RESTRICT"),
            sa.CheckConstraint("status IN ('draft','active','on_hold','retired','cancelled')", name="ck_factory_products_status"),
            sa.CheckConstraint("classification IN ('public','internal','confidential','restricted')",
                               name="ck_factory_products_classification"),
            sa.CheckConstraint("workflow_revision >= 0", name="ck_factory_products_revision"))
        op.create_index("ix_factory_products_organization_id", "factory_products", ["organization_id"])
    if "factory_product_versions" not in have:
        op.create_table(
            "factory_product_versions",
            sa.Column("id", sa.Integer, primary_key=True), _org(),
            sa.Column("product_id", sa.Integer, nullable=False),
            sa.Column("version", sa.String(40), nullable=False),
            sa.Column("status", sa.String(20), nullable=False, server_default="draft"),
            sa.Column("notes", sa.Text, nullable=False, server_default=""),
            sa.Column("created_by", sa.Integer, sa.ForeignKey("users.id"), nullable=True),
            _ts("created_at"),
            sa.UniqueConstraint("organization_id", "product_id", "version", name="uq_factory_versions_product_version"),
            sa.UniqueConstraint("organization_id", "id", name="uq_factory_versions_org_id"),
            sa.ForeignKeyConstraint(["organization_id", "product_id"], ["factory_products.organization_id", "factory_products.id"],
                                    name="fk_factory_versions_product", ondelete="RESTRICT"),
            sa.CheckConstraint("status IN ('draft','in_manufacturing','release_candidate','released','superseded','withdrawn')",
                               name="ck_factory_versions_status"))
        op.create_index("ix_factory_product_versions_organization_id", "factory_product_versions", ["organization_id"])
    if "factory_jobs" not in have:
        op.create_table(
            "factory_jobs",
            sa.Column("id", sa.Integer, primary_key=True), _org(),
            sa.Column("product_id", sa.Integer, nullable=False),
            sa.Column("version_id", sa.Integer, nullable=True),
            sa.Column("station_id", sa.String(3), nullable=False),
            sa.Column("workflow_revision", sa.Integer, nullable=False),
            sa.Column("status", sa.String(20), nullable=False),
            sa.Column("attempt", sa.Integer, nullable=False, server_default="0"),
            sa.Column("max_attempts", sa.Integer, nullable=False, server_default="3"),
            sa.Column("reason", sa.Text, nullable=False, server_default=""),
            sa.Column("task_id", sa.Integer, nullable=True),
            sa.Column("assignee_type", sa.String(20), nullable=True),
            sa.Column("assignee_ref", sa.String(120), nullable=True),
            _ts("queued_at", True), _ts("started_at", True), _ts("ended_at", True), _ts("created_at"), _ts("updated_at"),
            sa.UniqueConstraint("organization_id", "product_id", "workflow_revision", "station_id",
                                name="uq_factory_jobs_station_rev"),
            sa.UniqueConstraint("organization_id", "id", name="uq_factory_jobs_org_id"),
            sa.ForeignKeyConstraint(["organization_id", "product_id"], ["factory_products.organization_id", "factory_products.id"],
                                    name="fk_factory_jobs_product", ondelete="RESTRICT"),
            sa.ForeignKeyConstraint(["organization_id", "version_id"],
                                    ["factory_product_versions.organization_id", "factory_product_versions.id"],
                                    name="fk_factory_jobs_version", ondelete="RESTRICT"),
            sa.ForeignKeyConstraint(["organization_id", "task_id"], ["tasks.company_id", "tasks.id"],
                                    name="fk_factory_jobs_task", ondelete="RESTRICT"),
            sa.CheckConstraint("status IN ('pending','ready','running','waiting','blocked','failed','completed','cancelled')",
                               name="ck_factory_jobs_status"),
            sa.CheckConstraint("attempt >= 0 AND max_attempts >= 1 AND attempt <= max_attempts",
                               name="ck_factory_jobs_attempts"))
        op.create_index("ix_factory_jobs_org_station_status", "factory_jobs", ["organization_id", "station_id", "status"])
    if "factory_trace_links" not in have:
        op.create_table(
            "factory_trace_links",
            sa.Column("id", sa.Integer, primary_key=True), _org(),
            sa.Column("product_id", sa.Integer, nullable=False),
            sa.Column("from_type", sa.String(30), nullable=False),
            sa.Column("from_id", sa.String(64), nullable=False),
            sa.Column("relation", sa.String(30), nullable=False),
            sa.Column("to_type", sa.String(30), nullable=False),
            sa.Column("to_id", sa.String(64), nullable=False),
            sa.Column("created_by", sa.Integer, sa.ForeignKey("users.id"), nullable=True),
            _ts("created_at"),
            sa.UniqueConstraint("organization_id", "product_id", "from_type", "from_id", "relation", "to_type", "to_id",
                                name="uq_factory_trace_links_edge"),
            _product_fk("factory_trace_links"))
        op.create_index("ix_factory_trace_links_org_product", "factory_trace_links", ["organization_id", "product_id"])
    if "factory_events" not in have:
        op.create_table(
            "factory_events",
            sa.Column("id", sa.String(36), primary_key=True), _org(),
            sa.Column("seq", sa.Integer, nullable=False),
            sa.Column("product_id", sa.Integer, nullable=False),
            sa.Column("version_id", sa.Integer, nullable=True),
            sa.Column("job_id", sa.Integer, nullable=True),
            sa.Column("station_id", sa.String(3), nullable=True),
            sa.Column("event_type", sa.String(80), nullable=False),
            sa.Column("result", sa.String(30), nullable=False),
            sa.Column("actor_type", sa.String(20), nullable=False),
            sa.Column("actor_user_id", sa.Integer, sa.ForeignKey("users.id"), nullable=True),
            sa.Column("trace_id", sa.String(64), nullable=False),
            sa.Column("evidence_ref", sa.String(120), nullable=True),
            sa.Column("details", sa.Text, nullable=False, server_default="{}"),
            _ts("occurred_at"),
            sa.UniqueConstraint("organization_id", "seq", name="uq_factory_events_org_seq"),
            _product_fk("factory_events"))
        op.create_index("ix_factory_events_org_product", "factory_events", ["organization_id", "product_id"])


def _pg_security():
    op.execute("""
        CREATE OR REPLACE FUNCTION factory_records_append_only() RETURNS trigger AS $$
        BEGIN RAISE EXCEPTION '% is append-only (% rejected)', TG_TABLE_NAME, TG_OP; END;
        $$ LANGUAGE plpgsql
    """)
    using = f"{_SYS} OR organization_id = {_ORG}::integer"
    for table in TABLES:
        op.execute(f"ALTER TABLE {table} ENABLE ROW LEVEL SECURITY")
        op.execute(f"ALTER TABLE {table} FORCE ROW LEVEL SECURITY")
        op.execute(f"DROP POLICY IF EXISTS tenant_isolation ON {table}")
        op.execute(f"CREATE POLICY tenant_isolation ON {table} USING ({using}) WITH CHECK ({using})")
        note = COMMENT + ("; append-only" if table in APPEND_ONLY else "")
        op.execute(f"COMMENT ON TABLE {table} IS '{note}'")
    for table in APPEND_ONLY:
        op.execute(f"DROP TRIGGER IF EXISTS trg_{table}_append_only ON {table}")
        op.execute(f"CREATE TRIGGER trg_{table}_append_only BEFORE UPDATE OR DELETE ON {table} "
                   f"FOR EACH ROW EXECUTE FUNCTION factory_records_append_only()")
        op.execute(f"DROP TRIGGER IF EXISTS trg_{table}_no_truncate ON {table}")
        op.execute(f"CREATE TRIGGER trg_{table}_no_truncate BEFORE TRUNCATE ON {table} "
                   f"FOR EACH STATEMENT EXECUTE FUNCTION factory_records_append_only()")


def upgrade():
    _create(_have())
    if _pg():
        _pg_security()


def downgrade():
    bind = op.get_bind()
    pg = _pg()
    have = _have()
    if pg:
        op.execute("SELECT set_config('app.rls_system', 'on', true)")
        for table in APPEND_ONLY:
            if table in have:
                op.execute(f"DROP TRIGGER IF EXISTS trg_{table}_append_only ON {table}")
                op.execute(f"DROP TRIGGER IF EXISTS trg_{table}_no_truncate ON {table}")
    for table in reversed(TABLES):                 # children first
        if table not in have:
            continue
        if bind.execute(sa.text(f"SELECT count(*) FROM {table}")).scalar():
            name, n = f"__0052_archive_{table}", 1
            while name in have:
                n += 1
                name = f"__0052_archive_{table}_{n}"
            op.execute(f"CREATE TABLE {name} AS SELECT * FROM {table}")
            have.add(name)
            if pg:
                op.execute(f"ALTER TABLE {name} ENABLE ROW LEVEL SECURITY")      # no policy: unreadable to the app role
        op.drop_table(table)
    if pg:
        op.execute("DROP FUNCTION IF EXISTS factory_records_append_only()")
