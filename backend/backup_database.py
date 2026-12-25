"""PostgreSQL backup, verification and restore using native client utilities.

Usage:
  python backup_database.py backup "$DATABASE_URL" ./backups/aurora.dump
  python backup_database.py verify ./backups/aurora.dump
  python backup_database.py restore "$DATABASE_URL" ./backups/aurora.dump

Encryption at rest (AES-256-GCM): set BACKUP_ENCRYPTION_KEY_FILE (or BACKUP_ENCRYPTION_KEY) to a 32-byte key
(64 hex characters or base64; the file may also hold 32 raw bytes). It is mandatory when ENVIRONMENT=production or
BACKUP_ENCRYPTION_REQUIRED=true. Every archive gets a "<archive>.sha256" sidecar, verified before a restore.
See docs/04-operations/backup/BACKUP_AND_RESTORE.md.
"""
from __future__ import annotations
import argparse
import base64
import contextlib
import hashlib
import os
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path
from cryptography.exceptions import InvalidTag
from cryptography.hazmat.primitives.ciphers import Cipher, algorithms, modes
from sqlalchemy.engine import make_url

# Encrypted archive layout: MAGIC (also the authenticated header) | 12-byte nonce | ciphertext | 16-byte GCM tag
_MAGIC = b"AURENC01"
_NONCE_BYTES, _TAG_BYTES, _CHUNK = 12, 16, 1024 * 1024


def _flag(name: str) -> bool:
    return os.getenv(name, "").strip().lower() in {"1", "true", "yes"}


def _encryption_required() -> bool:
    return os.getenv("ENVIRONMENT", "").strip().lower() == "production" or _flag("BACKUP_ENCRYPTION_REQUIRED")


def _load_key() -> bytes | None:
    """The configured 256-bit key, or None when no key is configured. A configured but unusable key is an error."""
    key_file = os.getenv("BACKUP_ENCRYPTION_KEY_FILE", "").strip()
    if key_file:
        raw = Path(key_file).read_bytes()
        if len(raw) == 32:
            return raw
        text = raw.decode("ascii", errors="replace").strip()
    else:
        text = os.getenv("BACKUP_ENCRYPTION_KEY", "").strip()
        if not text:
            return None
    try:
        key = bytes.fromhex(text) if len(text) == 64 else base64.b64decode(text, validate=True)
    except ValueError:
        key = b""
    if len(key) != 32:
        raise ValueError("Backup encryption key must be 32 bytes (64 hex characters or base64)")
    return key


def _encrypt(source: Path, target: Path, key: bytes) -> None:
    nonce = os.urandom(_NONCE_BYTES)
    encryptor = Cipher(algorithms.AES(key), modes.GCM(nonce)).encryptor()
    encryptor.authenticate_additional_data(_MAGIC)
    partial = target.with_name(target.name + ".partial")
    try:
        with source.open("rb") as plain, partial.open("xb") as out:
            out.write(_MAGIC + nonce)
            while chunk := plain.read(_CHUNK):
                out.write(encryptor.update(chunk))
            out.write(encryptor.finalize() + encryptor.tag)
        os.replace(partial, target)
    finally:
        partial.unlink(missing_ok=True)


def _decrypt(source: Path, target: Path, key: bytes) -> None:
    remaining = source.stat().st_size - len(_MAGIC) - _NONCE_BYTES - _TAG_BYTES
    if remaining < 0:
        raise RuntimeError("Encrypted backup is truncated")
    with source.open("rb") as stream, target.open("xb") as out:
        stream.seek(-_TAG_BYTES, os.SEEK_END)
        tag = stream.read(_TAG_BYTES)
        stream.seek(len(_MAGIC))
        decryptor = Cipher(algorithms.AES(key), modes.GCM(stream.read(_NONCE_BYTES), tag)).decryptor()
        decryptor.authenticate_additional_data(_MAGIC)
        while remaining:
            chunk = stream.read(min(_CHUNK, remaining))
            if not chunk:
                raise RuntimeError("Encrypted backup is truncated")
            remaining -= len(chunk)
            out.write(decryptor.update(chunk))
        try:
            out.write(decryptor.finalize())
        except InvalidTag:
            raise RuntimeError("Backup decryption failed: wrong key or tampered archive") from None


@contextlib.contextmanager
def _plaintext(archive: Path):
    """Yield a pg_restore-readable path. Encrypted archives are fully authenticated before anything reads them."""
    with archive.open("rb") as stream:
        encrypted = stream.read(len(_MAGIC)) == _MAGIC
    if not encrypted:
        if _encryption_required() and not _flag("BACKUP_ALLOW_PLAINTEXT_RESTORE"):
            raise RuntimeError("Refusing an unencrypted backup: encryption is required "
                               "(BACKUP_ALLOW_PLAINTEXT_RESTORE=true accepts a known pre-encryption archive)")
        yield archive
        return
    key = _load_key()
    if key is None:
        raise RuntimeError("Backup is encrypted: set BACKUP_ENCRYPTION_KEY_FILE or BACKUP_ENCRYPTION_KEY")
    with tempfile.TemporaryDirectory(prefix="aurora-restore-") as work:
        plain = Path(work) / "archive.dump"
        _decrypt(archive, plain, key)
        yield plain


