"""Task journey persistence (AURORA Phase 1, see docs/01-architecture/data-architecture/TASK_LIFECYCLE_PERSISTENCE.md).

Adds, creating only what is missing (migrations 0001-0003 call Base.metadata.create_all(), so a fresh database already
has the current models; an upgraded 0041 database gets them here):

  * tasks.journey_state (+ ck_tasks_journey_status tying it to the five legacy `status` values, + uq_tasks_company_id_id,
    the target of tenant-aware composite FKs). Existing rows are backfilled from `status`
    (pending->CREATED approved->APPROVED rejected->REJECTED in_progress->EXECUTING completed->COMPLETED); an unknown legacy
    status aborts the migration instead of being guessed.
  * task_events (append-only), task_plans, task_steps, execution_artifacts (append-only), verification_records
    (append-only): all tenant-scoped (organization_id + composite FK to tasks(company_id, id)).
  * kernel_consumed_decisions (platform-wide, like kernel_manifests) and workflow_history_events (append-only) /
    workflow_activity_results (insert-only) keyed by tenant_id text.
  * PostgreSQL only: FORCE ROW LEVEL SECURITY + strict 0041-style `tenant_isolation` policies on every tenant table,
    row triggers rejecting UPDATE/DELETE on the immutable tables, COMMENT ON TABLE retention/classification notes.

Downgrade never silently destroys history: every non-empty new table is COPIED to `<name>__0042_archive` (RLS enabled
without a policy, i.e. unreadable to the application role) before it is dropped, and tasks.journey_state is copied to
`tasks_journey__0042_archive(company_id, task_id, journey_state)` before the column is dropped. Empty tables are dropped.
Archive tables are never removed by this migration (an operator drops them deliberately).
"""
import sqlalchemy as sa
from alembic import op

revision = "0042_task_journey_persistence"
down_revision = "0041_strict_rls"
branch_labels = None
depends_on = None

_ORG = "NULLIF(current_setting('app.current_org_id', true), '')"
_SYS = "COALESCE(current_setting('app.rls_system', true), '') = 'on'"

JOURNEY_CHECK = (
    "journey_state IN ('CREATED','ANALYZING','PLANNING','AWAITING_APPROVAL','APPROVED','EXECUTING','VERIFYING',"
    "'COMPLETED','REJECTED','FAILED','CANCELLED','EXPIRED') AND "
    "((journey_state IN ('CREATED','ANALYZING','PLANNING','AWAITING_APPROVAL') AND status = 'pending') "
    "OR (journey_state = 'APPROVED' AND status = 'approved') "
    "OR (journey_state IN ('EXECUTING','VERIFYING') AND status = 'in_progress') "
    "OR (journey_state = 'COMPLETED' AND status = 'completed') "
    "OR (journey_state IN ('REJECTED','FAILED','CANCELLED','EXPIRED') AND status = 'rejected'))")
LEGACY_STATUSES = ("pending", "approved", "rejected", "in_progress", "completed")

# creation order == dependency order (downgrade walks it backwards)
INT_TENANT_TABLES = ("task_events", "task_plans", "task_steps", "execution_artifacts", "verification_records")
TEXT_TENANT_TABLES = ("workflow_history_events", "workflow_activity_results")
PLATFORM_TABLES = ("kernel_consumed_decisions",)
ALL_TABLES = INT_TENANT_TABLES + PLATFORM_TABLES + TEXT_TENANT_TABLES
APPEND_ONLY = ("task_events", "execution_artifacts", "verification_records", "workflow_history_events",
               "workflow_activity_results")
COMMENTS = {
    "task_events": "classification=internal; retention=permanent (task audit trail); append-only",
    "task_plans": "classification=internal; retention=life of task; no producer before Phase 3",
    "task_steps": "classification=internal; retention=life of task; no producer before Phase 3",
    "execution_artifacts": "classification=per row (public|internal|confidential|restricted); retention=life of task; append-only",
    "verification_records": "classification=internal; retention=life of task; append-only; no producer before Phase 3",
    "kernel_consumed_decisions": "classification=internal; platform-wide single-use ledger; expired rows prunable",
    "workflow_history_events": "classification=confidential (workflow data); retention=life of workflow; append-only",
    "workflow_activity_results": "classification=confidential (workflow data); retention=life of workflow; insert-only",
}


def _ts():
    return sa.DateTime(timezone=True)


def _have():
    return set(sa.inspect(op.get_bind()).get_table_names())


def _pg():
    return op.get_bind().dialect.name == "postgresql"


def _system_scope():
    """Transaction-local system flag so a non-superuser owner role still sees/updates every tenant's rows (FORCE RLS)."""
    if _pg():
        op.execute("SELECT set_config('app.rls_system', 'on', true)")


