"""Product lifecycle and station-job state machines (single transition tables), and station status derivation.

Job states:  pending (predecessors not done) -> ready -> running -> completed
             running -> waiting (human decision / provider) -> running
             any non-terminal -> blocked (with a reason) -> ready ; running -> failed -> ready (retry, bounded) ; -> cancelled
A timeout is a failure, never a success. A completed job is final: rework creates a job in a new workflow revision.

Station status is DERIVED from real jobs. "NO_DATA" (the jobs could not be read) is distinct from "IDLE" (read, nothing active).
"""
from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime
from typing import Iterable, Mapping

# --- product lifecycle --------------------------------------------------------------------------------------------
PRODUCT_STATUSES = ("draft", "active", "on_hold", "retired", "cancelled")
PRODUCT_TRANSITIONS: Mapping[str, frozenset[str]] = {
    "draft": frozenset({"active", "cancelled"}),
    "active": frozenset({"on_hold", "retired", "cancelled"}),
    "on_hold": frozenset({"active", "cancelled"}),
    "retired": frozenset(),
    "cancelled": frozenset(),
}

# --- station jobs ---------------------------------------------------------------------------------------------------
JOB_STATUSES = ("pending", "ready", "running", "waiting", "blocked", "failed", "completed", "cancelled")
TERMINAL_JOB = frozenset({"completed", "cancelled"})
ACTIVE_JOB = frozenset({"running", "waiting"})
JOB_TRANSITIONS: Mapping[str, frozenset[str]] = {
    "pending": frozenset({"ready", "blocked", "cancelled"}),
    "ready": frozenset({"running", "blocked", "cancelled"}),
    "running": frozenset({"completed", "failed", "waiting", "blocked", "cancelled"}),
    "waiting": frozenset({"running", "blocked", "failed", "cancelled"}),
    "blocked": frozenset({"ready", "cancelled"}),
    "failed": frozenset({"ready", "cancelled"}),          # ready again = a retry (bounded by max_attempts)
    "completed": frozenset(),
    "cancelled": frozenset(),
}
REASON_REQUIRED = frozenset({"waiting", "blocked", "failed", "cancelled"})
DEFAULT_MAX_ATTEMPTS = 3
MAX_ATTEMPTS_CAP = 10


class TransitionError(ValueError):
    def __init__(self, code: str, message: str):
        super().__init__(message)
        self.code = code


def check_product_transition(current: str, target: str) -> None:
    if target not in PRODUCT_TRANSITIONS.get(current, frozenset()):
        raise TransitionError("invalid_product_transition", f"product cannot move from {current} to {target}")


@dataclass(frozen=True)
class JobTransition:
    status: str
    attempt: int
    is_retry: bool


def check_job_transition(current: str, target: str, *, attempt: int, max_attempts: int, reason: str | None = None
                         ) -> JobTransition:
    """Validate a job transition; returns the new status and attempt counter. A retry is failed -> ready and needs an
    attempt budget left; starting (ready -> running) consumes one attempt."""
    if target not in JOB_TRANSITIONS.get(current, frozenset()):
        raise TransitionError("invalid_job_transition", f"job cannot move from {current} to {target}")
    if target in REASON_REQUIRED and not (reason and reason.strip()):
        raise TransitionError("reason_required", f"a reason is required to move a job to {target}")
    is_retry = current == "failed" and target == "ready"
    if is_retry and attempt >= max_attempts:
        raise TransitionError("retry_limit_reached", f"retry limit reached ({attempt}/{max_attempts})")
    new_attempt = attempt + 1 if (current == "ready" and target == "running") else attempt
    if new_attempt > max_attempts:
        raise TransitionError("retry_limit_reached", f"attempt limit reached ({max_attempts})")
    return JobTransition(target, new_attempt, is_retry)


# --- station status -------------------------------------------------------------------------------------------------
STATION_STATUSES = ("NO_DATA", "IDLE", "READY", "RUNNING", "WAITING", "BLOCKED", "DEGRADED", "FAILED", "MAINTENANCE")
DEGRADED_MIN_OUTCOMES = 4
DEGRADED_FAILURE_RATE = 0.5


@dataclass(frozen=True)
class JobView:
    status: str
    ended_at: datetime | None = None
    attempt_failures: int = 0          # failed attempts recorded for this job (from its events)


@dataclass(frozen=True)
class StationMetrics:
    status: str
    active: int
    queued: int
    blocked: int
    failures: int
    completed: int
    failure_rate: float | None         # None when there is no finished outcome (never shown as 0)


def station_metrics(jobs: Iterable[JobView] | None, *, maintenance: bool = False) -> StationMetrics:
    """Derive a station's status from its jobs. `jobs=None` means the data could not be read -> NO_DATA."""
    if jobs is None:
        return StationMetrics("NO_DATA", 0, 0, 0, 0, 0, None)
    jobs = list(jobs)
    count = {s: sum(1 for j in jobs if j.status == s) for s in JOB_STATUSES}
    failures = count["failed"] + sum(j.attempt_failures for j in jobs if j.status != "failed")
    completed = count["completed"]
    outcomes = failures + completed
    rate = (failures / outcomes) if outcomes else None
    active, queued = count["running"] + count["waiting"], count["ready"]
    if maintenance:
        status = "MAINTENANCE"
    elif count["running"]:
        status = "DEGRADED" if rate is not None and outcomes >= DEGRADED_MIN_OUTCOMES and rate >= DEGRADED_FAILURE_RATE \
            else "RUNNING"
    elif count["blocked"]:
        status = "BLOCKED"
    elif count["waiting"]:
        status = "WAITING"
    elif count["failed"]:
        status = "FAILED"
    elif queued:
        status = "READY"
    else:
        status = "IDLE"
    return StationMetrics(status, active, queued, count["blocked"], failures, completed, rate)
