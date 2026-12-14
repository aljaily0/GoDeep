"""Structural checks for Alembic migration history; does not mutate a real database."""
from pathlib import Path

from alembic.config import Config
from alembic.script import ScriptDirectory


def _script_directory() -> ScriptDirectory:
    backend_dir = Path(__file__).resolve().parents[1]
    config = Config(str(backend_dir / "alembic.ini"))
    config.set_main_option("script_location", str(backend_dir / "alembic"))
    return ScriptDirectory.from_config(config)


def test_migration_history_has_one_head():
    scripts = _script_directory()
    assert len(scripts.get_heads()) == 1


def test_every_migration_has_resolvable_parent():
    scripts = _script_directory()
    revisions = list(scripts.walk_revisions())
    known = {revision.revision for revision in revisions}
    assert revisions, "No Alembic revisions found"
    for revision in revisions:
        parents = revision.down_revision
        if parents is None:
            continue
        parent_ids = parents if isinstance(parents, tuple) else (parents,)
        assert all(parent in known for parent in parent_ids), f"Unresolved parent for {revision.revision}"


def test_migration_revision_ids_are_unique():
    revisions = list(_script_directory().walk_revisions())
    ids = [revision.revision for revision in revisions]
    assert len(ids) == len(set(ids))


def test_fresh_postgresql_database_upgrades_to_head():
    """Fresh scratch PostgreSQL DB: upgrade to head, then 0022 downgrade/upgrade round trip."""
    import os
    import pytest
    from sqlalchemy import create_engine, text
    from tests.conftest import make_scratch_database, run_alembic

    base_url = os.getenv("TEST_DATABASE_URL")
    if not base_url:
        pytest.skip("requires disposable PostgreSQL TEST_DATABASE_URL")
    url, drop = make_scratch_database(base_url)
    try:
        for args in (("upgrade", "head"), ("downgrade", "0021_iam_sessions_mfa"), ("upgrade", "head")):
            result = run_alembic(url, *args)
            assert result.returncode == 0, " ".join(args) + "\n" + result.stdout + "\n" + result.stderr
        engine = create_engine(url)
        with engine.connect() as conn:
            assert conn.execute(text("SELECT to_regclass('public.enterprise_audit_events')")).scalar() is not None
        engine.dispose()
    finally:
        drop()
