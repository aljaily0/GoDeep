# Increment 1 - Independent Verification Review

Reviewer: Independent Verifier (did not write the code). Date: 2026-12-13.
Scope: backend enterprise core + aurora agent platform, as listed in the task. Code was NOT modified.

## ملخص بالعربية

- النتيجة العامة: الزيادة الأولى تعمل في المسارات السعيدة (18 اختبار backend ناجح؛ 27 من 28 في aurora)، لكن توجد ثغرات حقيقية في الحدود الأمنية. لم نجد تسرّباً بين المستأجرين (tenants) في الواجهة الخلفية، ولا طريقة لتزوير أحداث التدقيق عبر الـ API.
- أخطر ما وُجد في الواجهة الخلفية: (1) احتمال قفل ميت (deadlock) في PostgreSQL عند طلبين متزامنين لنفس المنظمة لأن `FOR UPDATE` على صف `companies` يتعارض مع `KEY SHARE` الذي تأخذه عمليات الإدراج ذات المفتاح الأجنبي (مستنتج من مصفوفة الأقفال؛ لم يُجرَّب لعدم وجود PostgreSQL). (2) سلسلة التدقيق لا تكشف حذف الذيل (آخر الأحداث) وغير موقّعة بمفتاح. (3) الموافقات لا تنتهي ولا تُستهلك لمرة واحدة ولا يوجد API للتحقق منها وقت التنفيذ. (4) حماية "إلحاق فقط" عبر ORM تُتجاوز بالحذف الجماعي، وزناد PostgreSQL لم يُختبر فعلياً ولا يغطي TRUNCATE.
- أخطر ما وُجد في aurora (جميعها أُثبتت بتجارب فعلية): (1) القيمة NaN في `cost` تعطّل فحص الميزانية بالكامل. (2) ميزانية الأبناء لا تُجمع: عشرة أبناء استهلكوا 9.0 مقابل ميزانية أب 1.0. (3) فصل المهام يعتمد على سلسلة نصية: `Agent:x` أو ` agent:x` أو معرّف وكيل آخر يتجاوز الفحص. (4) النماذج قابلة للتعديل بعد التحقق (limits مشتركة مع الجلسة، وtool_permissions في السجل يمكن تعديلها)، و`approved_by` قابل للتعيين مباشرة. (5) `max_autonomy_level` لا يُفرض عملياً عند وجود منحة. (6) المهلة تُفحص فقط عند حدود الخطوات.
- ادعاءات دُحضت أو لم تتحقق: "never raises" في `run()` (يمرّر استثناءات الـ runtime)؛ "unknown legacy shape never rejected" في محمّل الكتالوج (مفتاح زائد يُرفض)؛ `test_exported_schemas_current` يفشل حالياً (مخططات JSON المحفوظة قديمة بعد تعديل agent_contract). الأدلة التفصيلية في الجداول أدناه.
- ملاحظة: الملفان agent_contract.py و execution_guard.py عُدّلا أثناء المراجعة (22:53)؛ أرقام الأسطر أدناه للنسخة الحالية بعد التعديل.

## Method and file-stability notes

- Tests run (targeted only): `backend/tests/test_enterprise_core.py` -> 18 passed (145 s). `aurora/tests/test_agent_platform.py` -> 27 passed, 1 failed (`test_exported_schemas_current`, see A13).
- Probe scripts (throwaway, outside the project): `C:\Users\hme2\AppData\Local\Temp\claude\s\755759714758\scratchpad\verifier\p1.py`. All aurora findings marked "probe-confirmed" were reproduced there.
- No PostgreSQL was available (no container running; I did not start one). Everything PostgreSQL-specific is "from code reading / lock-matrix reasoning" and labelled UNVERIFIED-RUNTIME.
- File state reviewed: backend files last modified 22:02-22:03 (test file 22:08), unchanged during review. `aurora/aurora/agent_contract.py` and `execution_guard.py` changed at 22:53 while I was reading (added `GuardSession.emit`, `check_proposed_actions`, `AUTONOMY_EXCEEDED`); line numbers below are for the post-22:53 version. `platform_registry.py` unchanged (22:03).

## Findings summary

| Severity | Count |
|---|---|
| Critical | 0 |
| High | 4 (B1, A1, A2, A3) |
| Medium | 10 (B2, B3, B4, B5, A4, A5, A6, A7, A8, A9) |
| Low | 8 (B6, B7, B8, B9, A10, A11, A12, A13) |

