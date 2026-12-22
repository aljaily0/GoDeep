"""Effective classification for an outbound request (reuses retrieval.Classification / PiiRedactor, swe_scan)."""
from __future__ import annotations

from typing import Any, Iterable

from aurora.retrieval import Classification, PiiRedactor
from aurora.swe_scan import scan_line

_REDACTOR = PiiRedactor()


def coerce(value: Any) -> Classification:
    """Anything that is not a valid Classification is RESTRICTED (fail closed)."""
    try:
        if isinstance(value, str):
            return Classification[value.strip().upper()]
        return Classification(value)
    except (KeyError, ValueError, TypeError):
        return Classification.RESTRICTED


def has_secret_like(texts: Iterable[str]) -> bool:
    for t in texts:
        for line in t.splitlines() or [t]:
            if scan_line(line):
                return True
    return False


def pii_counts(texts: Iterable[str]) -> dict[str, int]:
    total: dict[str, int] = {}
    for t in texts:
        _, c = _REDACTOR.redact(t)
        for k, v in c.items():
            total[k] = total.get(k, 0) + v
    return total


def redact(text: str) -> tuple[str, dict[str, int]]:
    return _REDACTOR.redact(text)


def effective(declared: Any, *, floors: Iterable[Classification], texts: list[str]) -> tuple[Classification, dict]:
    """max(declared, floors, detected). Detection: secret-like => RESTRICTED; PII => at least CONFIDENTIAL.
    Returns (class, detection summary). Redaction later never lowers the result."""
    cls = coerce(declared)
    for f in floors:
        cls = max(cls, f)
    secret = has_secret_like(texts)
    pii = pii_counts(texts)
    if secret:
        cls = max(cls, Classification.RESTRICTED)
    if pii:
        cls = max(cls, Classification.CONFIDENTIAL)
    return cls, {"secret_like": secret, "pii": pii}
