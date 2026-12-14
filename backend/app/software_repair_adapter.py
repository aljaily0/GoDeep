"""Apply a bounded, pre-approved repair payload inside a staged workspace.

This adapter does not call an AI model and does not execute code. A trusted upstream
repair provider must create the payload; tests must still be run separately through
software_test_runner (Docker-only) before quality acceptance.
"""
from __future__ import annotations
import hashlib
import json
import os
from pathlib import Path, PurePosixPath
from typing import Any, Mapping

MAX_ATTEMPT = 5
MAX_PATCH_FILES = 50
MAX_PATCH_BYTES = 1_000_000
ALLOWED_PREFIXES = ("generated/src/", "generated/tests/")


def _digest(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def apply_repair_payload(workspace_path: str | Path, payload: Mapping[str, Any], *, attempt: int) -> dict[str, Any]:
    """Apply complete-file replacements to an existing staged workspace.

    Payload format: {"changes": [{"path": "generated/src/x.py", "content": "..."}]}
    Paths must stay under generated/src or generated/tests. Existing symlinks and
    non-regular targets are rejected. A change is all-or-nothing: invalid payloads
    are rejected before writing any file.
    """
    if isinstance(attempt, bool) or not isinstance(attempt, int) or not 1 <= attempt <= MAX_ATTEMPT:
        raise ValueError("attempt must be between 1 and 5")
    root = Path(workspace_path).expanduser().resolve(strict=True)
    if not root.is_dir() or not (root / "repair_manifest.json").is_file():
        raise ValueError("workspace must be a staged repair workspace")
    changes = payload.get("changes") if isinstance(payload, Mapping) else None
    if not isinstance(changes, list) or not changes or len(changes) > MAX_PATCH_FILES:
        raise ValueError("payload must contain 1 to 50 changes")
    prepared: list[tuple[Path, str, bytes, str | None]] = []
    seen: set[str] = set()
    total = 0
    for change in changes:
        if not isinstance(change, Mapping) or not isinstance(change.get("path"), str) or not isinstance(change.get("content"), str):
            raise ValueError("each change requires string path and content")
        raw = change["path"]
        posix = PurePosixPath(raw)
        normalized = posix.as_posix()
        if posix.is_absolute() or ".." in posix.parts or "\\" in raw or normalized != raw:
            raise ValueError("unsafe patch path")
        if not any(raw.startswith(prefix) for prefix in ALLOWED_PREFIXES):
            raise ValueError("patch path is outside allowed source/test directories")
        if raw in seen:
            raise ValueError("duplicate patch path")
        seen.add(raw)
        target = root.joinpath(*posix.parts)
        # Resolve parent to prevent path escape; reject symlink components.
        parent = target.parent
        parent.mkdir(parents=True, exist_ok=True)
        resolved_parent = parent.resolve(strict=True)
        if not resolved_parent.is_relative_to(root):
            raise ValueError("patch path escapes workspace")
        cursor = root
        for part in posix.parts[:-1]:
            cursor = cursor / part
            if cursor.is_symlink():
                raise ValueError("symlink path components are not allowed")
        if target.is_symlink() or (target.exists() and not target.is_file()):
            raise ValueError("patch target must be a regular non-symlink file")
        data = change["content"].encode("utf-8")
        if len(data) > MAX_PATCH_BYTES:
            raise ValueError("patch file exceeds size limit")
        total += len(data)
        if total > MAX_PATCH_BYTES:
            raise ValueError("total patch payload exceeds size limit")
        before = _digest(target.read_bytes()) if target.exists() else None
        prepared.append((target, raw, data, before))

    results = []
    for target, raw, data, before in prepared:
        # exclusive temp file + atomic replace; workspace is a staged copy, not source.
        temp = target.with_name(target.name + ".repair-tmp")
        if temp.exists() or temp.is_symlink():
            raise ValueError("repair temporary file already exists")
        try:
            with temp.open("xb") as stream:
                stream.write(data)
            os.chmod(temp, 0o600)
            os.replace(temp, target)
        finally:
            if temp.exists():
                temp.unlink()
        results.append({"path": raw, "before_sha256": before, "after_sha256": _digest(data), "size_bytes": len(data)})

    report = {
        "attempt": attempt,
        "status": "patch_applied_pending_tests",
        "repair_performed": True,
        "code_executed": False,
        "tests_executed": False,
        "changes": results,
    }
    report_path = root / f"repair_attempt_{attempt}_result.json"
    if report_path.exists() or report_path.is_symlink():
        raise FileExistsError("repair attempt result already exists")
    report_path.write_text(json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8")
    return report