(A14, informational, is listed but not counted.)

---

## Backend findings

### B1 - HIGH (UNVERIFIED-RUNTIME) - Audit-chain lock can deadlock with FK row locks
File: `backend/app/enterprise_core.py:69`; trigger path `backend/app/enterprise_api.py:105-109`.
Defect: `append_audit_event` serialises chain heads with `SELECT ... FROM companies WHERE id=? FOR UPDATE`. In PostgreSQL, `FOR UPDATE` conflicts with `FOR KEY SHARE`, which every INSERT into a table with an FK to `companies` takes on the parent row. `request_approval` inserts the `enterprise_approvals` row (FK `organization_id` -> `companies`) and flushes it BEFORE calling `append_audit_event`.
Scenario: two concurrent `POST /approvals` in the same org. T1 and T2 each insert their approval (both hold KEY SHARE on the company row), then each requests FOR UPDATE and waits for the other's KEY SHARE: deadlock; PostgreSQL aborts one with 40P001 after `deadlock_timeout`, the client gets an unhandled 500 (not problem+json, not retried). The same applies to any legacy transaction that inserts a company-FK row and then appends audit.
Fix: lock with `with_for_update(key_share=True)` (renders `FOR NO KEY UPDATE`, still self-conflicting so it serialises, but not blocked by KEY SHARE), or use `pg_advisory_xact_lock(organization_id)` as the first statement of the transaction, or acquire the chain lock before any child-row insert. Add a two-thread PostgreSQL test. The unique `(organization_id, seq)` is a good backstop but turns races into 500s unless retried.

### B2 - MEDIUM - Hash chain does not detect tail truncation, is unkeyed, verification is unbounded
File: `backend/app/enterprise_core.py:56-62, 87-98`.
Defect: `verify_audit_chain` only checks internal consistency. Deleting the newest N events (or the whole chain) yields `valid: true` because the head hash is never anchored outside the table. The hash is plain SHA-256 (no HMAC / signature), so anyone able to write the table can recompute the whole chain. `verify` loads every row into memory per call (`.all()`), reachable by any role with `audit.read` (DoS on large orgs).
Canonicalisation itself is sound (sorted keys, compact separators, UTF-8, UTC fixed-width timestamp, details hashed as an already-serialised string, all fields incl. id/seq/prev_hash covered).
Scenario: a DB admin deletes the last 50 events (the PG trigger is bypassed by `ALTER TABLE ... DISABLE TRIGGER`); verification still reports valid.
Fix: periodically publish/anchor the head (seq + hash) to an external store or signed checkpoint table (trust plane), include a per-org head row, verify against it; use HMAC or signatures with a key outside the DB; stream/chunk verification.

### B3 - MEDIUM - "Append-only" is enforced only for ORM flushes; DB trigger untested and incomplete
File: `backend/app/enterprise_core.py:101-108`; `backend/alembic/versions/0022_enterprise_core.py:81-92`; `backend/tests/test_enterprise_core.py:1-4,98-110`.
Defect: `before_update`/`before_delete` mapper events do not fire for `Query.delete()`, `session.execute(delete(...))` or raw SQL (the test itself tampers with raw SQL and notes the bypass). The only real protection is the PostgreSQL trigger, which (a) is created only when dialect is postgresql, (b) was never executed by any test (SQLite in-memory; docstring admits it), (c) is `FOR EACH ROW` so `TRUNCATE` is not blocked, (d) can be dropped by the table owner; the app role is not restricted via REVOKE.
Scenario: a future code path does `db.query(EnterpriseAuditEvent).filter(...).delete()`; it succeeds on SQLite/dev and, on PG, succeeds if the app role owns the table and the trigger is disabled; TRUNCATE always succeeds.
Fix: add a statement-level `BEFORE TRUNCATE` trigger, REVOKE UPDATE/DELETE/TRUNCATE from the app role and run the app as a non-owner, and add a PostgreSQL-marked test that attempts UPDATE/DELETE/TRUNCATE.

