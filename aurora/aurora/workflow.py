"""Durable workflow kernel (Phase 2, deliverable 6): event-sourced, deterministic, fail closed.

Model (Temporal-like, but small and dependency free; see docs/DURABLE_WORKFLOW_PHASE2.md):
  * A workflow definition is a DETERMINISTIC generator ``def wf(ctx, input)`` that yields
    commands (``ctx.activity(...)``, ``ctx.wait_signal(...)``) and returns a JSON result.
    All side effects live in activities; time comes only from ``ctx.now()`` (history).
  * The only source of truth is an append-only, hash-chained history behind the
    ``WorkflowHistoryStore`` port. State is rebuilt by REPLAYING the definition against the
    history; every yielded command must match the recorded event, otherwise the engine
    stops (``NonDeterminismError``) and nothing further is executed.
  * Write-ahead: an activity is only executed after ``activity_started`` (a lease) was
    appended with optimistic concurrency, so two workers cannot both advance one instance.
  * Activity results are memoised by idempotency key (``get/put_activity_result``) so a
    completed activity is never re-executed after a crash. A crash DURING an activity is
    at-least-once: activities must be idempotent by key.
  * Durable timers: ``wait_signal`` records ``timer_started(fire_at)``; expiry is decided by
    the injectable clock and recorded as ``timer_fired``.
  * Fail closed: corrupt / tampered history, non-deterministic code, kill switch, storage
    errors => no further activity runs.
No I/O of its own; the clock, store and activities are injected. Not Temporal: see the
``temporal_adapter`` module (UNTESTED stub).
"""
from __future__ import annotations

import hashlib
import hmac
import json
import threading
from collections import deque
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from enum import StrEnum
from typing import Any, Callable, Generator, Protocol, runtime_checkable

from .contracts import utc_now
from .ports import InMemoryKillSwitchStore, KillSwitchStore

# --- event names -------------------------------------------------------------
STARTED = "workflow_started"
SCHEDULED = "activity_scheduled"
ACT_STARTED = "activity_started"
ACT_ATTEMPT_FAILED = "activity_attempt_failed"
ACT_COMPLETED = "activity_completed"
ACT_FAILED = "activity_failed"
TIMER_STARTED = "timer_started"
TIMER_FIRED = "timer_fired"
SIGNAL = "signal_received"
WF_COMPLETED = "workflow_completed"
WF_FAILED = "workflow_failed"
WF_HALTED = "workflow_halted"
_TERMINAL = {WF_COMPLETED, WF_FAILED, WF_HALTED}


# --- errors ------------------------------------------------------------------
class WorkflowError(Exception):
    pass


class HistoryCorruptError(WorkflowError):
    """The stored history failed its integrity check. Fail closed."""


class NonDeterminismError(WorkflowError):
    """Replaying the definition diverged from the recorded history. Fail closed."""


class HistoryConflict(WorkflowError):
    """Optimistic append lost the race (another writer advanced the instance)."""


class ActivityError(Exception):
    """Raised INTO the workflow when an activity failed for good (retries exhausted)."""

    def __init__(self, name: str, error: str, attempts: int = 0) -> None:
        super().__init__(f"{name}: {error}")
        self.name, self.error, self.attempts = name, error, attempts


class NonRetryableError(Exception):
    """An activity raises this to fail immediately without further attempts."""


# --- history -----------------------------------------------------------------
@dataclass(frozen=True)
class HistoryEvent:
    instance_id: str
    seq: int
    type: str
    data: dict
    ts: str
    prev_hash: str
    hash: str


def _canon(value: Any) -> str:
    return json.dumps(value, sort_keys=True, separators=(",", ":"), allow_nan=False)


def _digest(key: bytes, payload: str) -> str:
    if key:
        return hmac.new(key, payload.encode(), hashlib.sha256).hexdigest()
    return hashlib.sha256(payload.encode()).hexdigest()


def make_event(key: bytes, instance_id: str, seq: int, type_: str, data: dict, ts: str,
               prev_hash: str) -> HistoryEvent:
    payload = _canon([instance_id, seq, type_, data, ts, prev_hash])
    return HistoryEvent(instance_id, seq, type_, json.loads(_canon(data)), ts, prev_hash,
                        _digest(key, payload))


