"""Evidence export/import (sharing between developer machines / CI).

Trust rules: imported records are DATA.  Every record is schema-validated, path-checked (no absolute or
``..`` paths anywhere), repo-identity-checked and hash-checked.  A record only ever becomes usable
evidence if its HMAC (key: ``AURORA_TEST_EVIDENCE_KEY``) verifies; without a key, well-formed records
are stored as *informational* (state UNKNOWN, never reused).  A bad signature, wrong repository, or
unsafe path rejects the record outright.  The importer forces ``source = imported:<origin>`` and never
executes anything from a record.  Exported bundles contain only currently-VALID local records.
"""
from __future__ import annotations

import json
import os
import re
from pathlib import Path

from . import schema
from .validator import KEY_ENV, Context, evaluate

MAX_BUNDLE_BYTES = 32 * 1024 * 1024
BUNDLE_VERSION = 1


def export_bundle(ctx: Context, store, units, dest: str) -> dict:
    recs, skipped = [], 0
    for u in units:
        ev = evaluate(ctx, u, store.records_for(u["id"]))
        if ev["state"] == "VALID" and ev["record"]["source"] == "local":
            rec = dict(ev["record"])
            if ctx.key:
                rec["hmac"] = schema.sign(ctx.key, rec["record_hash"])
            recs.append(rec)
        else:
            skipped += 1
    Path(dest).write_text(json.dumps({"bundle_version": BUNDLE_VERSION, "repo_identity": ctx.identity, "signed": bool(ctx.key), "records": recs},
                                     indent=1, sort_keys=True), "utf-8", newline="\n")
    return {"exported": len(recs), "skipped_not_valid": skipped, "signed": bool(ctx.key)}


def import_bundle(ctx: Context, store, src: str, origin: str = "bundle") -> dict:
    origin = re.sub(r"[^A-Za-z0-9._-]", "_", origin)[:64] or "bundle"
    p = Path(src)
    if not p.is_file() or p.stat().st_size > MAX_BUNDLE_BYTES:
        return {"imported": 0, "informational": 0, "rejected": [{"record": "*", "why": "bundle missing or too large"}]}
    try:
        data = json.loads(p.read_text("utf-8"))
        recs = data["records"]
        assert isinstance(recs, list) and data.get("bundle_version") == BUNDLE_VERSION
    except (ValueError, KeyError, AssertionError, UnicodeDecodeError):
        return {"imported": 0, "informational": 0, "rejected": [{"record": "*", "why": "malformed bundle"}]}
    rejected, trusted, info = [], 0, 0
    for i, rec in enumerate(recs):
        label = rec.get("test_id", f"#{i}") if isinstance(rec, dict) else f"#{i}"
        errs = schema.validate(rec) if isinstance(rec, dict) else ["record is not an object"]
        if errs:
            rejected.append({"record": label, "why": errs[0]}); continue
        if rec["repo_identity"] != ctx.identity:
            rejected.append({"record": label, "why": "repo identity mismatch"}); continue
        if schema.record_hash(rec) != rec["record_hash"]:
            rejected.append({"record": label, "why": "record_hash mismatch"}); continue
        if rec.get("hmac") and ctx.key and not schema.verify_sig(ctx.key, rec):
            rejected.append({"record": label, "why": "bad HMAC"}); continue
        rec = dict(rec, source=f"imported:{origin}")
        verified = bool(ctx.key and rec.get("hmac"))
        store.add_record(rec, informational=not verified)
        trusted, info = trusted + verified, info + (not verified)
    note = None if ctx.key else f"{KEY_ENV} not set: records stored as informational (never reused)"
    return {"imported": trusted, "informational": info, "rejected": rejected, "note": note}
