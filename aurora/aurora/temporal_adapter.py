"""Temporal adapter - UNTESTED, NOT WIRED, NOT A WORKING INTEGRATION.

``temporalio`` is not a dependency of aurora and no Temporal server/test environment has been
used. This module only documents the intended mapping (see docs/DURABLE_WORKFLOW_PHASE2.md)
and refuses to run without the library. Nothing imports it. Do not claim Temporal support
until replay/determinism tests run against Temporal's test environment.

Mapping: engine ``WorkflowHistoryStore``/event log -> Temporal event history; workflow
generator -> workflow function (``workflow.execute_activity`` / ``workflow.wait_condition``
with timeout); ``RetryPolicy`` -> ``temporalio.common.RetryPolicy``; idempotency key ->
activity id / business idempotency key; ``signal`` -> workflow signal handler; durable timer
-> ``workflow.sleep`` / ``wait_condition(timeout=)``; ``ctx.now()`` -> ``workflow.now()``;
kill-switch check -> a first activity of every step (Temporal workers cannot be gated
otherwise); history_key hash chain has no Temporal equivalent (rely on Temporal's own store).
"""
from __future__ import annotations


class TemporalUnavailableError(RuntimeError):
    pass


def require_temporalio():
    """Import ``temporalio`` lazily; raise a clear error if it is not installed."""
    try:
        import temporalio          # noqa: F401
    except ImportError as exc:
        raise TemporalUnavailableError(
            "temporalio is not installed; the Temporal adapter is an untested stub "
            "(adding the dependency requires approval)") from exc
    return temporalio


class TemporalWorkflowEngine:
    """UNIMPLEMENTED placeholder for the ``WorkflowEngine`` port."""

    def __init__(self, *args, **kwargs) -> None:
        require_temporalio()
        raise NotImplementedError("Temporal adapter is not implemented (UNTESTED stub)")
