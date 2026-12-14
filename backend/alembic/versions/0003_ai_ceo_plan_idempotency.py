"""Add idempotency records for AI CEO plan approvals."""
from alembic import op
from app.db import Base
from app import models  # noqa: F401

revision = "0003_ai_ceo_plan_idempotency"
down_revision = "0002_business_modules"
branch_labels = None
depends_on = None

def upgrade():
    Base.metadata.create_all(bind=op.get_bind(), checkfirst=True)

def downgrade():
    # Keep approval history during downgrade to avoid deleting operational audit data.
    pass
