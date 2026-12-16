# Phase 5 - AI & Data (core), aurora kernel

Status: core implemented in-memory with fakes. Not production RAG. aurora does not import backend (ADR-0008).

## Files
- `aurora/retrieval.py` - `TenantContext`, `VectorStore` port, `InMemoryVectorStore`, `HashEmbedder` (fake), `PiiRedactor`, injection guard, `IngestionPipeline`, `Retriever`.
- `aurora/evals.py` - `Intelligence` port (model gateway, Phase 2 item 5), `FakeModel`, `GoldenCase`, scorers (`exact_match`, `contains`, any `(output, expected)->0..1`), `EvalGate`, sealed `EvalReport`.
- `aurora/model_registry.py` - `PromptRegistry`: immutable content-addressed versions, promotion gated by eval.
- `tests/test_ai_data_phase5.py` - 28 tests.

## Design and guarantees
- Tenant isolation by construction: every store/ingest/retrieve call needs a `TenantContext` (validated tenant id `[a-z0-9_-]`); the collection is `aurora_t_<tenant>`, derived inside the adapter. There is no API to name a collection, and filters naming `tenant`/`tenant_id` are rejected. Defensively, each record must carry the context tenant on write and on read, else `TenantContextError` (fail closed). Missing/non-`TenantContext` arguments fail closed.
- Residency: `TenantContext.region` pins the tenant; a store whose `region` differs refuses all operations. Unpinned (`None`) contexts are accepted anywhere - pinning is opt-in.
- Ingestion: source allow-list per tenant (empty = deny) -> content digest (per-tenant dedup) -> injection scan on the ORIGINAL text -> PII redaction (email, Luhn-checked cards, national-id-like: 14-digit starting 2/3 and `ddd-dd-dddd`, phone) -> chunking -> metadata (tenant_id, source, digest, classification, ingested_at, chunk) -> embed -> upsert. Redaction rules are configurable (`PiiRedactor(rules=...)`).
- Poisoning guard: documents matching prompt-injection markers are quarantined (recorded in `pipeline.quarantine` with reasons, never embedded, never silently dropped).
- Retrieval: results are `Tainted(..., Provenance.RETRIEVED)` with source@digest (str() raises `TaintError`); hits above the caller's clearance are dropped.
- Registry/eval: versions are immutable; digest = sha256(model_id + text). `promote` requires a report sealed (HMAC) by the trusted `EvalGate`, passed, for that exact digest, with baseline == currently promoted version (stale/forged/other-gate reports refused). Regression beyond `max_regression` vs the promoted baseline, or score below `min_score`, blocks. Empty golden set is an error.

## Threats addressed (and limits)
- Tenant bleed: covered by construction + defensive checks + tests (crafted ids/filters). In-memory only; a real adapter must re-prove it.
- Poisoning: regex markers are heuristic and bypassable (paraphrase, encoding, other languages). Retrieved text is also tainted so it cannot select tools/security args downstream; that is the stronger control.
- PII: regex, best effort; misses names, addresses, unformatted numbers; phone/national-id patterns are only examples and false positives/negatives exist. Original text is not stored.
- Residency: enforced by region tag comparison only.

## NOT done
- Qdrant adapter (no dependency/server; mapping notes only in `retrieval.py` docstring), LiteLLM/real model adapters, real embeddings (hash embedder is not semantic), persistence (all state in memory, lost on restart), backend API/DB tables, dataset pipelines beyond ingestion (versioned datasets, lineage, schedulers), embedding/chunk re-index and deletion-by-source, retrieval-time injection re-scan, clearance over-fetch is a fixed multiple (`top_k*4+4`) so heavily restricted corpora may return fewer than `top_k` hits, no registry audit persistence or separation-of-duties between registrant and promoter, no authN of `TenantContext` (caller must build it from a verified principal).

## Tests
```
cd aurora
..\.venv\Scripts\python -m pytest tests/test_ai_data_phase5.py -q
```
Result: 28 passed, 0 skipped, 0 failed. The full aurora suite was not run (done by the lead).