def _tenant_fk(name, cols, ref, ondelete="RESTRICT"):
    return sa.ForeignKeyConstraint(cols, ref, name=name, ondelete=ondelete)


def _create_tables(have):
    org = lambda: sa.Column("organization_id", sa.Integer, sa.ForeignKey("companies.id", ondelete="RESTRICT"), nullable=False)
    if "task_events" not in have:
        op.create_table(
            "task_events",
            sa.Column("id", sa.Integer, primary_key=True), org(),
            sa.Column("task_id", sa.Integer, nullable=False), sa.Column("seq", sa.Integer, nullable=False),
            sa.Column("event_type", sa.String(80), nullable=False), sa.Column("operation", sa.String(40), nullable=False),
            sa.Column("from_state", sa.String(30), nullable=True), sa.Column("to_state", sa.String(30), nullable=False),
            sa.Column("from_status", sa.String(30), nullable=True), sa.Column("to_status", sa.String(30), nullable=False),
            sa.Column("actor_user_id", sa.Integer, sa.ForeignKey("users.id"), nullable=True),
            sa.Column("actor_kind", sa.String(20), nullable=False, server_default="user"),
            sa.Column("reason", sa.Text, nullable=False, server_default=""),
            sa.Column("details", sa.Text, nullable=False, server_default="{}"),
            sa.Column("correlation_id", sa.String(100), nullable=False, server_default=""),
            sa.Column("occurred_at", _ts(), nullable=False),
            sa.UniqueConstraint("task_id", "seq", name="uq_task_events_task_seq"),
            _tenant_fk("fk_task_events_task", ["organization_id", "task_id"], ["tasks.company_id", "tasks.id"]))
        op.create_index("ix_task_events_org_occurred", "task_events", ["organization_id", "occurred_at"])
    if "task_plans" not in have:
        op.create_table(
            "task_plans",
            sa.Column("id", sa.Integer, primary_key=True), org(),
            sa.Column("task_id", sa.Integer, nullable=False), sa.Column("version", sa.Integer, nullable=False),
            sa.Column("source", sa.String(40), nullable=False),
            sa.Column("status", sa.String(20), nullable=False, server_default="proposed"),
            sa.Column("summary", sa.Text, nullable=False, server_default=""),
            sa.Column("model_ref", sa.String(200), nullable=True), sa.Column("prompt_ref", sa.String(200), nullable=True),
            sa.Column("content_digest", sa.String(64), nullable=False),
            sa.Column("created_by", sa.Integer, sa.ForeignKey("users.id"), nullable=True),
            sa.Column("created_at", _ts(), nullable=False),
            sa.UniqueConstraint("task_id", "version", name="uq_task_plans_task_version"),
            sa.UniqueConstraint("organization_id", "id", name="uq_task_plans_org_id"),
            _tenant_fk("fk_task_plans_task", ["organization_id", "task_id"], ["tasks.company_id", "tasks.id"]))
    if "task_steps" not in have:
        op.create_table(
            "task_steps",
            sa.Column("id", sa.Integer, primary_key=True), org(),
            sa.Column("plan_id", sa.Integer, nullable=False), sa.Column("task_id", sa.Integer, nullable=False),
            sa.Column("position", sa.Integer, nullable=False), sa.Column("title", sa.String(300), nullable=False),
            sa.Column("description", sa.Text, nullable=False, server_default=""),
            sa.Column("role", sa.String(60), nullable=False, server_default=""),
            sa.Column("status", sa.String(20), nullable=False, server_default="pending"),
            sa.Column("depends_on", sa.Text, nullable=False, server_default="[]"),
            sa.Column("created_at", _ts(), nullable=False), sa.Column("updated_at", _ts(), nullable=False),
            sa.UniqueConstraint("plan_id", "position", name="uq_task_steps_plan_position"),
            _tenant_fk("fk_task_steps_plan", ["organization_id", "plan_id"], ["task_plans.organization_id", "task_plans.id"]),
            _tenant_fk("fk_task_steps_task", ["organization_id", "task_id"], ["tasks.company_id", "tasks.id"]))
    if "execution_artifacts" not in have:
        op.create_table(
            "execution_artifacts",
            sa.Column("id", sa.String(36), primary_key=True), org(),
            sa.Column("task_id", sa.Integer, nullable=False), sa.Column("execution_id", sa.Integer, nullable=True),
            sa.Column("kind", sa.String(60), nullable=False),
            sa.Column("media_type", sa.String(100), nullable=False, server_default="text/plain"),
            sa.Column("content", sa.Text, nullable=False, server_default=""),
            sa.Column("size_bytes", sa.Integer, nullable=False, server_default="0"),
            sa.Column("sha256", sa.String(64), nullable=False),
            sa.Column("classification", sa.String(20), nullable=False, server_default="internal"),
            sa.Column("producer", sa.String(200), nullable=False, server_default=""),
            sa.Column("provenance", sa.Text, nullable=False, server_default="{}"),
            sa.Column("created_at", _ts(), nullable=False),
            sa.UniqueConstraint("execution_id", "kind", name="uq_execution_artifacts_exec_kind"),
            sa.UniqueConstraint("organization_id", "id", name="uq_execution_artifacts_org_id"),
            _tenant_fk("fk_execution_artifacts_task", ["organization_id", "task_id"], ["tasks.company_id", "tasks.id"]),
            _tenant_fk("fk_execution_artifacts_execution", ["organization_id", "execution_id"],
                       ["kernel_agent_executions.organization_id", "kernel_agent_executions.id"]))
        op.create_index("ix_execution_artifacts_org_task", "execution_artifacts", ["organization_id", "task_id"])
    if "verification_records" not in have:
        op.create_table(
            "verification_records",
            sa.Column("id", sa.String(36), primary_key=True), org(),
            sa.Column("task_id", sa.Integer, nullable=False), sa.Column("execution_id", sa.Integer, nullable=True),
            sa.Column("artifact_id", sa.String(36), nullable=True),
            sa.Column("verifier", sa.String(200), nullable=False), sa.Column("verifier_kind", sa.String(40), nullable=False),
            sa.Column("subject_digest", sa.String(64), nullable=False), sa.Column("verdict", sa.String(10), nullable=False),
            sa.Column("findings", sa.Text, nullable=False, server_default="[]"),
            sa.Column("evidence", sa.Text, nullable=False, server_default="{}"),
            sa.Column("created_at", _ts(), nullable=False),
            sa.CheckConstraint("verdict IN ('pass','fail','error')", name="ck_verification_records_verdict"),
            _tenant_fk("fk_verification_records_task", ["organization_id", "task_id"], ["tasks.company_id", "tasks.id"]),
            _tenant_fk("fk_verification_records_execution", ["organization_id", "execution_id"],
                       ["kernel_agent_executions.organization_id", "kernel_agent_executions.id"]),
            _tenant_fk("fk_verification_records_artifact", ["organization_id", "artifact_id"],
                       ["execution_artifacts.organization_id", "execution_artifacts.id"]))
        op.create_index("ix_verification_records_org_task", "verification_records", ["organization_id", "task_id"])
    if "kernel_consumed_decisions" not in have:
        op.create_table(
            "kernel_consumed_decisions",
            sa.Column("decision_id", sa.String(200), primary_key=True), sa.Column("expires_at", _ts(), nullable=True),
            sa.Column("consumed_at", _ts(), nullable=False))
    if "workflow_history_events" not in have:
        op.create_table(
            "workflow_history_events",
            sa.Column("tenant_id", sa.String(100), nullable=False), sa.Column("instance_id", sa.String(200), nullable=False),
            sa.Column("seq", sa.Integer, nullable=False, autoincrement=False),
            sa.Column("type", sa.String(80), nullable=False), sa.Column("data", sa.Text, nullable=False),
            sa.Column("ts", sa.String(64), nullable=False), sa.Column("prev_hash", sa.String(64), nullable=False, server_default=""),
            sa.Column("hash", sa.String(64), nullable=False),
            sa.PrimaryKeyConstraint("tenant_id", "instance_id", "seq"))
        op.create_index("ix_workflow_history_tenant", "workflow_history_events", ["tenant_id", "instance_id"])
    if "workflow_activity_results" not in have:
        op.create_table(
            "workflow_activity_results",
            sa.Column("tenant_id", sa.String(100), nullable=False), sa.Column("key", sa.String(400), nullable=False),
            sa.Column("result", sa.Text, nullable=False),
            sa.PrimaryKeyConstraint("tenant_id", "key"))


