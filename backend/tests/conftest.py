"""Shared PostgreSQL test fixtures.

Set TEST_DATABASE_URL to a disposable PostgreSQL server (any database on it; a fresh scratch database is
created, migrated to Alembic head and dropped at session end). Never point it at real data.
"""
import os
import secrets
import subprocess
import sys
from pathlib import Path

import pytest
from sqlalchemy import create_engine, text
from sqlalchemy.engine import make_url

BACKEND_DIR = Path(__file__).resolve().parents[1]


def run_alembic(url: str, *args: str) -> subprocess.CompletedProcess:
    env = os.environ.copy()
    env["DATABASE_URL"] = url
    env.setdefault("ENVIRONMENT", "test")
    return subprocess.run([sys.executable, "-m", "alembic", *args], cwd=BACKEND_DIR, env=env,
                          capture_output=True, text=True, timeout=300)


def make_scratch_database(base_url: str):
    """Create a scratch DB on the server of base_url; return (url_string, drop_callable)."""
    base = make_url(base_url)
    name = "aurora_t_" + secrets.token_hex(6)
    admin = create_engine(base.set(database="postgres"), isolation_level="AUTOCOMMIT")
    with admin.connect() as conn:
        conn.execute(text(f'CREATE DATABASE "{name}"'))
    url = base.set(database=name)

    def drop():
        with admin.connect() as conn:
            conn.execute(text(f'DROP DATABASE IF EXISTS "{name}" WITH (FORCE)'))
        admin.dispose()

    return url.render_as_string(hide_password=False), drop


@pytest.fixture(scope="session")
def pg_migrated_url():
    """Scratch PostgreSQL database migrated to head via Alembic (skips when TEST_DATABASE_URL is unset)."""
    base_url = os.getenv("TEST_DATABASE_URL")
    if not base_url:
        pytest.skip("requires disposable PostgreSQL TEST_DATABASE_URL")
    url, drop = make_scratch_database(base_url)
    try:
        result = run_alembic(url, "upgrade", "head")
        assert result.returncode == 0, result.stdout + "\n" + result.stderr
        yield url
    finally:
        drop()


@pytest.fixture
def pg_engine(pg_migrated_url):
    """Engine on the migrated scratch DB; all tables are truncated before each test."""
    engine = create_engine(pg_migrated_url)
    with engine.begin() as conn:
        tables = [r[0] for r in conn.execute(text(
            "SELECT tablename FROM pg_tables WHERE schemaname='public' AND tablename <> 'alembic_version'"))]
        # append-only tables are TRUNCATE-protected (0023, 0050); lift those guards only for test cleanup, inside this transaction
        guarded = [r[0] for r in conn.execute(text(
            "SELECT DISTINCT c.relname FROM pg_trigger t JOIN pg_class c ON c.oid = t.tgrelid "
            "JOIN pg_namespace n ON n.oid = c.relnamespace WHERE NOT t.tgisinternal AND n.nspname = 'public'"))]
        for t in guarded:
            conn.execute(text(f'ALTER TABLE "{t}" DISABLE TRIGGER USER'))
        conn.execute(text("TRUNCATE " + ", ".join(f'"{t}"' for t in tables) + " RESTART IDENTITY CASCADE"))
        for t in guarded:
            conn.execute(text(f'ALTER TABLE "{t}" ENABLE TRIGGER USER'))
    yield engine
    engine.dispose()
