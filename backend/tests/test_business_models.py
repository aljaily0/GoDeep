from app.models import Base

def test_business_module_tables_are_registered():
    expected = {
        "customers", "projects", "products", "finance_entries",
        "knowledge_documents", "automation_rules", "agent_executions",
        "task_comments", "notifications",
    }
    assert expected.issubset(set(Base.metadata.tables))
