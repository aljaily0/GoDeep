"""Shared /api/v1 contract helpers (Phase 6, increment 4): one Idempotency-Key check, one cursor vocabulary.

Behaviour is byte-identical to the per-router copies this module replaced:
  - missing header   -> 428 `idempotency_key_required`
  - malformed header -> 400 `idempotency_key_invalid`
Pagination keeps the opaque, URL-safe base64 cursors of `enterprise_core` (`encode_cursor`/`decode_cursor`, integer keyset)
and adds the composite (timestamp, uuid) keyset cursor used by the outbox dead-letter list.
"""
from __future__ import annotations

import base64
import json
import re
import uuid
from datetime import datetime

from fastapi import Header

from app.enterprise_core import decode_cursor, encode_cursor  # noqa: F401  (re-exported: the one integer cursor contract)
from app.problem import ProblemError

IDEMPOTENCY_KEY_RE = re.compile(r"^[A-Za-z0-9._:-]{8,200}$")
IDEMPOTENCY_HEADER = "Idempotency-Key"


def validate_idempotency_key(key: str | None) -> str:
    """Require a present, well-formed Idempotency-Key and return it."""
    if not key:
        raise ProblemError(428, "idempotency_key_required", "An Idempotency-Key header is required")
    return validate_optional_idempotency_key(key)


def validate_optional_idempotency_key(key: str) -> str:
    """Format check only (for endpoints where the header is optional but must be well-formed when sent)."""
    if not IDEMPOTENCY_KEY_RE.match(key):
        raise ProblemError(400, "idempotency_key_invalid", "Idempotency-Key must match [A-Za-z0-9._:-]{8,200}")
    return key


def idempotency_key_header(idempotency_key: str | None = Header(default=None, alias=IDEMPOTENCY_HEADER)) -> str:
    """FastAPI dependency form: `key: str = Depends(idempotency_key_header)`."""
    return validate_idempotency_key(idempotency_key)


def encode_time_cursor(created_at: datetime, event_id: str) -> str:
    raw = json.dumps({"c": created_at.isoformat(), "i": event_id}, separators=(",", ":")).encode()
    return base64.urlsafe_b64encode(raw).decode().rstrip("=")


def decode_time_cursor(cursor: str | None) -> tuple[datetime, str] | None:
    if not cursor:
        return None
    try:
        d = json.loads(base64.urlsafe_b64decode(cursor + "=" * (-len(cursor) % 4)))
        if set(d) != {"c", "i"} or not isinstance(d["c"], str) or not isinstance(d["i"], str):
            raise ValueError
        return datetime.fromisoformat(d["c"]), str(uuid.UUID(d["i"]))
    except (ValueError, TypeError, KeyError, json.JSONDecodeError):
        raise ProblemError(400, "invalid_cursor", "Cursor is malformed")


def decode_int_cursor_compat(cursor: str | None, *, max_value: int = 2**31 - 1) -> int | None:
    """Opaque integer cursor that also accepts the legacy raw-integer form (egress audit used `?cursor=123`)."""
    if not cursor:
        return None
    if cursor.isascii() and cursor.isdigit():
        value = int(cursor)
        if not 1 <= value <= max_value:
            raise ProblemError(400, "invalid_cursor", "Cursor is malformed")
        return value
    return decode_cursor(cursor)
