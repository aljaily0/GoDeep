"""Periodic integrity jobs for the worker process (increment 6): audit-chain verification and RLS re-check.

Both are off unless their interval (seconds) is > 0 (AUDIT_VERIFY_INTERVAL_SECONDS, RLS_RECHECK_INTERVAL_SECONDS).
RLS: the app role is NOSUPERUSER NOBYPASSRLS and is never given more. The tenant_isolation policies are unrestricted
only while `app.current_org_id` is unset, so this job does NOT rely on that: it lists organizations (companies has no
RLS) and verifies each one in its OWN session/transaction scoped with set_rls_org(), i.e. it sees exactly that
organization's audit rows, the same as the API does. No organization id is ever a metric label.
"""
from __future__ import annotations

import hashlib
import logging
import time
from typing import Callable

from sqlalchemy import select

from app.enterprise_core import (
    rls_policy_problems, rls_role_problems, set_rls_org, verify_audit_chain,
)
from app.metrics import (
    AUDIT_CHAIN_EVENTS_TOTAL, AUDIT_CHAIN_INVALID_ORGS, AUDIT_CHAIN_LAST_VERIFIED, AUDIT_CHAIN_ORGS_WITH_EVENTS, AUDIT_CHAIN_UNVERIFIABLE_ORGS, AUDIT_CHAIN_VERIFICATIONS,
    record_rls_check,
)
from app.audit_anchor import anchor_all_audit_heads, anchor_context, apply_anchor_check
from app.models import Company

log = logging.getLogger("ai_business_os.integrity")


def verify_all_audit_chains(session_factory, *, now: Callable[[], float] = time.time) -> dict:
    """One sweep. Returns {"valid": n, "invalid": n, "error": n, "organizations": n}."""
    counts = {"valid": 0, "invalid": 0, "error": 0}
    anchor_lines: list[str] = []        # "org:last_seq:last_hash" of every VALID chain, for the external anchor
    try:
        anchors = anchor_context()          # None = no sink configured: chain-only verification (as before)
    except Exception:                       # inconsistent anchor configuration: cannot compare, fail closed
        log.exception("audit anchor configuration is invalid", extra={"event": "audit_anchor_config_invalid"})
        AUDIT_CHAIN_VERIFICATIONS.labels("error").inc()
        AUDIT_CHAIN_UNVERIFIABLE_ORGS.set(1)
        return {**counts, "error": 1, "organizations": 0}
    lister = session_factory()
    try:
        org_ids = [r[0] for r in lister.execute(select(Company.id).order_by(Company.id))]
    except Exception:
        lister.rollback()
        log.exception("audit chain sweep could not list organizations", extra={"event": "audit_chain_sweep_failed"})
        AUDIT_CHAIN_VERIFICATIONS.labels("error").inc()
        AUDIT_CHAIN_UNVERIFIABLE_ORGS.set(0)    # unknown, not zero: AUDIT_CHAIN_LAST_VERIFIED is not advanced either
        return {**counts, "error": 1, "organizations": 0}
    finally:
        lister.close()
    for org_id in org_ids:
        db = session_factory()
        try:
            set_rls_org(db, org_id)
            res = apply_anchor_check(db, org_id, anchors, verify_audit_chain(db, org_id))
        except Exception:
            db.rollback()
            counts["error"] += 1
            AUDIT_CHAIN_VERIFICATIONS.labels("error").inc()
            log.exception("audit chain verification failed to run", extra={
                "event": "audit_chain_verify_error", "organization_id": org_id})
            continue
        finally:
            db.rollback()
            db.close()
        reason = res.get("reason")
        if res["valid"]:
            counts["valid"] += 1
            if res.get("last_seq"):
                anchor_lines.append(f"{org_id}:{res['last_seq']}:{res['last_hash']}")
            AUDIT_CHAIN_VERIFICATIONS.labels("valid").inc()
        elif reason in ("key_unavailable", "unknown_algorithm", "anchor_unreadable", "anchor_key_unavailable"):     # cannot be verified: fail closed, never valid
            counts["error"] += 1
            AUDIT_CHAIN_VERIFICATIONS.labels("error").inc()
            log.error("audit chain UNVERIFIABLE", extra={
                "event": "audit_chain_unverifiable", "organization_id": org_id, "reason": reason,
                "key_id": res.get("key_id"), "first_invalid_seq": res.get("first_invalid_seq")})
        else:
            counts["invalid"] += 1
            AUDIT_CHAIN_VERIFICATIONS.labels("invalid").inc()
            log.error("audit chain INVALID", extra={
                "event": "audit_chain_invalid", "organization_id": org_id, "reason": reason or "hash_mismatch",
                "first_invalid_seq": res.get("first_invalid_seq"), "checked": res.get("checked")})
    AUDIT_CHAIN_INVALID_ORGS.set(counts["invalid"])
    AUDIT_CHAIN_UNVERIFIABLE_ORGS.set(counts["error"])
    if counts["error"] == 0:
        AUDIT_CHAIN_LAST_VERIFIED.set(now())
    # External anchor (V6-02): whole-chain deletion (events + head) cannot be seen from inside the database. Each sweep
    # logs a digest over every verified (org, last_seq, last_hash) and exports totals; ship the log line / metrics to
    # storage the DB attacker cannot write. Totals must never decrease. Hashes are not secret (no key material).
    total = sum(int(line.split(":")[1]) for line in anchor_lines)
    AUDIT_CHAIN_EVENTS_TOTAL.set(total)
    AUDIT_CHAIN_ORGS_WITH_EVENTS.set(len(anchor_lines))
    anchor = hashlib.sha256("\n".join(anchor_lines).encode("utf-8")).hexdigest()
    log.info("audit chain anchor", extra={"event": "audit_chain_anchor", "anchor": anchor, "orgs_with_events": len(anchor_lines),
                                          "events_total": total, "invalid": counts["invalid"], "error": counts["error"]})
    return {**counts, "organizations": len(org_ids), "anchor": anchor, "events_total": total}


