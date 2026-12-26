"""Manufacturing workflows as a validated Directed Acyclic Graph G = (V, E).

V = stations used by the product, E = finish-to-start dependencies. A workflow must be acyclic (Kahn's algorithm; a cycle is
rejected with its members), reference only known stations, and respect the governance gates below whenever both stations of a
gate are present (the gate station must be an ANCESTOR of the gated one, i.e. it cannot be bypassed by a parallel branch):

    S06 prototype            -> S07 prototype validation (a prototype is never used unvalidated)
    S07 prototype validation -> S08 planning            (no manufacturing plan before the prototype/scope is approved)
    S08 planning             -> S09 development          (no development before an approved plan)
    S11 build                -> S12 testing, S13 security
    S12, S13                 -> S14 independent verification
    S14 verification         -> S15 release              (no release without independent verification)
    S15 release              -> S16 deployment           (no deployment request without a release)

Rework never introduces a cycle: it creates a new workflow REVISION in which the reworked station and all its descendants are
redone; the number of revisions is bounded by `max_rework`.
"""
from __future__ import annotations

from collections import deque
from dataclasses import dataclass
from typing import Iterable, Mapping

from aurora.factory.stations import STATIONS_BY_ID

GATES: tuple[tuple[str, str], ...] = (
    ("S06", "S07"), ("S07", "S08"), ("S08", "S09"), ("S11", "S12"), ("S11", "S13"), ("S12", "S14"), ("S13", "S14"),
    ("S14", "S15"), ("S15", "S16"),
)


class WorkflowError(ValueError):
    def __init__(self, code: str, message: str, detail: object = None):
        super().__init__(message)
        self.code, self.detail = code, detail


@dataclass(frozen=True)
class WorkflowTemplate:
    id: str
    title: str
    stations: tuple[str, ...]
    edges: tuple[tuple[str, str], ...]
    max_rework: int = 3


def _chain(*ids: str) -> tuple[tuple[str, str], ...]:
    return tuple(zip(ids, ids[1:]))


_FULL_EDGES = (_chain("S01", "S02", "S03", "S04", "S05", "S06", "S07", "S08", "S09", "S10", "S11")
               + (("S11", "S12"), ("S11", "S13"), ("S12", "S14"), ("S13", "S14"))
               + _chain("S14", "S15", "S16", "S17", "S18"))
_SERVICE_EDGES = (_chain("S01", "S02", "S03", "S04", "S06", "S07", "S08", "S09", "S10", "S11")
                  + (("S11", "S12"), ("S11", "S13"), ("S12", "S14"), ("S13", "S14"))
                  + _chain("S14", "S15", "S16", "S17", "S18"))

TEMPLATES: tuple[WorkflowTemplate, ...] = (
    WorkflowTemplate("full_product", "Full product (all 18 stations)", tuple(f"S{i:02d}" for i in range(1, 19)), _FULL_EDGES),
    WorkflowTemplate("backend_service", "Backend service / API (no UX studio; PoC prototype)",
                     tuple(s for s in (f"S{i:02d}" for i in range(1, 19)) if s != "S05"), _SERVICE_EDGES),
    WorkflowTemplate("prototype_only", "Discovery to approved prototype", ("S01", "S02", "S05", "S06", "S07"),
                     _chain("S01", "S02", "S05", "S06", "S07"), max_rework=5),
)
TEMPLATES_BY_ID: Mapping[str, WorkflowTemplate] = {t.id: t for t in TEMPLATES}


def template(template_id: str) -> WorkflowTemplate:
    try:
        return TEMPLATES_BY_ID[template_id]
    except KeyError:
        raise WorkflowError("unknown_template", f"unknown workflow template {template_id!r}") from None


def predecessors(t: WorkflowTemplate) -> dict[str, set[str]]:
    pred: dict[str, set[str]] = {s: set() for s in t.stations}
    for a, b in t.edges:
        pred[b].add(a)
    return pred


