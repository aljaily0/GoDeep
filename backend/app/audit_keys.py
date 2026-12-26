"""Keyed (HMAC-SHA256) audit-chain hashing: key ring from settings, never logged (increment 6).

Environment (see docs/02-roadmap/increments/backend/AUDIT_INTEGRITY_INCREMENT_6.md):
  AUDIT_HMAC_KEY            current signing key (>= 32 chars in production); empty = new events stay legacy/unkeyed
  AUDIT_HMAC_KEY_ID         id of the current key, recorded per event (default "k1"); [A-Za-z0-9_.-]{1,32}
  AUDIT_HMAC_PREVIOUS_KEYS  "id1:key1,id2:key2" - retired keys, still accepted for VERIFICATION only
The key must live outside the database (secret manager / orchestrator secret). Key material never appears in
log messages, exceptions, metrics or API responses; only key ids do.
"""
from __future__ import annotations

import hashlib
import hmac
import re
from dataclasses import dataclass

HASH_ALG_HMAC = "hmac-sha256"
HASH_ALG_LEGACY = "sha256"          # reported name for rows whose hash_alg column is NULL
MIN_KEY_CHARS_PRODUCTION = 32
KEY_ID_RE = re.compile(r"^[A-Za-z0-9_.-]{1,32}$")


class AuditKeyConfigError(ValueError):
    """Invalid audit key configuration. Messages never contain key material."""


@dataclass(frozen=True)
class AuditKeyRing:
    current_id: str | None
    keys: dict          # key_id -> bytes (current + previous)

    def current(self) -> tuple[str, bytes] | None:
        return None if self.current_id is None else (self.current_id, self.keys[self.current_id])

    def get(self, key_id: str) -> bytes | None:
        return self.keys.get(key_id)

    def __repr__(self) -> str:      # never leak key bytes through repr/logging
        return f"AuditKeyRing(current_id={self.current_id!r}, key_ids={sorted(self.keys)!r})"


def parse_previous_keys(raw: str) -> dict:
    out: dict = {}
    for item in (raw or "").split(","):
        item = item.strip()
        if not item:
            continue
        key_id, sep, key = item.partition(":")
        key_id = key_id.strip()
        if not sep or not key or not KEY_ID_RE.match(key_id):
            raise AuditKeyConfigError("AUDIT_HMAC_PREVIOUS_KEYS entries must look like <key_id>:<key>")
        if key_id in out:
            raise AuditKeyConfigError(f"AUDIT_HMAC_PREVIOUS_KEYS repeats key id {key_id!r}")
        out[key_id] = key.encode("utf-8")
    return out


def build_keyring(key: str, key_id: str, previous: str) -> AuditKeyRing:
    keys = parse_previous_keys(previous)
    if not key:
        # no current key: new events are unkeyed, but previously keyed history stays verifiable
        return AuditKeyRing(None, keys)
    if not KEY_ID_RE.match(key_id or ""):
        raise AuditKeyConfigError("AUDIT_HMAC_KEY_ID must match [A-Za-z0-9_.-]{1,32}")
    if key_id in keys:
        raise AuditKeyConfigError("AUDIT_HMAC_KEY_ID must differ from every id in AUDIT_HMAC_PREVIOUS_KEYS")
    keys[key_id] = key.encode("utf-8")
    return AuditKeyRing(key_id, keys)


def get_keyring(config=None) -> AuditKeyRing:
    """Built from settings at call time (so tests/rotation via env + restart both work)."""
    if config is None:
        from app.config import settings as config
    return build_keyring(config.audit_hmac_key, config.audit_hmac_key_id, config.audit_hmac_previous_keys)


def hmac_hex(key: bytes, canonical: bytes) -> str:
    return hmac.new(key, canonical, hashlib.sha256).hexdigest()
