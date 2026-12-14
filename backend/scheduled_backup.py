"""Periodic PostgreSQL backups with verification, checksums and retention."""
from __future__ import annotations
import hashlib
import logging
import os
import signal
import time
from datetime import datetime, timezone
from pathlib import Path

from backup_database import backup_database, verify_backup

logging.basicConfig(level=os.getenv("LOG_LEVEL", "INFO"))
log = logging.getLogger("ai_business_os.backup")
stopping = False

def _stop(*_args):
    global stopping
    stopping = True

def run_once() -> Path:
    database_url = os.environ["DATABASE_URL"]
    directory = Path(os.getenv("BACKUP_DIR", "/backups"))
    directory.mkdir(parents=True, exist_ok=True)
    stamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
    archive = directory / f"ai-business-os-{stamp}.dump"
    backup_database(database_url, archive)
    verification = verify_backup(archive)
    digest = hashlib.sha256(archive.read_bytes()).hexdigest()
    archive.with_suffix(archive.suffix + ".sha256").write_text(
        f"{digest}  {archive.name}\\n", encoding="utf-8"
    )
    log.info("Backup verified: file=%s size_bytes=%s toc_entries=%s sha256=%s",
             archive.name, verification["size_bytes"], verification["toc_entries"], digest)
    retention = max(1, int(os.getenv("BACKUP_RETENTION_DAYS", "14")))
    cutoff = time.time() - retention * 86400
    for old in directory.glob("ai-business-os-*.dump"):
        if old.stat().st_mtime < cutoff:
            old.unlink(missing_ok=True)
            old.with_suffix(old.suffix + ".sha256").unlink(missing_ok=True)
            log.info("Expired backup removed: %s", old.name)
    return archive

def main():
    signal.signal(signal.SIGINT, _stop)
    signal.signal(signal.SIGTERM, _stop)
    interval = max(3600, int(os.getenv("BACKUP_INTERVAL_SECONDS", "86400")))
    while not stopping:
        try:
            run_once()
        except Exception:
            log.exception("Scheduled backup failed")
        for _ in range(interval):
            if stopping:
                break
            time.sleep(1)

if __name__ == "__main__":
    main()