def verify_history(key: bytes, instance_id: str, events: tuple[HistoryEvent, ...]) -> None:
    prev = ""
    for i, e in enumerate(events):
        if e.instance_id != instance_id or e.seq != i or e.prev_hash != prev:
            raise HistoryCorruptError(f"history chain broken at seq {i}")
        try:
            good = _digest(key, _canon([e.instance_id, e.seq, e.type, e.data, e.ts, e.prev_hash]))
        except (TypeError, ValueError):
            raise HistoryCorruptError(f"unserialisable event at seq {i}") from None
        if not hmac.compare_digest(good, e.hash):
            raise HistoryCorruptError(f"event hash mismatch at seq {i}")
        prev = e.hash
    if events and events[0].type != STARTED:
        raise HistoryCorruptError("history does not start with workflow_started")


@runtime_checkable
class WorkflowHistoryStore(Protocol):
    """Append-only event log + activity-result memo. Contract:
      * ``append`` atomically adds ``event`` iff the log currently has exactly ``expected_len``
        events (``event.seq == expected_len``); otherwise raises ``HistoryConflict``. A SQL
        implementation is ``UNIQUE(instance_id, seq)`` + insert; never update or delete rows.
      * ``read`` returns all events ordered by seq (empty tuple if unknown).
      * ``put_activity_result`` is first-write-wins and returns the stored result;
        ``get_activity_result`` returns None if absent. Keyed by idempotency key.
    Any exception is treated as fail-closed by the engine."""
    def append(self, instance_id: str, expected_len: int, event: HistoryEvent) -> None: ...
    def read(self, instance_id: str) -> tuple[HistoryEvent, ...]: ...
    def put_activity_result(self, key: str, result: dict) -> dict: ...
    def get_activity_result(self, key: str) -> dict | None: ...


class InMemoryWorkflowHistoryStore:
    """Reference store. Thread-safe; process-local (NOT durable across a real process death:
    a PostgreSQL implementation is a remaining deliverable)."""

    def __init__(self) -> None:
        self._logs: dict[str, list[HistoryEvent]] = {}
        self._results: dict[str, dict] = {}
        self._lock = threading.Lock()

    def append(self, instance_id: str, expected_len: int, event: HistoryEvent) -> None:
        with self._lock:
            log = self._logs.setdefault(instance_id, [])
            if len(log) != expected_len or event.seq != expected_len:
                raise HistoryConflict(f"{instance_id}: expected length {expected_len}, "
                                      f"found {len(log)}")
            log.append(event)

    def read(self, instance_id: str) -> tuple[HistoryEvent, ...]:
        with self._lock:
            return tuple(self._logs.get(instance_id, ()))

    def put_activity_result(self, key: str, result: dict) -> dict:
        with self._lock:
            return self._results.setdefault(key, json.loads(_canon(result)))

    def get_activity_result(self, key: str) -> dict | None:
        with self._lock:
            r = self._results.get(key)
            return None if r is None else json.loads(_canon(r))


# --- commands & context --------------------------------------------------------
@dataclass(frozen=True)
class RetryPolicy:
    max_attempts: int = 3
    initial_backoff_seconds: float = 1.0
    backoff_coefficient: float = 2.0

    def backoff(self, attempt: int) -> float:
        return self.initial_backoff_seconds * (self.backoff_coefficient ** (attempt - 1))


@dataclass(frozen=True)
class ActivityCommand:
    seq: int
    name: str
    input: dict
    key: str
    retry: RetryPolicy

    @property
    def input_digest(self) -> str:
        return hashlib.sha256(_canon(self.input).encode()).hexdigest()


@dataclass(frozen=True)
class WaitSignalCommand:
    seq: int
    name: str
    timeout_seconds: float


class WorkflowContext:
    """Handed to workflow code. Everything here is a pure function of the history."""

    def __init__(self, instance_id: str, tenant_id: str) -> None:
        self.instance_id, self.tenant_id = instance_id, tenant_id
        self._seq = 0
        self._now: datetime | None = None

    def now(self) -> datetime:
        assert self._now is not None
        return self._now

    def activity(self, name: str, input: dict | None = None, *, retry: RetryPolicy | None = None,
                 key: str | None = None) -> ActivityCommand:
        data = dict(input or {})
        _canon(data)                                   # must be JSON
        seq = self._seq
        self._seq += 1
        return ActivityCommand(seq, name, data,
                               key or f"{self.instance_id}:{seq}:{name}", retry or RetryPolicy())

    def wait_signal(self, name: str, timeout_seconds: float) -> WaitSignalCommand:
        if isinstance(timeout_seconds, bool) or not isinstance(timeout_seconds, (int, float)) \
                or not (0 < timeout_seconds < 10 ** 9):
            raise ValueError("a signal wait needs a finite positive timeout (durable timer)")
        seq = self._seq
        self._seq += 1
        return WaitSignalCommand(seq, name, float(timeout_seconds))


