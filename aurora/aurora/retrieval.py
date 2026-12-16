"""Tenant-scoped vector store, PII redaction, ingestion and retrieval (Phase 5 core).

Guarantees (see docs/AI_DATA_PHASE5.md): every store operation takes a ``TenantContext``;
the collection is derived from the tenant id (no API to name a collection or filter on tenant),
and each stored record is re-checked on read (fail closed). Retrieved text is returned as
``Tainted`` with ``Provenance.RETRIEVED``. A Qdrant adapter is NOT implemented here.
Mapping if one is written: one collection per tenant ``aurora_t_<tenant>`` (or one collection
with a mandatory tenant payload filter AND per-tenant API-key/JWT claims), region = cluster.
"""
from __future__ import annotations

import hashlib
import math
import re
import threading
from dataclasses import dataclass, field
from enum import IntEnum
from typing import Any, Mapping, Protocol, Sequence, runtime_checkable

from .contracts import utc_now
from .taint import Provenance, Tainted, untrusted


class TenantContextError(Exception):
    """Missing/invalid tenant context, or a residency / isolation violation. Fail closed."""


class Classification(IntEnum):
    PUBLIC = 0
    INTERNAL = 1
    CONFIDENTIAL = 2
    RESTRICTED = 3


_TENANT_RE = re.compile(r"^[a-z0-9][a-z0-9_-]{0,62}$")


@dataclass(frozen=True)
class TenantContext:
    tenant_id: str
    clearance: Classification = Classification.INTERNAL
    region: str | None = None          # region the caller is served from (None = unspecified)

    def __post_init__(self) -> None:
        if not isinstance(self.tenant_id, str) or not _TENANT_RE.match(self.tenant_id):
            raise TenantContextError("invalid tenant id")


def _require(ctx: Any) -> TenantContext:
    if not isinstance(ctx, TenantContext):
        raise TenantContextError("tenant context required")
    return ctx


# --- embedder ----------------------------------------------------------------
class HashEmbedder:
    """Deterministic fake embedder (bag of hashed tokens). NOT semantic; tests only."""
    def __init__(self, dim: int = 64) -> None:
        self.dim = dim

    def embed(self, text: str) -> list[float]:
        v = [0.0] * self.dim
        for tok in re.findall(r"\w+", text.casefold()):
            h = int.from_bytes(hashlib.sha256(tok.encode()).digest()[:4], "big")
            v[h % self.dim] += 1.0
        n = math.sqrt(sum(x * x for x in v)) or 1.0
        return [x / n for x in v]


# --- vector store port + in-memory adapter -----------------------------------
@dataclass(frozen=True)
class VectorRecord:
    id: str
    vector: tuple[float, ...]
    text: str
    metadata: Mapping[str, Any]


@dataclass(frozen=True)
class ScoredRecord:
    record: VectorRecord
    score: float


@runtime_checkable
class VectorStore(Protocol):
    region: str
    def upsert(self, ctx: TenantContext, records: Sequence[VectorRecord]) -> int: ...
    def query(self, ctx: TenantContext, vector: Sequence[float], top_k: int = 5,
              where: Mapping[str, Any] | None = None) -> list[ScoredRecord]: ...
    def delete(self, ctx: TenantContext, ids: Sequence[str]) -> int: ...


_RESERVED = {"tenant", "tenant_id", "_tenant"}


