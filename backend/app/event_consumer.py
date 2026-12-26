"""Idempotent, tenant-safe consumer framework for the `aurora:events` stream (docs/01-architecture/platform-architecture/EVENTING.md).

STATUS: runtime framework. It registers no handler itself: the runnable process is `app.event_consumer_worker`
(`python -m app.event_consumer_worker`), which wires the first real handler registry (`app.event_handlers`). Only those two
modules import this one (tests/test_event_inbox.py guards that). Tests also drive it with test handlers.

Guarantees per message (Redis consumer group, at-least-once delivery):

  1. The envelope is validated against the contract registry (app.event_contracts.parse_envelope). A message whose event_id is not
     a UUID, whose organization_id is missing/invalid/unknown, whose type is unregistered, whose payload violates the contract or
     disagrees with the envelope tenant is REJECTED: counted, logged by reason only (never content), written as a metadata-only
     record to the poison stream `<stream>:poison`, XACKed, and NEVER processed.
  2. The handler runs in a TENANT-scoped session opened from the envelope's organization_id (set_rls_org). It is never given a
     system-scope session. By default the envelope must also match a real outbox row of THAT tenant (`verify_origin`): a forged
     envelope that names another tenant finds no row under that tenant's RLS and is rejected.
  3. Inbox: the (consumer_name, event_id) row is inserted with ON CONFLICT DO NOTHING in the SAME transaction as the handler's side
     effect and committed together with it; only then is the message XACKed. A redelivery finds the row, skips the handler and
     XACKs: handler side effects happen at most once per (consumer, event) even though delivery is at-least-once.
  3b. Version check: the envelope's `aggregate_seq` is compared with the consumer's cursor for that aggregate
     (`consumer_aggregate_cursors`, row-locked, advanced in the SAME transaction). <= last processed: duplicate, acked, no effect.
     > last + 1 (a gap): not processed and left pending; after `max_deliveries` it goes to the poison stream with reason
     `sequence_gap`. The relay itself HOLDS the later events of an aggregate behind a dead-lettered one, so a gap normally only appears
     when stream entries were trimmed or a consumer started midway; other aggregates are never blocked by it.
  4. A handler exception rolls the transaction back (inbox row included) and the message is NOT acknowledged: it stays pending and
     is redelivered (XAUTOCLAIM after `claim_min_idle_ms`). After `max_deliveries` deliveries it is moved to the poison stream
     (reason max_deliveries_exceeded) and acknowledged: a poison message cannot loop forever.

Handler contract: `handler(db, envelope)`; use `db` for every write, do NOT commit or roll back (the framework commits once, together
with the inbox row), keep it idempotent anyway where it also talks to the outside world (an external call is not rolled back).
"""
from __future__ import annotations

import logging
import os
import socket
import time
from typing import Callable, Mapping

from sqlalchemy import select, update
from sqlalchemy.orm import Session

from app.enterprise_core import set_rls_org
from app.event_contracts import Envelope, EnvelopeRejected, parse_envelope
from app.metrics import (EVENT_CONSUMER_DURATION, EVENT_CONSUMER_LAG, EVENT_CONSUMER_OLDEST_PENDING_AGE, EVENT_CONSUMER_PENDING,
                         EVENT_CONSUMER_REDELIVERIES, EVENT_CONSUMER_RESULTS, EVENT_POISON_STREAM_LENGTH)
from app.models import Company, ConsumerAggregateCursor, OutboxEvent, ProcessedEvent, now_utc
from app.problem import correlation_scope

log = logging.getLogger("ai_business_os.event_consumer")

DEFAULT_GROUP = "aurora-consumers"
Handler = Callable[[Session, Envelope], None]


def _text(v) -> str:
    return v.decode("utf-8", "replace") if isinstance(v, bytes) else str(v)


def _insert_inbox(db: Session, consumer: str, env: Envelope) -> bool:
    """INSERT ... ON CONFLICT DO NOTHING; True when this call claimed the event (first processing)."""
    values = {"consumer_name": consumer, "event_id": env.event_id, "organization_id": env.organization_id,
              "event_type": env.event_type, "processed_at": now_utc()}
    if db.get_bind().dialect.name == "postgresql":
        from sqlalchemy.dialects.postgresql import insert
    else:
        from sqlalchemy.dialects.sqlite import insert
    res = db.execute(insert(ProcessedEvent.__table__).values(**values).on_conflict_do_nothing(
        index_elements=["consumer_name", "event_id"]).returning(ProcessedEvent.__table__.c.event_id))
    return res.first() is not None       # RETURNING yields a row only when this call inserted it (not rowcount: driver dependent)