WorkflowFn = Callable[[WorkflowContext, dict], Generator[Any, Any, dict]]
ActivityFn = Callable[[dict, str], dict]               # (input, idempotency_key) -> JSON result


# --- replay ----------------------------------------------------------------------
@dataclass
class _Act:
    cmd: ActivityCommand
    attempts: int = 0
    lease_owner: str | None = None
    lease_until: datetime | None = None
    retry_at: datetime | None = None
    scheduled: bool = False


@dataclass
class ReplayState:
    status: str = "running"            # running | completed | failed | halted
    result: dict | None = None
    error: str | None = None
    now: datetime | None = None
    pending: ActivityCommand | WaitSignalCommand | None = None
    act: _Act | None = None
    timer_fire_at: datetime | None = None
    gen_done: bool = False
    gen_result: dict | None = None
    gen_error: str | None = None
    tenant_id: str = ""
    input: dict = field(default_factory=dict)
    workflow: str = ""
    events: int = 0

    @property
    def terminal(self) -> bool:
        return self.status != "running"


def _t(ts: str) -> datetime:
    return datetime.fromisoformat(ts)


def replay(workflows: dict[str, WorkflowFn], instance_id: str,
           events: tuple[HistoryEvent, ...]) -> ReplayState:
    """Rebuild state from history. Pure: runs workflow code only, never activities."""
    st = ReplayState()
    if not events:
        raise NonDeterminismError("empty history")
    first = events[0]
    if first.type != STARTED:
        raise HistoryCorruptError("missing workflow_started")
    wf_name = first.data.get("workflow")
    fn = workflows.get(wf_name)
    if fn is None:
        raise NonDeterminismError(f"unknown workflow definition: {wf_name}")
    st.workflow, st.tenant_id, st.input = wf_name, first.data["tenant_id"], first.data["input"]
    ctx = WorkflowContext(instance_id, st.tenant_id)
    buffers: dict[str, deque] = {}
    gen = fn(ctx, json.loads(_canon(st.input)))

    def drive(value: Any = None, exc: Exception | None = None, start: bool = False) -> None:
        while True:
            ctx._now = st.now
            try:
                if start:
                    cmd = next(gen)
                elif exc is not None:
                    cmd = gen.throw(exc)
                else:
                    cmd = gen.send(value)
            except StopIteration as stop:
                try:
                    st.gen_result = json.loads(_canon(stop.value if stop.value is not None else {}))
                except (TypeError, ValueError):
                    raise NonDeterminismError("workflow result is not JSON") from None
                st.gen_done, st.pending, st.act, st.timer_fire_at = True, None, None, None
                return
            except ActivityError as e:                 # unhandled activity failure
                st.gen_done, st.gen_error = True, f"activity_failed:{e.name}:{e.error}"
                st.pending, st.act, st.timer_fire_at = None, None, None
                return
            except NonDeterminismError:
                raise
            except Exception as e:                     # bug in workflow code: fail closed
                st.gen_done, st.gen_error = True, f"workflow_code_error:{type(e).__name__}"
                st.pending, st.act, st.timer_fire_at = None, None, None
                return
            start, exc = False, None
            if not isinstance(cmd, (ActivityCommand, WaitSignalCommand)) \
                    or cmd.seq != ctx._seq - 1:
                raise NonDeterminismError("workflow yielded something that is not a command")
            st.pending, st.timer_fire_at = cmd, None
            st.act = _Act(cmd) if isinstance(cmd, ActivityCommand) else None
            if isinstance(cmd, WaitSignalCommand) and buffers.get(cmd.name):
                value = buffers[cmd.name].popleft()    # signal arrived before the wait
                continue
            return

    def need(cond: bool, what: str) -> None:
        if not cond:
            raise NonDeterminismError(what)

    for i, e in enumerate(events):
        need(not st.terminal, f"event after terminal state at seq {i}")
        st.now, st.events = _t(e.ts), i + 1
        d, t = e.data, e.type
        if i == 0:
            drive(start=True)
            continue
        if t == STARTED:
            raise HistoryCorruptError("duplicate workflow_started")
        if t == SIGNAL:
            p = st.pending
            if isinstance(p, WaitSignalCommand) and p.name == d["name"]:
                drive(value=d["payload"])
            else:
                buffers.setdefault(d["name"], deque()).append(d["payload"])
        elif t == WF_HALTED:
            st.status, st.error = "halted", d.get("reason", "")
        elif t in (WF_COMPLETED, WF_FAILED):
            need(st.gen_done, "terminal event while workflow code is still waiting")
            if t == WF_COMPLETED:
                need(st.gen_error is None and _canon(d["result"]) == _canon(st.gen_result),
                     "recorded result differs from replayed result")
                st.status, st.result = "completed", st.gen_result
            else:
                need(st.gen_error is not None and d["error"] == st.gen_error,
                     "recorded failure differs from replayed failure")
                st.status, st.error = "failed", st.gen_error
        elif t in (SCHEDULED, ACT_STARTED, ACT_ATTEMPT_FAILED, ACT_COMPLETED, ACT_FAILED):
            a, p = st.act, st.pending
            need(isinstance(p, ActivityCommand) and a is not None and d["seq"] == p.seq,
                 f"{t} does not match the pending command")
            if t == SCHEDULED:
                need(not a.scheduled and d["name"] == p.name and d["key"] == p.key
                     and d["input_digest"] == p.input_digest, "scheduled activity differs")
                a.scheduled = True
                continue
            need(a.scheduled, f"{t} before activity_scheduled")
            if t == ACT_STARTED:
                need(d["attempt"] == a.attempts + 1 and a.lease_owner is None, "attempt order")
                a.attempts, a.lease_owner, a.lease_until = d["attempt"], d["worker"], \
                    _t(d["lease_until"])
            elif t == ACT_ATTEMPT_FAILED:
                need(d["attempt"] == a.attempts and a.lease_owner is not None, "attempt order")
                a.lease_owner = a.lease_until = None
                a.retry_at = _t(d["retry_at"])
            elif t == ACT_COMPLETED:
                drive(value=d["result"])
            else:
                drive(exc=ActivityError(p.name, d["error"], d.get("attempts", 0)))
        elif t in (TIMER_STARTED, TIMER_FIRED):
            p = st.pending
            need(isinstance(p, WaitSignalCommand) and d["seq"] == p.seq, f"{t} mismatch")
            if t == TIMER_STARTED:
                need(st.timer_fire_at is None and d["name"] == p.name, "timer mismatch")
                fire = _t(d["started_at"]) + timedelta(seconds=p.timeout_seconds)
                need(_t(d["fire_at"]) == fire, "timer deadline differs from the command")
                st.timer_fire_at = fire
            else:
                need(st.timer_fire_at is not None, "timer_fired before timer_started")
                drive(value=None)
        else:
            raise HistoryCorruptError(f"unknown event type {t!r}")
    return st


