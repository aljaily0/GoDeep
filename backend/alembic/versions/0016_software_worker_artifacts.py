"""Persist worker result metadata and generated artifact location."""
from alembic import op
import sqlalchemy as sa

revision = "0016_software_worker_artifacts"
down_revision = "0015_software_task_runs"
branch_labels = None
depends_on = None

def upgrade():
    columns = {c["name"] for c in sa.inspect(op.get_bind()).get_columns("software_task_runs")}
    if "result_json" not in columns:
        op.add_column("software_task_runs", sa.Column("result_json", sa.Text(), nullable=False, server_default="{}"))
    if "artifact_path" not in columns:
        op.add_column("software_task_runs", sa.Column("artifact_path", sa.String(length=1000), nullable=False, server_default=""))

def downgrade():
    op.drop_column("software_task_runs", "artifact_path")
    op.drop_column("software_task_runs", "result_json")
