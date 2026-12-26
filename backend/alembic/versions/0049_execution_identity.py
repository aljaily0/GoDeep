"""Execution identity on kernel_agent_executions (traceability only; see docs/01-architecture/platform-architecture/EXECUTION_IDENTITY_AND_TRACE_PROPAGATION.md).

Adds three NULLable columns (+ an index on the first), each only when missing (a fresh database already has the current models
from the create_all() baseline migrations):

  * workflow_instance_id  String(160)  the durable-workflow instance id ("eng:{task}:{execution}" analysis, "exe:{task}:{execution}"
                                       governed execution); NULL for inline agent runs and for rows that cannot be derived.
  * policy_version        String(40)   the policy version in force when the run was created (iam.v1 = CURRENT_POLICY_VERSION).
  * correlation_id        String(64)   the X-Correlation-ID of the request that created the run (workers re-bind it).

Backfill: ONLY rows whose instance id is fully derivable (engineering-intelligence / engineering-executor with a task id).
policy_version and correlation_id are never guessed for old rows. The table already has FORCE ROW LEVEL SECURITY with its
tenant policy; adding columns changes no policy. Downgrade drops the index and the columns (the data is derived/traceability
metadata: workflow_instance_id is re-derivable from agent_id/task_id/id, the other two are lost by design).
"""
import sqlalchemy as sa
from alembic import op

revision = "0049_execution_identity"
down_revision = "0048_ai_provider_controls"
branch_labels = None
depends_on = None

TABLE = "kernel_agent_executions"
INDEX = "ix_kernel_agent_executions_workflow_instance_id"
COLUMNS = (("workflow_instance_id", 160), ("policy_version", 40), ("correlation_id", 64))
PREFIX_BY_AGENT = {"engineering-intelligence": "eng", "engineering-executor": "exe"}


def backfill_workflow_instance_ids(bind) -> int:
    """Set workflow_instance_id for derivable rows only; returns the number of rows updated. Idempotent."""
    total = 0
    for agent_id, prefix in PREFIX_BY_AGENT.items():
        res = bind.execute(sa.text(
            f"UPDATE {TABLE} SET workflow_instance_id = '{prefix}:' || CAST(task_id AS VARCHAR(20)) || ':' || CAST(id AS VARCHAR(20)) "
            "WHERE agent_id = :agent AND task_id IS NOT NULL AND workflow_instance_id IS NULL"), {"agent": agent_id})
        total += res.rowcount or 0
    return total


def upgrade():
    bind = op.get_bind()
    insp = sa.inspect(bind)
    if TABLE not in insp.get_table_names():
        return
    have = {c["name"] for c in insp.get_columns(TABLE)}
    for name, size in COLUMNS:
        if name not in have:
            op.add_column(TABLE, sa.Column(name, sa.String(size), nullable=True))
    if INDEX not in {i["name"] for i in sa.inspect(bind).get_indexes(TABLE)}:
        op.create_index(INDEX, TABLE, ["workflow_instance_id"])
    if bind.dialect.name == "postgresql":
        op.execute("SELECT set_config('app.rls_system', 'on', true)")        # FORCE RLS: the backfill spans tenants
    backfill_workflow_instance_ids(bind)


def downgrade():
    bind = op.get_bind()
    insp = sa.inspect(bind)
    if TABLE not in insp.get_table_names():
        return
    if INDEX in {i["name"] for i in insp.get_indexes(TABLE)}:
        op.drop_index(INDEX, table_name=TABLE)
    have = {c["name"] for c in sa.inspect(bind).get_columns(TABLE)}
    for name, _size in reversed(COLUMNS):
        if name in have:
            op.drop_column(TABLE, name)
