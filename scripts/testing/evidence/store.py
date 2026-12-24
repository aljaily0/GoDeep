"""Persistent evidence store: ``<root>/.aurora-test-data/evidence.sqlite3`` (+ ``runs/<run_id>.json``).

Append-only in normal operation: records are never deleted; ``forget`` marks them superseded.
Corruption (bad sqlite file, failed integrity_check, unparsable record JSON) never yields a PASS:
a corrupt store is opened as ``CorruptStore`` (no records, no writes) and every unit becomes
UNKNOWN; ``rebuild`` renames the bad file aside (never deletes it).
"""
from __future__ import annotations

import json
import sqlite3
import time
from pathlib import Path

DATA_DIR = ".aurora-test-data"
DB_NAME = "evidence.sqlite3"

DDL = """
CREATE TABLE IF NOT EXISTS meta(key TEXT PRIMARY KEY, value TEXT);
CREATE TABLE IF NOT EXISTS hashcache2(path TEXT PRIMARY KEY, size INTEGER, mtime_ns INTEGER, ctime_ns INTEGER, ino INTEGER, sha TEXT);
CREATE TABLE IF NOT EXISTS evidence(id INTEGER PRIMARY KEY AUTOINCREMENT, test_id TEXT NOT NULL,
  record_hash TEXT NOT NULL, record_json TEXT NOT NULL, source TEXT NOT NULL,
  informational INTEGER NOT NULL DEFAULT 0, superseded INTEGER NOT NULL DEFAULT 0, created_at TEXT NOT NULL);
CREATE INDEX IF NOT EXISTS ev_test ON evidence(test_id);
"""


class StoreCorrupt(Exception):
    pass


class CorruptStore:
    corrupt = True

    def __init__(self, reason: str):
        self.reason = reason

    def get(self, *a): return None
    def put(self, *a): pass
    def records_for(self, test_id): return []
    def test_ids(self): return []
    def get_meta(self, key, default=None): return default
    def commit(self): pass
    def close(self): pass

    def __getattr__(self, name):
        raise StoreCorrupt(f"evidence store is corrupt ({self.reason}); run with --rebuild-store")


class Store:
    corrupt = False

    def __init__(self, root: Path):
        self.dir = Path(root) / DATA_DIR
        self.dir.mkdir(parents=True, exist_ok=True)
        (self.dir / "runs").mkdir(exist_ok=True)
        self.path = self.dir / DB_NAME
        self.db = None
        # Something on some Windows hosts (security/sync software) re-creates a just-deleted rollback journal as an
        # EMPTY DIRECTORY, which makes the store unusable. An empty directory is never valid SQLite state: remove it,
        # and keep the journal file persistent (PERSIST) so it is not deleted after every commit.
        journal = Path(str(self.path) + "-journal")
        if journal.is_dir():
            try:
                journal.rmdir()  # only succeeds when empty
            except OSError:
                pass
        try:
            self.db = sqlite3.connect(self.path, timeout=30)
            self.db.execute("PRAGMA journal_mode=PERSIST")
            self.db.executescript(DDL)
            ok = self.db.execute("PRAGMA integrity_check").fetchone()
            if not ok or ok[0] != "ok":
                raise StoreCorrupt(f"integrity_check: {ok}")
        except (sqlite3.DatabaseError, StoreCorrupt) as e:
            if self.db is not None:
                self.db.close()  # release the file handle so rebuild can rename it (Windows)
            raise StoreCorrupt(str(e)) from e

    # --- hash cache protocol (used by fingerprint.Hasher) ---
    def get(self, path, size, mtime_ns, ctime_ns=0, ino=0):
        r = self.db.execute("SELECT sha FROM hashcache2 WHERE path=? AND size=? AND mtime_ns=? AND ctime_ns=? AND ino=?",
                            (path, size, mtime_ns, ctime_ns, ino)).fetchone()
        return r[0] if r else None

    def put(self, path, size, mtime_ns, ctime_ns, ino, sha):
        try:
            self.db.execute("INSERT OR REPLACE INTO hashcache2 VALUES(?,?,?,?,?,?)", (path, size, mtime_ns, ctime_ns, ino, sha))
        except sqlite3.OperationalError:
            pass  # cache is only an optimisation (e.g. another process holds the write lock)

    # --- meta ---
    def get_meta(self, key, default=None):
        r = self.db.execute("SELECT value FROM meta WHERE key=?", (key,)).fetchone()
        return r[0] if r else default

    def set_meta(self, key, value):
        self.db.execute("INSERT OR REPLACE INTO meta VALUES(?,?)", (key, value))
        self.db.commit()

    # --- evidence ---
    def add_record(self, rec: dict, informational: bool = False):
        self.db.execute("INSERT INTO evidence(test_id,record_hash,record_json,source,informational,created_at) VALUES(?,?,?,?,?,?)",
                        (rec["test_id"], rec["record_hash"], json.dumps(rec, sort_keys=True), rec["source"], int(informational),
                         time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())))
        self.db.commit()

    def records_for(self, test_id: str) -> list:
        """Non-superseded records, newest first: [(informational, record-or-None)] (None = unparsable)."""
        out = []
        for rj, inf in self.db.execute("SELECT record_json, informational FROM evidence WHERE test_id=? AND superseded=0 ORDER BY id DESC", (test_id,)):
            try:
                rec = json.loads(rj)
                out.append((bool(inf), rec if isinstance(rec, dict) else None))
            except ValueError:
                out.append((bool(inf), None))
        return out

    def test_ids(self) -> list:
        return [r[0] for r in self.db.execute("SELECT DISTINCT test_id FROM evidence WHERE superseded=0 ORDER BY test_id")]

    def supersede(self, test_id: str) -> int:
        n = self.db.execute("UPDATE evidence SET superseded=1 WHERE test_id=? AND superseded=0", (test_id,)).rowcount
        self.db.commit()
        return n

    def write_run(self, run_id: str, payload: dict):
        (self.dir / "runs" / f"{run_id}.json").write_text(json.dumps(payload, indent=1, sort_keys=True), "utf-8", newline="\n")

    def commit(self):
        self.db.commit()

    def close(self):
        try:
            self.db.commit()
            self.db.close()
        except sqlite3.Error:
            pass


def open_store(root: Path, rebuild: bool = False):
    """Open the store; on corruption return a CorruptStore (or, with rebuild=True, rename the bad file aside)."""
    try:
        return Store(root)
    except StoreCorrupt as e:
        path = Path(root) / DATA_DIR / DB_NAME
        if rebuild:
            path.rename(path.with_name(f"{DB_NAME}.corrupt-{int(time.time())}"))
            return Store(root)
        return CorruptStore(str(e))
