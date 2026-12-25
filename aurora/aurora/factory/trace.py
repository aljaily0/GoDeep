"""End-to-end traceability graph.

Requirement -> design artifact -> prototype -> task -> execution (code change) -> build -> test / security finding ->
verification -> release -> deployment. Links point DOWNSTREAM (from the reason to what realizes / checks it). Only the
(from_type, relation, to_type) triples below are allowed; anything else is refused, so the graph keeps one meaning.
"""
from __future__ import annotations

from dataclasses import dataclass
from typing import Iterable

NODE_TYPES: tuple[str, ...] = (
    "product_version", "requirement", "design_artifact", "prototype", "task", "execution", "artifact", "build",
    "test_record", "security_finding", "verification", "release", "deployment", "job",
)

ALLOWED: frozenset[tuple[str, str, str]] = frozenset({
    ("requirement", "derives", "requirement"),
    ("requirement", "realized_by", "design_artifact"),
    ("requirement", "realized_by", "prototype"),
    ("requirement", "realized_by", "task"),
    ("requirement", "verified_by", "test_record"),
    ("design_artifact", "realized_by", "prototype"),
    ("design_artifact", "realized_by", "task"),
    ("prototype", "realized_by", "task"),
    ("task", "produced", "execution"),
    ("task", "produced", "artifact"),
    ("execution", "produced", "artifact"),
    ("execution", "built_into", "build"),
    ("build", "verified_by", "test_record"),
    ("build", "verified_by", "security_finding"),
    ("build", "verified_by", "verification"),
    ("execution", "verified_by", "verification"),
    ("verification", "approves", "release"),
    ("build", "packaged_in", "release"),
    ("release", "deployed_as", "deployment"),
    ("product_version", "includes", "requirement"),
    ("product_version", "includes", "release"),
    ("job", "produced", "artifact"),
    ("job", "produced", "verification"),
    ("job", "worked_on", "task"),
})
RELATIONS: tuple[str, ...] = tuple(sorted({r for _, r, _ in ALLOWED}))
ROOT_TYPES = frozenset({"product_version", "requirement"})     # may legitimately have no inbound link


class TraceError(ValueError):
    def __init__(self, code: str, message: str):
        super().__init__(message)
        self.code = code


@dataclass(frozen=True)
class Node:
    type: str
    id: str


@dataclass(frozen=True)
class Link:
    source: Node
    relation: str
    target: Node


def check_link(from_type: str, relation: str, to_type: str, from_id: str, to_id: str) -> None:
    if from_type not in NODE_TYPES or to_type not in NODE_TYPES:
        raise TraceError("unknown_node_type", "unknown node type")
    if (from_type, relation, to_type) not in ALLOWED:
        raise TraceError("link_not_allowed", f"{from_type} -{relation}-> {to_type} is not an allowed trace link")
    if from_type == to_type and from_id == to_id:
        raise TraceError("self_link", "a node cannot link to itself")


def orphans(nodes: Iterable[Node], links: Iterable[Link]) -> list[Node]:
    """Non-root nodes without any inbound link (records that lost their product context)."""
    inbound = {l.target for l in links}
    return sorted((n for n in nodes if n.type not in ROOT_TYPES and n not in inbound), key=lambda n: (n.type, n.id))


def requirement_coverage(requirements: Iterable[str], links: Iterable[Link]) -> dict:
    """A requirement is covered when it is realized by at least one downstream node (design, prototype or task) and
    verified when a test record verifies it. Returned as separate figures; never merged into one score."""
    reqs = sorted(set(requirements))
    links = list(links)
    realized = {l.source.id for l in links if l.source.type == "requirement" and l.relation == "realized_by"}
    verified = {l.source.id for l in links if l.source.type == "requirement" and l.relation == "verified_by"}
    return {"total": len(reqs), "realized": sorted(r for r in reqs if r in realized),
            "verified": sorted(r for r in reqs if r in verified),
            "unrealized": sorted(r for r in reqs if r not in realized),
            "unverified": sorted(r for r in reqs if r not in verified)}
