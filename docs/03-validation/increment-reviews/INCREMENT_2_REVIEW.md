# Increment 2 - Independent Verification Review

Reviewer: Independent Verifier (did not write the code). Round 3. Date: 2026-12-14.
Scope: backend enterprise core increment 2 and aurora agent platform increment 2 (correctness + security). No code was modified.
Producer docs: `docs/02-roadmap/increments/backend/ENTERPRISE_CORE_INCREMENT_2.md`, `aurora/docs/AGENT_PLATFORM_INCREMENT_2.md`. Previous review: `docs/03-validation/increment-reviews/INCREMENT_1_REVIEW.md`.

## ملخص بالعربية

- النتيجة العامة: الزيادة الثانية تُصلح فعلاً معظم ما وُجد في الزيادة الأولى، ولم نجد ثغرة حرجة. أُعيد إنتاج المشكلة الأصلية B1 (deadlock مع `FOR UPDATE`) على PostgreSQL حقيقي، وأثبتنا أن `FOR NO KEY UPDATE` يحلّها. خمسة اختبارات PostgreSQL للمؤلف نجحت عندنا (B1، B3، B4، وRLS مرتين)، و122 اختبار aurora نجحت، و13 اختبار backend غير-PG نجحت.
- أخطر ما وجدناه: (1) إصلاح A3 (تطبيع هوية الـ principal) لم يُعمَّم على الوحدات الجديدة الأكثر حساسية: بوابة الأدوات `tool_gateway.py:64-65`، و`Allowance` في `taint.py:100`، و`TrustGate` في `trust.py:97-98`. ما زال `Agent:x` و` agent:x` و`AGENT:x` تُقبل لتشغيل/إيقاف kill switch وتغيير قائمة الأدوات المسموحة للمستأجر وتسجيل الأدوات والموافقة عبر TrustGate (مثبت بـ probe). (2) استقلال المُنتِج عن المُوافِق في TrustGate يعتمد مقارنة نصية حرفية: المنتج `dev` والموافق `Dev` يمرّان (probe). (3) سياسة RLS لا تعمل فعلياً في ملف docker-compose المُرفق لأن التطبيق والـ migrations يعملان بمستخدم `aurora` وهو superuser (صاحب `POSTGRES_USER`)؛ RLS وFORCE وREVOKE جميعها بلا أثر هناك. (4) ترتيب الأحداث في outbox relay غير مضمون مع `SKIP LOCKED` (مثبت بـ probe على PG): قد يُنشر `task.completed` قبل `task.started`. (5) مسارات `/api/v1/tasks/{id}/start|complete` أسقطت قيد المشغّل (operator) في المسار القديم الذي يمنعه من تنفيذ مهام مسندة لغيره (`api.py:1273-1277`). (6) الموافقات المخزنة من الزيادة الأولى بلا `expires_at` تبقى صالحة للأبد لأن 0023 لا يملأ العمود.
- بوابة الأدوات والـ taint: المحاولات المباشرة تُحجب (قيم غير موسومة، هروب المسار، kill switch)، لكن `user(Tainted_غير_موثوق)` يُعيد وسمه إلى USER فيمر (probe: تم تنفيذ الأداة)، و`derive(x, [])` يعيد SYSTEM، ومفاتيح القواميس لا تُفحص. حدّ الـ models: `ExecutionLimits.model_construct(cost_budget=nan)` أو `model_copy(update=...)` يتجاوز إصلاح A1/A14 ويُصرّح به `authorize` (probe). حالة الجلسة `GuardSession.cost/steps/allowed/parent` سمات عامة قابلة للكتابة (probe).
- الوضع غير المحكوم (ungoverned) ما زال افتراضياً، وهو يتجاهل سجلّ manifests حتى لو كان مرفقاً: وكيل بحالة SUSPENDED يُنفَّذ (probe) بينما المحكوم يمنعه.
- حالة نتائج الزيادة الأولى: B1 مُصلَح، B9 مُصلَح، A2/A4/A5/A6/A8/A9/A13 مُصلَحة، والباقي جزئي أو غير مُصلَح (التفاصيل في جدول الحالة). B8 غير مُصلَح وأصبح أسوأ (تدقيق عند كل قراءة).
- الادعاءات المدحوضة: "Core DML على النموذج محجوب" (يُتجاوز عبر `delete(Table)` أو text)، "B6 مُصلَح" (القيمة `Infinity` تُسبب 500)، "A3 مُصلَح" خارج registry/approve_result، "TrustGate: timeout => منع" (مُحقَّق فقط للـ verifiers غير الحاجبة).
- مواضع عدم اليقين مُعلَّمة صراحة أدناه (UNVERIFIED). الملفات تغيّرت أثناء المراجعة (زيادة ثالثة قيد العمل)، انظر قسم الاستقرار.

## Method and file-stability notes