# --- engine port & reference engine ---------------------------------------------------
class AdvanceStatus(StrEnum):
    COMPLETED = "completed"
    FAILED = "failed"
    HALTED = "halted"            # kill switch (terminal)
    WAITING = "waiting"          # blocked on a signal/timer/backoff; see ``wake_at``
    BUSY = "busy"                # another worker holds a live lease
    CONFLICT = "conflict"        # lost an optimistic append race; retry later
    FAILED_CLOSED = "failed_closed"   # corrupt history / non-determinism / storage error


@dataclass(frozen=True)
class AdvanceResult:
    status: AdvanceStatus
    wake_at: datetime | None = None
    reason: str = ""
    result: dict | None = None
    executed: tuple[str, ...] = ()       # idempotency keys this call executed


@runtime_checkable
class WorkflowEngine(Protocol):
    """Port for a durable workflow engine (reference: ``InProcessWorkflowEngine``; Temporal
    mapping documented). NOTE: distinct from the legacy ``execution_guard.WorkflowEngine``
    stub, which is not used by this module."""
    def start(self, instance_id: str, workflow: str, input: dict, tenant_id: str) -> None: ...
    def signal(self, instance_id: str, name: str, payload: dict) -> bool: ...
    def advance(self, instance_id: str) -> AdvanceResult: ...
    def state(self, instance_id: str) -> ReplayState: ...


