"""PostgreSQL backup, verification and restore using native client utilities.

Usage:
  python backup_database.py backup "$DATABASE_URL" ./backups/aurora.dump
  python backup_database.py verify ./backups/aurora.dump
  python backup_database.py restore "$DATABASE_URL" ./backups/aurora.dump
"""
from __future__ import annotations
import argparse
import os
import shutil
import subprocess
import sys
from pathlib import Path
from sqlalchemy.engine import make_url


def _connection_env(database_url: str) -> tuple[str, dict[str, str]]:
    url = make_url(database_url)
    if not url.drivername.startswith("postgresql"):
        raise ValueError("PostgreSQL DATABASE_URL is required")
    env = os.environ.copy()
    if url.password:
        env["PGPASSWORD"] = url.password
    safe_url = url.set(password=None).render_as_string(hide_password=False)
    return safe_url, env


def backup_database(database_url: str, destination: str | Path) -> Path:
    executable = shutil.which("pg_dump")
    if not executable:
        raise RuntimeError("pg_dump is required (install PostgreSQL client tools)")
    target = Path(destination).resolve()
    target.parent.mkdir(parents=True, exist_ok=True)
    if target.exists():
        raise FileExistsError(f"Backup already exists: {target}")
    safe_url, env = _connection_env(database_url)
    result = subprocess.run([executable, "--format=custom", "--no-owner",
        "--no-acl", "--file", str(target), "--dbname", safe_url],
        env=env, capture_output=True, text=True)
    if result.returncode:
        target.unlink(missing_ok=True)
        raise RuntimeError(result.stderr.strip() or "pg_dump failed")
    return target


def verify_backup(path: str | Path) -> dict[str, int | str]:
    executable = shutil.which("pg_restore")
    if not executable:
        raise RuntimeError("pg_restore is required (install PostgreSQL client tools)")
    source = Path(path).resolve()
    if not source.is_file():
        raise FileNotFoundError(source)
    result = subprocess.run([executable, "--list", str(source)],
                            capture_output=True, text=True)
    if result.returncode:
        raise RuntimeError(result.stderr.strip() or "pg_restore archive verification failed")
    return {"status": "ok", "size_bytes": source.stat().st_size,
            "toc_entries": sum(1 for line in result.stdout.splitlines() if line.strip() and not line.startswith(";"))}


def restore_backup(database_url: str, source: str | Path) -> None:
    executable = shutil.which("pg_restore")
    if not executable:
        raise RuntimeError("pg_restore is required (install PostgreSQL client tools)")
    archive = Path(source).resolve()
    verify_backup(archive)
    safe_url, env = _connection_env(database_url)
    result = subprocess.run([executable, "--exit-on-error", "--no-owner",
        "--no-acl", "--dbname", safe_url, str(archive)],
        env=env, capture_output=True, text=True)
    if result.returncode:
        raise RuntimeError(result.stderr.strip() or "pg_restore failed")


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    sub = parser.add_subparsers(dest="command", required=True)
    backup = sub.add_parser("backup"); backup.add_argument("database_url"); backup.add_argument("destination")
    verify = sub.add_parser("verify"); verify.add_argument("archive")
    restore = sub.add_parser("restore"); restore.add_argument("database_url"); restore.add_argument("archive")
    args = parser.parse_args(argv)
    try:
        if args.command == "backup":
            print(f"Backup created: {backup_database(args.database_url, args.destination)}")
        elif args.command == "verify":
            print(verify_backup(args.archive))
        else:
            restore_backup(args.database_url, args.archive)
            print("Restore completed")
        return 0
    except (OSError, ValueError, RuntimeError) as exc:
        print(f"ERROR: {exc}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
