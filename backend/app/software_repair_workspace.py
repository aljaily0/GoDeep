"""Safe staging for bounded repair attempts; no code execution or model calls."""
from __future__ import annotations
import hashlib
import json
import os
import shutil
from pathlib import Path
from typing import Any

MAX_FILES = 200
MAX_FILE_BYTES = 1_000_000
MAX_TOTAL_BYTES = 5_000_000
ALLOWED_TOP_LEVEL = {"generated", "task_bundle.json", "WORK_PACKAGE.md", "worker_result.json", "test_result.json"}


def _sha256(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as stream:
        for chunk in iter(lambda: stream.read(65536), b""):
            digest.update(chunk)
    return digest.hexdigest()


def stage_repair_attempt(source_root: str | Path, attempts_root: str | Path, *, run_id: int, attempt: int) -> dict[str, Any]:
    """Copy a strict allowlist into a fresh attempt directory and write a hash manifest.

    Symlinks, path escapes, oversized files, and excessive file counts are rejected.
    The source workspace is never modified. Staging does not execute code or perform
    repairs; an explicitly provisioned repair adapter must consume the staged copy.
    """
    if isinstance(run_id, bool) or not isinstance(run_id, int) or run_id < 1:
        raise ValueError("run_id must be a positive integer")
    if isinstance(attempt, bool) or not isinstance(attempt, int) or not 1 <= attempt <= 5:
        raise ValueError("attempt must be between 1 and 5")
    source = Path(source_root).resolve(strict=True)
    destination_root = Path(attempts_root).expanduser().resolve()
    destination_root.mkdir(parents=True, exist_ok=True)
    destination = destination_root / f"run-{run_id}" / f"attempt-{attempt}"
    if destination.exists():
        raise FileExistsError("repair attempt workspace already exists")
    destination.parent.mkdir(parents=True, exist_ok=True)
    files: list[dict[str, Any]] = []
    total_bytes = 0
    try:
        for entry in sorted(source.rglob("*")):
            rel = entry.relative_to(source)
            if rel.parts[0] not in ALLOWED_TOP_LEVEL:
                continue
            if entry.is_symlink():
                raise ValueError(f"symlink is not allowed: {rel.as_posix()}")
            if entry.is_dir():
                continue
            if not entry.is_file():
                raise ValueError(f"non-regular file is not allowed: {rel.as_posix()}")
            if len(files) >= MAX_FILES:
                raise ValueError("repair workspace exceeds file-count limit")
            size = entry.stat().st_size
            if size > MAX_FILE_BYTES:
                raise ValueError(f"file exceeds size limit: {rel.as_posix()}")
            total_bytes += size
            if total_bytes > MAX_TOTAL_BYTES:
                raise ValueError("repair workspace exceeds total-size limit")
            target = destination / rel
            target.parent.mkdir(parents=True, exist_ok=True)
            shutil.copyfile(entry, target, follow_symlinks=False)
            os.chmod(target, 0o600)
            files.append({"path": rel.as_posix(), "size_bytes": size, "sha256": _sha256(target)})
        if not files:
            raise ValueError("no allowlisted files found to stage")
        manifest = {"run_id": run_id, "attempt": attempt, "source_modified": False,
                    "code_executed": False, "repair_performed": False,
                    "files": files, "total_bytes": total_bytes}
        (destination / "repair_manifest.json").write_text(json.dumps(manifest, indent=2), encoding="utf-8")
        return {"workspace_path": str(destination), "manifest": manifest,
                "status": "staged_waiting_for_repair_adapter"}
    except Exception:
        shutil.rmtree(destination, ignore_errors=True)
        raise
