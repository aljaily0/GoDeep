"""Provider health and failure management: normalised states and a per-provider circuit breaker.

The breaker is advisory to routing and dispatch only: an OPEN breaker makes the gateway skip the provider (and
fall back to the next authorised candidate); it never widens what is allowed. Retries stay bounded by the
gateway (``MAX_RETRIES``); authentication and bad-request failures are never retried (``ProviderError.retryable``).
"""
from __future__ import annotations

import threading
import time
from dataclasses import dataclass
from enum import Enum
from typing import Callable

from .contracts import ErrorCategory


class ProviderState(str, Enum):
    AVAILABLE = "AVAILABLE"
    DEGRADED = "DEGRADED"                       # failures seen, breaker still closed
    RATE_LIMITED = "RATE_LIMITED"               # provider asked us to back off
    UNAVAILABLE = "UNAVAILABLE"                 # breaker open (consecutive failures)
    DISABLED = "DISABLED"                       # operator disabled
    CONFIGURATION_ERROR = "CONFIGURATION_ERROR"  # credentials rejected / not configured


@dataclass(frozen=True)
class ProviderHealth:
    provider_id: str
    state: ProviderState
    consecutive_failures: int
    retry_at: float | None        # monotonic-clock time at which a probe / new call is allowed again
    detail: str = ""              # category names only, never content or credentials


@dataclass
class _Entry:
    failures: int = 0
    opened_at: float | None = None
    probing: bool = False
    rate_limited_until: float = 0.0
    config_error: bool = False
    disabled: bool = False
    last_category: str = ""


# categories that count as provider-side failures for the breaker (bad_request / content_filter / cancelled do not)
_FAILURES = frozenset({ErrorCategory.UNAVAILABLE, ErrorCategory.TIMEOUT, ErrorCategory.UNKNOWN,
                       ErrorCategory.MALFORMED_RESPONSE})


class ProviderHealthRegistry:
    """Thread-safe per-provider breaker: CLOSED -> (threshold consecutive failures) -> OPEN -> (open_seconds) ->
    HALF-OPEN (exactly one probe call) -> CLOSED on success / OPEN again on failure."""

    def __init__(self, *, failure_threshold: int = 3, open_seconds: float = 30.0,
                 clock: Callable[[], float] = time.monotonic) -> None:
        if failure_threshold < 1 or open_seconds < 0:
            raise ValueError("invalid breaker configuration")
        self._threshold = failure_threshold
        self._open = open_seconds
        self._clock = clock
        self._lock = threading.Lock()
        self._e: dict[str, _Entry] = {}

    def _entry(self, pid: str) -> _Entry:
        return self._e.setdefault(pid, _Entry())

    # ----------------------------------------------------------------- queries
    def _blocked_until(self, e: _Entry, now: float) -> float | None:
        if e.disabled:
            return float("inf")
        if e.opened_at is not None:
            until = e.opened_at + self._open
            if now < until or e.probing:
                return until if now < until else now
        if now < e.rate_limited_until:
            return e.rate_limited_until
        return None

    def would_allow(self, provider_id: str) -> bool:
        """Side-effect free check used by routing. True when a call (or the half-open probe) may be attempted."""
        with self._lock:
            return self._blocked_until(self._entry(provider_id), self._clock()) is None

    def acquire(self, provider_id: str) -> bool:
        """Called right before dispatch. In half-open state only one caller obtains the probe."""
        with self._lock:
            e, now = self._entry(provider_id), self._clock()
            if self._blocked_until(e, now) is not None:
                return False
            if e.opened_at is not None:         # open interval elapsed: this call is the half-open probe
                e.probing = True
            return True

    def state(self, provider_id: str) -> ProviderHealth:
        with self._lock:
            e, now = self._entry(provider_id), self._clock()
            retry = None
            if e.disabled:
                st = ProviderState.DISABLED
            elif e.config_error:
                st = ProviderState.CONFIGURATION_ERROR
                retry = (e.opened_at + self._open) if e.opened_at is not None else None
            elif e.opened_at is not None:
                st = ProviderState.UNAVAILABLE
                retry = e.opened_at + self._open
            elif now < e.rate_limited_until:
                st, retry = ProviderState.RATE_LIMITED, e.rate_limited_until
            elif e.failures > 0:
                st = ProviderState.DEGRADED
            else:
                st = ProviderState.AVAILABLE
            return ProviderHealth(provider_id, st, e.failures, retry, e.last_category)

    def snapshot(self) -> dict[str, ProviderHealth]:
        with self._lock:
            ids = sorted(self._e)
        return {p: self.state(p) for p in ids}

    # ----------------------------------------------------------------- outcomes
    def record_success(self, provider_id: str) -> None:
        with self._lock:
            e = self._entry(provider_id)
            e.failures, e.opened_at, e.probing = 0, None, False
            e.rate_limited_until, e.config_error, e.last_category = 0.0, False, ""

    def record_failure(self, provider_id: str, category: ErrorCategory, retry_after: float | None = None) -> None:
        with self._lock:
            e, now = self._entry(provider_id), self._clock()
            e.last_category = category.value
            was_probe = e.probing
            e.probing = False
            if category == ErrorCategory.RATE_LIMITED:
                e.rate_limited_until = now + max(0.0, min(float(retry_after) if retry_after is not None else 1.0, 3600.0))
                return
            if category in (ErrorCategory.AUTH, ErrorCategory.NOT_CONFIGURED):
                e.config_error = True
                e.opened_at = now             # stop hammering a rejected credential until the interval elapses
                e.failures += 1
                return
            if category not in _FAILURES:
                return                        # bad_request / content_filter / cancelled say nothing about health
            e.failures += 1
            if was_probe or e.failures >= self._threshold:
                e.opened_at = now

    def release_probe(self, provider_id: str) -> None:
        """A call that was acquired but never produced an outcome (denied/cancelled): free the half-open probe."""
        with self._lock:
            self._entry(provider_id).probing = False

    # ----------------------------------------------------------------- operator controls
    def disable(self, provider_id: str) -> None:
        with self._lock:
            self._entry(provider_id).disabled = True

    def enable(self, provider_id: str) -> None:
        with self._lock:
            e = self._entry(provider_id)
            e.disabled = False

    def reset(self, provider_id: str) -> None:
        with self._lock:
            self._e[provider_id] = _Entry()


__all__ = ["ProviderHealth", "ProviderHealthRegistry", "ProviderState"]