def _unique_names(table):
    insp = sa.inspect(op.get_bind())
    return {u["name"] for u in insp.get_unique_constraints(table)} | {i["name"] for i in insp.get_indexes(table)}


def _upgrade_tasks(have):
    bind = op.get_bind()
    cols = {c["name"] for c in sa.inspect(bind).get_columns("tasks")}
    if "journey_state" not in cols:
        _system_scope()
        listed = ",".join(f"'{s}'" for s in LEGACY_STATUSES)
        bad = bind.execute(sa.text(f"SELECT DISTINCT status FROM tasks WHERE status NOT IN ({listed})")).fetchall()
        if bad:
            raise RuntimeError("0042: tasks.status has values with no journey mapping, refusing to guess: "
                               + ", ".join(repr(r[0]) for r in bad))
        op.add_column("tasks", sa.Column("journey_state", sa.String(30), nullable=False, server_default="CREATED"))
        op.execute("UPDATE tasks SET journey_state = CASE status WHEN 'pending' THEN 'CREATED' "
                   "WHEN 'approved' THEN 'APPROVED' WHEN 'rejected' THEN 'REJECTED' "
                   "WHEN 'in_progress' THEN 'EXECUTING' WHEN 'completed' THEN 'COMPLETED' END")
    if not _pg():
        return          # SQLite: fresh databases get the constraints from create_all (ALTER ADD CONSTRAINT is unsupported)
    checks = {c["name"] for c in sa.inspect(bind).get_check_constraints("tasks")}
    if "ck_tasks_journey_status" not in checks:
        op.create_check_constraint("ck_tasks_journey_status", "tasks", JOURNEY_CHECK)
    if "uq_tasks_company_id_id" not in _unique_names("tasks"):
        op.create_unique_constraint("uq_tasks_company_id_id", "tasks", ["company_id", "id"])
    if "kernel_agent_executions" in have and "uq_kernel_exec_org_id" not in _unique_names("kernel_agent_executions"):
        op.create_unique_constraint("uq_kernel_exec_org_id", "kernel_agent_executions", ["organization_id", "id"])