def successors(t: WorkflowTemplate) -> dict[str, set[str]]:
    succ: dict[str, set[str]] = {s: set() for s in t.stations}
    for a, b in t.edges:
        succ[a].add(b)
    return succ


def topological_order(t: WorkflowTemplate) -> list[str]:
    """Kahn's algorithm, deterministic (ties broken by station id). Raises WorkflowError('cycle') with the cycle members."""
    pred = predecessors(t)
    indeg = {s: len(p) for s, p in pred.items()}
    succ = successors(t)
    ready = sorted(s for s, d in indeg.items() if d == 0)
    order: list[str] = []
    while ready:
        s = ready.pop(0)
        order.append(s)
        for n in sorted(succ[s]):
            indeg[n] -= 1
            if indeg[n] == 0:
                ready.append(n)
                ready.sort()
    if len(order) != len(t.stations):
        raise WorkflowError("cycle", "workflow contains a cycle", sorted(s for s, d in indeg.items() if d > 0))
    return order


def ancestors(t: WorkflowTemplate, station_id: str) -> set[str]:
    pred, seen, todo = predecessors(t), set(), deque([station_id])
    while todo:
        for p in pred.get(todo.popleft(), ()):
            if p not in seen:
                seen.add(p)
                todo.append(p)
    return seen


def descendants(t: WorkflowTemplate, station_id: str) -> set[str]:
    succ, seen, todo = successors(t), set(), deque([station_id])
    while todo:
        for n in succ.get(todo.popleft(), ()):
            if n not in seen:
                seen.add(n)
                todo.append(n)
    return seen


def validate(t: WorkflowTemplate) -> list[str]:
    """Return the topological order or raise WorkflowError (unknown/duplicate station, bad edge, cycle, bypassed gate)."""
    if not t.stations:
        raise WorkflowError("empty", "a workflow needs at least one station")
    if len(set(t.stations)) != len(t.stations):
        raise WorkflowError("duplicate_station", "a station appears twice")
    unknown = [s for s in t.stations if s not in STATIONS_BY_ID]
    if unknown:
        raise WorkflowError("unknown_station", "unknown station id(s)", unknown)
    members = set(t.stations)
    bad = [(a, b) for a, b in t.edges if a not in members or b not in members or a == b]
    if bad:
        raise WorkflowError("bad_edge", "edge endpoints must be distinct stations of the workflow", bad)
    if t.max_rework < 0:
        raise WorkflowError("bad_rework_limit", "max_rework must be >= 0")
    order = topological_order(t)
    for gate, gated in GATES:
        if gate in members and gated in members and gate not in ancestors(t, gated):
            raise WorkflowError("gate_bypassed", f"{gate} must precede {gated}", [gate, gated])
    return order


def ready_stations(t: WorkflowTemplate, completed: Iterable[str], active: Iterable[str] = ()) -> list[str]:
    """Stations whose every predecessor is completed and that are neither completed nor active (sorted)."""
    done, busy = set(completed), set(active)
    pred = predecessors(t)
    return sorted(s for s in t.stations if s not in done and s not in busy and pred[s] <= done)


def plan_rework(t: WorkflowTemplate, station_id: str, current_revision: int) -> tuple[int, list[str]]:
    """Rework from `station_id`: returns (new_revision, stations to redo in topological order). Bounded by max_rework."""
    if station_id not in t.stations:
        raise WorkflowError("unknown_station", f"{station_id} is not part of workflow {t.id}", [station_id])
    if current_revision + 1 > t.max_rework:
        raise WorkflowError("rework_limit_reached", f"rework limit {t.max_rework} reached", t.max_rework)
    redo = {station_id} | descendants(t, station_id)
    return current_revision + 1, [s for s in topological_order(t) if s in redo]


def template_json(t: WorkflowTemplate) -> dict:
    return {"id": t.id, "title": t.title, "stations": list(t.stations), "edges": [list(e) for e in t.edges],
            "max_rework": t.max_rework, "order": topological_order(t)}


for _t in TEMPLATES:      # the shipped templates are valid by construction (checked at import)
    validate(_t)
