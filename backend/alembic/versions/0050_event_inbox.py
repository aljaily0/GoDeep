"""Reliable eventing (Phase 6, increment 3; docs/01-architecture/platform-architecture/EVENTING.md).

Creates / adds, each only when missing (a fresh database already has the current models from the create_all() baseline migrations):

  * processed_events   PK(consumer_name, event_id)   consumer inbox: tenant table, ENABLE + FORCE ROW LEVEL SECURITY with the strict
                       0041-style `tenant_isolation` policy, append-only (UPDATE/DELETE row trigger + TRUNCATE statement trigger).
  * outbox_events.aggregate_seq BIGINT NULL + UNIQUE (organization_id, aggregate_type, aggregate_id, aggregate_seq) (uq_outbox_aggregate_seq):
                       the per-aggregate version assigned under the aggregate lock; the unique constraint is the backstop if the lock is
                       ever bypassed. Existing rows are backfilled 1,2,3.. per aggregate in (seq, created_at, id) order (idempotent).
  * consumer_aggregate_cursors  PK(consumer_name, organization_id, aggregate_type, aggregate_id)  the consumer's last processed
                       aggregate_seq (version check). Tenant table, FORCE RLS, mutable (updated with the handler's transaction).
  * outbox_requeue_events (id)   append-only evidence of platform-operator requeues of dead-lettered outbox events. PLATFORM-WIDE:
                       no RLS (same precedent as ai_platform_provider_events, 0048); holds no event payload.
  * PostgreSQL only: partial index ix_outbox_dead_letter_aggregate (hold lookups / dead-letter listing).
  * PostgreSQL only: BEFORE TRUNCATE guards (`trg_<table>_no_truncate`, statement level) on the append-only tables that only had
    the UPDATE/DELETE trigger: task_events, execution_artifacts, verification_records, workflow_history_events,
    workflow_activity_results (0042), ai_usage_records (0044), ai_egress_audit (0047), ai_platform_provider_events (0048). Each of
    them already rejects UPDATE and DELETE for every role, so TRUNCATE was the only remaining way to erase them silently.

Downgrade removes exactly what upgrade adds: the TRUNCATE guards, the two triggers/function of the new tables, the index; each non-empty new table is COPIED to `<name>__0050_archive` (RLS enabled with no policy, i.e. unreadable to the
application role) before it is dropped, so no data is destroyed silently. Test/maintenance cleanup that truncates guarded tables
must first `ALTER TABLE ... DISABLE TRIGGER USER` inside its own transaction (tests/conftest.py does).
"""
import sqlalchemy as sa
from alembic import op

revision = "0050_event_inbox"
down_revision = "0049_execution_identity"
branch_labels = None
depends_on = None

_ORG = "NULLIF(current_setting('app.current_org_id', true), '')"
_SYS = "COALESCE(current_setting('app.rls_system', true), '') = 'on'"
NEW_TABLES = ("processed_events", "outbox_requeue_events", "consumer_aggregate_cursors")
TENANT_TABLES = ("processed_events", "consumer_aggregate_cursors")
APPEND_ONLY_NEW = {"processed_events": "event_inbox_append_only", "outbox_requeue_events": "event_inbox_append_only"}
# table -> existing append-only trigger function (its RAISE message names TG_TABLE_NAME and TG_OP, so it serves TRUNCATE as well)
TRUNCATE_GUARDS = {
    "task_events": "task_records_append_only", "execution_artifacts": "task_records_append_only",
    "verification_records": "task_records_append_only", "workflow_history_events": "task_records_append_only",
    "workflow_activity_results": "task_records_append_only", "ai_usage_records": "ai_usage_append_only",
    "ai_egress_audit": "ai_egress_audit_append_only", "ai_platform_provider_events": "ai_platform_provider_events_append_only",
}
COMMENTS = {
    "processed_events": "classification=internal; retention=life of organization (no pruning: append-only); tenant-isolated by RLS",
    "consumer_aggregate_cursors": "classification=internal; retention=life of organization; tenant-isolated by RLS",
    "outbox_requeue_events": "classification=internal; retention=permanent; append-only; platform-wide (no tenant), no event payload",
}


def _ts():
    return sa.DateTime(timezone=True)


