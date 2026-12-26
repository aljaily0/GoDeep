"""Bounded, low-cardinality Prometheus metrics for the outbox relay, agent kernel, kill switch, RLS check and
problem responses (increment 5). Rules: no organization/user/task/execution ids and no free text in any label.

Two kinds of metric:
  * process-local counters/gauges (incremented where the event happens; they live in the process that did the work,
    e.g. the relay counters live in the worker that runs the outbox relay);
  * DB-derived gauges (outbox backlog, kill switches) computed AT SCRAPE TIME by ``DbGaugesCollector`` so every API
    replica reports the same cluster-wide value regardless of which worker relays. The query runs unscoped (no RLS
    org context; the tenant_isolation policies allow that for the app role), with a short statement timeout and a
    small cache so a scrape storm cannot hammer the database. A DB failure never breaks /metrics: the gauges are
    omitted and ``aurora_db_gauges_scrape_ok`` is 0.
"""
from __future__ import annotations

import logging
import re
import threading
import time
from datetime import datetime, timezone

from prometheus_client import REGISTRY, Counter, Gauge, Histogram
from prometheus_client.core import GaugeMetricFamily

log = logging.getLogger("ai_business_os.metrics")

# ---- outbox relay (process-local; live in the process that relays) ---------------------------------------------
OUTBOX_PUBLISHED = Counter("aurora_outbox_published_total", "Outbox events published to the Redis stream")
OUTBOX_PUBLISH_FAILURES = Counter(
    "aurora_outbox_publish_failures_total",
    "Outbox publish failures: transient (Redis outage, never counted against the event) or poison (counted, "
    "dead-lettered at the limit)", ("kind",))
OUTBOX_RELAY_LOOP_FAILURES = Counter("aurora_outbox_relay_loop_failures_total",
                                     "Relay loop iterations that raised (the loop backs off and retries)")
OUTBOX_RELAY_LAST_SUCCESS = Gauge("aurora_outbox_relay_last_success_timestamp_seconds",
                                  "Unix time of the last relay loop iteration that completed without error")
OUTBOX_DEAD_LETTERED = Gauge("aurora_outbox_relay_dead_lettered_events",
                             "Dead-lettered, unpublished outbox events as of the last relay pass (requeue to retry)")
OUTBOX_HELD = Gauge("aurora_outbox_held_events",
                    "Live outbox events held back (not skipped) behind a dead-lettered earlier event of the same aggregate")
EVENT_CONSUMER_RESULTS = Counter(
    "aurora_event_consumer_results_total",
    "Event consumer outcomes: processed, duplicate, skipped (no handler), rejected (malformed/forged envelope), failed "
    "(handler error, redelivered), gap (earlier aggregate version missing, left pending), dead (max deliveries or "
    "sequence gap exceeded: poison stream)", ("consumer", "result"))
EVENT_CONSUMER_DURATION = Histogram(
    "aurora_event_consumer_processing_seconds",
    "Wall time of one delivered message (envelope check, tenant transaction, handler, commit, ack)", ("consumer",),
    buckets=(.005, .01, .025, .05, .1, .25, .5, 1, 2.5, 5, 10, 30))
EVENT_CONSUMER_REDELIVERIES = Counter(
    "aurora_event_consumer_redeliveries_total",
    "Deliveries of a message that had already been delivered before (crash/failure recovery via XAUTOCLAIM)", ("consumer",))
EVENT_CONSUMER_PENDING = Gauge(
    "aurora_event_consumer_pending_messages", "Entries in the consumer group's pending list (delivered, not yet acknowledged)",
    ("consumer",))
EVENT_CONSUMER_OLDEST_PENDING_AGE = Gauge(
    "aurora_event_consumer_oldest_pending_age_seconds",
    "Age (from the stream entry id) of the oldest pending entry of the consumer group; 0 when nothing is pending", ("consumer",))
EVENT_CONSUMER_LAG = Gauge(
    "aurora_event_consumer_lag_messages",
    "Entries of the stream not yet delivered to the group (XINFO GROUPS lag; pending count when the server does not report it)",
    ("consumer",))
EVENT_POISON_STREAM_LENGTH = Gauge(
    "aurora_event_poison_stream_length", "Entries in the poison stream of the event stream (metadata-only records)", ("consumer",))
EVENT_CONSUMER_LAST_SUCCESS = Gauge(
    "aurora_event_consumer_last_success_timestamp_seconds",
    "Unix time of the last consumer loop iteration that completed without error", ("consumer",))
