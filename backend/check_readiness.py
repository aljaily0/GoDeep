"""Pre-start checks for application dependencies, settings, and Alembic history."""
from __future__ import annotations

import importlib
import sys
from pathlib import Path

from alembic.config import Config
from alembic.script import ScriptDirectory

REQUIRED_MODULES = (
    "fastapi",
    "uvicorn",
    "sqlalchemy",
    "pydantic_settings",
    "pwdlib",
    "jwt",
    "alembic",
    "email_validator",
)


def main() -> int:
    backend_dir = Path(__file__).resolve().parent
    failures: list[str] = []

    for module in REQUIRED_MODULES:
        try:
            importlib.import_module(module)
        except Exception as exc:  # report the missing/broken dependency clearly
            failures.append(f"Python dependency '{module}' is unavailable: {exc}")

    try:
        from app.config import settings, validate_production_settings
        from app.database_url import normalize_database_url

        normalized_url = normalize_database_url(settings.database_url)
        validate_production_settings(settings)
        if normalized_url.startswith(("postgresql://", "postgres://", "postgresql+psycopg://")):
            try:
                importlib.import_module("psycopg")
            except Exception as exc:
                failures.append(
                    "PostgreSQL URL configured but psycopg is unavailable; install "
                    f"requirements.txt (psycopg 3 is included in the base requirements) ({exc})"
                )
    except Exception as exc:
        failures.append(f"Application settings validation failed: {exc}")

    try:
        config = Config(str(backend_dir / "alembic.ini"))
        config.set_main_option("script_location", str(backend_dir / "alembic"))
        scripts = ScriptDirectory.from_config(config)
        heads = scripts.get_heads()
        if len(heads) != 1:
            failures.append(f"Alembic must have exactly one head; found: {heads}")
        revisions = list(scripts.walk_revisions())
        known = {revision.revision for revision in revisions}
        if not revisions:
            failures.append("No Alembic migrations were found")
        for revision in revisions:
            parents = revision.down_revision
            if parents is None:
                continue
            parent_ids = parents if isinstance(parents, tuple) else (parents,)
            for parent in parent_ids:
                if parent not in known:
                    failures.append(
                        f"Migration {revision.revision} has unresolved parent {parent}"
                    )
    except Exception as exc:
        failures.append(f"Alembic history validation failed: {exc}")

    if failures:
        print("Readiness check FAILED:", file=sys.stderr)
        for failure in failures:
            print(f" - {failure}", file=sys.stderr)
        return 1

    print("Readiness check passed.")
    print("Alembic head:", heads[0])
    print("Migrations discovered:", len(revisions))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