def _advance_cursor(db: Session, consumer: str, env: Envelope) -> str:
    """Version check per (consumer, aggregate), row-locked: 'ok' (aggregate_seq == last+1, cursor advanced), 'duplicate'
    (<= last: already processed) or 'gap' (> last+1: an earlier version has not been processed yet)."""
    cur = ConsumerAggregateCursor.__table__
    if db.get_bind().dialect.name == "postgresql":
        from sqlalchemy.dialects.postgresql import insert
    else:
        from sqlalchemy.dialects.sqlite import insert
    db.execute(insert(cur).values(consumer_name=consumer, organization_id=env.organization_id,
                                  aggregate_type=env.aggregate_type, aggregate_id=env.aggregate_id, last_seq=0,
                                  updated_at=now_utc()).on_conflict_do_nothing(
        index_elements=["consumer_name", "organization_id", "aggregate_type", "aggregate_id"]))
    where = (cur.c.consumer_name == consumer, cur.c.organization_id == env.organization_id,
             cur.c.aggregate_type == env.aggregate_type, cur.c.aggregate_id == env.aggregate_id)
    last = db.execute(select(cur.c.last_seq).where(*where).with_for_update()).scalar() or 0
    if env.aggregate_seq <= last:
        return "duplicate"
    if env.aggregate_seq != last + 1:
        return "gap"
    db.execute(update(cur).where(*where).values(last_seq=env.aggregate_seq, updated_at=now_utc()))
    return "ok"


