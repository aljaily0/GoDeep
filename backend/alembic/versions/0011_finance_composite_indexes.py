"""Add composite indexes for company-scoped finance queries."""
from alembic import op
import sqlalchemy as sa

revision = "0011_finance_composite_indexes"
down_revision = "0010_ownership_transfer_audit"
branch_labels = None
depends_on = None


def upgrade():
    bind = op.get_bind()
    indexes = {index.get("name") for index in sa.inspect(bind).get_indexes("finance_entries")}
    if "ix_finance_company_entry_date" not in indexes:
        op.create_index("ix_finance_company_entry_date", "finance_entries", ["company_id", "entry_date"])
    if "ix_finance_company_entry_type" not in indexes:
        op.create_index("ix_finance_company_entry_type", "finance_entries", ["company_id", "entry_type"])


def downgrade():
    bind = op.get_bind()
    indexes = {index.get("name") for index in sa.inspect(bind).get_indexes("finance_entries")}
    if "ix_finance_company_entry_type" in indexes:
        op.drop_index("ix_finance_company_entry_type", table_name="finance_entries")
    if "ix_finance_company_entry_date" in indexes:
        op.drop_index("ix_finance_company_entry_date", table_name="finance_entries")
