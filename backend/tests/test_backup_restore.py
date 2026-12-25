"""Encryption, checksum and retention behaviour of the backup job. Real files and real AES-GCM; only the PostgreSQL
client binaries (which / subprocess.run) are replaced. The real dump/restore is evidenced in
docs/04-operations/backup/BACKUP_AND_RESTORE.md."""
import hashlib
import os
import sys
import time
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import backup_database as bd  # noqa: E402
import scheduled_backup as sb  # noqa: E402

PAYLOAD = b"PGDMP-test-payload " * 100_000  # larger than one cipher chunk
URL = "postgresql://u:pw@h/db"


@pytest.fixture
def client(monkeypatch):
    """Fake pg_dump writes PAYLOAD; fake pg_restore records what it was given."""
    seen = []

    def run(cmd, **kw):
        if "--file" in cmd:
            Path(cmd[cmd.index("--file") + 1]).write_bytes(PAYLOAD)
        else:
            seen.append(Path(cmd[-1]).read_bytes())
        return type("R", (), {"returncode": 0, "stderr": "", "stdout": "1; entry\n"})()

    for name in ("BACKUP_ENCRYPTION_KEY", "BACKUP_ENCRYPTION_KEY_FILE", "BACKUP_ENCRYPTION_REQUIRED",
                 "BACKUP_ALLOW_PLAINTEXT_RESTORE", "ENVIRONMENT"):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setattr(bd.shutil, "which", lambda name: "/usr/bin/" + name)
    monkeypatch.setattr(bd.subprocess, "run", run)
    return seen


def test_encrypted_round_trip(tmp_path, monkeypatch, client):
    monkeypatch.setenv("ENVIRONMENT", "production")
    monkeypatch.setenv("BACKUP_ENCRYPTION_KEY", "11" * 32)
    archive = bd.backup_database(URL, tmp_path / "a.dump")
    raw = archive.read_bytes()
    assert raw.startswith(b"AURENC01") and b"PGDMP" not in raw
    assert sorted(p.name for p in tmp_path.iterdir()) == ["a.dump", "a.dump.sha256"]
    assert (tmp_path / "a.dump.sha256").read_text().split()[0] == hashlib.sha256(raw).hexdigest()
    assert bd.verify_backup(archive)["encrypted"] is True
    bd.restore_backup(URL, archive)
    assert client[-1] == PAYLOAD


def test_key_file_with_raw_bytes(tmp_path, monkeypatch, client):
    key = tmp_path / "key"
    key.write_bytes(os.urandom(32))
    monkeypatch.setenv("BACKUP_ENCRYPTION_KEY_FILE", str(key))
    bd.restore_backup(URL, bd.backup_database(URL, tmp_path / "a.dump"))
    assert client == [PAYLOAD]


@pytest.mark.parametrize("env", [{"ENVIRONMENT": "production"}, {"BACKUP_ENCRYPTION_REQUIRED": "true"},
                                 {"BACKUP_ENCRYPTION_KEY": "too-short"}, {"BACKUP_ENCRYPTION_KEY_FILE": "/no/key"}])
def test_missing_or_unusable_key_fails_closed(tmp_path, monkeypatch, client, env):
    for name, value in env.items():
        monkeypatch.setenv(name, value)
    with pytest.raises((RuntimeError, ValueError, OSError)):
        bd.backup_database(URL, tmp_path / "a.dump")
    assert not list(tmp_path.iterdir())


def test_wrong_key_tamper_and_missing_files_never_reach_pg_restore(tmp_path, monkeypatch, client):
    monkeypatch.setenv("BACKUP_ENCRYPTION_KEY", "11" * 32)
    archive = bd.backup_database(URL, tmp_path / "a.dump")
    monkeypatch.setenv("BACKUP_ENCRYPTION_KEY", "22" * 32)
    with pytest.raises(RuntimeError, match="wrong key or tampered"):
        bd.restore_backup(URL, archive)

    monkeypatch.setenv("BACKUP_ENCRYPTION_KEY", "11" * 32)
    data = bytearray(archive.read_bytes())
    data[1000] ^= 1
    archive.write_bytes(data)
    with pytest.raises(RuntimeError, match="Checksum mismatch"):
        bd.restore_backup(URL, archive)
    # an attacker who also rewrites the sidecar is still stopped by the GCM tag
    sidecar = tmp_path / "a.dump.sha256"
    sidecar.write_text(f"{hashlib.sha256(data).hexdigest()}  a.dump\n")
    with pytest.raises(RuntimeError, match="wrong key or tampered"):
        bd.restore_backup(URL, archive)
    sidecar.unlink()
    with pytest.raises(RuntimeError, match="Checksum file is missing"):
        bd.restore_backup(URL, archive)
    with pytest.raises(FileNotFoundError):
        bd.restore_backup(URL, tmp_path / "absent.dump")
    assert client == []


def test_plaintext_archive_is_refused_when_encryption_is_required(tmp_path, monkeypatch, client):
    archive = bd.backup_database(URL, tmp_path / "a.dump")
    monkeypatch.setenv("ENVIRONMENT", "production")
    with pytest.raises(RuntimeError, match="unencrypted"):
        bd.restore_backup(URL, archive)
    monkeypatch.setenv("BACKUP_ALLOW_PLAINTEXT_RESTORE", "true")
    bd.restore_backup(URL, archive)
    assert client == [PAYLOAD]


def test_retention_deletes_only_expired_scheduled_archives(tmp_path, monkeypatch, client):
    def aged(name, days):
        path = tmp_path / name
        path.write_bytes(b"x")
        stamp = time.time() - days * 86400
        os.utime(path, (stamp, stamp))

    for name in ("ai-business-os-old.dump", "ai-business-os-old.dump.sha256", "manual-old.dump", "notes-old.txt"):
        aged(name, 15)
    aged("ai-business-os-recent.dump", 13)
    aged("ai-business-os-recent.dump.sha256", 13)
    monkeypatch.setenv("DATABASE_URL", URL)
    monkeypatch.setenv("BACKUP_DIR", str(tmp_path))
    monkeypatch.setenv("BACKUP_RETENTION_DAYS", "14")
    new = sb.run_once().name
    assert sorted(p.name for p in tmp_path.iterdir()) == sorted([
        new, new + ".sha256", "ai-business-os-recent.dump", "ai-business-os-recent.dump.sha256",
        "manual-old.dump", "notes-old.txt"])