_last_rls_ok: bool | None = None


def recheck_rls(engine) -> list[str]:
    """Re-run the startup RLS role/policy check, update aurora_rls_check_* and log ERROR on any problem
    (flagging a regression when the previous check was clean). Never raises."""
    global _last_rls_ok
    try:
        with engine.connect() as conn:
            problems = rls_role_problems(conn) + rls_policy_problems(conn)
    except Exception:
        record_rls_check([], check_failed=True)
        log.error("periodic RLS re-check could not complete", exc_info=True,
                  extra={"event": "rls_recheck_failed", "regression": _last_rls_ok is True})
        _last_rls_ok = False
        return ["check_failed"]
    record_rls_check(problems)
    if problems:
        log.error("periodic RLS re-check found problems", extra={
            "event": "rls_recheck_problems", "rls_problems": problems, "regression": _last_rls_ok is True})
    _last_rls_ok = not problems
    return problems


def run_integrity_jobs(session_factory, engine, should_stop: Callable[[], bool], *, audit_interval: float,
                       rls_interval: float, anchor_interval: float = 0, tick: float = 1.0, sleep: Callable[[float], None] = time.sleep,
                       clock: Callable[[], float] = time.monotonic) -> None:
    """Single loop; each enabled job runs immediately, then every `interval` seconds. A job error never kills
    the loop. Several workers may run this concurrently: both jobs are read-only, so it is merely redundant."""
    jobs = []
    if audit_interval and audit_interval > 0:
        jobs.append(["audit_chain", float(audit_interval), lambda: verify_all_audit_chains(session_factory), 0.0])
    if anchor_interval and anchor_interval > 0:
        jobs.append(["audit_anchor", float(anchor_interval), lambda: anchor_all_audit_heads(session_factory), 0.0])
    if rls_interval and rls_interval > 0:
        jobs.append(["rls_recheck", float(rls_interval), lambda: recheck_rls(engine), 0.0])
    while jobs and not should_stop():
        t = clock()
        for job in jobs:
            if t >= job[3]:
                try:
                    job[2]()
                except Exception:
                    log.exception("integrity job crashed", extra={"event": "integrity_job_crashed", "job": job[0]})
                job[3] = clock() + job[1]
        sleep(tick)
