# Durable workflow (Phase 2, deliverable 6)

Status: reference engine + first workflow IMPLEMENTED and tested in-process. Temporal adapter and
PostgreSQL history store are NOT done (see "Not done"). No new dependency was added.

## Files
- `aurora/workflow.py` - `WorkflowEngine` port, `WorkflowHistoryStore` port, `InMemoryWorkflowHistoryStore`,
  `InProcessWorkflowEngine`, replay, retry policy, hash-chained history. (Distinct from the legacy
  stub `execution_guard.WorkflowEngine`, which is untouched and unused here.)
- `aurora/task_workflow.py` - `task_approval_v1`: task -> agent run -> verify -> human approval -> complete.
- `aurora/temporal_adapter.py` - UNTESTED, NOT WIRED stub (lazy import, clear error, raises NotImplementedError).
- Tests: `tests/test_workflow_engine.py`, `tests/test_workflow_task.py`.

## Design
- Workflows are deterministic generators yielding `ctx.activity(...)` / `ctx.wait_signal(name, timeout)`.
  Time only via `ctx.now()` (= timestamp of the history event being replayed). Side effects only in activities.
- Source of truth: append-only history of events (`workflow_started`, `activity_scheduled/started/
  attempt_failed/completed/failed`, `timer_started/fired`, `signal_received`, `workflow_completed/failed/halted`).
  Each event is hash-chained (`prev_hash`, optional HMAC key via `history_key`).
- State = `replay(definition, history)`; the engine never keeps state outside history. Every yielded command
  must match the recorded event (name, idempotency key, input digest, timer deadline); recorded results must
  equal replayed results. Divergence => `NonDeterminismError` => `FAILED_CLOSED`, nothing executes.
- Write-ahead + lease: `activity_started{worker, lease_until}` is appended with optimistic concurrency
  (`append(expected_len)`) BEFORE the activity runs. Another worker sees `BUSY` until the lease expires (injectable
  clock); a lost append race returns `CONFLICT`.
- Idempotency: result memo keyed by idempotency key (default `<instance>:<command-seq>:<activity>`), written before
  the completion event. A completed activity is never re-executed (even if the worker died before logging it).
  A crash DURING an activity is at-least-once with the same key (activities must be idempotent by key).
- Retries: `RetryPolicy(max_attempts, backoff)`; backoff is a persisted `retry_at`; `NonRetryableError` fails
  immediately; crashed attempts count towards `max_attempts`.
- Durable timers/signals: `wait_signal` persists `timer_started(fire_at)`; expiry is decided by the clock and
  recorded (`timer_fired`). Signals are buffered if they arrive before the wait. Late signal (history order after
  the deadline) is treated as expired by workflow code.
- Kill switch: checked before EVERY step (store error => halted). Halt is terminal (`workflow_halted`); resuming
  the switch does not revive the instance, and no compensation is attempted (the kill switch also blocks it) -
  operator remediation required.
- Fail closed: corrupt/tampered/deleted-middle history, non-determinism, storage/engine error, unknown activity.

### First workflow
1. `run_agent`: `ExecutionGuard.run` + `ToolGateway.call` (all existing gateway checks). Non-success => no retry.
2. `verify`: `TrustGate.evaluate_sync` over the output digest; DENY/INCONCLUSIVE => result `vetoed` + compensation.
3. Approval: durable timer (`approval_timeout_seconds`); expiry => `rejected` + compensation. Approver must be a
   non-agent principal, not the requester, decision approve/reject, bound to the verified digest; refused
   approvals are audited and ignored (workflow keeps waiting until the deadline).
4. `complete`: `TrustGate.consume_decision` on a `DecisionLedgerStore` (single use). Replayed/expired => fail closed.
Compensations (`revert_agent_output`) run in reverse order for vetoed/rejected/failed; compensation failures are
reported in `compensation_failed`, not hidden.

### Mapping to Temporal (documentation only, untested)
history -> event history; generator -> workflow function; activity+RetryPolicy -> `execute_activity`+`RetryPolicy`;
idempotency key -> activity id / business key; signal -> signal handler; durable timer -> `workflow.sleep` /
`wait_condition(timeout)`; `ctx.now()` -> `workflow.now()`; kill switch -> a guard activity before each step;
hash chain -> none (Temporal's store). Replay tests against Temporal's test environment are required before any claim.

## Not done / limitations
- Temporal adapter: stub only; `temporalio` not installed; no Temporal test environment run.
- PostgreSQL `WorkflowHistoryStore` (UNIQUE(instance_id, seq), insert-only) not written; the in-memory store is
  process-local so "kill the worker" is SIMULATED (BaseException from an activity / a store that raises at a chosen
  append); no real process-kill test.
- Truncation of the history tail is not detectable by the chain alone (needs an external head pointer / DB).
- Engine is synchronous (`TrustGate.evaluate_sync` cannot run inside a running event loop); no scheduler/poller:
  callers invoke `advance` (use `wake_at` to schedule). Task-manager status updates are not wired.
- Tools called by `run_agent` must themselves be idempotent (at-least-once on a mid-activity crash).
- Tenant authorization of `signal` callers is the API layer's job (not in the kernel).

## Tests
```
cd aurora
..\.venv\Scripts\python -m pytest -q -p no:cacheprovider tests/test_workflow_engine.py tests/test_workflow_task.py
```
Result: 43 passed (engine 22 + task 21, incl. parametrised approvers). 
Full suite (`cd aurora; ..\.venv\Scripts\python -m pytest -q -p no:cacheprovider`): 478 passed, 11 skipped, 0 failed
(1177 s on a loaded machine; previous baseline 435 passed, 11 skipped).