- Tests run by me: aurora `tests/test_agent_platform_inc2.py` (49), `tests/test_agent_platform_hardening.py` (45), `tests/test_agent_platform.py`: 122 passed total (08:36). Backend `tests/test_enterprise_increment2.py -k "not pg_"`: 13 passed, 12 skipped (no PG in that run). Backend PostgreSQL (container `aurora-test-pg`, scratch DB): `-k pg_` 5 passed in 182 s (B1 two-thread, B4 concurrent consume, B3 trigger UPDATE/DELETE/TRUNCATE, RLS x2). A second PG run for relay / tail-truncation / TTL purge was started; its result is in the "Late result" line at the end of this file.
- Probe scripts (not part of the repo): `C:\Users\hme2\AppData\Local\Temp\claude\s\755759714758\scratchpad\verifier3\` : `b_probe1.py` (cursor, Core DML), `b_probe2.py` (migration vs model), `pg_probe.py` (lock modes, GUC, SKIP LOCKED), `a_probe1.py`, `a_probe2.py` (aurora). Probe results were re-run at 08:38 on the current tree and were identical.
- Files that changed while I was reviewing (a third increment is being built concurrently; code I read at ~08:28 vs the tree at 08:38):
  - aurora: `principals.py` (08:30, now also has a typed `Principal`; string path unchanged), `agent_contract.py` (08:32), `execution_guard.py` and `orchestrator.py` (08:33), `tool_gateway.py` (08:33, now takes pin/allow-list stores; `_bad_principal` unchanged at lines 64-65), `trust.py` (08:33, grew: verifier kinds/advisory verifiers; `_is_agent` unchanged at lines 97-98), `platform_registry.py` (08:35), `agents.py`, `ports.py`, new `tests/test_agent_platform_inc3.py`, `tests/test_principals_typed.py`.
  - backend: `app/api.py` (08:32), `app/models.py` (08:30, new `KernelAgentExecution` model), new `app/agent_executions_api.py`, `app/agent_kernel.py`, `app/outbox_relay.py`, migration `0025_kernel_agent_executions.py`, `tests/test_enterprise_core.py`, `tests/test_kernel_integration.py`. These are increment 3 and are NOT reviewed here. `enterprise_core.py` (23:34), `enterprise_api.py`, `tasks_api.py`, `problem.py`, migrations 0022-0024 and `taint.py`, `release.py` were unchanged since increment 2.
  - All aurora line numbers below are against the tree at 08:38.
- Not git: no diff available; stability judged by mtimes.

## Findings summary

| Severity | Count | IDs |
|---|---|---|
| Critical | 0 | |
| High | 1 | I2A-1 |
| Medium | 11 | I2B-1, I2B-2, I2B-3, I2B-4, I2B-5, I2A-2, I2A-3, I2A-4, I2A-5, I2A-6, I2A-7 |
| Low | 12 | I2B-6 .. I2B-12, I2A-8, I2A-9, I2A-10, I2A-11, I2A-13 |
| Info | 1 | I2A-14 |

## Backend findings

### I2B-1 - MEDIUM - RLS (and REVOKE/trigger hardening) is inert in the shipped docker-compose
File: `docker-compose.yml:9-10,29,45,70,105,127`, `docker-compose.app-ha.yml:12,29,64,88,114`; `backend/alembic/versions/0024_row_level_security.py:25-36`.
Defect: the compose files set `POSTGRES_USER: aurora` (a PostgreSQL superuser) and every service, including the migration run, connects as `aurora`. Superusers bypass RLS even with FORCE; the owner/superuser can also `ALTER TABLE ... DISABLE TRIGGER` on the audit table. The producer doc states the requirement (non-superuser, NOBYPASSRLS role) but ships nothing that creates such a role, and the CI and the test fixture connect as `postgres` (superuser) too. Only the two purpose-made-role tests prove the policy.
Scenario: a deployment started from the shipped compose believes "RLS protects /api/v1"; a bug in an application-layer `organization_id` filter is not caught by the database.
Evidence: reading; the PG tests `test_pg_rls_*` pass (5 passed) only because they create `aurora_rls_app_*` with NOSUPERUSER NOBYPASSRLS.
Fix: add a bootstrap SQL/migration-time step that creates `aurora_app` (NOSUPERUSER NOBYPASSRLS) with the documented GRANTs and REVOKEs, point the app services at it, keep the migrator as a separate owner role, and add a startup check that refuses production start when `rolsuper OR rolbypassrls`.

### I2B-2 - MEDIUM (code-confirmed, not run) - v1 task transitions drop the legacy operator-assignee restriction
File: `backend/app/tasks_api.py:105-123` vs legacy `backend/app/api.py:1273-1277`.
Defect: legacy `transition_task` forbids an `operator` from advancing a task assigned to another member. The v1 `_transition` only checks `tasks.update` (held by `operator`, `iam.py:29`) and the status. It also does not write the legacy `AuditLog` row, so legacy audit views miss it.
Scenario: operator B calls `POST /api/v1/organizations/1/tasks/{id}/start` and `/complete` on operator A's task; the legacy route would return 403.
Fix: port the assignee rule (or move it to a shared helper) and add a test.

### I2B-3 - MEDIUM - Approvals created before increment 2 never expire
File: `backend/app/enterprise_core.py:282`; `backend/alembic/versions/0023_enterprise_hardening.py:29-30`.
Defect: `expires_at` is added as NULL and not backfilled; `check_approval_usable` treats NULL as "never expires". Any `granted`, unconsumed increment-1 approval is consumable forever, which is exactly the B4 scenario for existing data.
Fix: backfill `expires_at = created_at + interval '24 hours'` (or expire everything) in 0023, and make the column NOT NULL going forward.

### I2B-4 - MEDIUM - Audit-on-read: write amplification and chain bloat (B8 not fixed, now worse)
File: `backend/app/enterprise_core.py:87-103` (`require_permission`), used by every `/api/v1` route.
Defect: every request, including GET list/get and `audit-events/verify`, appends a chain event, updates the single hot `enterprise_audit_heads` row, takes the per-org `FOR NO KEY UPDATE` lock and commits before the handler runs. Any member (even `viewer`, `tasks.read`) can grow their own org's chain unboundedly by polling; a `viewer` hitting an endpoint it lacks permission for writes `authz.deny` rows. Writers of one org are serialised on the company row and the head row, and `verify_audit_chain` cost grows with the noise.
Cross-org abuse: NOT possible. `resolve_tenant` raises 404 for non-members before any audit append (`enterprise_core.py:68-74`), so outsiders cannot write into another org's chain (checked by reading; test `test_every_decision_is_audited_allow_and_deny` passes).
Fix: audit reads sampled/aggregated or only denials plus state changes; rate-limit per user; keep the lock window minimal; consider per-request correlation instead of one row per check.

### I2B-5 - MEDIUM (probe-confirmed on PostgreSQL) - Outbox relay does not preserve per-aggregate order and holds row locks during network I/O
File: `backend/app/enterprise_core.py:327-345` (`relay_outbox_events_once`).
Defect: `ORDER BY created_at, id LIMIT n FOR UPDATE SKIP LOCKED` is correct for "no two relays publish the same row" and gives at-least-once (crash after `XADD`, before `commit`, republishes; consumers dedupe on `event_id`). It does not preserve order: relay A locks event 1 (`task.started`), relay B skips it and claims event 2 (`task.completed`) and may publish it first. Rows stay locked while `xadd` runs against Redis (no client timeout set here), so a stalled Redis holds locks and blocks other relays from those rows. `published_at` is set per row but committed once, so one failing `xadd` mid-batch rolls back all marks (duplicates of the earlier ones next run, acceptable).
Evidence: `pg_probe.py`: "relay A claims [1] relay B claims (skips A's row, takes later event) [2]". Also nothing schedules the relay at the baseline (producer admits it; `outbox_relay.py` is new increment-3 code, not reviewed).
Fix: either a single relay per aggregate (advisory lock on `hashtext(org||aggregate)`), or claim per aggregate, or document that consumers must reorder by a per-aggregate sequence and add that sequence to the payload; set socket timeouts.

### I2B-6 - LOW - ORM guard against audit DML is bypassed by Core/text SQL; heads table unprotected
File: `backend/app/enterprise_core.py:192-197`.
Defect: `do_orm_execute` only blocks statements whose mapper is `EnterpriseAuditEvent`. `session.execute(delete(EnterpriseAuditEvent.__table__))`, `text("DELETE ...")` and `session.connection().execute(...)` all execute (probe on SQLite: "Core Table delete EXECUTED; rows left: 0"). On PostgreSQL the trigger from 0022/0023 blocks UPDATE/DELETE/TRUNCATE (PG test passed), but only until the owner disables it (see I2B-1). `enterprise_audit_heads` has no trigger and no ORM guard, so the head (the truncation anchor) can be rewritten by the app role.
Fix: statement-level guard on `Table` too, immutability trigger on heads allowing only monotonic seq increase, REVOKE from the app role (I2B-1).

### I2B-7 - LOW (probe-confirmed) - `decode_cursor` raises OverflowError on `Infinity`
File: `backend/app/enterprise_core.py:226-232`.
Defect: `int(float('inf'))` raises `OverflowError`, which is not in the caught tuple (`ValueError, KeyError, TypeError, JSONDecodeError`). Probe: cursor `{"after": Infinity}` and `-Infinity` -> `UNHANDLED OverflowError` (500 problem+json via the new generic handler, but not the intended 400). Also `true` -> 1 and `1e3` -> 1000 are accepted. B6 therefore only partially fixed. Fix: catch `OverflowError`, require `type(value) is int`.

### I2B-8 - LOW - Migration 0022 "create only missing tables" cannot detect a schema mismatch
File: `backend/alembic/versions/0022_enterprise_core.py:17-22`, `0023_enterprise_hardening.py:17-34`.
Defect: 0022 checks only `enterprise_audit_events`; if that table exists, nothing is verified for the other three tables, columns, constraints or indexes, and `_create_pg_guards` runs regardless. 0023 checks column names only (not type/nullability). Because 0001-0003 call `create_all`, a fresh database gets tables from the CURRENT models while an upgraded database gets the migration's DDL.
Evidence: `b_probe2.py` (SQLite, alembic `compare_metadata` of migration-built tables vs models, excluding 0023 columns): only server_default drift (the migration defines defaults the model lacks: `status`, `decision_reason`, `created_at`, `details`, `correlation_id`, `payload`, ...). Columns, uniques and indexes matched. FK `ondelete` and PostgreSQL-specific types were not compared (UNVERIFIED). So fresh and upgraded databases differ in server defaults (raw-SQL inserts behave differently).
Fix: after the guard, assert the expected columns/constraints (or run `compare_metadata` in CI against both a fresh and an upgraded database) and fail the migration on a mismatch.

### I2B-9 - LOW - Approval consume/decide permissions are coarse
File: `backend/app/enterprise_api.py:180-197`.
Defect: any `tasks.update` holder (operator) can consume any granted approval in the org if the binding and approval id are known (ids are listable with `tasks.read`), including one requested by someone else, burning it. Any `tasks.approve` holder can grant approvals for any `operation` string (e.g. `deploy.release`); there is no per-operation permission. Consume is not bound to the requester or to an intended executor. `target_id`/`artifact_digest` are still self-asserted (acknowledged by producer).
Fix: bind consume to `requested_by` or an explicit executor, add per-operation permissions.

### I2B-10 - LOW (code-confirmed) - Task title is validated before stripping
File: `backend/app/tasks_api.py:29,62`. `title` has `min_length=2` but `title.strip()` is stored; `"  "` passes validation and stores an empty title. Fix: strip in a validator before the length check.

### I2B-11 - LOW - CI workflow hygiene
File: `.github/workflows/backend-tests.yml`.
Observations: no secret exposure (the PostgreSQL password is a service-container-only value; no `secrets.*` used; fork PRs get no secrets) - OK. Gaps: no top-level `permissions:` block (GITHUB_TOKEN gets repo default scope), actions pinned by tag not SHA, `push:` and `pull_request:` both unfiltered (each PR commit runs twice), `pip install` unpinned beyond requirement ranges, no job timeout. The workflow runs the PG tests as superuser (RLS tests create their own role).

### I2B-12 - LOW - Idempotency edge cases
File: `backend/app/enterprise_api.py:121-125`, `backend/app/tasks_api.py:71-75`.
`except IntegrityError` maps every integrity error (not only the idempotency unique key) to `409 idempotency_conflict`; a concurrent duplicate returns 409 "in progress" even after the first request has completed (the second waits on the company lock, then fails on the unique key) instead of replaying the stored response. State transitions and grant/reject are not idempotent (retry -> 409), as already noted in B7. Fix: on unique violation re-read and replay the stored record.

### Backend: what was checked and found sound
- B1 fix: `with_for_update(key_share=True)` renders `FOR NO KEY UPDATE` (`enterprise_core.py:134`). Reproduced the original deadlock with `FOR UPDATE` (`pg_probe.py`: `['DeadlockDetected']`) and showed `FOR NO KEY UPDATE` gives no error under the identical insert-then-lock sequence. The author's two-thread test passes.
- RLS correctness (PostgreSQL, non-superuser role): `set_config(..., true)` is transaction-local; the `after_begin` listener re-applies it for every later transaction of the same Session (`enterprise_core.py:61-65`); after a transaction ends on a pooled connection the setting reads `''` (probe), which `NULLIF(...,'')` turns into NULL (policy then unrestricted, as designed), so no org value leaks to the next request. All `/api/v1` routes depend on `require_permission` -> `tenant` -> `set_rls_org` (checked: only the two routers exist under `/api/v1`, `api.py:2517-2519`), so an `/api/v1` request cannot run with the setting unset, except for the membership/company lookups that precede it (those tables are not RLS-protected). The `unset = unrestricted` design remains a deliberate trade-off: legacy routes, workers and the relay have no DB-level isolation.
- Approvals: row lock `FOR UPDATE` + re-check at use time; concurrent consume PG test gives exactly one winner (passed). TTL bounds 60 s..7 d at creation; an approval expiring while pending cannot be granted (`enterprise_api.py:158-160`).
- Lock order is consistent: approval/task row first, company row second; no cycle found.
- Task transitions are guarded by `FOR UPDATE` and status check, so two concurrent `start` calls give one winner and one 409.

## Aurora findings

### I2A-1 - HIGH (probe-confirmed) - A3 principal hardening is not applied to the new security-critical modules
File: `aurora/aurora/tool_gateway.py:64-65` (`_bad_principal`), used at `:85,:102,:112,:...` (register_tool, set_tenant_allowlist, kill_global, resume_global, kill_tenant, resume_tenant); `aurora/aurora/taint.py:100` (`Allowance.__post_init__`); `aurora/aurora/trust.py:97-98` (`_is_agent`), used for `TrustGate` approver.
Defect: they use `p.startswith("agent:")` (case-sensitive, no normalisation) instead of `principals.is_agent_principal`. The producer table says A3 is fixed in registry, `approve_result`, `ExecutionGuard.approve_result` and `AgentResult` (true), but not here.
Evidence (`a_probe1.py`): `kill_global`, `resume_global`, `set_tenant_allowlist` ACCEPTED for `Agent:x`, ` agent:x`, `AGENT:x`; refused only for exact `agent:x`. `Allowance(granted_by="Agent:x")` ACCEPTED. `TrustGate` with approver `Agent:x` or `AGENT:x` -> `allowed True`.
Scenario: runtime code holding the `ToolGateway` (it must, to call tools) calls `resume_global("Agent:me", "ok")` to lift an operator's kill switch, or widens the tenant allow-list, or registers a tool, or creates an `Allowance` that lets untrusted data pick recipients. More fundamentally the admin API lives on the same object as `call()` and is guarded only by a spoofable string (any non-`agent:` string such as `"alice"` passes), so the kill switch is not an independent control.
Fix: one shared principal check (`is_agent_principal`) everywhere; better, make admin operations require a typed `Principal` minted by the backend and expose to agent code only a narrow `ToolCaller` facade (call only), keeping admin methods off that object.

### I2A-2 - MEDIUM (probe-confirmed) - TrustGate independence uses exact string equality
File: `aurora/aurora/trust.py:145` (`vid in request.producer_principals or f"agent:{vid}" in ...`), `:171` (`request.approver in request.producer_principals`).
Evidence: producer `dev`, approver `Dev` -> allowed True; approver ` dev` -> allowed True; verifier id `Dev` (producer `dev`) counted as independent -> allowed True.
Scenario: the producer approves its own artifact or acts as its own verifier by changing case/whitespace/invisible characters. `producer_principals` itself is caller-supplied.
Fix: compare `normalize_principal` values; derive producers from signed provenance rather than the request.

### I2A-3 - MEDIUM (probe-confirmed) - `GuardSession` state is public and writable; admin state is reachable
File: `aurora/aurora/execution_guard.py:78-98` (`GuardSession.__init__` plain attributes), `taint.py:104-108` (`TaintPolicy.allowances` public list).
Evidence: after `s.step(0.5)`, `s.cost = 0.0; s.steps = 0` allowed another 0.9 cost (cumulative 1.4 against budget 1.0); `s.allowed = frozenset({"shell"})` then `s.use_tool("shell")` returned `None` (allowed); `s.parent = None` detaches the aggregation chain. The A1/A2 fixes hold against buggy code, not against the runtime the guard is meant to constrain.
Fix: make session state private/read-only, hand the runtime a facade exposing only `step/use_tool/spawn_child/emit`, keep counters in the guard (and ideally in the root ledger keyed by trace id).

### I2A-4 - MEDIUM (probe-confirmed) - Validation escape: NaN budget/timeout via `model_construct` / `model_copy(update=...)`
File: `aurora/aurora/execution_guard.py:268-296` (`authorize`), `agent_contract.py:77-78` (limits).
Evidence: a request whose context carries `ExecutionLimits.model_construct(cost_budget=nan, ...)` is authorized (`nan > cap` is False) and 5 steps of cost 1e9 succeed (`cost=5000000000.0`). `timeout_seconds=nan` is authorized and the session's limit is `nan` (never trips). The A1/A14 fix (`allow_inf_nan=False`, `_valid_cost`) protects only validated construction; `authorize` deep-copies but does not re-validate, and frozen models do not prevent `model_construct`.
Fix: in `authorize` re-validate (`ExecutionLimits.model_validate(lim.model_dump())`) and compare with `math.isfinite`; use `not (x <= cap)` comparisons so NaN fails closed.

### I2A-5 - MEDIUM (probe-confirmed) - Ungoverned Orchestrator ignores an attached manifest registry
File: `aurora/aurora/orchestrator.py:90-102` (ungoverned path), `aurora/aurora/registry.py:26-30` (`get`).
Evidence: `AgentRegistry(manifests=mreg)` with the agent SUSPENDED in `mreg`; `Orchestrator(areg, tasks)` (no governance) -> status `succeeded`, agent ran once; the governed orchestrator on the same registry -> `blocked`, agent not run. `registry.get()` returns the agent regardless of lifecycle. Backend does not use governance yet (no reference under `backend/app`), so nothing enforces it today.
Fix: when the `AgentRegistry` has `manifests`, make the ungoverned path refuse (or require an explicit `allow_ungoverned=True`); add a startup check/log when running ungoverned.

### I2A-6 - MEDIUM (probe-confirmed) - Taint labels can be laundered through the API itself
File: `aurora/aurora/taint.py:39-45` (`user`/`system`), `:53-59` (`derive`), `:62-75` (`_leaves`, `is_trusted`).
Evidence: `user(Tainted(..., TOOL_OUTPUT))` is labelled USER and `ToolGateway.call(..., {"recipient": user(t_out)})` executed the tool (`'sent'`); `Tainted(t_out, USER)` (nested) likewise. `derive("evil", [])` and `derive("evil", {})` return SYSTEM (vacuous truth: `all([])`); `is_trusted({"evil@x.com": user("a")})` is True because dict keys are not inspected. Fail-closed results confirmed: plain f-string/unlabelled values are untrusted and blocked (`InjectionBlocked`); path escapes and sandbox-prefix tricks blocked (`C:\sandbox\..\Windows`, `C:\sandbox_evil\f`); sandbox-inside path allowed.
Mitigation note: the producer documents that a runtime that mints labels defeats the scheme; the nested/empty cases are library behaviour the library could refuse.
Fix: `user()/system()/Tainted()` must reject (or inherit the worst provenance of) a value that already contains `Tainted` leaves; treat empty containers as "no information" in `derive`; include dict keys in `_leaves`; ideally only the gateway/session mints USER/SYSTEM.

### I2A-7 - MEDIUM (code-confirmed, forged-object constructibility probed) - `ReleaseController` accepts any `GateDecision`
File: `aurora/aurora/release.py:134-143`.
Defect: only `allowed` and `subject_digest` are read. A caller can construct `GateDecision(allowed=True, verdict=DENY, reasons=("vetoed",), results=(DENY...), policy_version="x")` (probe: constructible) and pass it; `policy_version`, the verdict/results consistency, the approver identity vs the `HumanApproval`, and freshness are not checked, so a decision can be replayed for the same digest indefinitely.
Fix: validate `allowed == (verdict == ALLOW and no DENY results and not reasons)` in `GateDecision` (model validator), check `policy_version`, add `decided_at`/expiry, and ideally have `TrustGate` sign decisions.

### I2A-8 - LOW (probe-confirmed) - TrustGate timeout cannot pre-empt blocking verifiers; `BaseException` escapes
File: `aurora/aurora/trust.py:153` (`asyncio.wait_for`), `:155-160`.
Evidence: a verifier that blocks synchronously for 1.0 s with `timeout_seconds=0.2` returned `allowed True` after 1.64 s (the "timeout => DENY" rule is not enforced). `CancelledError` and `SystemExit` raised by a verifier propagate out of `evaluate` instead of producing a DENY decision (no allow is produced, so still fail-closed by exception). `timeout_seconds=nan` is accepted but denies immediately (fails closed). Other error paths checked fail closed: exception, malformed result, id mismatch, mutating `verifier_id`, zero verifiers, missing required verifier, timeout of an async verifier.
Fix: run verifiers in executors/processes for a hard deadline, treat late results as DENY, catch `BaseException` except genuine cancellation of the gate itself, reject non-finite timeouts.

### I2A-9 - LOW (probe-confirmed) - Principal normalisation misses non-Cf invisible characters; two-person rule bypass by spelling
File: `aurora/aurora/principals.py:46-52`.
Evidence: `agent\u034f:x` (combining grapheme joiner, Mn), `agent\u2800:x` (braille blank), `agent\u3164:x` (hangul filler), `age\ufe0fnt:x` (variation selector) and Cyrillic `аgent:x` are NOT classified as agents (`is_agent_principal` False). The registrant/approver comparison uses `normalize_principal`, so `alice` registering and `alice\u034f` approving passed (`approve` succeeded) - one person satisfies the two-person rule. Fullwidth `ａgent`, zero-width space, NBSP and case variants ARE handled (the A3 fix works for those).
Context: any string that does not look like an agent is accepted by design, so this is a hardening gap; real identity must come from typed principals (the new `Principal` class, increment 3).
Fix: also strip `Mn/Me` (after NFKC) and map confusables, or restrict principal ids to `^[A-Za-z0-9._@-]+$` (as `Principal` does) and reject everything else.

### I2A-10 - LOW (code-confirmed) - Tool calls never consume the cost budget
File: `aurora/aurora/tool_gateway.py:173` (`session.use_tool(tool_name)`), `execution_guard.py:132-138`. `ToolDefinition` has no cost, `call()` passes the default cost 0.0, so the cost budget (A1/A2) is unreachable through the gateway; only the step count limits tool calls. Fix: add `cost` to `ToolDefinition` (hash-pinned) or accept a cost from the tool result.

### I2A-11 - LOW (probe-confirmed) - Argument serialisation runs before the kill switch and can raise unaudited
File: `aurora/aurora/tool_gateway.py:143-148`. `unwrap(args)` and `json.dumps(..., default=str)` execute before `tool.called` is emitted and before the kill-switch check. Evidence: args `{"x": {("a",1): 1}}` with the global kill switch ON -> `TypeError: keys must be str, int, float, bool or None` instead of `KillSwitchActive`, with no event. Nothing is executed (fail-closed), but the failure is not audited and `default=str` can run arbitrary `__str__` code even when killed. Fix: check kill switches first, then serialise inside a try that emits `tool.denied`.

### I2A-13 - LOW (code-confirmed) - `_children` token map is unbounded; task error leaks exception text
File: `aurora/aurora/execution_guard.py:249,272` (tokens for child requests that are never authorized are never evicted); `aurora/aurora/orchestrator.py:77-78` (`error=f"{type(exc).__name__}: {exc}"` stores arbitrary exception text in the task record). Fix: TTL/size bound on tokens; generic error codes.

### I2A-14 - INFO - Spend aggregation: races and root re-minting
Spend aggregation up the parent chain works (probe: three siblings, parent cost 0.6 after one child spent 0.6, sibling's 0.6 refused; reused child token refused with `ContextViolation`). `GuardSession.step` is check-then-act without a lock; an 8-thread x 2000-step probe never exceeded `max_steps` in 30 trials (no repro; async single-thread use is safe; threaded use is a theoretical race). A runtime can still mint fresh ROOT requests (depth 0): 10 fresh roots spent 9.0 against a 1.0 budget (this is the disclosed A7 residual). Kill switch scope: per `ToolGateway` instance/process, and it gates tool calls only (an agent can still run non-tool steps).

### Aurora: what was checked and found sound
- Frozen contract models: attribute and nested `resource_limits` assignment raise; `get()`/`get_executable()` return deep copies; mutating a copy or the caller's original after `register` does not change the registry (probe).
- Manifest-digest binding: `request_autonomy_change` after approval resets the state to REGISTERED and clears `approved_digest`; re-activation without re-approval raises `IllegalTransitionError`; `get_executable` re-checks the digest and grant on every call (`platform_registry.py:202-209`).
- Tool gateway order: kill switch is the first decision (after the `tool.called` event and arg hashing, see I2A-11), then registration, tenant allow-list (absent = deny), definition-hash pin, taint policy, then `use_tool`. Probe: kill switch ON -> `KillSwitchActive`; unlabelled recipient -> `InjectionBlocked`.
- `ExecutionGuard.run` catches all `Exception` and returns a FAILED/REFUSED contract result; `AgentResult.approved_by` rejects agent-like principals at validation (`AgentResult.model_construct` bypasses, as with all pydantic models).
- Governed orchestrator: SUSPENDED agent -> BLOCKED and not executed (probe).

## Status of increment-1 findings

| ID | Status | Evidence |
|---|---|---|
| B1 deadlock | Fixed | `enterprise_core.py:134`; `pg_probe.py` reproduced `DeadlockDetected` with `FOR UPDATE`, none with `FOR NO KEY UPDATE`; author's PG test passed. |
| B2 truncation/unkeyed | Partially | Head table + compare in `verify_audit_chain` (`enterprise_core.py:158-179`, test `test_tail_truncation_detected_via_head`; PG run result at the end). Still unkeyed SHA-256, head in the same DB and unprotected (I2B-6); verification now streams (`yield_per=500`) but remains O(n) per call for any `audit.read` holder. |
| B3 append-only | Partially | PG trigger UPDATE/DELETE/TRUNCATE passes (`test_pg_b3_...`). ORM guard covers entity DML only; `delete(Table)`/text/connection pass (probe, I2B-6); app role can disable the trigger under the shipped compose (I2B-1). |
| B4 approvals | Partially | Expiry, single use, binding re-check at use time work (PG concurrent-consume test passed). Gaps: increment-1 rows have NULL `expires_at` (I2B-3); coarse consume/grant permissions and self-asserted targets (I2B-9). |
| B5 two outboxes | Partially | Relay exists with SKIP LOCKED/at-least-once (`enterprise_core.py:327-345`) on the existing `aurora:events` stream; order not preserved (probe, I2B-5); no scheduler at the baseline; legacy `audit_logs` still outside the chain. |
| B6 cursor | Partially | Range 0..2^31-1 enforced; `Infinity` -> `OverflowError` 500 (probe, I2B-7); approvals still OFFSET-paged. |
| B7 idempotency | Partially | Malformed key -> 400 and TTL purge helper present (code + test); transitions/grant/reject still not idempotent; replay semantics edge (I2B-12). |
| B8 audit spam | Not fixed | Worse: every `/api/v1` request appends and commits a chain event (I2B-4). |
| B9 non-HTTP errors | Fixed | `problem.py:110-121`; test `test_unhandled_error_is_problem_json_with_correlation_id` passed (13 passed non-PG run). |
| A1 NaN cost | Partially | `_valid_cost` (`execution_guard.py:70-75`) and `allow_inf_nan=False` hold for validated paths (tests pass); `model_construct`/`model_copy(update)` limits with NaN pass `authorize` (probe, I2A-4). |
| A2 child fan-out | Fixed | Probe: siblings debited through `parent`, third spend refused; no "min 1 step" floor. Residual: re-minted roots (I2A-14, A7) and writable session counters (I2A-3). |
| A3 principal spoof | Partially | Registry, `approve_result`, `AgentResult` normalise NFKC/zero-width/case/NBSP (probe: all True). Not applied in `tool_gateway`, `taint.Allowance`, `trust._is_agent` (probe, I2A-1); Mn/Lo invisible chars evade (I2A-9); principals remain unauthenticated strings. |
| A4 mutable models | Fixed | Frozen models, copies on register/get/get_executable, request snapshot (probes). Residual: unvalidated `model_construct` (I2A-4) and public session state (I2A-3). |
| A5 max_autonomy ceiling | Fixed | `platform_registry.py:134-147` checks ceiling for autonomy and grant at validate/approve/activate/get_executable; tests `test_a5_*` pass (not separately probed). |
| A6 approval binding | Fixed | Probe: autonomy change resets to REGISTERED, activate requires re-approval; digest re-verified in `get_executable`; level validated via `AutonomyLevel()`. |
| A7 caller-supplied claims | Partially | Child tokens single-use and content-compared (probe: reuse refused); roots remain claims (probe: 10 fresh roots spent 9.0 of 1.0); `requester_policy` optional. As disclosed by the producer. |
| A8 timeout | Fixed (cooperative) | Session timeout = min(context, manifest) and re-check on completion (`execution_guard.py` run/_check_time; tests pass); orchestrator `wait_for` pre-empts async agents (`orchestrator.py:60`); a blocking sync runtime is still not interrupted. |
| A9 run() raises | Fixed | `execution_guard.py` `run` `except Exception` -> FAILED event + generic result; test passes. |
| A10 public emit | Not fixed | `GuardSession.emit` still public (acknowledged); gateway depends on it. |
| A11 grants revoke/expiry | Not fixed | No revoke/expiry (acknowledged). |
| A12 catalog docstring | Not fixed | `platform_registry.py` `load_catalog_manifests` docstring unchanged ("never rejected") (acknowledged). |
| A13 schema test | Fixed | `tests/test_agent_platform.py` (incl. `test_exported_schemas_current`) passed in the 122-test run. |
| A14 `inf` budget | Partially | `allow_inf_nan=False` on validated models; bypass via `model_construct` (I2A-4). |

## Producer claims table

### Backend

| # | Claim | Verdict | Evidence |
|---|---|---|---|
| 1 | Tests run on real PostgreSQL via scratch DB migrated by Alembic | Confirmed | `-k pg_` 5 passed against the container; fixture ran `alembic upgrade head` each session. |
| 2 | `alembic_version` widened, fresh `upgrade head` works; requirements last line fixed | Confirmed | Fixture migrations succeeded on a fresh DB; `requirements.txt` ends with normal lines (checked with `cat -A`). |
| 3 | 0022 creates only missing tables; trigger always recreated | Confirmed (weak) | Code reading; guard keys on one table only, no mismatch detection (I2B-8). |
| 4 | Outbox relay with SKIP LOCKED, at-least-once, one transport | Confirmed (semantics), refuted for ordering | Code; probe shows later event claimed first (I2B-5). Relay integration test on PG: see end of file. |
| 5 | Non-members get 404, not audited, so outsiders cannot write into another chain | Confirmed | `resolve_tenant` raises before audit; no cross-org write path found. |
| 6 | Every `/api/v1` route uses `require_permission` with allow/deny audit | Confirmed | All routes in `enterprise_api.py`, `tasks_api.py`; cost is I2B-4. |
| 7 | Tasks API: idempotent create, keyset pagination, approved->in_progress->completed with events | Confirmed (functional) / Refuted (parity) | Tests pass; legacy operator-assignee restriction not carried over (I2B-2). |
| 8 | RLS policy `tenant_isolation`, transaction-local `set_config`, `after_begin` re-apply, no pool leakage | Confirmed | PG tests passed; probe: GUC is `''` after commit and `NULLIF` handles it. |
| 9 | "RLS protects /api/v1 request sessions today" | Refuted for the shipped deployment | Compose uses a superuser (I2B-1); holds only with the documented non-superuser role. |
| 10 | FORCE RLS binds the table owner | Confirmed | `test_pg_rls_covers_enterprise_tables_and_force_applies_to_owner` passed. |
| 11 | B1 fixed with `FOR NO KEY UPDATE` | Confirmed | Probe + test. |
| 12 | B3 "blocks Query.delete()/update() and Core DML on the model" | Partially refuted | Blocked for the entity; `delete(__table__)`, `text`, `connection.execute` bypass (probe). PG trigger blocks all (test). |
| 13 | B4 FIXED | Partially refuted | NULL `expires_at` for old rows (I2B-3). |
| 14 | B6 FIXED (bounds) | Refuted for `Infinity` | Probe `OverflowError` (I2B-7). |
| 15 | B9 FIXED | Confirmed | Test passes. |
| 16 | CI uses `postgres:16` with a CI-only password | Confirmed | `backend-tests.yml:10-16,43-44`; no real secret; permissions block missing (I2B-11). |
| 17 | Legacy-route authorization backlog list is complete | Unverified | Not counted. |

### Aurora

| # | Claim | Verdict | Evidence |
|---|---|---|---|
| 18 | 49 inc2 tests and 45 hardening tests | Confirmed | `--collect-only`: 49 and 45; all pass (122 passed incl. the base file). |
| 19 | A3 principals shared by registry, `approve_result`, `ExecutionGuard.approve_result`, `AgentResult` | Confirmed | Probes; but not by gateway/taint/trust (I2A-1). |
| 20 | `approve_result` and `TrustGate` refuse agent/producer approvers | Partially refuted | `approve_result` yes; TrustGate only for lowercase `agent:` and exact producer strings (I2A-1, I2A-2). |
| 21 | TrustGate: timeout, exception, malformed, INCONCLUSIVE, missing verifier => not allowed | Mostly confirmed | All probed paths deny, except a blocking verifier past its deadline is ALLOWed and BaseException escapes (I2A-8). |
| 22 | Tool gateway call order with kill switch first and denials audited | Confirmed with caveat | Kill switch precedes registration/allow-list/pin/taint (probe); arg serialisation precedes it (I2A-11). |
| 23 | Taint propagates through `derive` and nested containers; untrusted cannot set security-relevant args | Partially confirmed | Plain/unlabelled values blocked, path escapes blocked (probe); relabelling and vacuous-trust holes (I2A-6). |
| 24 | Governed flow: ACTIVE-only, subset of manifest tools, budgets, pre-emptive timeout | Confirmed | Probe (SUSPENDED -> blocked); code. Sync blocking code not pre-empted. |
| 25 | A7 child requests only accepted if minted by `spawn_child` (single-use, content-compared) | Confirmed | Probe: reuse refused. Root claims remain (as disclosed). |
| 26 | Ungoverned mode remains the default and bypasses all | Confirmed and understated | Also ignores an attached manifest registry (I2A-5). |
| 27 | Kill-switch state is per process, in-memory | Confirmed | Code; no persistence. |
| 28 | A1/A14 fixed (`NaN/inf` rejected) | Partially refuted | Validated paths only (I2A-4). |
| 29 | A2/A4/A5/A6/A8/A9/A13 fixed | Confirmed | See status table. |
| 30 | Schemas regenerated, `test_exported_schemas_current` passes | Confirmed | Passed in my run. |
| 31 | Catalog agents version mismatch makes governed lookup fail closed | Unverified | Not exercised. |

## Residual uncertainty
- Backend HTTP end-to-end under a non-superuser role was not run; RLS conclusions rest on the author's role tests (which I ran) and my GUC probe.
- `outbox_relay.py`, `agent_executions_api.py`, `agent_kernel.py`, migration 0025 and the typed `Principal`/advisory-verifier code are increment 3 and not reviewed.
- Thread-race on `GuardSession.step` could not be reproduced (not claimed as a defect).
- FK `ondelete` and PostgreSQL-specific type differences between migration-created and model-created tables were not compared.

## Late result
- Second PostgreSQL run (`-k "relay or tail_truncation or ttl_purge"`): 6 passed in 142 s (SQLite + PG variants of relay publish-once, tail-truncation detection via head, idempotency TTL purge). So B2's tail-truncation detection and the relay's basic publish-once behaviour are confirmed on PostgreSQL; the ordering gap (I2B-5) is not covered by those tests.
