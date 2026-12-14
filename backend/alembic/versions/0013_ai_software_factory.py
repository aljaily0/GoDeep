"""Add tenant-scoped AI Software Factory project and task tracking."""
from alembic import op
import sqlalchemy as sa

revision = "0013_ai_software_factory"
down_revision = "0012_tenant_query_indexes"
branch_labels = None
depends_on = None

def upgrade():
    bind = op.get_bind()
    inspector = sa.inspect(bind)
    tables = set(inspector.get_table_names())
    if "software_projects" not in tables:
        op.create_table(
        "software_projects",
        sa.Column("id", sa.Integer(), primary_key=True),
        sa.Column("company_id", sa.Integer(), sa.ForeignKey("companies.id", ondelete="CASCADE"), nullable=False, index=True),
        sa.Column("name", sa.String(200), nullable=False),
        sa.Column("objective", sa.Text(), nullable=False, server_default=""),
        sa.Column("status", sa.String(30), nullable=False, server_default="planning"),
        sa.Column("requirements_json", sa.Text(), nullable=False, server_default="[]"),
        sa.Column("created_by", sa.Integer(), sa.ForeignKey("users.id"), nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False),
    )
    inspector = sa.inspect(op.get_bind())
    if "ix_software_projects_company_status" not in {i["name"] for i in inspector.get_indexes("software_projects")}:
        op.create_index("ix_software_projects_company_status", "software_projects", ["company_id", "status"])
    if "software_tasks" not in set(inspector.get_table_names()):
        op.create_table(
        "software_tasks",
        sa.Column("id", sa.Integer(), primary_key=True),
        sa.Column("company_id", sa.Integer(), sa.ForeignKey("companies.id", ondelete="CASCADE"), nullable=False, index=True),
        sa.Column("project_id", sa.Integer(), sa.ForeignKey("software_projects.id", ondelete="CASCADE"), nullable=False, index=True),
        sa.Column("title", sa.String(240), nullable=False),
        sa.Column("description", sa.Text(), nullable=False, server_default=""),
        sa.Column("role", sa.String(40), nullable=False, server_default="backend"),
        sa.Column("status", sa.String(30), nullable=False, server_default="backlog"),
        sa.Column("created_by", sa.Integer(), sa.ForeignKey("users.id"), nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False),
    )
    inspector = sa.inspect(op.get_bind())
    if "ix_software_tasks_company_project_status" not in {i["name"] for i in inspector.get_indexes("software_tasks")}:
        op.create_index("ix_software_tasks_company_project_status", "software_tasks", ["company_id", "project_id", "status"])

def downgrade():
    op.drop_index("ix_software_tasks_company_project_status", table_name="software_tasks")
    op.drop_table("software_tasks")
    op.drop_index("ix_software_projects_company_status", table_name="software_projects")
    op.drop_table("software_projects")
