# Agent platform - Increment 4: durable single-use decisions and taint-laundering hardening

Scope: `aurora/` only. No `backend/` change (the PostgreSQL adapter is described, not built).
`aurora` still imports nothing from `backend`.

## 1. Decision ledger (gap 1)

Problem: `GateDecision` single use was tracked by an in-memory set per `ReleaseController`, so a
restart or a second process could replay a signed decision within its freshness window.

### Port (`aurora/ports.py`)
```python
class DecisionLedgerStore(Protocol):
    def consume(self, decision_id: str, expires_at: datetime | None = None) -> bool: ...
    def prune(self, now: datetime | None = None) -> int: ...
DecisionLedger = DecisionLedgerStore        # legacy name kept
```
Contract:
* `consume` is atomic and returns `True` only for the first successful consumption.
* It returns `False` if the id is already consumed **or** `expires_at` is in the past. Expiry is
  evaluated in `consume` itself, not by row presence, so an expired decision can never be consumed
  even after its row was pruned.
* `expires_at` is tz-aware. `None` = never expires and is never pruned (kept for the legacy
  one-argument call; `trust.py` always passes a value when `max_age_seconds` is set).
* `prune(now)` deletes rows with `expires_at <= now`, returns the count. Safe at any time.
* Implementations may raise on storage errors.

Default: `InMemoryDecisionLedger(clock=utc_now)` (alias `InMemoryDecisionLedgerStore`), thread safe,
process-local. Two instances do not share state; a restart forgets everything (tested and documented).

### Fail closed (`aurora/trust.py`)
`TrustGate.consume_decision(decision, ledger, max_age_seconds=300.0) -> ConsumeResult`:
1. not a `GateDecision`, `allowed is not True`, or no `decision_id` -> `INVALID`
2. `verify_decision` fails (signature, tenant tamper, future-dated, stale) -> `EXPIRED` if it would
   verify without the age limit, else `INVALID`. The store is never touched.
3. `expires_at = decided_at + max_age_seconds` (`None` when `max_age_seconds is None`)
4. `ledger.consume(id, expires_at)`: any exception -> `STORE_ERROR`; anything other than exactly
   `True` -> `REPLAYED` (or `EXPIRED` if the window has passed); `True` -> `CONSUMED`.

`ReleaseController` now calls this (after every other check passed, as before, so a retry after
fixing e.g. the approval still works). Reasons: "already used" (replayed), "has expired", or
"could not be consumed (store_error); denied (fail closed)". Store failure blocks the release and
consumes nothing.

### Intended PostgreSQL table (for the backend to implement later; not implemented here)
```sql
CREATE TABLE kernel_consumed_decisions (
    decision_id  varchar(64)  PRIMARY KEY,           -- secrets.token_hex(16) = 32 chars
    expires_at   timestamptz  NULL,                  -- NULL = never expires
    consumed_at  timestamptz  NOT NULL DEFAULT now()
);
CREATE INDEX kernel_consumed_decisions_expires_idx ON kernel_consumed_decisions (expires_at)
    WHERE expires_at IS NOT NULL;
```
`consume` (one statement, one transaction, autocommit-safe):
```sql
INSERT INTO kernel_consumed_decisions (decision_id, expires_at)
SELECT :id, :exp WHERE :exp IS NULL OR :exp > now()
ON CONFLICT (decision_id) DO NOTHING;
-- consumed  <=>  rowcount == 1
```
`prune`: `DELETE FROM kernel_consumed_decisions WHERE expires_at IS NOT NULL AND expires_at <= :now`
(run from a periodic job). Platform-wide table like `kernel_tool_pins` (decision ids are random,
unguessable and carry no tenant data), so no RLS is required; use the database clock (`now()`) for
the expiry comparison. The signing key must be shared across processes (`TrustGate(signing_key=)`)
for another process to verify the decision at all.

Caveat: `decided_at` uses the issuing gate's clock; keep clock skew well below `max_age_seconds`.

## 2. Taint laundering (gap 2)

What changed in `aurora/taint.py` (pure Python, best effort):

