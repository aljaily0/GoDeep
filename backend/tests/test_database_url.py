import pytest
from app.database_url import UnsupportedDatabaseURL, normalize_database_url


def test_postgres_alias_normalized_to_psycopg3():
    assert normalize_database_url("postgres://user:pass@db.example:5432/business") == (
        "postgresql+psycopg://user:pass@db.example:5432/business"
    )


def test_postgresql_url_normalized():
    assert normalize_database_url("postgresql://user@localhost/business") == (
        "postgresql+psycopg://user@localhost/business"
    )


@pytest.mark.parametrize("value", ["", "mysql://localhost/business",
                                  "sqlite:///./forbidden.db", "postgresql://localhost"])
def test_rejects_invalid_or_unsupported_urls(value):
    with pytest.raises(UnsupportedDatabaseURL):
        normalize_database_url(value)