### B4 - MEDIUM - Approvals cannot be consumed safely (no expiry, no single use, no verification API, self-asserted binding)
File: `backend/app/enterprise_api.py:92-120, 140-172`.
Defect: a granted approval is just a row. There is no expiry, no `consumed_at`/single-use semantics, no endpoint or function to check "is there a granted, unexpired, unconsumed approval for exactly (operation, target, digest, policy_version)". `artifact_digest`/`target_id` are supplied by the requester and never validated against a real artifact or target in the org. The approver "restates" the binding, but since it is read from the listing, a rubber-stamp copies it (the restatement proves a copy, not review). `policy_version` is only compared with the constant `iam.v1`.
Scenario: a granted approval for `deploy.release / rel-1 / sha256:a..` stays valid forever and can be presented any number of times, including after the artifact or policy changed (the policy check only happens at decision time, not at use time).
Fix: add `expires_at`, `consumed_at` plus an atomic `consume_approval(ctx, binding)` that re-checks status, expiry, policy version and binding under a row lock; validate target existence in the org; bind to a digest the server computes where possible.

### B5 - MEDIUM - Parallel audit and outbox mechanisms; new outbox has no relay
File: `backend/app/models.py` (OutboxEvent), `backend/app/enterprise_core.py:112-125`, vs `backend/app/distributed_runtime.py:75-120` and migration `0020`.
Defect/answer to the duplication question: `outbox_events` is not a code duplicate of `distributed_outbox`, but it is a second, parallel outbox: 0020's table is job-bound (`job_id`, `stream_name`, raw psycopg, SKIP LOCKED relay to Redis Streams) while the new one is org/aggregate-bound with versioned event types and NO publisher (`published_at` is never set anywhere; the test asserts it stays NULL). Likewise the legacy `AuditLog` (`api.py: audit()`) is untouched, so the hash chain contains only approval events, not the existing audited actions. The plan (04-implementation-plan.md:43) says "generalize migration 0020 pattern"; this is a new table instead.
Scenario: operators believe approvals are emitted as events; nothing consumes them; two audit stores diverge and compliance export from the "ledger" is incomplete.
Fix: either ship a relay (SKIP LOCKED publisher) reusing `distributed_runtime.publish_outbox_once` semantics, or document `outbox_events` as write-only until Phase 1 completes; plan the migration of legacy `audit()` calls into the chain.

### B6 - LOW (UNVERIFIED-RUNTIME) - Cursor decoding accepts values that break PostgreSQL
File: `backend/app/enterprise_core.py:133-140`; `backend/app/enterprise_api.py:127-130`.
Defect: `decode_cursor` accepts any int, including negative or huge. The approvals list uses it as `OFFSET`; PostgreSQL errors on a negative offset ("OFFSET must not be negative") and on values beyond bigint, giving a 500 instead of 400 (SQLite treats negative as 0, so tests do not see it). Approvals pagination is offset-based (O(n) scan, unstable if rows are inserted with earlier `created_at`), while the plan asks for cursor pagination; the audit endpoint is correct keyset pagination.
Fix: reject `after < 0` or above a sane bound with `invalid_cursor`; use keyset `(created_at, id)` for approvals.

### B7 - LOW - Idempotency details
File: `backend/app/enterprise_core.py:148-163`; `backend/app/enterprise_api.py:96-120`.
Observations (scoping is correct: unique on org+user+scope+key; concurrent duplicates are caught by the unique constraint and rolled back as 409): records never expire or are cleaned; a malformed key returns 428 rather than 400/422; replay returns the stored (possibly stale) body; grant/reject have no idempotency, so a client retry after a lost response gets 409 `approval_already_decided`. Fix: TTL job, 400 for malformed key, document replay semantics.

### B8 - LOW - Audit-chain spam by authorised users; long transactions
File: `backend/app/enterprise_api.py:148-152, 159-164`.
Defect: every denied self-decision or binding mismatch appends and commits a chain event; any holder of `tasks.approve` can grow the chain unboundedly and, because each append takes the per-org lock, slow every other writer in the org. Fix: rate-limit, or aggregate denied attempts; keep the lock window minimal.

### B9 - LOW - Non-HTTP errors on /api/v1 are not problem+json
File: `backend/app/problem.py:91-106`.
Defect: only `StarletteHTTPException` and `RequestValidationError` are handled; unhandled exceptions (deadlock, DB error, `ProblemError(500, audit_immutable)` aside) fall to Starlette's plain-text 500 without `X-Correlation-ID` (ServerErrorMiddleware sits outside the correlation middleware). The 500 body also gives no correlation id to support. Fix: add a generic `Exception` handler for `/api/v1` that returns problem+json with the correlation id and no internals.