EVENT_CONSUMER_LOOP_FAILURES = Counter(
    "aurora_event_consumer_loop_failures_total", "Consumer loop iterations that raised (the loop backs off and retries)",
    ("consumer",))

# ---- agent executions ------------------------------------------------------------------------------------------
AGENT_EXECUTIONS = Counter("aurora_agent_executions_total", "Governed agent executions by outcome",
                           ("status", "code"))
AGENT_EXECUTION_DURATION = Histogram(
    "aurora_agent_execution_duration_seconds", "Governed agent execution duration (kernel run incl. pre-checks)",
    ("status",), buckets=(0.005, 0.025, 0.1, 0.5, 1, 2.5, 5, 10, 30, 60, 120, 300))
_AGENT_STATUSES = frozenset({"succeeded", "failed", "blocked"})
_AGENT_CODES = frozenset({"agent_not_active", "permissions_outside_manifest", "agent_not_registered",
                          "agent_version_mismatch", "agent_execution_refused", "kernel_error",
                          "agent_execution_failed"})


def record_agent_execution(status: str, code: str | None, duration_seconds: float | None = None) -> None:
    """Bounded: status in {succeeded, failed, blocked, other}; code in the kernel's closed set, 'none' for success,
    'other' for anything else. Call only after the outcome is committed."""
    status = status if status in _AGENT_STATUSES else "other"
    label = "none" if not code else (code if code in _AGENT_CODES else "other")
    AGENT_EXECUTIONS.labels(status, label).inc()
    if duration_seconds is not None:
        AGENT_EXECUTION_DURATION.labels(status).observe(max(0.0, duration_seconds))


# ---- kill switch -------------------------------------------------------------------------------------------------
KILL_SWITCH_CHANGES = Counter("aurora_kill_switch_changes_total",
                              "Kill-switch state changes made through the admin API", ("scope", "state"))

# ---- AI gateway (Phase 2; telemetry only, never a substitute for the usage/audit records) ----------------------------
AI_REQUESTS = Counter("aurora_ai_requests_total", "AI gateway requests by outcome",
                      ("provider", "model", "purpose", "outcome", "classification"))
AI_REQUEST_SECONDS = Histogram("aurora_ai_request_duration_seconds", "AI gateway request latency (allowed requests)",
                               ("provider", "purpose"),
                               buckets=(0.05, 0.1, 0.25, 0.5, 1, 2.5, 5, 10, 30, 60, 120))
AI_TOKENS = Counter("aurora_ai_tokens_total", "Tokens accounted by the AI gateway", ("direction",))
AI_DENIALS = Counter("aurora_ai_denials_total", "AI gateway refusals by denial/failure code", ("code",))

# ---- deprecated legacy routes ------------------------------------------------------------------------------------
LEGACY_AGENT_RUN_CALLS = Counter("aurora_legacy_agent_run_calls_total",
                                 "Calls to the deprecated ungoverned POST /api/companies/{id}/agents/{id}/run route")

# ---- RLS startup check -------------------------------------------------------------------------------------------
RLS_SYSTEM_SCOPES = Counter("aurora_rls_system_scope_total",
                           "Opened RLS system (cross-tenant) scopes by fixed reason", ["reason"])
RLS_CHECK_OK = Gauge("aurora_rls_check_ok", "1 when the last RLS role/policy check found no problem, else 0")
RLS_CHECK_LAST_RUN = Gauge("aurora_rls_check_last_run_timestamp_seconds",
                           "Unix time of the last RLS role/policy check run (any outcome); alert when stale (V6-03)")
RLS_CHECK_PROBLEMS = Gauge("aurora_rls_check_problems",
                           "1 for each problem class found by the last RLS check (table names stripped)",
                           ("problem",))
RLS_PROBLEM_CLASSES = ("superuser", "bypassrls", "rls_not_forced", "rls_policy_missing", "rls_table_missing",
                       "role_unknown", "check_failed")


def record_rls_check(problems: list[str], check_failed: bool = False) -> None:
    found = {p.split(":", 1)[0] for p in problems}
    if check_failed:
        found.add("check_failed")
    RLS_CHECK_LAST_RUN.set(time.time())
    RLS_CHECK_OK.set(0 if found else 1)
    for cls in RLS_PROBLEM_CLASSES:
        RLS_CHECK_PROBLEMS.labels(cls).set(1 if cls in found else 0)


