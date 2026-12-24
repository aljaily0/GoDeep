"""Engineering Intelligence + Execution worker: the restart-safe recovery path (AURORA Phase 3, extended in Phase 4+5).

The API schedules a best-effort immediate advance of each run it creates; THIS worker is what guarantees progress: it
finds every running engineering analysis (any tenant, through the audited `engineering_worker` system scope), then works
each one in a tenant-scoped session. A run whose workflow was never started (API died after the commit) is started from
its persisted request; a run whose worker died mid-activity resumes from the durable, hash-chained history (completed
activities are memoised and are not executed again; a crash INSIDE an activity re-runs only that activity, which is
idempotent by (execution, artifact kind)).

Phase 4+5: running `engineering-executor` executions (governed code generation + sandboxed checks) are advanced the same
way, with the same per-run failure isolation. A worker that dies mid-execution leaves the hash-chained workflow history
exactly as persisted; the next pass resumes it (the dead attempt's lease expires, memoised activities are not repeated).

    python -m app.engineering_worker            # loop (ENGINEERING_WORKER_INTERVAL_SECONDS, default 5)
    python -m app.engineering_worker --once     # one pass, exit
"""
from __future__ import annotations

import argparse
import logging
import os
import time
from typing import Callable

from sqlalchemy import select
from sqlalchemy.orm import Session

from app import engineering_execution_service as exe
from app import engineering_service as svc
from app.models import KernelAgentExecution
from app.observability import configure_worker_logging
from app.problem import correlation_scope
from app.rls_system import system_session

log = logging.getLogger("ai_business_os.engineering_worker")


def pending_executions(session_factory: Callable[[], Session], *, limit: int = 10) -> list[tuple[int, int]]:
    """(organization_id, execution_id) of running engineering analyses, oldest first (cross-tenant, read only)."""
    with system_session("engineering_worker", session_factory) as db:
        rows = db.execute(select(KernelAgentExecution.organization_id, KernelAgentExecution.id).where(
            KernelAgentExecution.agent_id == svc.AGENT_ID, KernelAgentExecution.status == "running"
        ).order_by(KernelAgentExecution.id).limit(limit)).all()
    return [(int(o), int(i)) for o, i in rows]


def pending_executor_executions(session_factory: Callable[[], Session], *, limit: int = 10) -> list[tuple[int, int]]:
    """(organization_id, execution_id) of running governed executions (Phase 4+5), oldest first (cross-tenant, read only)."""
    with system_session("engineering_worker", session_factory) as db:
        rows = db.execute(select(KernelAgentExecution.organization_id, KernelAgentExecution.id).where(
            KernelAgentExecution.agent_id == exe.EXECUTOR_AGENT_ID, KernelAgentExecution.status == "running"
        ).order_by(KernelAgentExecution.id).limit(limit)).all()
    return [(int(o), int(i)) for o, i in rows]


def _correlation_of(db_factory: Callable[[], Session], org: int, execution_id: int) -> str | None:
    """The correlation id recorded when the run was requested (None when unknown: the scope then mints a `wrk-` id)."""
    try:
        with system_session("engineering_worker", db_factory) as db:
            return db.execute(select(KernelAgentExecution.correlation_id).where(
                KernelAgentExecution.organization_id == org, KernelAgentExecution.id == execution_id)).scalar()
    except Exception:                                                      # noqa: BLE001 - traceability must not block work
        return None


def advance_pending(db_factory: Callable[[], Session], *, limit: int = 10, kernel_provider: Callable | None = None,
                    runtime: svc.EngineeringRuntime | None = None, clock=None) -> int:
    """Advance up to `limit` running analyses and `limit` running executions once; returns how many were attempted. Never
    raises for one bad run."""
    if runtime is None:
        if kernel_provider is None:
            from app.agent_kernel import get_agent_kernel as kernel_provider
        runtime = svc.EngineeringRuntime(db_factory, kernel_provider)
    done = 0
    for org, execution_id in pending_executions(db_factory, limit=limit):
        try:
            with correlation_scope(_correlation_of(db_factory, org, execution_id)):
                svc.advance_execution(runtime, org, execution_id, clock=clock)
        except Exception:                                                  # noqa: BLE001 - isolate runs
            log.exception("engineering advance failed for execution %s", execution_id)
        done += 1
    for org, execution_id in pending_executor_executions(db_factory, limit=limit):
        try:
            with correlation_scope(_correlation_of(db_factory, org, execution_id)):
                exe.advance_execution(runtime, org, execution_id, clock=clock)
        except Exception:                                                  # noqa: BLE001 - isolate runs
            log.exception("engineering execution advance failed for execution %s", execution_id)
        done += 1
    return done


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="AURORA Engineering Intelligence worker")
    parser.add_argument("--once", action="store_true", help="run one pass and exit")
    parser.add_argument("--limit", type=int, default=10)
    args = parser.parse_args(argv)
    configure_worker_logging()
    from app.db import SessionLocal
    from app.agent_kernel import get_agent_kernel
    interval = max(1.0, float(os.getenv("ENGINEERING_WORKER_INTERVAL_SECONDS", "5")))
    runtime = svc.EngineeringRuntime(SessionLocal, get_agent_kernel)
    while True:
        try:
            advance_pending(SessionLocal, limit=args.limit, runtime=runtime)
        except Exception:                                                  # noqa: BLE001 - keep the loop alive
            log.exception("engineering worker pass failed")
        if args.once:
            return 0
        time.sleep(interval)


if __name__ == "__main__":
    raise SystemExit(main())
