"""Ensure tenant query indexes are declared and represented in the schema."""
from app.db import Base
import app.models  # noqa: F401 - register all model tables


def test_company_scoped_filter_indexes_exist():
    expected = {
        "customers": "ix_customers_company_stage",
        "projects": "ix_projects_company_status",
        "products": "ix_products_company_status",
        "finance_entries": "ix_finance_company_currency_date",
    }
    for table_name, index_name in expected.items():
        table = Base.metadata.tables[table_name]
        assert index_name in {index.name for index in table.indexes}