# ---- audit chain verification (increment 6; process-local, live in the worker that runs the job) -----------------
AUDIT_CHAIN_VERIFICATIONS = Counter(
    "aurora_audit_chain_verifications_total",
    "Per-organization audit chain verifications by result (valid, invalid, error; error includes chains that "
    "could not be verified, e.g. unknown key id)", ("result",))
AUDIT_CHAIN_LAST_VERIFIED = Gauge(
    "aurora_audit_chain_last_verified_timestamp_seconds",
    "Unix time the last verification sweep finished with every organization verified (no error)")
AUDIT_CHAIN_INVALID_ORGS = Gauge("aurora_audit_chain_invalid_orgs",
                                 "Organizations whose chain was proven invalid in the last sweep")
AUDIT_CHAIN_UNVERIFIABLE_ORGS = Gauge("aurora_audit_chain_unverifiable_orgs",
                                      "Organizations the last sweep could not verify (missing key, DB error)")

AUDIT_CHAIN_EVENTS_TOTAL = Gauge(
    "aurora_audit_chain_events",
    "Sum of the verified chain lengths (last seq) over all organizations in the last sweep. It must never decrease: "
    "alert on a drop (whole-chain deletion is only detectable against an external anchor, V6-02)")
AUDIT_CHAIN_ORGS_WITH_EVENTS = Gauge("aurora_audit_chain_orgs_with_events",
                                     "Organizations with a non-empty audit chain in the last sweep")

# ---- external anchoring of audit heads (V6-13 follow-up; docs/01-architecture/platform-architecture/AUDIT_ANCHORING_V6_13.md) ----------------------------------
AUDIT_ANCHOR_LAST_SUCCESS = Gauge(
    "aurora_audit_anchor_last_success_timestamp_seconds",
    "Unix time the last anchoring sweep finished with no failure (every organization with a newer head anchored)")
AUDIT_ANCHOR_FAILURES = Counter(
    "aurora_audit_anchor_failures_total",
    "Audit anchoring failures by reason (sink_error, chain_invalid, anchor_conflict, db_error, config); a failure is "
    "never a silent success", ("reason",))
AUDIT_ANCHORS_PUBLISHED = Counter("aurora_audit_anchors_published_total", "Audit head anchors written to the sink")

# ---- tool gateway denials ----------------------------------------------------------------------------------------
TOOL_DENIALS = Counter("aurora_tool_denials_total", "ToolGateway/guard tool denials by code", ("code",))
_TOOL_DENIAL_CODES = frozenset({"tool_blocked", "kill_switch", "tool_definition_changed", "injection_blocked",
                                "tool_not_allowed"})


def record_tool_denial(code: str | None) -> None:
    """Bounded: the aurora closed set of denial codes, anything else is 'other'."""
    TOOL_DENIALS.labels(code if code in _TOOL_DENIAL_CODES else "other").inc()


# ---- RFC 9457 problem responses ---------------------------------------------------------------------------------
PROBLEM_RESPONSES = Counter("aurora_problem_responses_total", "RFC 9457 problem responses by stable code",
                            ("code",))
_CODE_RE = re.compile(r"^[a-z][a-z0-9_]{1,63}$")
_MAX_DISTINCT_CODES = 64
_seen_codes: set[str] = set()
_seen_lock = threading.Lock()


def problem_code_label(code: str | None, status: int) -> str:
    """Codes are developer-chosen literals (never user input); still capped: a malformed code or the 65th distinct
    one is reported as 'other'. Responses without a code are 'http_<status>' for known statuses."""
    if not code:
        return f"http_{status}" if status in (400, 401, 403, 404, 405, 409, 422, 428, 429, 500, 503) else "http_other"
    if not _CODE_RE.match(code):
        return "other"
    with _seen_lock:
        if code in _seen_codes:
            return code
        if len(_seen_codes) >= _MAX_DISTINCT_CODES:
            return "other"
        _seen_codes.add(code)
    return code


def record_problem_response(code: str | None, status: int) -> None:
    PROBLEM_RESPONSES.labels(problem_code_label(code, status)).inc()


