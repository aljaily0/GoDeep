"""Process-local login throttling.

For multi-worker or multi-instance production deployments, replace this store with
an atomic shared backend (for example Redis). Do not trust forwarded IP headers
unless the reverse proxy is explicitly configured as trusted.
"""
from __future__ import annotations

import hashlib
import threading
import time
from collections import defaultdict, deque


class LoginRateLimiter:
    def __init__(self, max_attempts: int = 5, window_seconds: int = 60):
        if max_attempts < 1 or window_seconds < 1:
            raise ValueError("Rate limit values must be positive")
        self.max_attempts = max_attempts
        self.window_seconds = window_seconds
        self._attempts: dict[str, deque[float]] = defaultdict(deque)
        self._lock = threading.Lock()

    @staticmethod
    def account_key(username: str) -> str:
        normalized = username.strip().lower().encode("utf-8", "ignore")
        return "account:" + hashlib.sha256(normalized).hexdigest()

    def _prune(self, key: str, now: float) -> deque[float]:
        attempts = self._attempts[key]
        cutoff = now - self.window_seconds
        while attempts and attempts[0] <= cutoff:
            attempts.popleft()
        return attempts

    def retry_after(self, keys: list[str], now: float | None = None) -> int:
        now = time.monotonic() if now is None else now
        with self._lock:
            waits = []
            for key in keys:
                attempts = self._prune(key, now)
                if len(attempts) >= self.max_attempts:
                    waits.append(max(1, int(self.window_seconds - (now - attempts[0]) + 0.999)))
            return max(waits, default=0)

    def record_failure(self, keys: list[str], now: float | None = None) -> None:
        now = time.monotonic() if now is None else now
        with self._lock:
            for key in set(keys):
                self._prune(key, now).append(now)
            # Opportunistically discard expired keys to bound memory growth.
            if len(self._attempts) > 4096:
                for key in list(self._attempts):
                    if not self._prune(key, now):
                        self._attempts.pop(key, None)

    def clear(self, keys: list[str]) -> None:
        with self._lock:
            for key in set(keys):
                self._attempts.pop(key, None)