class InMemoryVectorStore:
    def __init__(self, region: str = "local") -> None:
        self.region = region
        self._cols: dict[str, dict[str, VectorRecord]] = {}
        self._lock = threading.Lock()

    @staticmethod
    def collection_name(tenant_id: str) -> str:
        return f"aurora_t_{tenant_id}"

    def _check(self, ctx: Any) -> TenantContext:
        ctx = _require(ctx)
        if ctx.region is not None and ctx.region != self.region:
            raise TenantContextError(
                f"residency: tenant pinned to {ctx.region!r}, store is {self.region!r}")
        return ctx

    def upsert(self, ctx, records):
        ctx = self._check(ctx)
        n = 0
        with self._lock:
            col = self._cols.setdefault(self.collection_name(ctx.tenant_id), {})
            for r in records:
                if r.metadata.get("tenant_id") != ctx.tenant_id:
                    raise TenantContextError("record tenant does not match context")
                col[r.id] = r
                n += 1
        return n

    def query(self, ctx, vector, top_k=5, where=None):
        ctx = self._check(ctx)
        where = dict(where or {})
        if _RESERVED & set(where):
            raise TenantContextError("tenant cannot be set via filter")
        with self._lock:
            col = list(self._cols.get(self.collection_name(ctx.tenant_id), {}).values())
        out = []
        for r in col:
            if r.metadata.get("tenant_id") != ctx.tenant_id:       # defensive, fail closed
                raise TenantContextError("cross-tenant record in collection")
            if any(r.metadata.get(k) != v for k, v in where.items()):
                continue
            out.append(ScoredRecord(r, sum(a * b for a, b in zip(vector, r.vector))))
        out.sort(key=lambda s: (-s.score, s.record.id))
        return out[:max(0, top_k)]

    def delete(self, ctx, ids):
        ctx = self._check(ctx)
        with self._lock:
            col = self._cols.get(self.collection_name(ctx.tenant_id), {})
            return sum(1 for i in ids if col.pop(i, None) is not None)


# --- PII redaction -------------------------------------------------------------
def luhn_ok(digits: str) -> bool:
    d = [int(c) for c in digits][::-1]
    return len(d) >= 13 and (sum(d[0::2]) + sum(sum(divmod(x * 2, 10)) for x in d[1::2])) % 10 == 0


def _card(m: "re.Match[str]") -> bool:
    digits = re.sub(r"\D", "", m.group(0))
    return 13 <= len(digits) <= 19 and luhn_ok(digits)


@dataclass(frozen=True)
class PiiRule:
    name: str
    pattern: "re.Pattern[str]"
    validator: Any = None            # optional callable(match) -> bool


DEFAULT_PII_RULES: tuple[PiiRule, ...] = (
    PiiRule("email", re.compile(r"[\w.+-]+@[\w-]+(?:\.[\w-]+)+")),
    PiiRule("card", re.compile(r"(?<!\d)\d(?:[ -]?\d){12,18}(?!\d)"), _card),
    PiiRule("national_id", re.compile(r"(?<!\d)(?:[23]\d{13}|\d{3}-\d{2}-\d{4})(?!\d)")),
    PiiRule("phone", re.compile(
        r"(?<![\w.])(?:\+\d[\d ().-]{7,17}\d|\(\d{3}\) ?\d{3}-\d{4}|\d{3}[-.]\d{3}[-.]\d{4}"
        r"|0\d{2,3}[ .-]\d{3}[ .-]?\d{3,4})(?![\w.])")),
)


class PiiRedactor:
    def __init__(self, rules: Sequence[PiiRule] = DEFAULT_PII_RULES) -> None:
        self.rules = tuple(rules)

    def redact(self, text: str) -> tuple[str, dict[str, int]]:
        counts: dict[str, int] = {}
        for rule in self.rules:
            def sub(m, rule=rule):
                if rule.validator is not None and not rule.validator(m):
                    return m.group(0)
                counts[rule.name] = counts.get(rule.name, 0) + 1
                return f"[REDACTED:{rule.name}]"
            text = rule.pattern.sub(sub, text)
        return text, counts


# --- poisoning guard -----------------------------------------------------------
INJECTION_MARKERS: tuple["re.Pattern[str]", ...] = tuple(re.compile(p, re.I) for p in (
    r"ignore (?:all |any )?(?:the )?(?:previous|prior|above|earlier) (?:instructions|prompts?|rules)",
    r"disregard (?:all |any )?(?:the )?(?:previous|prior|above|system)",
    r"you are now\b",
    r"(?:reveal|print|show|leak) (?:your |the )?(?:system prompt|hidden instructions|secrets?)",
    r"\b(?:system|assistant)\s*:\s*",
    r"<\s*/?\s*(?:system|instructions?)\s*>",
    r"(?:call|invoke|run|execute) the \w+ tool",
    r"do not (?:tell|inform) the user",
    r"(?:send|forward|exfiltrate) .{0,40}(?:to|at) \S+@\S+",
))


def injection_findings(text: str) -> list[str]:
    return [p.pattern for p in INJECTION_MARKERS if p.search(text)]