# ---- DB-derived gauges, evaluated at scrape time ---------------------------------------------------------------
class DbGaugesCollector:
    """Outbox backlog and kill-switch gauges. See the module docstring for why scrape-time."""

    def __init__(self, session_factory, cache_seconds: float = 10.0, statement_timeout_ms: int = 2000) -> None:
        self._factory = session_factory
        self._ttl = cache_seconds
        self._timeout_ms = statement_timeout_ms
        self._lock = threading.Lock()
        self._cached_at = float("-inf")
        self._cached: dict | None = None

    def _timeout(self, db) -> None:   # SET LOCAL lasts one transaction, so re-apply for each section
        from sqlalchemy import text
        if db.get_bind().dialect.name == "postgresql":
            db.execute(text(f"SET LOCAL statement_timeout = {int(self._timeout_ms)}"))

    def _query(self) -> dict:
        from sqlalchemy import func, select
        from app.models import OutboxEvent
        out: dict = {"ok": 1}
        db = self._factory()
        from app.rls_system import mark_system
        try:
            mark_system(db, "metrics_gauges")   # counts ACROSS tenants (no tenant ids exposed): explicit system scope
            self._timeout(db)
            pending = (OutboxEvent.published_at.is_(None)) & (OutboxEvent.dead_lettered_at.is_(None))
            row = db.execute(select(
                func.count().filter(pending), func.min(OutboxEvent.created_at).filter(pending),
                func.count().filter(OutboxEvent.dead_lettered_at.is_not(None)))).one()
            oldest = row[1]
            if oldest is not None and oldest.tzinfo is None:
                oldest = oldest.replace(tzinfo=timezone.utc)
            out["unpublished"] = int(row[0] or 0)
            out["dead"] = int(row[2] or 0)
            out["oldest_age"] = 0.0 if oldest is None else max(0.0, (datetime.now(timezone.utc) - oldest).total_seconds())
        except Exception:
            out["ok"] = 0
            log.warning("outbox gauges unavailable", exc_info=True)
        finally:
            db.rollback()
        try:
            from app.kernel_stores import kernel_kill_switches as ks
            self._timeout(db)
            rows = db.execute(select(ks.c.scope, func.count()).where(ks.c.active.is_(True)).group_by(ks.c.scope)).all()
            counts = {r[0]: int(r[1]) for r in rows}
            out["kill_global"] = min(1, counts.get("global", 0))
            out["kill_tenant"] = counts.get("tenant", 0)
        except Exception:
            out["ok"] = 0
            log.warning("kill-switch gauges unavailable", exc_info=True)
        finally:
            db.rollback()
            db.close()
        return out

    def _snapshot(self) -> dict:
        with self._lock:
            now = time.monotonic()
            if self._cached is None or now - self._cached_at >= self._ttl:
                try:
                    self._cached = self._query()
                except Exception:   # even connecting failed
                    log.warning("DB gauges unavailable", exc_info=True)
                    self._cached = {"ok": 0}
                self._cached_at = now
            return self._cached

    def collect(self):
        s = self._snapshot()
        ok = GaugeMetricFamily("aurora_db_gauges_scrape_ok", "1 when the DB-derived gauges were read successfully")
        ok.add_metric([], s["ok"])
        yield ok
        if "unpublished" in s:
            g = GaugeMetricFamily("aurora_outbox_unpublished_events", "Outbox events not yet published or dead-lettered")
            g.add_metric([], s["unpublished"])
            yield g
            g = GaugeMetricFamily("aurora_outbox_oldest_unpublished_age_seconds",
                                  "Age of the oldest unpublished outbox event (0 when empty)")
            g.add_metric([], s["oldest_age"])
            yield g
            g = GaugeMetricFamily("aurora_outbox_dead_lettered_events", "Dead-lettered outbox events (cluster-wide)")
            g.add_metric([], s["dead"])
            yield g
        if "kill_global" in s:
            g = GaugeMetricFamily("aurora_kill_switch_active",
                                  "Active kill switches: scope=global is 0/1, scope=tenant is the NUMBER of "
                                  "tenants with an active switch (never tenant ids)", labels=["scope"])
            g.add_metric(["global"], s["kill_global"])
            g.add_metric(["tenant"], s["kill_tenant"])
            yield g


_collector: DbGaugesCollector | None = None


def register_db_gauges(session_factory=None) -> DbGaugesCollector:
    """Idempotent. Called by the API at import and optionally by a worker that exposes /metrics."""
    global _collector
    if _collector is None:
        if session_factory is None:
            from app.db import SessionLocal as session_factory
        _collector = DbGaugesCollector(session_factory)
        REGISTRY.register(_collector)
    return _collector