def _sha256(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as stream:
        while chunk := stream.read(_CHUNK):
            digest.update(chunk)
    return digest.hexdigest()


def _checksum_path(archive: Path) -> Path:
    return archive.with_name(archive.name + ".sha256")


def _verify_checksum(archive: Path, *, required: bool) -> str:
    sidecar = _checksum_path(archive)
    if not sidecar.is_file():
        if required:
            raise RuntimeError(f"Checksum file is missing: {sidecar.name}")
        return "missing"
    expected = (sidecar.read_text(encoding="utf-8").split() or [""])[0].lower()
    if expected != _sha256(archive):
        raise RuntimeError(f"Checksum mismatch: {archive.name} is corrupted or was modified")
    return "ok"


def _connection_env(database_url: str) -> tuple[str, dict[str, str]]:
    url = make_url(database_url)
    if not url.drivername.startswith("postgresql"):
        raise ValueError("PostgreSQL DATABASE_URL is required")
    env = os.environ.copy()
    if url.password:
        env["PGPASSWORD"] = url.password
    env.setdefault("PGCONNECT_TIMEOUT", "10")  # an unreachable server fails instead of hanging the backup job
    # libpq (pg_dump/pg_restore --dbname) rejects the SQLAlchemy "postgresql+psycopg://" driver suffix: use the plain scheme.
    # NB: URL.set(password=None) is a no-op in SQLAlchemy 2 (None means "unchanged"), so rebuild the URL without a password:
    # it must not reach pg_dump's argv (visible in the process list); PGPASSWORD carries it instead.
    safe_url = url.__class__.create("postgresql", username=url.username, host=url.host, port=url.port,
                                    database=url.database, query=url.query).render_as_string(hide_password=False)
    return safe_url, env


def backup_database(database_url: str, destination: str | Path) -> Path:
    executable = shutil.which("pg_dump")
    if not executable:
        raise RuntimeError("pg_dump is required (install PostgreSQL client tools)")
    target = Path(destination).resolve()
    target.parent.mkdir(parents=True, exist_ok=True)
    if target.exists():
        raise FileExistsError(f"Backup already exists: {target}")
    key = _load_key()
    if key is None and _encryption_required():
        raise RuntimeError("Backup encryption is required: set BACKUP_ENCRYPTION_KEY_FILE or BACKUP_ENCRYPTION_KEY")
    safe_url, env = _connection_env(database_url)
    # With a key, pg_dump writes to private scratch space: plaintext never reaches the backup directory.
    with tempfile.TemporaryDirectory(prefix="aurora-backup-") as work:
        dump = Path(work) / "archive.dump" if key else target
        result = subprocess.run([executable, "--format=custom", "--no-owner",
            "--no-acl", "--file", str(dump), "--dbname", safe_url],
            env=env, capture_output=True, text=True)
        if result.returncode:
            dump.unlink(missing_ok=True)
            raise RuntimeError(result.stderr.strip() or "pg_dump failed")
        if key:
            _encrypt(dump, target, key)
    _checksum_path(target).write_text(f"{_sha256(target)}  {target.name}\n", encoding="utf-8")
    return target


def verify_backup(path: str | Path) -> dict[str, int | str]:
    executable = shutil.which("pg_restore")
    if not executable:
        raise RuntimeError("pg_restore is required (install PostgreSQL client tools)")
    source = Path(path).resolve()
    if not source.is_file():
        raise FileNotFoundError(source)
    checksum = _verify_checksum(source, required=False)
    with _plaintext(source) as plain:
        result = subprocess.run([executable, "--list", str(plain)],
                                capture_output=True, text=True)
        encrypted = plain != source
    if result.returncode:
        raise RuntimeError(result.stderr.strip() or "pg_restore archive verification failed")
    return {"status": "ok", "size_bytes": source.stat().st_size, "checksum": checksum, "encrypted": encrypted,
            "toc_entries": sum(1 for line in result.stdout.splitlines() if line.strip() and not line.startswith(";"))}


def restore_backup(database_url: str, source: str | Path) -> None:
    executable = shutil.which("pg_restore")
    if not executable:
        raise RuntimeError("pg_restore is required (install PostgreSQL client tools)")
    archive = Path(source).resolve()
    if not archive.is_file():
        raise FileNotFoundError(archive)
    _verify_checksum(archive, required=True)
    safe_url, env = _connection_env(database_url)
    with _plaintext(archive) as plain:
        result = subprocess.run([executable, "--exit-on-error", "--no-owner",
            "--no-acl", "--dbname", safe_url, str(plain)],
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