class EventConsumer:
    def __init__(self, redis_client, session_factory: Callable[[], Session], *, name: str,
                 handlers: Mapping[str, Handler], stream: str | None = None, group: str = DEFAULT_GROUP,
                 consumer_id: str | None = None, max_deliveries: int = 5, claim_min_idle_ms: int = 60_000,
                 verify_origin: bool = True, poison_maxlen: int = 10_000):
        if not name or len(name) > 80:
            raise ValueError("consumer name is required (1..80 chars)")
        if max_deliveries < 1:
            raise ValueError("max_deliveries must be >= 1")
        from app.distributed_runtime import EVENT_STREAM
        self.redis, self.session_factory, self.name, self.handlers = redis_client, session_factory, name, dict(handlers)
        self.stream, self.group = stream or EVENT_STREAM, group
        self.consumer_id = consumer_id or f"{socket.gethostname()}-{os.getpid()}"
        self.max_deliveries, self.claim_min_idle_ms, self.verify_origin = max_deliveries, claim_min_idle_ms, verify_origin
        self.poison_stream, self.poison_maxlen = f"{self.stream}:poison", poison_maxlen
        self._claim_cursor = "0-0"                    # XAUTOCLAIM scan position: continues where the previous page ended

    # -- plumbing ------------------------------------------------------------------------------------------------------
    def ensure_group(self) -> None:
        try:
            self.redis.xgroup_create(self.stream, self.group, id="0", mkstream=True)
        except Exception as exc:                      # BUSYGROUP: already exists
            if "BUSYGROUP" not in str(exc):
                raise

    def _result(self, result: str) -> None:
        EVENT_CONSUMER_RESULTS.labels(self.name, result).inc()

    def _ack(self, msg_id) -> None:
        self.redis.xack(self.stream, self.group, msg_id)

    def _poison(self, msg_id, fields: Mapping, reason: str) -> None:
        """Metadata-only record (ids and a machine reason, never the payload), then acknowledge."""
        def short(k: str) -> str:
            v = fields.get(k, fields.get(k.encode()))
            return _text(v)[:64] if v is not None else ""
        record = {"reason": reason, "consumer": self.name, "source_stream": self.stream, "source_id": _text(msg_id),
                  "event_id": short("event_id"), "event_type": short("event_type"), "organization_id": short("organization_id")}
        self.redis.xadd(self.poison_stream, record, maxlen=self.poison_maxlen, approximate=True)
        self._ack(msg_id)

    def _deliveries(self, msg_id) -> int:
        try:
            info = self.redis.xpending_range(self.stream, self.group, min=msg_id, max=msg_id, count=1)
            return int(info[0]["times_delivered"]) if info else 1
        except Exception:                             # unknown: treat as the first delivery (never drops a message)
            return 1

    # -- one message ---------------------------------------------------------------------------------------------------
    def handle_message(self, msg_id, fields: Mapping) -> str:
        """Process ONE delivered message; returns processed | duplicate | skipped | rejected | failed | gap | dead.
        The whole message is timed (aurora_event_consumer_processing_seconds)."""
        started = time.perf_counter()
        try:
            return self._handle_message(msg_id, fields)
        finally:
            EVENT_CONSUMER_DURATION.labels(self.name).observe(time.perf_counter() - started)

    def _handle_message(self, msg_id, fields: Mapping) -> str:
        try:
            env = parse_envelope(fields)
        except EnvelopeRejected as rej:
            log.warning("event rejected: %s", rej.reason, extra={"consumer": self.name, "reject_reason": rej.reason})
            self._poison(msg_id, fields, rej.reason)
            self._result("rejected")
            return "rejected"
        with correlation_scope(env.correlation_id):   # every log line of this message carries the event's correlation id
            return self._handle_envelope(msg_id, fields, env)

    def _handle_envelope(self, msg_id, fields: Mapping, env: Envelope) -> str:
        ctx = {"consumer": self.name, "event_id": env.event_id, "event_type": env.event_type,
               "organization_id": env.organization_id, "aggregate_type": env.aggregate_type, "aggregate_id": env.aggregate_id}
        deliveries = self._deliveries(msg_id)
        if deliveries > 1:
            EVENT_CONSUMER_REDELIVERIES.labels(self.name).inc()
        if deliveries > self.max_deliveries:
            log.error("event exceeded %d deliveries: moved to the poison stream", self.max_deliveries, extra=ctx)
            self._poison(msg_id, fields, "max_deliveries_exceeded")
            self._result("dead")
            return "dead"
        handler = self.handlers.get(env.event_type)
        if handler is None:
            self._ack(msg_id)
            self._result("skipped")
            return "skipped"
        db = self.session_factory()
        try:
            set_rls_org(db, env.organization_id)      # tenant scope from the envelope; never system scope
            if db.get(Company, env.organization_id) is None:
                db.rollback()
                self._poison(msg_id, fields, "organization_unknown")
                self._result("rejected")
                return "rejected"
            if self.verify_origin and db.execute(select(OutboxEvent.id).where(
                    OutboxEvent.id == env.event_id, OutboxEvent.organization_id == env.organization_id,
                    OutboxEvent.event_type == env.event_type)).first() is None:
                db.rollback()
                log.warning("event rejected: no outbox record of this tenant matches the envelope", extra=ctx)
                self._poison(msg_id, fields, "origin_not_found")
                self._result("rejected")
                return "rejected"
            if not _insert_inbox(db, self.name, env):
                db.rollback()
                self._ack(msg_id)
                self._result("duplicate")
                return "duplicate"
            verdict = _advance_cursor(db, self.name, env)
            if verdict == "duplicate":                  # an older or equal version of this aggregate was already processed
                db.rollback()
                self._ack(msg_id)
                self._result("duplicate")
                return "duplicate"
            if verdict == "gap":                        # an earlier version is missing: do NOT process, leave pending for redelivery
                db.rollback()
                if deliveries >= self.max_deliveries:
                    log.error("event still has a sequence gap after %d deliveries: poison", self.max_deliveries, extra=ctx)
                    self._poison(msg_id, fields, "sequence_gap")
                    self._result("dead")
                    return "dead"
                log.warning("event has a sequence gap (aggregate_seq=%d): left pending", env.aggregate_seq, extra=ctx)
                self._result("gap")
                return "gap"
            handler(db, env)
            db.commit()                               # side effect + inbox row become durable together
        except Exception as exc:
            db.rollback()
            log.error("event handler failed (%s): left pending for redelivery", type(exc).__name__, extra=ctx)
            self._result("failed")
            return "failed"
        finally:
            db.close()
        self._ack(msg_id)                             # a crash before this line only causes a (deduplicated) redelivery
        self._result("processed")
        log.info("event processed", extra=ctx)
        return "processed"

    # -- polling -------------------------------------------------------------------------------------------------------
    def _claim_stale(self, count: int) -> list:
        """One XAUTOCLAIM page. The scan position (`next_id`) is kept between calls so a long pending list is walked page by page
        instead of re-reading the first `count` entries forever; "0-0" (end of the list) restarts the scan."""
        claimed = self.redis.xautoclaim(self.stream, self.group, self.consumer_id, min_idle_time=self.claim_min_idle_ms,
                                        start_id=self._claim_cursor, count=count)
        next_id = _text(claimed[0]) if claimed else "0-0"
        self._claim_cursor = next_id if next_id and next_id != "0-0" else "0-0"
        return claimed[1] if len(claimed) > 1 else []     # (next_id, messages[, deleted_ids]) across redis-py versions

    def run_once(self, count: int = 10, block_ms: int | None = None,
                 should_stop: Callable[[], bool] | None = None) -> dict[str, int]:
        """Reclaim stale pending messages, then read new ones; returns outcome counts.

        `should_stop` is checked BETWEEN messages only: the message being processed always finishes (its transaction is never
        interrupted); messages already fetched but not started stay pending and are re-claimed after `claim_min_idle_ms`."""
        self.ensure_group()
        out: dict[str, int] = {}
        batches = [self._claim_stale(count)]
        resp = self.redis.xreadgroup(self.group, self.consumer_id, {self.stream: ">"}, count=count, block=block_ms or None)
        for _stream, messages in resp or []:
            batches.append(messages)
        for messages in batches:
            for msg_id, fields in messages:
                if should_stop is not None and should_stop():
                    return out
                if fields is None:                    # entry trimmed while pending
                    self._ack(msg_id)
                    continue
                result = self.handle_message(msg_id, fields)
                out[result] = out.get(result, 0) + 1
        return out

    def refresh_gauges(self) -> None:
        """Pending / oldest-pending age / lag / poison-stream length for this consumer group (best effort: a Redis error leaves
        the previous values and never raises)."""
        try:
            pending, oldest = 0, 0.0
            summary = self.redis.xpending(self.stream, self.group)
            if summary:
                pending = int(summary.get("pending", 0) or 0)
                low = summary.get("min")
                if pending and low:
                    try:
                        oldest = max(0.0, time.time() - int(_text(low).split("-")[0]) / 1000.0)
                    except ValueError:
                        oldest = 0.0
            lag = None
            for g in self.redis.xinfo_groups(self.stream):
                if _text(g.get("name")) == self.group:
                    lag = g.get("lag")
                    break
            EVENT_CONSUMER_PENDING.labels(self.name).set(pending)
            EVENT_CONSUMER_OLDEST_PENDING_AGE.labels(self.name).set(oldest)
            EVENT_CONSUMER_LAG.labels(self.name).set(pending if lag is None else int(lag))   # older servers: no lag field
            EVENT_POISON_STREAM_LENGTH.labels(self.name).set(self.redis.xlen(self.poison_stream))
        except Exception:
            log.warning("consumer gauges not refreshed (redis error)", extra={"consumer": self.name})


def run_consumer_loop(consumer: EventConsumer, should_stop: Callable[[], bool], *, idle_seconds: float = 1.0,
                      batch: int = 10, block_ms: int | None = None, sleep: Callable[[float], None] = time.sleep,
                      on_tick: Callable[[bool], None] | None = None) -> None:
    """Loop until should_stop(). `block_ms` makes the Redis read itself the idle wait (no extra sleep); `on_tick(ok)` is called after
    every iteration (ok=False when it raised) for heartbeats and gauges. A failing iteration backs off 5x idle_seconds."""
    while not should_stop():
        try:
            done = consumer.run_once(count=batch, block_ms=block_ms, should_stop=should_stop)
        except Exception:
            log.exception("event consumer loop failed; backing off")
            if on_tick:
                on_tick(False)
            sleep(idle_seconds * 5)
            continue
        if on_tick:
            on_tick(True)
        if not done and not block_ms:
            sleep(idle_seconds)