class InProcessWorkflowEngine:
    def __init__(self, store: WorkflowHistoryStore, workflows: dict[str, WorkflowFn],
                 activities: dict[str, ActivityFn], *, worker_id: str,
                 clock: Callable[[], datetime] = utc_now,
                 kill_switches: KillSwitchStore | None = None,
                 history_key: bytes = b"", lease_seconds: float = 60.0,
                 max_steps: int = 1000, activity_leases: dict[str, float] | None = None) -> None:
        if not worker_id:
            raise ValueError("worker_id required")
        self.store, self.workflows, self.activities = store, dict(workflows), dict(activities)
        self.worker_id, self._clock, self._key = worker_id, clock, bytes(history_key)
        self._kill = kill_switches if kill_switches is not None else InMemoryKillSwitchStore()
        self.lease_seconds, self.max_steps = lease_seconds, max_steps
        # Per-activity lease. INVARIANT: a lease must exceed the activity's own hard deadline, otherwise another worker
        # may take over (and re-run) an activity that is still running. Long activities therefore get a longer lease.
        self.activity_leases = {str(k): float(v) for k, v in (activity_leases or {}).items()}
        if lease_seconds <= 0 or any(v <= 0 for v in self.activity_leases.values()):
            raise ValueError("lease durations must be positive")

    # -- helpers --
    def lease_for(self, activity: str) -> float:
        return self.activity_leases.get(activity, self.lease_seconds)

    def _ts(self) -> str:
        return self._clock().isoformat()

    def _append(self, iid: str, events: tuple[HistoryEvent, ...], type_: str, data: dict
                ) -> tuple[HistoryEvent, ...]:
        ev = make_event(self._key, iid, len(events), type_, data, self._ts(),
                        events[-1].hash if events else "")
        self.store.append(iid, len(events), ev)
        return events + (ev,)

    def _load(self, iid: str) -> tuple[tuple[HistoryEvent, ...], ReplayState]:
        events = self.store.read(iid)
        verify_history(self._key, iid, events)
        return events, replay(self.workflows, iid, events)

    # -- port --
    def start(self, instance_id: str, workflow: str, input: dict, tenant_id: str) -> None:
        if workflow not in self.workflows:
            raise WorkflowError(f"unknown workflow: {workflow}")
        if not instance_id or not tenant_id:
            raise ValueError("instance_id and tenant_id are required")
        if self.store.read(instance_id):
            raise WorkflowError(f"instance already exists: {instance_id}")
        self._append(instance_id, (), STARTED, {"workflow": workflow, "tenant_id": tenant_id,
                                                "input": json.loads(_canon(input))})

    def state(self, instance_id: str) -> ReplayState:
        return self._load(instance_id)[1]

    def signal(self, instance_id: str, name: str, payload: dict) -> bool:
        """Record a signal. False if the instance is finished/unknown/untrustworthy."""
        if not isinstance(payload, dict):
            raise TypeError("signal payload must be a dict")
        for _ in range(20):
            try:
                events, st = self._load(instance_id)
                if st.terminal:
                    return False
                self._append(instance_id, events, SIGNAL,
                             {"name": name, "payload": json.loads(_canon(payload))})
                return True
            except HistoryConflict:
                continue
            except (WorkflowError, KeyError):
                return False
        return False

    def _killed(self, tenant_id: str) -> bool:
        try:
            return bool(self._kill.is_global() or self._kill.is_tenant(tenant_id))
        except Exception:
            return True                     # fail closed

    def advance(self, instance_id: str) -> AdvanceResult:
        executed: list[str] = []
        try:
            for _ in range(self.max_steps):
                events, st = self._load(instance_id)
                if st.terminal:
                    return self._final(st, tuple(executed))
                if st.gen_done:                        # code finished; record the outcome
                    if st.gen_error is None:
                        self._append(instance_id, events, WF_COMPLETED, {"result": st.gen_result})
                    else:
                        self._append(instance_id, events, WF_FAILED, {"error": st.gen_error})
                    continue
                if self._killed(st.tenant_id):         # checked before EVERY step
                    self._append(instance_id, events, WF_HALTED, {"reason": "kill_switch"})
                    return AdvanceResult(AdvanceStatus.HALTED, reason="kill_switch",
                                         executed=tuple(executed))
                now = self._clock()
                cmd = st.pending
                if isinstance(cmd, WaitSignalCommand):
                    if st.timer_fire_at is None:
                        self._append(instance_id, events, TIMER_STARTED, {
                            "seq": cmd.seq, "name": cmd.name, "started_at": now.isoformat(),
                            "fire_at": (now + timedelta(seconds=cmd.timeout_seconds)).isoformat()})
                    elif now >= st.timer_fire_at:
                        self._append(instance_id, events, TIMER_FIRED, {"seq": cmd.seq})
                    else:
                        return AdvanceResult(AdvanceStatus.WAITING, wake_at=st.timer_fire_at,
                                             executed=tuple(executed))
                    continue
                act = st.act
                assert isinstance(cmd, ActivityCommand) and act is not None
                if not act.scheduled:
                    self._append(instance_id, events, SCHEDULED, {
                        "seq": cmd.seq, "name": cmd.name, "key": cmd.key,
                        "input_digest": cmd.input_digest})
                    continue
                if act.lease_owner is not None and act.lease_until is not None \
                        and now < act.lease_until:
                    return AdvanceResult(AdvanceStatus.BUSY, wake_at=act.lease_until,
                                         reason=f"leased by {act.lease_owner}",
                                         executed=tuple(executed))
                if act.retry_at is not None and now < act.retry_at:
                    return AdvanceResult(AdvanceStatus.WAITING, wake_at=act.retry_at,
                                         executed=tuple(executed))
                if act.attempts >= cmd.retry.max_attempts:   # attempts exhausted incl. crashes
                    self._append(instance_id, events, ACT_FAILED, {
                        "seq": cmd.seq, "error": "attempts_exhausted", "attempts": act.attempts})
                    continue
                attempt = act.attempts + 1
                if act.lease_owner is not None:        # take over: close the dead attempt first
                    events = self._append(instance_id, events, ACT_ATTEMPT_FAILED, {
                        "seq": cmd.seq, "attempt": act.attempts, "error": "lease_expired",
                        "retry_at": now.isoformat()})
                events = self._append(instance_id, events, ACT_STARTED, {
                    "seq": cmd.seq, "attempt": attempt, "worker": self.worker_id,
                    "lease_until": (now + timedelta(seconds=self.lease_for(cmd.name))).isoformat()})
                self._run_activity(instance_id, events, cmd, attempt, executed)
            return AdvanceResult(AdvanceStatus.FAILED_CLOSED, reason="max_steps exceeded",
                                 executed=tuple(executed))
        except HistoryConflict:
            return AdvanceResult(AdvanceStatus.CONFLICT, executed=tuple(executed))
        except (HistoryCorruptError, NonDeterminismError) as exc:
            return AdvanceResult(AdvanceStatus.FAILED_CLOSED, reason=f"{type(exc).__name__}: {exc}",
                                 executed=tuple(executed))
        except Exception as exc:                       # storage error etc.: stop, never guess
            return AdvanceResult(AdvanceStatus.FAILED_CLOSED,
                                 reason=f"storage_or_engine_error: {type(exc).__name__}",
                                 executed=tuple(executed))
        # BaseException (a simulated or real worker death) propagates: the history is left
        # exactly as persisted and another worker resumes from it.

    def _run_activity(self, iid: str, events: tuple[HistoryEvent, ...], cmd: ActivityCommand,
                      attempt: int, executed: list[str]) -> None:
        cached = self.store.get_activity_result(cmd.key)
        if cached is None:
            fn = self.activities.get(cmd.name)
            try:
                if fn is None:
                    raise NonRetryableError("unknown activity")
                result = fn(json.loads(_canon(cmd.input)), cmd.key)
                cached = self.store.put_activity_result(cmd.key, result)
                executed.append(cmd.key)
            except Exception as exc:                   # BaseException (crash) propagates
                nonretry = isinstance(exc, NonRetryableError)
                if nonretry or attempt >= cmd.retry.max_attempts:
                    self._append(iid, events, ACT_FAILED, {
                        "seq": cmd.seq, "attempts": attempt, "error": type(exc).__name__})
                else:
                    retry_at = self._clock() + timedelta(seconds=cmd.retry.backoff(attempt))
                    self._append(iid, events, ACT_ATTEMPT_FAILED, {
                        "seq": cmd.seq, "attempt": attempt, "error": type(exc).__name__,
                        "retry_at": retry_at.isoformat()})
                return
        self._append(iid, events, ACT_COMPLETED, {"seq": cmd.seq, "result": cached})

    @staticmethod
    def _final(st: ReplayState, executed: tuple[str, ...]) -> AdvanceResult:
        if st.status == "completed":
            return AdvanceResult(AdvanceStatus.COMPLETED, result=st.result, executed=executed)
        if st.status == "halted":
            return AdvanceResult(AdvanceStatus.HALTED, reason=st.error or "", executed=executed)
        return AdvanceResult(AdvanceStatus.FAILED, reason=st.error or "", executed=executed)
