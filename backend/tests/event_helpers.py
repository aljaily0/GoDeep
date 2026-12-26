"""Shared helpers for the Phase 6 eventing tests: an in-memory Redis stream with consumer groups and a valid-event factory."""
import time

from app.enterprise_core import enqueue_outbox_event


def task_payload(org, task_id=1, op="started", seq=1):
    return {"task_id": task_id, "organization_id": org, "operation": op, "seq": seq, "from_state": "approved",
            "to_state": "executing", "from_status": "approved", "to_status": "in_progress", "actor_kind": "user",
            "actor_user_id": 1, "reason": ""}


def make_event(db, org, aggregate_id=1, op="started", seq=1, commit=True):
    """A registered, valid task event written through the real producer helper (same transaction rules)."""
    row = enqueue_outbox_event(db, org, f"aurora.task.{op}.v1", "task", aggregate_id, task_payload(org, aggregate_id, op, seq))
    if commit:
        db.commit()
    return row


class FakeStreamRedis:
    """Just enough of redis-py for the relay (xadd) and the consumer (groups, xreadgroup, xautoclaim, xpending_range, xack)."""

    def __init__(self):
        self.streams: dict[str, list[tuple[str, dict]]] = {}
        self.groups: dict[tuple[str, str], dict] = {}
        self.n = 0
        self.xadd_kwargs: list[dict] = []
        self.autoclaim_calls: list[str] = []

    def xadd(self, stream, fields, maxlen=None, approximate=None, **kw):
        self.n += 1
        entry_id = f"{self.n}-0"
        self.streams.setdefault(stream, []).append((entry_id, dict(fields)))
        self.xadd_kwargs.append({"maxlen": maxlen, "approximate": approximate})
        return entry_id

    def entries(self, stream):
        return list(self.streams.get(stream, []))

    def xgroup_create(self, stream, group, id="0", mkstream=False):
        if (stream, group) in self.groups:
            raise Exception("BUSYGROUP Consumer Group name already exists")
        self.streams.setdefault(stream, [])
        self.groups[(stream, group)] = {"next": 0, "pending": {}}

    def xreadgroup(self, group, consumer, streams, count=None, block=None):
        out = []
        for stream, marker in streams.items():
            g = self.groups[(stream, group)]
            entries = self.streams.get(stream, [])[g["next"]:][:count]
            g["next"] += len(entries)
            for entry_id, _ in entries:
                g["pending"][entry_id] = {"consumer": consumer, "delivered": 1, "ts": time.monotonic()}
            if entries:
                out.append([stream, list(entries)])
        return out

    def xautoclaim(self, stream, group, consumer, min_idle_time, start_id="0-0", count=None):
        """Like Redis: scans the pending list from `start_id`, claims up to `count` idle entries, returns the id to continue from
        ("0-0" when the end was reached)."""
        g = self.groups[(stream, group)]
        data = dict(self.streams.get(stream, []))
        start = int(start_id.split("-")[0])
        eligible = [(i, p) for i, p in g["pending"].items()
                    if int(i.split("-")[0]) >= start and (time.monotonic() - p["ts"]) * 1000 >= min_idle_time]
        page = eligible if count is None else eligible[:count]
        claimed = []
        for entry_id, p in page:
            p.update(consumer=consumer, ts=time.monotonic(), delivered=p["delivered"] + 1)
            claimed.append((entry_id, data.get(entry_id)))
        more = eligible[len(page):]
        self.autoclaim_calls.append(start_id)
        return (more[0][0] if more else "0-0"), claimed, []

    def xpending(self, stream, group):
        pend = self.groups[(stream, group)]["pending"]
        ids = sorted(pend, key=lambda i: int(i.split("-")[0]))
        return {"pending": len(ids), "min": ids[0] if ids else None, "max": ids[-1] if ids else None, "consumers": []}

    def xinfo_groups(self, stream):
        return [{"name": g, "consumers": 1, "pending": len(v["pending"]), "last-delivered-id": "0-0",
                 "entries-read": v["next"], "lag": len(self.streams.get(stream, [])) - v["next"]}
                for (s, g), v in self.groups.items() if s == stream]

    def xlen(self, stream):
        return len(self.streams.get(stream, []))

    def ping(self):
        return True

    def xpending_range(self, stream, group, min, max, count):
        p = self.groups[(stream, group)]["pending"].get(min)
        if p is None:
            return []
        return [{"message_id": min, "consumer": p["consumer"], "time_since_delivered": 0, "times_delivered": p["delivered"]}]

    def xack(self, stream, group, *ids):
        for i in ids:
            self.groups[(stream, group)]["pending"].pop(i, None)
        return len(ids)

    def pending(self, stream, group):
        return list(self.groups[(stream, group)]["pending"])
