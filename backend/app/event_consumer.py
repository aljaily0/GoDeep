"""Idempotent, tenant-safe consumer framework for the `aurora:events` stream (docs/01-architecture/platform-architecture/EVENTING.md).

STATUS: framework only. There is NO production consumer today and this module registers no handler; nothing in the application
starts it. It exists so that the first real consumer inherits the guarantees below instead of re-inventing them. Tests drive it
with a test handler.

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
from app.metrics import EVENT_CONSUMER_RESULTS
from app.models import Company, ConsumerAggregateCursor, OutboxEvent, ProcessedEvent, now_utc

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
        """Process ONE delivered message; returns processed | duplicate | skipped | rejected | failed | dead."""
        try:
            env = parse_envelope(fields)
        except EnvelopeRejected as rej:
            log.warning("event rejected: %s", rej.reason)
            self._poison(msg_id, fields, rej.reason)
            self._result("rejected")
            return "rejected"
        if self._deliveries(msg_id) > self.max_deliveries:
            log.error("event %s exceeded %d deliveries: moved to the poison stream", env.event_id, self.max_deliveries)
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
                log.warning("event rejected: no outbox record of this tenant matches the envelope")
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
                if self._deliveries(msg_id) >= self.max_deliveries:
                    log.error("event %s still has a sequence gap after %d deliveries: poison", env.event_id, self.max_deliveries)
                    self._poison(msg_id, fields, "sequence_gap")
                    self._result("dead")
                    return "dead"
                self._result("gap")
                return "gap"
            handler(db, env)
            db.commit()                               # side effect + inbox row become durable together
        except Exception as exc:
            db.rollback()
            log.error("event %s handler failed (%s): left pending for redelivery", env.event_id, type(exc).__name__)
            self._result("failed")
            return "failed"
        finally:
            db.close()
        self._ack(msg_id)                             # a crash before this line only causes a (deduplicated) redelivery
        self._result("processed")
        return "processed"

    # -- polling -------------------------------------------------------------------------------------------------------
    def run_once(self, count: int = 10, block_ms: int | None = None) -> dict[str, int]:
        """Reclaim stale pending messages, then read new ones; returns outcome counts."""
        self.ensure_group()
        out: dict[str, int] = {}
        batches = []
        claimed = self.redis.xautoclaim(self.stream, self.group, self.consumer_id, min_idle_time=self.claim_min_idle_ms,
                                        start_id="0-0", count=count)
        batches.append(claimed[1] if len(claimed) > 1 else [])    # (next_id, messages[, deleted_ids]) across redis-py versions
        resp = self.redis.xreadgroup(self.group, self.consumer_id, {self.stream: ">"}, count=count, block=block_ms)
        for _stream, messages in resp or []:
            batches.append(messages)
        for messages in batches:
            for msg_id, fields in messages:
                if fields is None:                    # entry trimmed while pending
                    self._ack(msg_id)
                    continue
                result = self.handle_message(msg_id, fields)
                out[result] = out.get(result, 0) + 1
        return out


def run_consumer_loop(consumer: EventConsumer, should_stop: Callable[[], bool], *, idle_seconds: float = 1.0,
                      batch: int = 10, sleep: Callable[[float], None] = time.sleep) -> None:
    while not should_stop():
        try:
            done = consumer.run_once(count=batch)
        except Exception:
            log.exception("event consumer loop failed; backing off")
            sleep(idle_seconds * 5)
            continue
        if not done:
            sleep(idle_seconds)
