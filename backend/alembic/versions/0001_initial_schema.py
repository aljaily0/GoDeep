"""Create initial schema and add fields missing from early MVP databases."""
from alembic import op
from sqlalchemy import inspect, Column, Boolean, DateTime, ForeignKey
from app.db import Base
from app import models  # noqa: F401
revision = "0001_initial_schema"
down_revision = None
branch_labels = None
depends_on = None

def upgrade():
    bind = op.get_bind()
    Base.metadata.create_all(bind=bind)
    # create_all intentionally does not alter existing tables; bring forward early MVP DBs.
    inspector = inspect(bind)
    tables = set(inspector.get_table_names())
    additions = {
        "departments": [Column("is_active", Boolean(), nullable=False, server_default="1")],
        "agents": [Column("department_id", __import__("sqlalchemy").Integer(), ForeignKey("departments.id"), nullable=True)],
        "tasks": [
            Column("assigned_to", __import__("sqlalchemy").Integer(), ForeignKey("users.id"), nullable=True),
            Column("due_at", DateTime(timezone=True), nullable=True),
            Column("updated_at", DateTime(timezone=True), nullable=True),
        ],
    }
    for table, columns in additions.items():
        if table not in tables:
            continue
        existing = {col["name"] for col in inspect(bind).get_columns(table)}
        for col in columns:
            if col.name not in existing:
                op.add_column(table, col)

def downgrade():
    # Never drop every application table implicitly: this migration may run against
    # a database that already contains customer/business data. Use a reviewed,
    # explicit migration and a verified backup before any destructive rollback.
    raise RuntimeError("Destructive downgrade blocked to protect business data; restore a verified backup or write an explicit rollback migration.")
