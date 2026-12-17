"""Alert -> incident model (Phase 6). Deterministic, in-memory, tenant-scoped.

Alerts with the same (tenant, correlation key) fold into the one open incident (dedup); severity
only escalates. State machine: open -> triaged -> contained -> resolved -> closed (see
``LEGAL``). Every change appends a timeline event. Ingesting an alert is observation, not an
action: acting on the asset still needs a verified authorization at the gateway.
"""
from __future__ import annotations

import threading
from dataclasses import dataclass, field
from datetime import datetime
from enum import StrEnum
from typing import Callable
from uuid import uuid4

from .contracts import utc_now
from .principals import is_agent_principal


class Severity(StrEnum):
    LOW = "low"
    MEDIUM = "medium"
    HIGH = "high"
    CRITICAL = "critical"

    @property
    def rank(self) -> int:
        return ("low", "medium", "high", "critical").index(self.value)


class IncidentState(StrEnum):
    OPEN = "open"
    TRIAGED = "triaged"
    CONTAINED = "contained"
    RESOLVED = "resolved"
    CLOSED = "closed"


LEGAL: dict[IncidentState, frozenset[IncidentState]] = {
    IncidentState.OPEN: frozenset({IncidentState.TRIAGED, IncidentState.CLOSED}),
    IncidentState.TRIAGED: frozenset({IncidentState.CONTAINED, IncidentState.RESOLVED,
                                      IncidentState.CLOSED}),
    IncidentState.CONTAINED: frozenset({IncidentState.RESOLVED}),
    IncidentState.RESOLVED: frozenset({IncidentState.CLOSED, IncidentState.OPEN}),   # reopen
    IncidentState.CLOSED: frozenset(),
}


class IncidentError(Exception):
    pass


@dataclass(frozen=True)
class Alert:
    alert_id: str
    tenant_id: str
    source: str
    asset_id: str
    rule: str
    severity: Severity
    summary: str = ""
    correlation_key: str | None = None     # default: "<asset_id>:<rule>"
    observed_at: datetime | None = None

    @property
    def key(self) -> str:
        return self.correlation_key or f"{self.asset_id}:{self.rule}"


@dataclass(frozen=True)
class TimelineEvent:
    at: datetime
    kind: str            # alert_received | alert_deduplicated | state_changed | severity_raised | note
    actor: str
    detail: dict


@dataclass
class Incident:
    incident_id: str
    tenant_id: str
    asset_id: str
    correlation_key: str
    severity: Severity
    state: IncidentState = IncidentState.OPEN
    alert_ids: list[str] = field(default_factory=list)
    timeline: list[TimelineEvent] = field(default_factory=list)


class IncidentManager:
    def __init__(self, clock: Callable[[], datetime] = utc_now) -> None:
        self._clock = clock
        self._incidents: dict[str, Incident] = {}
        self._lock = threading.RLock()

    def _event(self, inc: Incident, kind: str, actor: str, **detail) -> None:
        inc.timeline.append(TimelineEvent(self._clock(), kind, actor, detail))

    def ingest(self, alert: Alert) -> tuple[Incident, bool]:
        """Returns (incident, created). A duplicate folds into the existing non-closed incident."""
        if not alert.tenant_id or not alert.asset_id:
            raise IncidentError("alert needs tenant and asset")
        with self._lock:
            for inc in self._incidents.values():
                if (inc.tenant_id == alert.tenant_id and inc.correlation_key == alert.key
                        and inc.state != IncidentState.CLOSED):
                    if alert.alert_id in inc.alert_ids:          # replayed alert: idempotent
                        return inc, False
                    inc.alert_ids.append(alert.alert_id)
                    self._event(inc, "alert_deduplicated", f"source:{alert.source}",
                                alert_id=alert.alert_id)
                    if alert.severity.rank > inc.severity.rank:
                        self._event(inc, "severity_raised", f"source:{alert.source}",
                                    old=inc.severity.value, new=alert.severity.value)
                        inc.severity = alert.severity
                    return inc, False
            inc = Incident(f"inc-{uuid4().hex[:12]}", alert.tenant_id, alert.asset_id, alert.key,
                           alert.severity, alert_ids=[alert.alert_id])
            self._incidents[inc.incident_id] = inc
            self._event(inc, "alert_received", f"source:{alert.source}", alert_id=alert.alert_id,
                        rule=alert.rule)
            return inc, True

    def get(self, tenant_id: str, incident_id: str) -> Incident | None:
        inc = self._incidents.get(incident_id)
        return inc if inc is not None and inc.tenant_id == tenant_id else None

    def transition(self, tenant_id: str, incident_id: str, target: IncidentState, actor: str,
                   **detail) -> Incident:
        with self._lock:
            inc = self.get(tenant_id, incident_id)
            if inc is None:
                raise IncidentError("unknown incident")
            if target not in LEGAL[inc.state]:
                raise IncidentError(f"illegal transition {inc.state.value} -> {target.value}")
            if target == IncidentState.CLOSED and (
                    not isinstance(actor, str) or is_agent_principal(actor)):
                raise IncidentError("only a non-agent principal may close an incident")
            self._event(inc, "state_changed", actor, old=inc.state.value, new=target.value,
                        **detail)
            inc.state = target
            return inc

    def note(self, tenant_id: str, incident_id: str, actor: str, **detail) -> None:
        with self._lock:
            inc = self.get(tenant_id, incident_id)
            if inc is None:
                raise IncidentError("unknown incident")
            self._event(inc, "note", actor, **detail)