---

## Aurora findings

### A1 - HIGH (probe-confirmed) - NaN cost disables the cost budget
File: `aurora/aurora/execution_guard.py:96-106` (`step`), `:108-113` (`use_tool`).
Defect: `if cost < 0` is False for NaN; `self.cost + nan > cost_budget` is False; `self.cost += nan` makes the accumulator NaN forever, so every later comparison is False.
Scenario (reproduced): budget 1.0; `session.step(float("nan"))` then `step(100.0)` twice all succeed; `session.cost` is NaN. A runtime/tool adapter computing cost from a division by zero silently removes the budget; `usage()` reports NaN.
Fix: `if not math.isfinite(cost) or cost < 0: raise ValueError`; also type-check (reject bool/str); use `Decimal` or integer micro-units for cost.

### A2 - HIGH (probe-confirmed) - Child budgets are not aggregated, so fan-out multiplies the budget
File: `aurora/aurora/execution_guard.py:126-144` (`spawn_child`).
Defect: the child receives `limits - parent's consumption so far` but the parent is never debited for what the child (or its siblings) spend; each child gets a fresh session. Also `max(1, max_steps - steps)` grants a child one step even when the parent has none left.
Scenario (reproduced): parent budget 1.0, 10 children each spent 0.9: total 9.0 (`max_steps` times the budget in the worst case, depth multiplies further).
Fix: share one budget object (or a root ledger keyed by trace_id) that children debit atomically, or reserve the child's allotment from the parent at spawn and reconcile on completion; do not floor at 1.

