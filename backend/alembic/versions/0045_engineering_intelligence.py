"""Engineering Intelligence persistence (AURORA Phase 3, see docs/01-architecture/ai-architecture/ENGINEERING_INTELLIGENCE.md).

Adds, creating only what is missing (migrations 0001-0003 call Base.metadata.create_all(), so a fresh database already
has the current models; an upgraded 0044 database gets them here):

  * engineering_repositories   (id PK)  repositories an organization may inspect: a ROOT KEY (operator-configured
                                        AURORA_REPO_ROOTS entry) + a path relative to that root. No absolute path is ever
                                        stored. UNIQUE (organization_id, name) and (organization_id, id).
  * task_plans.details         Text NOT NULL default '{}'   full plan document (denormalised copy of the plan artifact)
  * task_steps.details         Text NOT NULL default '{}'   step fields beyond the existing columns
  * PostgreSQL only: FORCE ROW LEVEL SECURITY + the strict 0041-style `tenant_isolation` policy on
    engineering_repositories, COMMENT ON TABLE retention note.

Downgrade never silently destroys data: a non-empty engineering_repositories is COPIED to
`__0045_archive_engineering_repositories` (RLS enabled without a policy, i.e. unreadable to the application role) before
it is dropped; the two `details` columns are dropped (the plan documents also live in the immutable execution_artifacts
rows `engineering.plan.v<N>`, which this migration never touches). The archive table is never removed by this migration.
"""
import sqlalchemy as sa
from alembic import op

revision = "0045_engineering_intelligence"
down_revision = "0044_ai_gateway"
branch_labels = None
depends_on = None

_ORG = "NULLIF(current_setting('app.current_org_id', true), '')"
_SYS = "COALESCE(current_setting('app.rls_system', true), '') = 'on'"
TABLE = "engineering_repositories"
ARCHIVE = "__0045_archive_engineering_repositories"
COMMENT = ("classification=internal; retention=life of organization; tenant-isolated by RLS; stores a root key and a "
           "relative path only (never an absolute host path)")


def _have():
    return set(sa.inspect(op.get_bind()).get_table_names())


def _pg():
    return op.get_bind().dialect.name == "postgresql"


def _columns(table):
    return {c["name"] for c in sa.inspect(op.get_bind()).get_columns(table)}


def upgrade():
    if TABLE not in _have():
        op.create_table(
            TABLE,
            sa.Column("id", sa.Integer, primary_key=True),
            sa.Column("organization_id", sa.Integer, sa.ForeignKey("companies.id", ondelete="RESTRICT"), nullable=False),
            sa.Column("name", sa.String(120), nullable=False),
            sa.Column("provider", sa.String(20), nullable=False, server_default="local"),
            sa.Column("root_key", sa.String(64), nullable=False),
            sa.Column("relative_path", sa.String(500), nullable=False),
            sa.Column("classification", sa.String(20), nullable=False, server_default="internal"),
            sa.Column("status", sa.String(20), nullable=False, server_default="active"),
            sa.Column("created_by", sa.Integer, sa.ForeignKey("users.id"), nullable=True),
            sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
            sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False),
            sa.UniqueConstraint("organization_id", "name", name="uq_engineering_repositories_org_name"),
            sa.UniqueConstraint("organization_id", "id", name="uq_engineering_repositories_org_id"),
            sa.CheckConstraint("classification IN ('public','internal','confidential','restricted')",
                               name="ck_engineering_repositories_classification"),
            sa.CheckConstraint("status IN ('active','disabled')", name="ck_engineering_repositories_status"))
        op.create_index("ix_engineering_repositories_organization_id", TABLE, ["organization_id"])
    for table in ("task_plans", "task_steps"):
        if table in _have() and "details" not in _columns(table):
            op.add_column(table, sa.Column("details", sa.Text, nullable=False, server_default="{}"))
    if _pg():
        using = f"{_SYS} OR organization_id = {_ORG}::integer"
        op.execute(f"ALTER TABLE {TABLE} ENABLE ROW LEVEL SECURITY")
        op.execute(f"ALTER TABLE {TABLE} FORCE ROW LEVEL SECURITY")
        op.execute(f"DROP POLICY IF EXISTS tenant_isolation ON {TABLE}")
        op.execute(f"CREATE POLICY tenant_isolation ON {TABLE} USING ({using}) WITH CHECK ({using})")
        op.execute(f"COMMENT ON TABLE {TABLE} IS '{COMMENT}'")


def downgrade():
    bind = op.get_bind()
    pg = _pg()
    have = _have()
    if pg:
        op.execute("SELECT set_config('app.rls_system', 'on', true)")
    if TABLE in have:
        if bind.execute(sa.text(f"SELECT count(*) FROM {TABLE}")).scalar():
            name, n = ARCHIVE, 1
            while name in have:
                n += 1
                name = f"{ARCHIVE}_{n}"
            op.execute(f"CREATE TABLE {name} AS SELECT * FROM {TABLE}")
            if pg:
                op.execute(f"ALTER TABLE {name} ENABLE ROW LEVEL SECURITY")   # no policy: unreadable to the app role
        op.drop_table(TABLE)
    for table in ("task_steps", "task_plans"):
        if table in have and "details" in _columns(table):
            if pg:
                op.drop_column(table, "details")
            else:
                with op.batch_alter_table(table) as batch:
                    batch.drop_column("details")