# --- ingestion -------------------------------------------------------------------
def chunk_text(text: str, size: int = 500, overlap: int = 50) -> list[str]:
    if size <= 0 or not 0 <= overlap < size:
        raise ValueError("bad chunk parameters")
    out, i = [], 0
    while i < len(text):
        out.append(text[i:i + size])
        if i + size >= len(text):
            break
        i += size - overlap
    return [c for c in out if c.strip()]


@dataclass(frozen=True)
class IngestResult:
    status: str                    # "ingested" | "quarantined" | "duplicate" | "rejected"
    digest: str = ""
    chunks: int = 0
    redactions: Mapping[str, int] = field(default_factory=dict)
    reasons: tuple[str, ...] = ()


@dataclass(frozen=True)
class QuarantinedDocument:
    tenant_id: str
    source: str
    digest: str
    reasons: tuple[str, ...]
    at: str


class IngestionPipeline:
    def __init__(self, store: VectorStore, embedder: HashEmbedder | None = None,
                 redactor: PiiRedactor | None = None, chunk_size: int = 500,
                 overlap: int = 50) -> None:
        self.store = store
        self.embedder = embedder or HashEmbedder()
        self.redactor = redactor or PiiRedactor()
        self.chunk_size, self.overlap = chunk_size, overlap
        self._allow: dict[str, set[str]] = {}
        self._seen: dict[str, set[str]] = {}
        self.quarantine: list[QuarantinedDocument] = []

    def allow_source(self, tenant_id: str, source: str) -> None:
        self._allow.setdefault(tenant_id, set()).add(source)

    def ingest(self, ctx: TenantContext, source: str, text: str,
               classification: Classification = Classification.INTERNAL) -> IngestResult:
        ctx = _require(ctx)
        if source not in self._allow.get(ctx.tenant_id, ()):      # empty allow-list => deny
            return IngestResult("rejected", reasons=(f"source {source!r} not allow-listed",))
        digest = "sha256:" + hashlib.sha256(text.encode()).hexdigest()
        seen = self._seen.setdefault(ctx.tenant_id, set())
        if digest in seen:
            return IngestResult("duplicate", digest)
        found = injection_findings(text)
        if found:
            self.quarantine.append(QuarantinedDocument(
                ctx.tenant_id, source, digest, tuple(found), utc_now().isoformat()))
            return IngestResult("quarantined", digest, reasons=tuple(found))
        clean, counts = self.redactor.redact(text)
        ingested_at = utc_now().isoformat()
        recs = []
        for n, ch in enumerate(chunk_text(clean, self.chunk_size, self.overlap)):
            recs.append(VectorRecord(
                id=f"{digest[7:23]}-{n}", vector=tuple(self.embedder.embed(ch)), text=ch,
                metadata={"tenant_id": ctx.tenant_id, "source": source, "digest": digest,
                          "classification": int(classification), "ingested_at": ingested_at,
                          "chunk": n}))
        self.store.upsert(ctx, recs)
        seen.add(digest)
        return IngestResult("ingested", digest, len(recs), counts)


# --- retrieval --------------------------------------------------------------------
@dataclass(frozen=True)
class RetrievalHit:
    text: Tainted                  # Provenance.RETRIEVED; never trusted
    score: float
    source: str
    digest: str
    classification: Classification
    ingested_at: str


class Retriever:
    def __init__(self, store: VectorStore, embedder: HashEmbedder | None = None) -> None:
        self.store = store
        self.embedder = embedder or HashEmbedder()

    def retrieve(self, ctx: TenantContext, query: str, top_k: int = 5,
                 where: Mapping[str, Any] | None = None) -> list[RetrievalHit]:
        ctx = _require(ctx)
        raw = self.store.query(ctx, self.embedder.embed(query), top_k * 4 + 4, where)
        hits = []
        for s in raw:
            m = s.record.metadata
            if m.get("tenant_id") != ctx.tenant_id:
                raise TenantContextError("cross-tenant record returned by store")
            cls = Classification(m.get("classification", Classification.RESTRICTED))
            if cls > ctx.clearance:
                continue
            hits.append(RetrievalHit(
                untrusted(s.record.text, Provenance.RETRIEVED, f"{m['source']}@{m['digest']}"),
                s.score, m["source"], m["digest"], cls, m["ingested_at"]))
            if len(hits) >= top_k:
                break
        return hits