| Path | Before | Now |
|---|---|---|
| `str(t)`, `f"{t}"`, `format(t)`, `"{}".format(t)`, `"%s" % t`, `bytes(t)` | returned a dataclass repr containing the value | raise `TaintError` (a `TypeError`) |
| `repr(t)`, `repr` of containers holding it | leaked the value | redacted: `Tainted(<redacted>, provenance=..., source=...)` |
| `"a" + t`, `t + "a"`, `"".join([t])`, `json.dumps(t)`, `os.fspath(t)`, `int(t)`, `len(t)` | already `TypeError` (no such methods) | unchanged, now covered by tests |
| `unwrap(t)` | silent | still works; stripping UNTRUSTED content is recorded in `declassification_log()` and the extracted strings are fingerprinted |
| `declassify(value, reason, allowance)` | n/a | new audited path. Needs a non-empty reason and an `Allowance` from `declassify_allowance(granted_by, reason, purpose)` (non-agent principal); records a `DeclassificationRecord` (reason, granter, provenance, source, call site, time); optional `set_declassification_hook(fn)`; if the hook raises, the declassification fails |
| `t.value` of an UNTRUSTED label | silent | allowed (public API kept) but fingerprints the strings |
| `user(plain)` / `system(plain)` / `dataclasses.replace(t, provenance=USER)` after the string was extracted from untrusted content | trusted | downgraded to `EXTERNAL` (exact match, see below) |
| trusted label made before extraction, used later as a security/path arg | passed | `TaintPolicy.check` re-tests at call time and refuses |
| raw string equal to extracted untrusted content in a security arg | refused (unlabelled) | refused, with the reason "(matches declassified untrusted content)" |

`Tainted` is now `@dataclass(frozen=True, eq=False)` with explicit `__eq__`/`__hash__` (same
semantics, no access recording). `value`, `provenance`, `source` and `dataclasses.replace` remain.

Fingerprints: SHA-256 of the NFKC + casefold + whitespace-collapsed string, only for strings of
at least 6 characters (avoids false positives such as `"ok"`), process-global, capped at 8192
(oldest evicted), content itself not stored. Only strings extracted through `.value` / `unwrap` /
`declassify` of untrusted labels are registered, not every untrusted string, to keep trusted
runtime flows working.

`declassify(..., track=False)`: audited but not fingerprinted, for trusted runtime code that
deliberately consumes a deterministic tool result and forwards parts of it as trusted args. Used
by `swe_pipeline._call` (previously `out.value`; without this, the localization result would be
refused as a trusted argument in the next step - found by the existing SWE tests).
`tool_gateway` uses the internal `_strip` (plumbing, not a declassification).

### Residual risks (cannot be prevented in pure Python; covered by tests that pin them)
* `object.__getattribute__(t, "value")`, `vars(t)`, `t.__dict__`, `dataclasses.asdict/astuple`,
  `copy`/`pickle` read the value without the access hook; the string is then not fingerprinted.
* Any transformed string (slice, `.upper()`, concatenation, translation, re-encoding, an LLM
  paraphrase) is not matched; fingerprints are exact-match after normalisation.
* `object.__setattr__(t, "provenance", ...)` and calling `user()`/`system()` on never-extracted
  content (e.g. content recomputed by agent code) cannot be detected.
* Strings below 6 characters are not tracked; the registry is capped, so old entries age out.
* Fingerprints are per process; they are not shared and do not survive restarts.
* `unwrap` still needs no Allowance (compat); use `declassify` for anything new.
* A hostile in-process agent can do all of the above. The boundary is a process/sandbox, not
  this module. Only trusted runtime code may call `user()`/`system()`; give agents
  `ToolGateway.caller()` only.

## 3. Tests
New file `tests/test_agent_platform_inc4_ledger_taint.py` (25 tests): shared-store replay across two
gates and two ledger views, restart simulation, in-memory non-sharing, expiry incl. after prune,
prune bounds, store error / malformed answers fail closed, invalid decisions never reach the store,
thread atomicity, `ReleaseController` replay and store failure, every closed laundering path, the
residual paths, audit/hook behaviour, and a gateway end-to-end. No contract/JSON-schema model changed
(`GateDecision`, `ToolDefinition` untouched), so schemas were not regenerated.

Commands and results: see section 4.

## 4. Commands and results (run from the repo root unless noted)
* `cd aurora; ..\.venv\Scripts\python.exe -m pytest tests/test_agent_platform_inc4_ledger_taint.py -q -p no:cacheprovider`: 25 passed.
* Trust/taint/gateway/release/SWE group (`tests/test_release.py test_agent_platform*.py test_swe_center*.py`): the first run after the taint change failed 57 SWE tests (the `out.value` -> trusted-arg false positive described in section 2); fixed with `declassify(..., track=False)` in `swe_pipeline._call`. After the fix: `tests/test_swe_center.py tests/test_swe_center_inc2.py` 123 passed, 6 skipped; inc2/inc3/inc3_fixes/inc4 files 169 passed (before the new test file).
* Full suite: `.venv\Scripts\python.exe -m pytest aurora/tests -q -p no:cacheprovider`: **435 passed, 11 skipped** in 8 min on this host (Docker tests stay skipped; `AURORA_RUN_DOCKER_TESTS` not set).
* JSON schemas: not regenerated, no schema-bearing model changed.
* Not verified: a real PostgreSQL adapter (not implemented), multi-process behaviour (simulated with a shared in-process store).