def _have():
    return set(sa.inspect(op.get_bind()).get_table_names())


def _pg():
    return op.get_bind().dialect.name == "postgresql"


def _backfill_aggregate_seq():
    """1,2,3.. per aggregate in relay order for rows without a version, continuing after any existing maximum (idempotent)."""
    op.execute("""
        UPDATE outbox_events SET aggregate_seq = (
            SELECT COUNT(*) + COALESCE((SELECT MAX(x.aggregate_seq) FROM outbox_events x
                                        WHERE x.organization_id = outbox_events.organization_id
                                          AND x.aggregate_type = outbox_events.aggregate_type
                                          AND x.aggregate_id = outbox_events.aggregate_id), 0)
            FROM outbox_events y
            WHERE y.organization_id = outbox_events.organization_id AND y.aggregate_type = outbox_events.aggregate_type
              AND y.aggregate_id = outbox_events.aggregate_id AND y.aggregate_seq IS NULL
              AND (COALESCE(y.seq, 0), y.created_at, y.id) <= (COALESCE(outbox_events.seq, 0), outbox_events.created_at, outbox_events.id))
        WHERE aggregate_seq IS NULL
    """)


def _create(have):
    insp = sa.inspect(op.get_bind())
    if "aggregate_seq" not in {c["name"] for c in insp.get_columns("outbox_events")}:
        op.add_column("outbox_events", sa.Column("aggregate_seq", sa.BigInteger, nullable=True))
    if _pg():
        op.execute("SELECT set_config('app.rls_system', 'on', true)")      # FORCE RLS applies to the owner: backfill in system scope
    _backfill_aggregate_seq()
    if "uq_outbox_aggregate_seq" not in {u["name"] for u in insp.get_unique_constraints("outbox_events")} and _pg():
        op.create_unique_constraint("uq_outbox_aggregate_seq", "outbox_events",
                                    ["organization_id", "aggregate_type", "aggregate_id", "aggregate_seq"])
    if "consumer_aggregate_cursors" not in have:
        op.create_table(
            "consumer_aggregate_cursors",
            sa.Column("consumer_name", sa.String(80), primary_key=True),
            sa.Column("organization_id", sa.Integer, sa.ForeignKey("companies.id", ondelete="RESTRICT"), primary_key=True),
            sa.Column("aggregate_type", sa.String(80), primary_key=True),
            sa.Column("aggregate_id", sa.String(80), primary_key=True),
            sa.Column("last_seq", sa.BigInteger, nullable=False, server_default="0"),
            sa.Column("updated_at", _ts(), nullable=False))
    if "processed_events" not in have:
        op.create_table(
            "processed_events",
            sa.Column("consumer_name", sa.String(80), primary_key=True),
            sa.Column("event_id", sa.String(36), primary_key=True),
            sa.Column("organization_id", sa.Integer, sa.ForeignKey("companies.id", ondelete="RESTRICT"), nullable=False),
            sa.Column("event_type", sa.String(120), nullable=False),
            sa.Column("processed_at", _ts(), nullable=False))
        op.create_index("ix_processed_events_organization_id", "processed_events", ["organization_id"])
    if "outbox_requeue_events" not in have:
        op.create_table(
            "outbox_requeue_events",
            sa.Column("id", sa.Integer, primary_key=True, autoincrement=True),
            sa.Column("outbox_event_id", sa.String(36), nullable=True),
            sa.Column("organization_id", sa.Integer, nullable=True),
            sa.Column("actor_user_id", sa.Integer, sa.ForeignKey("users.id"), nullable=True),
            sa.Column("actor_role", sa.String(30), nullable=False),
            sa.Column("outcome", sa.String(10), nullable=False),
            sa.Column("reason", sa.String(500), nullable=False, server_default=""),
            sa.Column("previous_attempts", sa.Integer, nullable=True),
            sa.Column("previous_last_error", sa.String(200), nullable=True),
            sa.Column("idempotency_key", sa.String(200), nullable=True),
            sa.Column("request_hash", sa.String(64), nullable=True),
            sa.Column("correlation_id", sa.String(100), nullable=True),
            sa.Column("created_at", _ts(), nullable=False),
            sa.CheckConstraint("outcome IN ('applied','denied','failed')", name="ck_outbox_requeue_events_outcome"),
            sa.UniqueConstraint("actor_user_id", "idempotency_key", name="uq_outbox_requeue_actor_key"))
        op.create_index("ix_outbox_requeue_events_outbox_event_id", "outbox_requeue_events", ["outbox_event_id"])