### A3 - HIGH (probe-confirmed) - Separation of duties relies on an unauthenticated, case-sensitive string
File: `aurora/aurora/platform_registry.py:54-55` (`_is_agent_principal`); `aurora/aurora/execution_guard.py:211-216` (`approve_result`).
Defect: the principal is a free string. The only agent test is `actor == agent_id or actor.startswith("agent:")`. Reproduced: registering as `Agent:demo`, `AGENT:x`, ` agent:x` and `other_agent` (another agent's id) all succeed. Same for `approve_result(res, "Agent:evil")`. The `AgentResult` validator additionally accepts `approved_by="agent:other"` at construction (probe) because it only blocks the agent's own id.
Scenario: an agent (or a compromised runtime that controls the string it passes) registers, validates, approves (with a second spoofed string), grants autonomy, and activates itself.
Fix: represent principals as a typed value (`Principal(kind, id)`) minted only by the authentication layer, never parsed from caller strings; compare normalised kinds; apply one shared check in registry, `approve_result` and `AgentResult`. Until real identity exists, document that these checks are advisory.

### A4 - MEDIUM (probe-confirmed) - Mutable models allow post-validation changes
File: `aurora/aurora/agent_contract.py:24` (`model_config = ConfigDict(extra="forbid")` only: no `frozen`, no `validate_assignment`); `aurora/aurora/platform_registry.py:65,74,85-86,173-179`; `aurora/aurora/execution_guard.py:181`.
Defect and reproductions:
- `get()` / `get_executable()` return the live manifest; `got.tool_permissions.append("shell")` changed the registered manifest (confirmed). Changing `autonomy_level` directly happens to fail closed because `get_executable` re-checks the grant, but `tool_permissions`, `resource_limits` and `security_policy` changes are not re-validated or re-approved.
- `register()` stores a shallow `model_copy` of the caller's instance (`model_validate` returns the same instance), so mutating the caller's original list after registration changes the registry (confirmed: `alias via input`).
- `GuardSession.limits` is the same object as `req.context.limits`; setting `req.context.limits.max_steps = 10**6; cost_budget = 1e9` after `authorize` let a session take 10 steps at 50 cost each (confirmed). Assignments are not validated, so the manifest cap check in `authorize` is bypassed.
- `AgentResult.approved_by` can be assigned directly (`res.approved_by = "anything"`) with no validator (confirmed).
Fix: `ConfigDict(extra="forbid", frozen=True, validate_assignment=True)`, tuples/`frozenset` for collections, `model_copy(deep=True)` on registration and return, and snapshot `ExecutionLimits` into the session.

### A5 - MEDIUM (probe-confirmed) - `max_autonomy_level` is not enforced once a grant exists
File: `aurora/aurora/platform_registry.py:118-128` and `:140-146`.
Defect: in `_require_autonomy_ok`, the second condition (`level > max_autonomy_level and grant.level < level`) can never be true because the first block already raised when `grant.level < level`. `validate()` only checks the cap when NO grant exists. So a manifest with `autonomy_level=L4, max_autonomy_level=L2` plus a grant of L4 becomes ACTIVE (confirmed). The manifest cap is effectively meaningless; the claim "autonomy above L2 needs a grant" is true, but the manifest-declared ceiling is not a ceiling.
Fix: decide the semantics (grant may not exceed `max_autonomy_level`), then check `grant.level.rank <= max_autonomy_level.rank` and `autonomy_level.rank <= grant.level.rank` explicitly; add a test.

### A6 - MEDIUM (probe-confirmed) - Approval not bound to the manifest; autonomy change after approval skips re-approval; unvalidated `model_copy(update=...)`
File: `aurora/aurora/platform_registry.py:106-116`, `:148-157`.
Defect: lifecycle state is sticky. After APPROVED, `request_autonomy_change` is still allowed (only ACTIVE/DEPRECATED are blocked), so a manifest approved at L0 can be moved to L2 (no grant needed at or below L2) and activated by the registrant with no second approval (confirmed). `model_copy(update=...)` bypasses validation: passing the string `"L4"` is accepted and later crashes `activate` with `AttributeError` (confirmed), a registry-poisoning DoS.
Fix: any change to a manifest after VALIDATED resets state to REGISTERED (or bind approval to a manifest digest and re-verify it at `activate`/`get_executable`); validate with `AutonomyLevel(level)`.

### A7 - MEDIUM (code-confirmed) - Depth, limits and `requested_by` are caller-supplied claims
File: `aurora/aurora/execution_guard.py:163-186` (`authorize`).
Defect: `authorize` takes `ctx.depth`, `ctx.limits`, `parent_task_id` and `requested_by` at face value. Nothing proves the request came from `spawn_child`; a runtime can construct a fresh `AgentRequest` with `depth=0` and full limits (within the manifest cap) to reset recursion and budget. `requested_by` is never evaluated at all, and `tenant_id` is not tied to the manifest or registry (no per-tenant registry).
Fix: issue child requests with a signed/MAC'd token or register run ids in the guard (a session registry) and verify parent linkage; check `requested_by` against an allow policy; scope registry by tenant.

### A8 - MEDIUM (probe-confirmed) - Timeout only at step boundaries; manifest `timeout_seconds` ignored
File: `aurora/aurora/execution_guard.py:92-94, 96-99, 198-208`; `aurora/aurora/agent_contract.py` (`AgentManifest.timeout_seconds`).
Defect: `_check_time` runs only inside `step`. A runtime that does long work between steps, or performs no steps, is never interrupted; `run()` does not check elapsed time or budgets at completion. Reproduced: fake clock advanced 100000 s with a 10 s limit and the run returned `succeeded`. Also the manifest-level `timeout_seconds` (e.g. 5) is never read; the session got 300 s from `ctx.limits` (confirmed), so the declared per-agent timeout has no effect.
Fix: check time/budgets in `run()` before returning success and on every `emit`; enforce real preemption in the runtime (process/container deadline); clamp session timeout to `min(ctx.limits.timeout_seconds, manifest.timeout_seconds)`.

### A9 - MEDIUM (probe-confirmed) - `run()` can raise, contradicting its docstring
File: `aurora/aurora/execution_guard.py:188-208`.
Defect: only `GuardViolation` is caught around `runtime.execute`; any other exception (probe: `RuntimeError`) propagates, no FAILED/REFUSED event is emitted and no contract `AgentResult` is returned, so a crashing agent leaves a STARTED event with no terminal event.
Fix: catch `Exception`, emit FAILED, return `status=FAILED` with a generic error code (do not echo internals).

### A10 - LOW - Public `GuardSession.emit` lets a runtime forge events
File: `aurora/aurora/execution_guard.py:78-80` (added at 22:53).
Defect: any code holding the session can emit `COMPLETED`, `TOOL_ALLOWED`, `CHILD_SPAWNED`, etc. with arbitrary detail into the execution stream that is meant to be an audit source. Fix: restrict to a whitelist of event types for external callers (e.g. only tool-gateway events) or return a narrow emitter object.

### A11 - LOW - Grants have no revoke, no expiry, no manifest binding; weak two-person rule
File: `aurora/aurora/platform_registry.py:95-104`.
Defect: `grant_autonomy` accepts any non-agent string that differs from the registrant; the same principal can grant, approve and activate; grants are never revoked or expired and persist across suspend/re-activate. Fix: add `revoke_autonomy`, expiry, and require grantor != approver where policy demands.

### A12 - LOW (probe-confirmed) - Catalog loader docstring is false for extra keys
File: `aurora/aurora/platform_registry.py:183-193`.
Defect: "unknown legacy shape is never rejected" but an entry with an extra key raises `ValidationError` (confirmed), and a missing `id` raises `KeyError` rather than a clean error. The shipped catalog (17 agents, all L0, no tools) loads fine. Fix: fix the docstring or tolerate/ignore known legacy keys explicitly.

### A13 - LOW - `test_exported_schemas_current` currently fails
File: `aurora/tests/test_agent_platform.py:263-271`.
Evidence: 1 failed / 27 passed at review time; committed `aurora/contracts/json-schemas/*` differ from what `scripts/export_json_schemas.py` now emits, most likely because `agent_contract.py` was edited at 22:53 after the schemas were exported (race with the build agent). UNVERIFIED whether it has since been regenerated. Fix: re-run the exporter and commit the schemas; keep this test in CI.

### A14 - INFO - `cost_budget` accepts `inf`
File: `aurora/aurora/agent_contract.py:77` (`Field(default=1.0, ge=0)`). Pydantic floats allow `inf` by default, so a manifest or context with `cost_budget=inf` is legal and unbounded. (Checked by reading; not probed.) Fix: `allow_inf_nan=False`.

---

## Producer claims table

### Backend

| # | Claim | Verdict | Evidence |
|---|---|---|---|
| 1 | Hash-chained per-org audit with unique seq | Confirmed | `enterprise_core.py:65-98`; unique `uq_enterprise_audit_org_seq` in model and migration; test `test_audit_chain_integrity_and_tamper_detection` passes. Weakness: tail truncation undetected (B2). |
| 2 | Append-only enforced at ORM level | Confirmed (partial) | Listeners `enterprise_core.py:101-108`; test passes. Bulk/Core/raw SQL bypass (B3). |
| 3 | PostgreSQL trigger rejects UPDATE/DELETE | Unverified | Present in migration lines 81-92 by reading; never executed (no PG, tests on SQLite). TRUNCATE not covered. |
| 4 | Audit unique seq prevents chain-head race | Confirmed (by reading) / Unverified at runtime | Company-row `FOR UPDATE` + unique backstop, but see B1 deadlock risk. |
| 5 | Tenant dependency: 404 non-member, 403 missing permission | Confirmed | `resolve_tenant` and `require`; tests `test_cross_tenant_read_denied`, `test_rbac_denies_viewer_...` pass. All lookups by id also filter on `organization_id` (`enterprise_api.py:86-90, 143-147`); no cross-tenant leak found. |
| 6 | Approvals bound to operation/target_type/target_id/artifact_digest/policy_version | Confirmed (with caveat) | Binding compared in `_decide:155-164`, 5 parametrised mismatch tests pass. Binding values are self-asserted and approvals never expire or get consumed (B4). |
| 7 | Self-approval 403 | Confirmed | `_decide:148-152`; test passes (both grant and reject). Only protects the same user id, not colluding accounts. |
| 8 | Terminal decisions | Confirmed | Non-pending returns 409 (`:153-154`); test passes. Concurrency safety relies on PG `FOR UPDATE` (unverified at runtime; SQLite no-op). |
| 9 | Approval cannot be decided without permission | Confirmed | `ctx.require("tasks.approve")` first in `_decide`; viewer gets 403 (test). Roles with the grant: owner, admin, manager. |
| 10 | Idempotency: replay, 422 on different payload, 428 on missing key | Confirmed | `enterprise_core.py:148-163`, `enterprise_api.py:96-120`; test passes. Scoped to org + user + scope + key (unique constraint). Not scoped to request path beyond `scope` constant. |
| 11 | RFC 9457 only on /api/v1, legacy shape unchanged | Confirmed | `problem.py:87-106`; `test_rfc9457_...` and `test_legacy_error_shape_unchanged` pass. Unhandled 500s are not problem+json (B9). |
| 12 | Outbox written in same transaction | Confirmed | `enqueue_outbox_event` only `flush()`es; one `commit()` covers approval + audit + outbox + idempotency record (`:105-116`); replay test shows exactly 1 outbox row. No relay exists (B5). |
| 13 | Cursor pagination | Confirmed (with caveats) | Audit is keyset on seq; approvals uses OFFSET (B6). Test passes. |
| 14 | Audit events cannot be forged by callers | Confirmed | No API endpoint appends arbitrary events; actor is `ctx.user.id`; `action`/`target` are server constants; only `details` echoes the validated request body. |
| 15 | SQLite test shim does not leak into runtime | Confirmed | The `create_engine` patch is confined to `tests/test_enterprise_core.py:13-21` and only when `psycopg` is missing; no sqlite branch under `backend/app/` (grep). Migration has a harmless `dialect.name == "postgresql"` branch. |
| 16 | Pre-increment outbox in distributed_runtime does not duplicate the new OutboxEvent | Partially refuted | Different table and schema (job-bound vs aggregate-bound), but two outbox mechanisms now exist and only the old one has a relay (B5). |

### Aurora

| # | Claim | Verdict | Evidence |
|---|---|---|---|
| 17 | `extra=forbid` everywhere | Confirmed | `_Model` base (`agent_contract.py:23-24`) used by all contract models. Probe: unknown catalog key raises ValidationError. (Does not give immutability, A4.) |
| 18 | Required non-empty ids | Confirmed | `_Id = Field(min_length=1, max_length=200)` on tenant/project/task/trace/sandbox/agent ids; `AgentManifest.id` has pattern. `parent_task_id` is optional by design. |
| 19 | Legal lifecycle transitions only | Confirmed | `LEGAL_TRANSITIONS`/`check_transition`; `transition()` routes through guarded methods; tests pass. Registry state is not persisted and approval is not bound to content (A6). |
| 20 | Only ACTIVE executable | Confirmed | `get_executable` (`platform_registry.py:173-179`), used by `authorize`. |
| 21 | Autonomy above L2 needs a grant from a principal that is neither agent nor registrant | Confirmed, with defects | `_require_autonomy_ok` + `grant_autonomy`. Principal test is string-spoofable (A3); `max_autonomy_level` not enforced when a grant exists (A5). |
| 22 | `agent:` principals refused for admin actions | Refuted in substance | Exact lowercase-prefix match only; `Agent:`/`AGENT:`/leading-space/other-agent-id bypass (A3, probe). |
| 23 | Tools must be a subset of the manifest | Confirmed | `authorize:167-170` rejects extra tools; `use_tool` checks the frozenset. Manifest itself is mutable after approval (A4). |
| 24 | Budgets enforced | Refuted (partially) | Steps/cost/time checked at `step()`, but NaN bypass (A1), child fan-out (A2), mutable limits (A4), boundary-only timeout (A8), ignored manifest timeout (A8). |
| 25 | Children never widen tools or budget | Partially refuted | Tools: child gets parent's set and must be a subset of its own manifest (Confirmed). Budget: each child gets the full remaining budget independently; total can exceed the parent's (A2); depth/limits are caller-claims (A7). |
| 26 | No self-approval | Partially refuted | `approve_result` blocks exact `agent:`/own-id strings only; spoofable and `approved_by` is directly assignable (A3, A4). |
| 27 | `run()` always returns a contract AgentResult (never raises on guard violations) | Refuted for non-guard errors | Probe: `RuntimeError` from the runtime propagates (A9). Guard violations themselves are handled. |
| 28 | Catalog loader backward compatible, unknown legacy shapes never rejected | Refuted | Extra key raises ValidationError (A12). The shipped 17-agent catalog loads. |
| 29 | Tests green | Refuted at review time | 27 passed, 1 failed (`test_exported_schemas_current`, A13); backend 18 passed. |

## What was checked and found sound

- No cross-tenant lookup by bare id in the new backend code; 404 for non-members hides tenant existence.
- Hash canonicalisation: deterministic and covers every field; the `details` string is hashed exactly as stored.
- Idempotency keys are scoped per org, user and scope; replay does not re-run side effects; concurrent duplicate is rolled back as a whole.
- Correlation-ID input is validated by regex (no header injection); legacy `/api/*` handlers untouched.
- Self-decision and binding-mismatch attempts are themselves audited and committed.
- Alembic 0022 chains from `0021_iam_sessions_mfa` and has a symmetrical downgrade.
