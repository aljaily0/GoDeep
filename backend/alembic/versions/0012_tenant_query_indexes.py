"""Add composite indexes for tenant-scoped CRM, product and finance filters."""
from alembic import op
import sqlalchemy as sa

revision = "0012_tenant_query_indexes"
down_revision = "0011_finance_composite_indexes"
branch_labels = None
depends_on = None

INDEXES = (
    ("customers", "ix_customers_company_stage", ["company_id", "stage"]),
    ("projects", "ix_projects_company_status", ["company_id", "status"]),
    ("products", "ix_products_company_status", ["company_id", "status"]),
    ("finance_entries", "ix_finance_company_currency_date", ["company_id", "currency", "entry_date"]),
)


def upgrade():
    bind = op.get_bind()
    inspector = sa.inspect(bind)
    for table_name, index_name, columns in INDEXES:
        existing = {index.get("name") for index in sa.inspect(bind).get_indexes(table_name)}
        if index_name not in existing:
            op.create_index(index_name, table_name, columns)


def downgrade():
    bind = op.get_bind()
    for table_name, index_name, _columns in reversed(INDEXES):
        existing = {index.get("name") for index in sa.inspect(bind).get_indexes(table_name)}
        if index_name in existing:
            op.drop_index(index_name, table_name=table_name)
