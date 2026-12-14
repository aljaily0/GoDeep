"""Dependency-free resilience primitives."""
import time
from typing import Any, Callable

class CircuitBreaker:
    """Synchronous circuit breaker with closed/open/half-open states."""
    def __init__(self, failure_threshold: int = 5, reset_timeout: float = 30):
        if failure_threshold < 1 or reset_timeout <= 0:
            raise ValueError("invalid circuit breaker configuration")
        self.failure_threshold = failure_threshold
        self.reset_timeout = reset_timeout
        self.failures = 0
        self.opened_at: float | None = None

    @property
    def state(self) -> str:
        if self.opened_at is None:
            return "closed"
        if time.monotonic() - self.opened_at >= self.reset_timeout:
            return "half_open"
        return "open"

    def call(self, operation: Callable[..., Any], *args, **kwargs):
        if self.state == "open":
            raise RuntimeError("circuit_open")
        try:
            result = operation(*args, **kwargs)
        except Exception:
            self.failures += 1
            if self.failures >= self.failure_threshold:
                self.opened_at = time.monotonic()
            raise
        self.failures = 0
        self.opened_at = None
        return result
