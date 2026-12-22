"""Evidence record schema, canonical hashing, HMAC and a tiny JSON-Schema subset validator.

The authoritative schema lives in ``.aurora/testing/evidence-schema.json`` (inside the
engine's own repository).  ``validate`` implements only what that file uses:
type, required, enum, properties, items, pattern, minimum, additionalProperties.
"""
from __future__ import annotations

import hashlib
import hmac
import json
import re
from pathlib import Path, PurePosixPath

SCHEMA_VERSION = 1
SCHEMA_FILE = Path(__file__).resolve().parents[3] / ".aurora" / "testing" / "evidence-schema.json"
RESULTS = ("PASSED", "FAILED", "ERROR", "SKIPPED_ALL", "BLOCKED")
STATES = ("VALID", "INVALIDATED", "EXPIRED", "BLOCKED", "FAILED", "UNKNOWN")
# Fields excluded from record_hash: derived (state), the hash itself, the signature,
# and `source` (the importer overwrites it, so it must not be attacker-controlled input to trust).
HASH_EXCLUDED = ("state", "record_hash", "hmac", "source")
_TYPES = {"string": str, "integer": int, "boolean": bool, "object": dict, "array": list}


def canonical(obj) -> bytes:
    return json.dumps(obj, sort_keys=True, separators=(",", ":"), ensure_ascii=True).encode()


def sha256_bytes(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def sha256_obj(obj) -> str:
    return sha256_bytes(canonical(obj))


def record_hash(rec: dict) -> str:
    return sha256_obj({k: v for k, v in rec.items() if k not in HASH_EXCLUDED})


def sign(key: str, rhash: str) -> str:
    return hmac.new(key.encode(), rhash.encode(), hashlib.sha256).hexdigest()


def verify_sig(key: str, rec: dict) -> bool:
    sig = rec.get("hmac")
    return isinstance(sig, str) and hmac.compare_digest(sig, sign(key, record_hash(rec)))


def safe_rel_path(p) -> bool:
    """True for a relative POSIX path with no traversal, drive letters, or NULs."""
    if not isinstance(p, str) or not p or "\x00" in p or "\\" in p or re.match(r"^[A-Za-z]:", p):
        return False
    pp = PurePosixPath(p)
    return not pp.is_absolute() and ".." not in pp.parts


def record_paths(rec: dict) -> list:
    out = [rec.get("test_path")]
    for k in ("deps", "config_files", "dependency_files"):
        v = rec.get(k)
        out += list(v) if isinstance(v, dict) else []
    return out


def _check(val, sch, path, errs):
    t = sch.get("type")
    if t:
        py = _TYPES[t]
        if not isinstance(val, py) or (t == "integer" and isinstance(val, bool)):
            errs.append(f"{path}: expected {t}")
            return
    if "enum" in sch and val not in sch["enum"]:
        errs.append(f"{path}: not in enum")
    if "pattern" in sch and isinstance(val, str) and not re.search(sch["pattern"], val):
        errs.append(f"{path}: pattern mismatch")
    if "minimum" in sch and isinstance(val, int) and val < sch["minimum"]:
        errs.append(f"{path}: below minimum")
    if isinstance(val, dict):
        for r in sch.get("required", []):
            if r not in val:
                errs.append(f"{path}.{r}: required")
        props = sch.get("properties", {})
        for k, v in val.items():
            if k in props:
                _check(v, props[k], f"{path}.{k}", errs)
            elif sch.get("additionalProperties") is False:
                errs.append(f"{path}.{k}: unexpected property")
            elif isinstance(sch.get("additionalProperties"), dict):
                _check(v, sch["additionalProperties"], f"{path}.{k}", errs)
    if isinstance(val, list) and "items" in sch:
        for i, v in enumerate(val):
            _check(v, sch["items"], f"{path}[{i}]", errs)


def validate(rec) -> list:
    """Return a list of schema violations (empty == valid)."""
    errs: list = []
    try:
        sch = json.loads(SCHEMA_FILE.read_text("utf-8"))
    except (OSError, ValueError) as e:
        return [f"schema file unreadable: {e}"]
    _check(rec, sch, "$", errs)
    if not errs and rec.get("schema_version") != SCHEMA_VERSION:
        errs.append("$.schema_version: unsupported")
    if not errs:
        errs += [f"unsafe path in record: {p!r}" for p in record_paths(rec) if not safe_rel_path(p)]
    return errs