def _function_exists(name):
    return op.get_bind().execute(sa.text("SELECT to_regprocedure(:n) IS NOT NULL"), {"n": f"{name}()"}).scalar()


def _pg_security(have):
    op.execute("""
        CREATE OR REPLACE FUNCTION event_inbox_append_only() RETURNS trigger AS $$
        BEGIN RAISE EXCEPTION '% is append-only (% rejected)', TG_TABLE_NAME, TG_OP; END;
        $$ LANGUAGE plpgsql
    """)
    using = f"{_SYS} OR organization_id = {_ORG}::integer"
    for table in TENANT_TABLES:
        op.execute(f"ALTER TABLE {table} ENABLE ROW LEVEL SECURITY")
        op.execute(f"ALTER TABLE {table} FORCE ROW LEVEL SECURITY")
        op.execute(f"DROP POLICY IF EXISTS tenant_isolation ON {table}")
        op.execute(f"CREATE POLICY tenant_isolation ON {table} USING ({using}) WITH CHECK ({using})")
    for table, fn in APPEND_ONLY_NEW.items():
        op.execute(f"DROP TRIGGER IF EXISTS trg_{table}_append_only ON {table}")
        op.execute(f"CREATE TRIGGER trg_{table}_append_only BEFORE UPDATE OR DELETE ON {table} "
                   f"FOR EACH ROW EXECUTE FUNCTION {fn}()")
        op.execute(f"DROP TRIGGER IF EXISTS trg_{table}_no_truncate ON {table}")
        op.execute(f"CREATE TRIGGER trg_{table}_no_truncate BEFORE TRUNCATE ON {table} "
                   f"FOR EACH STATEMENT EXECUTE FUNCTION {fn}()")
    for table, fn in TRUNCATE_GUARDS.items():
        if table in have and _function_exists(fn):
            op.execute(f"DROP TRIGGER IF EXISTS trg_{table}_no_truncate ON {table}")
            op.execute(f"CREATE TRIGGER trg_{table}_no_truncate BEFORE TRUNCATE ON {table} "
                       f"FOR EACH STATEMENT EXECUTE FUNCTION {fn}()")
    op.execute("CREATE INDEX IF NOT EXISTS ix_outbox_dead_letter_aggregate ON outbox_events "
               "(organization_id, aggregate_type, aggregate_id) WHERE published_at IS NULL AND dead_lettered_at IS NOT NULL")
    for table, text in COMMENTS.items():
        op.execute(f"COMMENT ON TABLE {table} IS '{text}'")


def upgrade():
    _create(_have())
    if _pg():
        _pg_security(_have())


def _archive_name(base, have):
    name, n = f"{base}__0050_archive", 1
    while name in have:
        n += 1
        name = f"{base}__0050_archive_{n}"
    return name


def downgrade():
    bind = op.get_bind()
    pg = _pg()
    have = _have()
    if pg:
        op.execute("SELECT set_config('app.rls_system', 'on', true)")
        for table in TRUNCATE_GUARDS:
            if table in have:
                op.execute(f"DROP TRIGGER IF EXISTS trg_{table}_no_truncate ON {table}")
        op.execute("DROP INDEX IF EXISTS ix_outbox_dead_letter_aggregate")
        for table in NEW_TABLES:
            if table in have:
                op.execute(f"DROP TRIGGER IF EXISTS trg_{table}_append_only ON {table}")
                op.execute(f"DROP TRIGGER IF EXISTS trg_{table}_no_truncate ON {table}")
    for table in reversed(NEW_TABLES):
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
        op.execute("DROP FUNCTION IF EXISTS event_inbox_append_only()")
        op.execute("ALTER TABLE outbox_events DROP CONSTRAINT IF EXISTS uq_outbox_aggregate_seq")
    if "aggregate_seq" in {c["name"] for c in sa.inspect(bind).get_columns("outbox_events")}:
        op.drop_column("outbox_events", "aggregate_seq")
