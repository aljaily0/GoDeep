"""PostgreSQL-only DATABASE_URL normalization."""
from __future__ import annotations
from sqlalchemy.engine import make_url


class UnsupportedDatabaseURL(ValueError):
    """Raised when DATABASE_URL is not PostgreSQL."""


def normalize_database_url(value: str) -> str:
    raw = (value or "").strip()
    if not raw:
        raise UnsupportedDatabaseURL("DATABASE_URL must not be empty")
    if raw.startswith("postgres://"):
        raw = "postgresql+psycopg://" + raw[len("postgres://"):]
    elif raw.startswith("postgresql://"):
        raw = "postgresql+psycopg://" + raw[len("postgresql://"):]
    try:
        url = make_url(raw)
    except Exception as exc:
        raise UnsupportedDatabaseURL("DATABASE_URL is not a valid SQLAlchemy URL") from exc
    if url.drivername != "postgresql+psycopg":
        raise UnsupportedDatabaseURL("Only PostgreSQL with the psycopg 3 driver is supported")
    if not url.host or not url.database:
        raise UnsupportedDatabaseURL("PostgreSQL DATABASE_URL must specify a host and database")
    return url.render_as_string(hide_password=False)
