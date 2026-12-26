"""Engineering Execution persistence (AURORA Phase 4+5, see docs/01-architecture/ai-architecture/ENGINEERING_EXECUTION.md).

Adds ONE nullable column and nothing else (executions are `kernel_agent_executions` rows, artifacts are
`execution_artifacts`, verdicts are `verification_records`, history is `workflow_history_events`):

  * engineering_repositories.execution_profile   String(40) NULL   server-side execution profile id (a key of the kernel's
                                                                  PROFILES); NULL = governed execution is refused for the repository.

Existing RLS, constraints and rows are untouched (a fresh database already has the column because migrations 0001-0003 call
Base.metadata.create_all(); the upgrade only adds it when missing). Downgrade drops the column (the value is a
configuration choice, re-settable through the registration route; no business data is lost).
"""
import sqlalchemy as sa
from alembic import op

revision = "0046_engineering_execution"
down_revision = "0045_engineering_intelligence"
branch_labels = None
depends_on = None

TABLE = "engineering_repositories"
COLUMN = "execution_profile"


def _columns():
    inspector = sa.inspect(op.get_bind())
    if TABLE not in inspector.get_table_names():
        return None
    return {c["name"] for c in inspector.get_columns(TABLE)}


def upgrade():
    cols = _columns()
    if cols is not None and COLUMN not in cols:
        op.add_column(TABLE, sa.Column(COLUMN, sa.String(40), nullable=True))


def downgrade():
    cols = _columns()
    if cols is not None and COLUMN in cols:
        if op.get_bind().dialect.name == "postgresql":
            op.drop_column(TABLE, COLUMN)
        else:
            with op.batch_alter_table(TABLE) as batch:
                batch.drop_column(COLUMN)
