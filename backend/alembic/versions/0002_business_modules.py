"""Add CRM, projects, products, finance, knowledge, automation and execution tables."""
from alembic import op
from app.db import Base
from app import models  # noqa: F401

revision = "0002_business_modules"
down_revision = "0001_initial_schema"
branch_labels = None
depends_on = None

def upgrade():
    # Creates only missing tables; safe for PostgreSQL existing v0.2 databases.
    bind = op.get_bind()
    Base.metadata.create_all(bind=bind, checkfirst=True)

def downgrade():
    # Destructive downgrade intentionally omitted to avoid accidental business-data loss.
    pass