def _pg_security():
    op.execute("""
        CREATE OR REPLACE FUNCTION task_records_append_only() RETURNS trigger AS $$
        BEGIN RAISE EXCEPTION '% is append-only (% rejected)', TG_TABLE_NAME, TG_OP; END;
        $$ LANGUAGE plpgsql
    """)
    for table in INT_TENANT_TABLES + TEXT_TENANT_TABLES:
        col, using = ("organization_id", f"{_SYS} OR organization_id = {_ORG}::integer") if table in INT_TENANT_TABLES \
            else ("tenant_id", f"{_SYS} OR tenant_id = {_ORG}")
        op.execute(f"ALTER TABLE {table} ENABLE ROW LEVEL SECURITY")
        op.execute(f"ALTER TABLE {table} FORCE ROW LEVEL SECURITY")
        op.execute(f"DROP POLICY IF EXISTS tenant_isolation ON {table}")
        op.execute(f"CREATE POLICY tenant_isolation ON {table} USING ({using}) WITH CHECK ({using})")
    for table in APPEND_ONLY:
        op.execute(f"DROP TRIGGER IF EXISTS trg_{table}_append_only ON {table}")
        op.execute(f"CREATE TRIGGER trg_{table}_append_only BEFORE UPDATE OR DELETE ON {table} "
                   f"FOR EACH ROW EXECUTE FUNCTION task_records_append_only()")
    for table, text in COMMENTS.items():
        op.execute(f"COMMENT ON TABLE {table} IS '{text}'")


def upgrade():
    have = _have()
    _upgrade_tasks(have)
    _create_tables(_have())
    if _pg():
        _pg_security()


def _archive_name(base, have):
    name, n = f"{base}__0042_archive", 1
    while name in have:
        n += 1
        name = f"{base}__0042_archive_{n}"
    return name


def _lock_down_archive(name):
    # RLS on with NO policy: the (non-owner) application role can read and write nothing; the owner role can.
    op.execute(f"ALTER TABLE {name} ENABLE ROW LEVEL SECURITY")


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
                _lock_down_archive(archive)
        op.drop_table(table)
        have.discard(table)
    if "tasks" in have and "journey_state" in {c["name"] for c in sa.inspect(bind).get_columns("tasks")}:
        if bind.execute(sa.text("SELECT count(*) FROM tasks")).scalar():
            archive = _archive_name("tasks_journey", have)
            op.execute(f"CREATE TABLE {archive} AS SELECT company_id, id AS task_id, journey_state FROM tasks")
            if pg:
                _lock_down_archive(archive)
        if pg:
            op.execute("ALTER TABLE tasks DROP CONSTRAINT IF EXISTS ck_tasks_journey_status")
            op.execute("ALTER TABLE kernel_agent_executions DROP CONSTRAINT IF EXISTS uq_kernel_exec_org_id")
            op.execute("ALTER TABLE tasks DROP CONSTRAINT IF EXISTS uq_tasks_company_id_id")
            op.drop_column("tasks", "journey_state")
        else:
            with op.batch_alter_table("tasks") as batch:
                batch.drop_column("journey_state")
    if pg:
        op.execute("DROP FUNCTION IF EXISTS task_records_append_only()")
