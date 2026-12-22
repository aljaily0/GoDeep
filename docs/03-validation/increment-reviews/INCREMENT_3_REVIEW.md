# Increment 3 - Independent Verification Review

Reviewer: Independent Verifier (did not write the code). Round 4. Date: 2026-12-14.
Scope: kernel integration in the backend (`agent_kernel.py`, `agent_executions_api.py`, outbox relay, enterprise_core changes, migrations 0025/0026, worker wiring) and aurora increment 3 (principals, trust, tool gateway, taint, execution guard, orchestrator, ports, platform registry, release). Correctness + security. No code was modified.
Producer docs: `docs/02-roadmap/increments/backend/KERNEL_INTEGRATION_INCREMENT_3.md`, `aurora/docs/AGENT_PLATFORM_INCREMENT_3.md` (incl. fix addendum). Previous reviews: `INCREMENT_1_REVIEW.md`, `INCREMENT_2_REVIEW.md`.

## ملخص بالعربية

- النتيجة العامة: الزيادة الثالثة تُصلح فعلاً معظم ملاحظات الزيادة الثانية (I2A-1 .. I2A-5, I2A-8, I2B-2, I2B-3, I2B-7) ولم نجد ثغرة حرجة ولا مسارًا يشغّل وكيلًا بلا حوكمة أو بهوية مأخوذة من جسم الطلب: الهوية تُشتق من `TenantContext.user` فقط، والنماذج `extra=forbid`، وكل `Orchestrator` في الواجهة الخلفية محكوم (`governance=` + سجل manifests).
- النتائج الأهم (backend): (1) قاعدة "شخصين" لاعتماد نتيجة الوكيل ضعيفة: من شغّل الوكيل (المنتِج) لا يستطيع الاعتماد بنفسه، لكنه يستطيع أن يكون هو من **منح** (grant) طلب الموافقة، ثم يستهلكها حساب آخر (probe: 200). والتحقق داخل `HumanApprovalVerifier` شبه حشو (`consumed_by == approver` صحيح دائمًا لأنه يُبنى من نفس المستخدم بعد الاستهلاك). (2) نقطة `/approvals/{id}/consume` العامة تسمح لأي حامل `tasks.update` بـ"حرق" موافقة نتيجة الوكيل قبل أن يستخدمها المعتمِد (probe: 200 ثم 409). (3) الـidempotency في `agent-executions` يفحص ثم ينفّذ ثم يخزّن بلا حجز: طلبان متزامنان بنفس المفتاح ينفّذان الوكيل مرتين على PostgreSQL (probe: 201 + 409 والوكيل دخل مرتين). (4) قفل الاستشاري (advisory lock) للـrelay: إذا ماتت الوصلة الحاملة للقفل يتحرر القفل بصمت ويستمر الـrelay الأول بالنشر بينما يبدأ relay ثانٍ (probe: كلاهما نشر 3 أحداث)؛ وإذا فشل `pg_advisory_unlock` تعود الوصلة للـpool وهي ممسكة بالقفل فتتجوّع بقية العمليات (probe بحقن عطل). (5) فحص RLS عند الإقلاع يفشل بالانفتاح: إن تعذّر الاتصال بقاعدة البيانات عند الإقلاع يستمر التطبيق في production (probe)، وأي قيمة غير `production/prod` (مثل `staging` أو `" production"`) تتجاوز المنع مع دور superuser (probe).
- النتائج الأهم (aurora): (1) واجهة `ToolCaller` "للقراءة والاستدعاء فقط" تترك للوكيل اختيار `sandbox_root` و`selected_by` (probe: مسار غير موثوق خارج الـsandbox نُفّذ بـ `sandbox_root="C:\\"`) ويمكن الهروب منها عبر `caller._call.__self__` للوصول إلى البوابة كاملة وتشغيل kill switch (probe). (2) ما زال بالإمكان "غسل" وسم taint عبر الحاويات غير المدعومة (dataclass، `deque`، `MappingProxyType`، كائن مخصص) أو عبر `user(unwrap(x))` (probe). (3) `ReleaseController`: الافتراضي `require_trust=False` يتجاهل أي قرار حتى لو كان DENY، ومع `require_trust=True` يمكن إعادة استخدام نفس القرار الموقّع مرات عديدة خلال 300 ثانية (probe: 3 مرات) والتوقيع لا يغطي tenant/subject_kind/approver. (4) قيود الميزانية لكل مهمة/مستأجر موجودة في المكتبة لكنها غير مفعّلة فعليًا في الـbackend لأن `ExecutionGuard` يُنشأ من جديد لكل تشغيل (probe: 15 خطوة مقابل سقف 3).
- مع ذلك: I2A-11 (التسلسل قبل kill switch) وI2A-10 وI2A-13 وI2B-6 وI2B-8 وI2B-9 وI2B-10 وI2B-12 لم تُصلح. I2B-1 (RLS في compose) غير مُصلَح في ما سُلّم، وملفات compose وملف `db/provision_app_role.sql` تتغير أثناء المراجعة (عمل لاحق، لم يُراجع).
- الاختبارات: aurora كامل 296 نجح/6 تخطّي. probes للـbackend على SQLite وPostgreSQL الحقيقي (انظر "Evidence"). مواضع عدم اليقين مُعلَّمة UNVERIFIED.

## Method, evidence and file-stability notes

- Reviewed the files as they were at the start of this round. I extracted `snapshot_before_round4` to `scratchpad\verifier4\snap\` and compared: every file in scope except `backend/app/agent_kernel.py` is byte-identical to the current tree. `agent_kernel.py` gained +44 lines at 09:25 (PostgreSQL-backed `KernelStores`, `bootstrap_catalog`, `default_kernel_stores`; new `app/kernel_stores.py`, migration `0027_kernel_state_stores.py`, `tests/test_persistence_increment4.py`, `backend/db/provision_app_role.sql`, edited `docker-compose.yml` / `docker-compose.app-ha.yml` at 09:22). Those are increment-4 work in progress and are NOT reviewed here. All `agent_kernel.py` line numbers below refer to the increment-3 version (identical to the snapshot); in the current file everything after line 206 is shifted by +44. The approval and run functions I analysed are unchanged apart from that shift.
- aurora line numbers are against the tree at 09:26 (unchanged since the snapshot).
- Tests run by me: aurora full suite from repo root: `296 passed, 6 skipped` (50 s). Author backend tests (SQLite variants, `-k "not postgres"`): see "Late result" at the end of this file. Backend PostgreSQL: one probe test (concurrent idempotency) passed on the real container (`aurora-test-pg`), 176 s; one direct-PG relay probe (no fixture, scratch DB dropped afterwards). I did not rerun the author's PG-variant tests (cost); I did not run the Redis test (`TEST_REDIS_URL` not set).
- Probe scripts (not part of the repo), in `C:\Users\hme2\AppData\Local\Temp\claude\s\755759714758\scratchpad\verifier4\`: `a_probe.py`, `a_probe2.py` (aurora: principals, taint, gateway, trust, ledgers, grants, release, orchestrator), `test_probe_b.py` (backend approval flow, concurrent idempotency; uses the author's `kenv` fixture), `pg_relay_probe.py` (advisory lock behaviour), `rls_env_probe.py` (startup RLS check), `misc_probe.py` (cursor, title), outputs `probe_b_out.txt`, `probe_pg_out.txt`.
- Probe-contamination note (my own): in `a_probe.py` I relabelled a shared object in section P3, which invalidated the first version of check 4a; I re-ran it with a fresh object in `a_probe2.py` (result: blocked, so the tool-argument taint check itself holds). Only the re-run is cited.

## Findings summary

| Severity | Count | IDs |
|---|---|---|
| Critical | 0 | |
| High | 0 | |
| Medium | 8 | I3B-1, I3B-2, I3B-3, I3B-4, I3B-5, I3B-6, I3A-1, I3A-3 |
| Low | 10 | I3B-7, I3B-8, I3B-9, I3B-10, I3B-11, I3A-2, I3A-4, I3A-5, I3A-6, I3A-7 |
| Info | 4 | I3B-12, I3B-13, I3A-8, I3A-9 |

(I3A-2 is rated Low-to-Medium; counted as Low because the remaining routes need either deliberate relabelling or a non-primitive container.)

## Backend findings

### I3B-1 - MEDIUM (probe-confirmed) - Result approval: the producer can be the grantor; the TrustGate evidence checks are mostly tautological
File: `backend/app/agent_kernel.py:94-105` (`HumanApprovalVerifier`), `:316-319` (evidence + producers), `:300-333`; `backend/app/enterprise_api.py:144-160` (`_decide`).
Defect: the producers handed to the gate are the agent and the *requester of the run*. They are excluded only as the **approver**, defined as the user who *consumes* the approval. Nobody checks who *granted* it (`decided_by`). In `HumanApprovalVerifier` the other conditions cannot fail: `e.consumed_by != e.approver_user_id` is always false because `consumed_by` was just set by `consume_approval` to `ctx.user.id` and `approver_user_id` is that same `ctx.user.id`; `request.approver != f"user:{approver_user_id}"` is built from the same value; `e.status != "granted"` and the digest equality are already guaranteed by `consume_approval`'s binding check. The only live conditions are "approval decided_by != approval requested_by" (enforced already by `_decide`, `enterprise_api.py:154`) and "approver is not an agent / not the run requester".
Scenario (reproduced): owner_a runs an agent (the producer). admin_a creates an approval bound to the execution's digest, owner_a **grants** it (allowed, because owner_a is not the approval's requester), admin_a calls `approve-result`: HTTP 200, `approved_by_user_id` = admin_a. The producer supplied the only real human judgement. Second, a single person controlling two accounts in the same org passes the same way (the sybil case you asked about): requester X, second account W; X requests an approval as W... any pairing works because no check ties `decided_by` or the consumer to an independent human. Direct attempt by the requester is correctly refused (`403 trust_gate_denied`) and the approval is NOT burned (probe: `consumed_at` stays None after the denial, so the rollback at `agent_kernel.py:321` works).
Evidence: `test_probe_b.py::test_producer_decides_approval_sybil`, output lines "(a) 403 trust_gate_denied / approval consumed after denial?: None" and "(b) ... 200".
Fix: add `decided_by` (and `requested_by` of the approval) to the producer-exclusion set; require `decided_by != consumer` or collapse grant+consume into one atomic "approve-result" act by a user with a dedicated permission (e.g. `agents.results.approve`); document that same-human multi-account cannot be prevented by RBAC alone (needs identity-level uniqueness or a minimum of N distinct approvers from an approver pool).

### I3B-2 - MEDIUM (probe-confirmed) - The generic consume endpoint can burn an agent-result approval (I2B-9 not fixed)
File: `backend/app/enterprise_api.py:191-197` (`consume`, permission `tasks.update`), `backend/app/enterprise_core.py:320-344`.
Defect: `/approvals/{id}/consume` accepts any exact binding for any operation, including the kernel's `agent.result.approve`. Approval ids and bindings are listable with `tasks.read`.
Scenario (reproduced): after owner_a grants the approval, admin_a (or any `tasks.update` holder) calls the generic consume: 200. The legitimate `approve-result` now returns `409 approval_already_consumed`, and the execution stays unapproved (`approved_at` None). The approval is single-use, so approvers must start over; a hostile or careless member can starve result approval indefinitely.
Fix: reserve the `agent.result.*` operation namespace for the kernel endpoint (refuse in the generic consume and grant paths), and bind consume to the intended executor.

### I3B-3 - MEDIUM (probe-confirmed on PostgreSQL) - agent-executions idempotency is check-then-run-then-store: concurrent duplicates run the agent twice
File: `backend/app/agent_executions_api.py:57-80`.
Defect: `idempotency_lookup` -> run the agent inline -> `idempotency_store` -> `commit`. There is no reservation of the key before the run. The only protection is the unique index at commit time, after the agent already executed. Blocked runs are intentionally not stored (`:71`), so retries re-run them (documented, harmless since nothing ran).
Evidence: PostgreSQL run of `test_probe_b.py::test_concurrent_same_idempotency_key_runs_agent_twice[postgres]`: statuses `[201, 409]`, the agent body entered twice (a `threading.Barrier(2)` inside the agent was satisfied by two concurrent runs), one execution row persisted. The loser's rows, audit and outbox events roll back, but anything the agent did outside the transaction (tool calls, notes to external systems) already happened twice. (On SQLite the same probe is not meaningful: one shared connection; it produced a UNIQUE audit-seq collision instead.)
Scenario: a client timeout-retry (or a double click) with the same `Idempotency-Key` while the first call is still running doubles the agent's side effects and returns a misleading 409 "in progress" for a run that later succeeds.
Fix: insert the idempotency record first (status `in_progress`) in its own short transaction/advisory lock keyed by (org,user,scope,key), run the agent, then complete the record; on a duplicate return 409 or wait/replay.

### I3B-4 - MEDIUM (probe-confirmed) - Relay advisory lock: silent loss on connection death, and lock leak on unlock failure
File: `backend/app/enterprise_core.py:351-396`.
Facts verified: the lock is a session-level `pg_try_advisory_lock` on a dedicated connection (`:365-367`); the read/publish/mark use another session; the prefix published before a failing `xadd` IS marked (`:384-388`, also covered by the author's test).
Defect A (lock lost silently): nothing re-checks the lock after acquisition. If the lock connection dies (network drop, failover, `pg_terminate_backend`, idle-session kill) PostgreSQL releases the lock, but relay 1 keeps publishing and a second relay acquires the lock and publishes the same rows. Probe (`pg_relay_probe.py`, real PG): lock held by connection 1; terminated mid-publish; relay 2 started afterwards and also published all 3 events (`{'held_before': 1, 'killed': 1, 'second_relay_sent': 3}`, relay1 sent `['0','1','2']`, relay2 sent `['0','1','2']`). Relay 1 only learns about it when the `finally` unlock raises `OperationalError`. Consequence: duplicates (acceptable under at-least-once) but also interleaving of two publishers, so the "single relay, strict order" guarantee in the doc does not hold in that window.
Defect B (lock leak): the unlock is in a `finally` that then does `lock_conn.close()`; if the unlock statement fails while the connection is still alive (probe used a fault-injection hook on `pg_advisory_unlock`; no genuine failure was reproduced) the connection goes back to the pool still holding the lock. Probe: lock still held by a pooled connection (count 1); a relay in another process returns 0 forever; a relay in the same process re-acquires (the lock is re-entrant per session) and returns 0 events only because there was nothing to send in the test, so the leak is masked in-process. Also the acquisition code (`:365-370`) sits outside the `try`, so an exception between `connect()` and the `try` leaks the connection.
Not checked / UNVERIFIED: behaviour behind PgBouncer in transaction-pooling mode (session advisory locks are not valid there); no pgbouncer exists in the shipped compose files.
Fix: invalidate (not return to pool) the lock connection on any failure path (`lock_conn.invalidate()`), verify liveness of the lock connection before each `xadd` batch (`SELECT 1` on it, abort the batch on error), keep one long-lived lock connection per relay loop, and pass a fencing token (e.g. lock acquisition epoch) if strict ordering matters.

### I3B-5 - MEDIUM (code-confirmed; not run) - "Monotonic" outbox timestamps are per-process; cross-process ordering relies on wall clocks; one poisoned event blocks everything
File: `backend/app/enterprise_core.py:206-219,222-235,372-375`.
Defect: `_monotonic_now` serialises only inside one Python process. Events written by different API workers/hosts are ordered by their own wall clocks (`created_at`), not by commit order. For one aggregate the writers are serialised by row locks (`FOR UPDATE` on the task/approval/execution), so the second event is created later in real time, but with clock skew between hosts (ms-level NTP error is enough for fast transitions, e.g. start -> complete) its `created_at` can be earlier than the first event's, and the relay publishes them reversed. The relay also only ever looks at `published_at IS NULL`, so an old-timestamped event committed late is published after newer ones (cross-aggregate; per-aggregate holds only under the lock ordering above).
Related: strict single-relay ordering means head-of-line blocking: a persistently failing event (Redis OOM, oversized value, serialization error) stops publication for ALL tenants; the loop only backs off (max 30 s) and retries the same head forever. No dead-letter.
Fix: order by a database-assigned monotonic key (identity column / sequence assigned at insert under the aggregate lock; or `clock_timestamp()` from the one DB clock) instead of an application timestamp; add a per-aggregate sequence to the payload; add a dead-letter/skip policy with alerting.

### I3B-6 - MEDIUM (probe-confirmed) - Startup RLS role check fails open; environment string match is exact
File: `backend/app/enterprise_core.py:411-428`, `backend/app/api.py:112-116`, `backend/app/config.py:36`.
Facts (probe `rls_env_probe.py`, real PG, superuser role): `ENVIRONMENT` = `production`, `prod`, `Production` -> startup refused (RuntimeError). `" production"`, `staging`, `live`, `prd` -> startup continues with `['superuser','bypassrls']` (warning only). With the database unreachable at startup (connection timeout) in `production`, `enforce_rls_role` swallows the exception (`:418-420`), logs a warning and returns `[]`: the app starts. So the check can be bypassed by (a) any environment value other than the two literals, (b) a transient DB failure at start, and (c) nothing verifies that RLS is actually enabled/forced and the policies exist on the tables (only the role attributes). I2B-1 is therefore only partially addressed in code, and not at all in the deployment artifacts as delivered (see status table; compose/provisioning files are being edited now and were not reviewed).
Fix: treat any environment that is not explicitly `development`/`test` as strict; re-raise in strict mode on any error; also assert `relrowsecurity`/`relforcerowsecurity` and the `tenant_isolation` policy per table from `pg_class`/`pg_policies`; the unset-GUC-means-unrestricted policy design remains a documented trade-off (legacy routes and workers run unscoped).

### I3B-7 - LOW (probe-confirmed in aurora; code-confirmed in backend) - A7 budget ledgers are not wired: a fresh `ExecutionGuard` per run; no size or rate limits on runs
File: `backend/app/agent_kernel.py:160-165` (new `ExecutionGuard` per run, no `tenant_budgets`), `backend/app/agent_executions_api.py:31-37` (no size cap on `payload`; `permissions` items unbounded in length).
Evidence: aurora `a_probe.py` P6: with a new guard per run (the backend pattern) 5 runs of the same task id spent 15 steps against a per-task cap of 3; the same guard shared: 3 (library fix works); same guard with varying task ids: 15 (documented, needs `tenant_budgets`); with `tenant_budgets` 4 (works). A 5 MB `payload` was accepted and run (SQLite probe, 201). Runs execute inline in the request thread and hold the request's DB transaction open.
Scenario: an `agents.manage` member (owner/admin) can trigger unlimited runs per tenant; per-run manifest limits bound each run only. Within the trust model (owner/admin) this is a resource-exhaustion/cost problem, not a privilege problem.
Fix: keep a process-wide (better: DB-backed) tenant ledger passed to every guard (`tenant_budgets` + a shared `_ledger`), cap payload size, rate-limit per org.

### I3B-8 - LOW (code-confirmed) - Agent notes are unbounded and each one becomes a chained audit row
File: `aurora/aurora/execution_guard.py:166-175` (`emit` allows `AGENT_NOTE` without limit), `backend/app/agent_kernel.py:279-283` (one `append_audit_event` per kernel event: select-last + company lock + head update).
Scenario: a buggy or prompt-injected agent emitting notes in a loop bloats memory (`CollectingSink`) and the org's audit chain in one request; verification cost grows (I2B-4 revisited). `STEP`/budget events are bounded by `max_steps`, notes are not.
Fix: cap notes per session and bytes per `detail`; aggregate beyond the cap.

### I3B-9 - LOW (probe-confirmed in aurora; latent in backend) - The adapter hands agents an admin-capable `ToolGateway`
File: `backend/app/agent_kernel.py:142-151` (`tool_gateway()` returns the full gateway built as `ToolGateway()` without `known_agent_ids`), producer doc "Agents obtain the tenant gateway from the kernel"; the integration test's `ToolAgent` does exactly this.
Evidence: aurora probes 4h/4i: `kill_global("alice")` and `kill_global("demo")` (a registered agent id) are accepted because any non-agent-looking string passes and `known_agent_ids` is empty; the `ToolCaller` facade exists (`tool_gateway.py:161`) but the backend never uses it. The allow-list is never set from any API (only `set_tenant_tools` in code), so today every tool is denied by default and the catalog agents use no tools: latent, not exploitable with the shipped catalog.
Fix: expose only `gateway.caller()` to agents (bound to a tenant/sandbox, see I3A-1) and pass `known_agent_ids` to the gateway.

### I3B-10 - LOW (code-confirmed) - Raw exception text is persisted and returned; `BaseException` from an agent escapes the adapter
File: `aurora/aurora/orchestrator.py:81` (`error=f"{type(exc).__name__}: {exc}"`), `backend/app/agent_kernel.py:191-192,270-271,273` (`row.error = out.error`, returned by `execution_json`); `agent_kernel.py:269-271` catches only `Exception`.
Defect: I2A-13 (arbitrary exception text in the task record) is now user-visible in the API (`error`, and problem `detail` for refusals). An agent raising `SystemExit`/`CancelledError` propagates out of `asyncio.run` as a 500 with the request's rows rolled back (nothing recorded). Not probed (no such agent in the fixtures).
Fix: store a code plus a sanitised message; catch `BaseException` (re-raise only `KeyboardInterrupt`) in the adapter and record `kernel_error`.

### I3B-11 - LOW (code-confirmed) - Relay thread health is unobserved; stream growth is unbounded
File: `backend/distributed_worker.py:24-29,45-50`, `backend/app/outbox_relay.py:29-44`, `enterprise_core.py:382` (`xadd` without `maxlen`).
Defect: the relay runs in a daemon thread; an exception outside the loop's `try` (e.g. `session_factory()` raising, a `BaseException`) ends the thread silently while the worker keeps reporting healthy. `relay.join(timeout=10)` may abandon a thread stuck in Redis I/O. No heartbeat/metric for "oldest unpublished event age". The events stream has no `MAXLEN`/trim policy.
Fix: watchdog + restart, expose lag metric, set `maxlen=~N` or a consumer-side trim job. (Worker wiring was not integration-tested by the author either; UNVERIFIED by me.)

### I3B-12 - INFO - `StaticRequesterPolicy` in the adapter is a self-referential no-op
File: `backend/app/agent_kernel.py:158-162`. The policy is built from the very principal the request carries (`{str(principal): {tenant}}`), so it can only refuse agent-kind principals; real authorization is `require_permission("agents.manage")` and tenant resolution. Harmless (defence in depth), but it is not an independent control and must not be counted as one.

### I3B-13 - INFO - Legacy agent-run endpoint is outside the kernel and the structural test
File: `backend/app/api.py:1561` (`POST /api/companies/{company_id}/agents/{agent_id}/run`, roles owner/admin/manager/operator, creates tasks via `make_plan`, legacy `AuditLog`). It does not use aurora, so "no ungoverned agent run" holds only for the aurora kernel; the structural test scans for `Orchestrator(` only. Privilege parity differs from v1 (`agents.manage` = owner/admin only). Not a kernel bypass, but worth listing when claiming "no ungoverned path".

### Backend: checked and found sound
- No API path runs an aurora agent ungoverned: only `AgentKernel._orchestrator` builds an `Orchestrator`, always with `governance=` and `AgentRegistry(manifests=...)`; `ExecutionCreateIn` is `extra=forbid`; principal is `Principal("user", str(ctx.user.id), str(org))` from the authenticated identity (`agent_kernel.py:54-57`); `agent_id` is regex-constrained; `permissions` may only narrow (probe: `shell.exec` -> `409 permissions_outside_manifest`); viewer -> 403; task and execution lookups are scoped by org.
- Result approval: binding (`operation`, `target_type`, `target_id`, `artifact_digest`, `policy_version`) checked at use time under a row lock; double approval -> `409 execution_not_approvable` (probe); denial rolls back consumption and audits (probe: `consumed_at` None); agent principals are refused before consumption.
- Atomicity: execution row + audit + outbox + idempotency record in one commit (author's test with a forced outbox failure; read, not re-run on PG).
- Cursor parsing (B6/I2B-7): `Infinity`, `NaN`, `true`, `1e3`, `1e400`, negatives, over-range, arrays all -> 400; integers in range accepted (probe).
- NULL `expires_at` treated as expired in `check_approval_usable` (`enterprise_core.py:303`) and in `_decide` (`enterprise_api.py:159-160`); migration 0026 backfills (SQL read; not executed on a pre-0026 database).
- Operator parity (I2B-2): `tasks_api.py:110-111` is equivalent to legacy `api.py:1285-1288` (read; the author's test not run by me on PG).
- Migration 0025: table + `ENABLE/FORCE ROW LEVEL SECURITY` + `tenant_isolation` policy with `NULLIF(current_setting(...),'')` mirror of 0024; guarded for `create_all`. I did not run a non-superuser RLS test on this table myself (an increment-4 test `tests/test_persistence_increment4.py:331-351` appears to cover it; not reviewed). The shipped test fixture and compose still connect as a superuser, so any RLS proof needs the dedicated-role setup.

## Aurora findings

### I3A-1 - MEDIUM (probe-confirmed) - `ToolCaller` facade: caller-controlled policy inputs and trivial escape
File: `aurora/aurora/tool_gateway.py:74-90` (`ToolCaller`), `:161-163`, `:166-210`.
Defect 1: the facade forwards `selected_by` and `sandbox_root`, both inputs to the taint policy, from whoever holds the facade, i.e. the agent. Probe: an untrusted path argument `C:\Windows\x` is blocked with the default `sandbox_root=None`, but EXECUTED when the caller passes `sandbox_root="C:\\"`. (The untrusted *recipient* check is not affected by `selected_by`: with `selected_by=USER` an untrusted recipient is still blocked - re-verified.) `selected_by=Provenance.USER` lets untrusted content choose the tool.
Defect 2: `ToolCaller.__init__` stores `gateway.call` (a bound method) in `_call`; `caller._call.__self__` is the full gateway. Probe: `caller._call.__self__.kill_global("service:evil","x")` ran. The producer says deliberate in-process hostility is out of scope; but the facade is the stated fix for I2A-1, so its API should not carry policy inputs the agent does not own.
Fix: bind `sandbox_root` and the selection label at `gateway.caller(tenant, sandbox_root=...)` time (operator side), derive `selected_by` from the runtime, not a parameter; implement the facade as a closure without `__self__`/`__closure__` leakage only as hygiene (real isolation = process boundary).

### I3A-2 - LOW (probe-confirmed; Low-to-Medium) - Taint laundering remains for non-primitive containers and via explicit relabelling
File: `aurora/aurora/taint.py:36-43,73-82` (`_leaves` walks only dict/list/tuple/set/frozenset), `:50-55` (`user`/`system` are free public functions).
Probe results (`trusted=True` means laundered): `user(Box(untrusted))` (custom object), `user(DC(untrusted))` (dataclass), `user(MappingProxyType({...}))`, `user(deque([...]))`, `user(lambda: untrusted)` all become trusted; `user(unwrap(untrusted))`, `user(f"{untrusted.value}")`, `user(str(untrusted))`, `dataclasses.replace(untrusted, provenance=USER)` and `object.__setattr__` relabelling likewise. Correctly NOT laundered: nested `user(t)`, dict values/keys, lists, tuples, sets, `system(t)`, `Tainted(t, SYSTEM)`, `derive(x)` with no inputs, `derive(x, [])`, `derive(x, {})`, `derive(x, "")`, `derive(x, Box(untrusted))` (the I2A-6 fixes hold). bytes stay unlabelled-untrusted unless wrapped by `user()`.
Scenario: a developer who unwraps a tool result and re-labels it (the natural "I validated it" pattern) or stores tainted values in a dataclass/pydantic model or `deque` defeats the check without any malice. The deliberate-relabel cases are inherent to in-process Python and documented; the container cases are fixable.
Fix: reject (raise) trusted labels over leaves that are not JSON primitives; recurse through `Mapping`/`Iterable`/dataclass fields/pydantic models; make `user()`/`system()` available only to the runtime/gateway.

### I3A-3 - MEDIUM (probe-confirmed) - ReleaseController/TrustGate decision: default ignores decisions, replay within max-age, weak binding
File: `aurora/aurora/release.py:105,141-154`, `aurora/aurora/trust.py:71-92,142-165`.
Facts (`a_probe2.py`): (a) `ReleaseController(...)` defaults to `require_trust=False`; a supplied `GateDecision` - even a DENY - is then ignored entirely (probe: no trust reasons added). (b) With `require_trust=True` the same valid ALLOW decision was accepted on three consecutive releases (no nonce, no consumption, 300 s window). (c) The signed payload (`decided_at`, `allowed`, `verdict`, `subject_digest`, `policy_version`, `reasons`, `results`) does not include `tenant_id`, `subject_kind`, `approver` or `producer_principals`, so a decision issued for tenant A's digest is valid for any tenant releasing the same digest. (d) `policy_version` is signed but never compared with an expected value. (e) the gate's key is per-gate random unless supplied (probe: a second gate cannot verify the first's decision - fails closed; cross-process use needs `signing_key=`).
Verified OK: tampering (`model_copy(update=...)`) fails verification; forged coherent `GateDecision` without signature refused; `hmac.compare_digest` used; future-dated (< -5 s) and stale decisions rejected; `decision.allowed` must be a real bool.
Scenario: a legitimately issued ALLOW for artifact digest D can be replayed for repeated deployments within 5 minutes, or by another tenant that builds the identical artifact.
Fix: include tenant, subject_kind, approver, producers in the signature and verify them against the release request; single-use `decision_id` recorded by the controller; default `require_trust=True` (or refuse a supplied non-allowed decision even when not required); compare `policy_version`.

### I3A-4 - LOW (probe-confirmed) - TrustGate key management
File: `aurora/aurora/trust.py:133-145`. `signing_key` has no minimum length (a 1-byte key was accepted); no rotation/key-id; the key lives in `gate._key` and `gate._sign` is callable, so in-process code with the gate object can mint valid decisions (probe: forged ALLOW for another digest verified True). With random per-gate keys a multi-process deployment fails closed (decisions not verifiable elsewhere) which pushes operators to share a static key. Fix: require >= 32 bytes, add `kid` + rotation, keep signing in a separate component.

### I3A-5 - LOW (probe-confirmed) - I2A-11 not fixed: serialisation before the kill switch, unaudited
File: `aurora/aurora/tool_gateway.py:171-176`. With the global kill switch ON, args `{"x": {("a",1):1}}` raise `TypeError` (no `tool.called`/`tool.denied` event), and an object argument's `__str__` is executed (`default=str`) before the kill-switch check (probe: "Evil.__str__ executed during killed call"). Nothing runs (fail closed), but the denial is not audited and arbitrary `__str__` code runs while killed. Fix: check kill switches first; serialise inside a try that emits `tool.denied`.

### I3A-6 - LOW (probe-confirmed) - Principal normalisation: confusables and separators still evade
File: `aurora/aurora/principals.py:18-19,50-71`.
Fixed and verified (probe, all classified as agents): mathematical bold, fullwidth letters and colon, small colon, RLO/bidi override (Cf), ZWJ/ZWNJ/ZWSP, combining marks over letters (Mn), circled/superscript letters, tag characters, soft hyphen, NBSP/ideographic space around the colon, U+2063, U+180E, U+FE0F, Braille blank, Hangul fillers, NUL, `AGENT/x`.
Still evading `is_agent_principal`: Cyrillic `а`/`е`, Latin `ɡ` (U+0261), small-capital `ᴀ` (U+1D00), colon look-alikes U+2236 and U+0589, U+FFFC. The producer lists cross-script confusables as not covered. Concrete effects (probe): `ToolGateway.kill_global("agent\u2236x")` accepted; a verifier/approver `dеv` (Cyrillic е) passes the producer != approver check for producer `dev`; `grant_autonomy(..., granted_by="l3а")` (Cyrillic а) is accepted although the agent id is `l3`. Backend principals are typed numeric ids, so the backend is not exposed; the string API is.
Fix: for admin/approver/grantor principals accept only `^[A-Za-z0-9._@-]+$` after NFKC (use `Principal`), refuse everything else.

### I3A-7 - LOW (probe-confirmed) - `Principal` id regex accepts a trailing newline
File: `aurora/aurora/principals.py:22,37`. `_ID` ends with `$`, which matches before a final `\n`: `Principal("user", "alice\n")` is valid and `str(p)` is `"user:alice\n"` (log/audit injection; raw string comparison differs from `alice`, normalised comparison strips it). Also `tenant_id` is only checked for non-blank (` 5 ` accepted unnormalised). Fix: `re.fullmatch` / `\Z`, strip or reject whitespace in `tenant_id`.

### I3A-8 - INFO (probe-confirmed) - Verifier independence is declarative
File: `aurora/aurora/trust.py:106-107,174-197`. An advisory judge declaring model family `"сlaude"` (Cyrillic с) is accepted as independent of a producer family `"claude"` (probe: allowed True). A verifier with no `kind` is DETERMINISTIC and can ALLOW alone even if it is an LLM judge. The producer documents this ("lineage declarations are trusted configuration"); confirmed, no code defect beyond the confusable comparison. Deterministic-first ordering and "advisory cannot allow alone" verified by code and by the suite; late results (blocking verifier 0.3 s vs 0.1 s timeout) are DENY (probe).

### I3A-9 - INFO - Items verified sound in aurora
- Orchestrator: an ungoverned `Orchestrator` with a manifest registry attached is BLOCKED (probe); without manifests it still runs ungoverned (the default; backend never builds that). After construction, setting `registry.manifests = None` makes the governed path fail closed (probe: blocked).
- `GuardSession` counters/limits/allowed/parent are read-only properties (probe: no assignment succeeded); private names (`_steps = -100`) are writable, as documented. `model_construct` NaN limits are refused at `authorize` (probe: `ContextViolation`). Tenant budgets work and unlisted tenants are refused (probe).
- Grants: TTL expiry makes an L3 agent non-executable (probe), revoke likewise, agents cannot revoke, naive `expires_at` refused; re-granting revives the agent (by design, requires a non-registrant). `activate` has no separation-of-duties check (the registrant may activate after another principal approved) - design choice, noted.
- `GuardSession.emit` accepts only `AGENT_NOTE` (read; EventType members listed in the probe).

## Status of increment-2 findings

| ID | Status | Evidence |
|---|---|---|
| I2B-1 RLS inert in compose | Not fixed as delivered | Startup check added (`enterprise_core.py:411-428`) but fails open and uses exact env match (I3B-6). Producer states compose was not edited; compose/`db/provision_app_role.sql` are being edited now (increment 4, unreviewed). |
| I2B-2 operator-assignee parity | Fixed | `tasks_api.py:110-111` equals legacy `api.py:1285-1288` (read; author's test not run by me). Legacy `AuditLog` row intentionally not written. |
| I2B-3 NULL-expiry approvals | Fixed | `enterprise_core.py:303`, `enterprise_api.py:159-160`, migration 0026 (SQL read, not executed against old data). |
| I2B-4 audit-on-read | Partially fixed | Allowed reads no longer chained (`enterprise_core.py:96`). Denials and every write still append + commit + take the org lock, so a member can still grow the chain with denied calls. |
| I2B-5 outbox order / locks during I/O | Partially fixed | Row locks no longer held across Redis I/O; single relay under an advisory lock; prefix marked. Residuals: I3B-4, I3B-5. |
| I2B-6 Core DML bypass of ORM guard | Not fixed (acknowledged) | `enterprise_core.py:197-202` unchanged; protection = PG trigger + role split. |
| I2B-7 cursor `Infinity` | Fixed | Probe: all non-int forms -> 400 (`enterprise_core.py:249-252`). |
| I2B-8 migration cannot detect mismatch | Not fixed | 0025 uses the same "table exists" guard. |
| I2B-9 coarse consume/grant permissions | Not fixed | Exploited on the new operation: I3B-2. |
| I2B-10 title validated before strip | Not fixed | Probe: `TaskCreateIn(title="  ")` valid, stored as `''` (`tasks_api.py:29,62`). |
| I2B-11 CI hygiene | Not fixed | `backend-tests.yml` still has no `permissions:` block (grep); other workflows do. |
| I2B-12 idempotency edge cases | Not fixed | `tasks_api.py:71-75`, `agent_executions_api.py:73-77` unchanged; new, worse variant I3B-3. |
| I2A-1 gateway/Allowance/TrustGate principals | Fixed (spellings), residual confusables | Probe: case/space/ZW/fullwidth refused; Cyrillic/U+2236 accepted (I3A-6); `known_agent_ids` not passed by backend (I3B-9). |
| I2A-2 TrustGate exact-string independence | Fixed (spellings) | Probe: `DEV`, `Agent:dev` denied; `dеv` (Cyrillic) allowed (I3A-6). |
| I2A-3 public GuardSession state | Fixed | Probe: no attribute assignable. |
| I2A-4 NaN via `model_construct` | Fixed | Probe: `ContextViolation`. |
| I2A-5 ungoverned ignores registry | Fixed | Probe: blocked; default ungoverned without registry unchanged. |
| I2A-6 taint laundering | Partially fixed | Nested/dict-key/empty fixed (probe); non-primitive containers and relabelling remain (I3A-2). |
| I2A-7 ReleaseController accepts any decision | Partially fixed | Forging/tampering refused, but default ignores decisions, replay, weak binding (I3A-3). |
| I2A-8 TrustGate timeout/BaseException | Fixed | Probe: blocking verifier -> DENY "late result discarded"; `SystemExit`/`CancelledError` paths covered by the suite (296 passed), not individually re-probed. |
| I2A-9 Mn/Lo invisible characters | Fixed (listed chars) | Probe table in I3A-6. |
| I2A-10 tool cost always 0 | Not fixed (acknowledged) | `tool_gateway.py:203` `session.use_tool(tool_name)`. |
| I2A-11 serialise before kill switch | Not fixed | I3A-5. |
| I2A-13 `_children` unbounded / error text | Not fixed | `execution_guard.py:260`; `orchestrator.py:81`; now API-visible (I3B-10). |
| I2A-14 A7 re-minted roots | Partially fixed | Library ledgers work (probe); not wired in backend (I3B-7). |

## Still-open increment-1 items

| ID | Status | Note |
|---|---|---|
| B2 keyed/anchored audit head | Open | Head table + compare present; SHA-256 unkeyed, head in same DB; unchanged. |
| B3 append-only | Open (documented) | Trigger holds only if the app role cannot disable it (needs role split; I2B-1). |
| B5 single outbox / scheduler | Partially | Relay now started from `distributed_worker.py`; relay thread unobserved (I3B-11); legacy `audit_logs` still outside the chain. |
| B7 idempotency | Partially | See I2B-12 / I3B-3. |
| B8 audit spam | Partially | See I2B-4. |
| A7 caller-supplied claims | Partially | See I2A-14. |
| A10 public emit | Fixed | `execution_guard.py:166-175` accepts only `AGENT_NOTE` (read; no runtime probe of the exception). Unbounded notes: I3B-8. |
| A11 grant revoke/expiry | Fixed | Probe (P7). |
| A12 catalog docstring/duplicates | Fixed | `platform_registry.py:250-273` (read). |
| A14 `inf` budget | Fixed | Probe (NaN limits refused). |

## Producer claims

| # | Claim | Verdict | Evidence |
|---|---|---|---|
| 1 | Principals minted only from authenticated identity; bodies carry no identity | Confirmed | `agent_kernel.py:54-61`, `ExecutionCreateIn extra=forbid`; author's spoof test not run, read only. |
| 2 | Governed mode only; no API parameter selects ungoverned | Confirmed (aurora kernel) | Single `Orchestrator(` site; but a legacy non-kernel agent endpoint exists (I3B-13). |
| 3 | Audit + outbox + row + idempotency in the same transaction | Confirmed (code); PG not re-run | `agent_executions_api.py:68-77`. |
| 4 | Result approval consumes an enterprise approval with exact binding and the requester cannot approve | Confirmed for the requester-as-consumer; Refuted as a two-person guarantee | Probe: requester refused and approval not burned; producer as grantor + second account succeeds (I3B-1). |
| 5 | A denial rolls back the consumption (approval not burned) | Confirmed | Probe: `consumed_at` None. |
| 6 | Idempotency-Key on agent-executions | Partially refuted | Replay and key-reuse work sequentially; concurrent duplicates run the agent twice (I3B-3). |
| 7 | Relay: single publisher via dedicated-connection advisory lock; ordered; no locks during I/O; prefix marked | Partially refuted | Single-publisher guarantee breaks when the lock connection dies; leak on unlock failure; order per-process clock (I3B-4, I3B-5). Prefix marking and no row locks: Confirmed (code + author test). |
| 8 | Outbox `created_at` strictly monotonic per process | Confirmed, with the multi-process caveat | Code `enterprise_core.py:210-219`; cross-host skew not addressed (I3B-5). |
| 9 | Allowed reads are no longer chained | Confirmed (code); denials/writes still chained | `enterprise_core.py:96`. |
| 10 | `decode_cursor` accepts only integers 0..2^31-1 | Confirmed | Probe. |
| 11 | NULL `expires_at` treated as expired + migration 0026 | Confirmed (code) | Not executed on pre-0026 data. |
| 12 | v1 task transitions restore the operator rule | Confirmed (read) | Equivalent to legacy. |
| 13 | `enforce_rls_role` warns, and raises in production, for superuser/BYPASSRLS | Partially refuted | Only for `production`/`prod`; fails open on DB error (I3B-6). |
| 14 | Compose files currently use the superuser for app and migrations | Confirmed at snapshot; now being changed | Not reviewed. |
| 15 | Migration 0025 table + tenant RLS policy | Confirmed (read); behaviour under a non-superuser not run by me | See "Backend: sound". |
| 16 | Structural test shows no ungoverned path | Partially confirmed | It scans for `Orchestrator(`; does not cover the legacy agent endpoint (I3B-13). |
| 17 | Principal normalisation covers Cf/Cc/Mn/Me + blank letters; cross-script confusables NOT mapped | Confirmed (both halves) | Probe table. |
| 18 | `ToolCaller` call-only facade without admin methods, policy or stores | Partially refuted | No admin methods exposed directly, but `_call.__self__` escape and caller-controlled `sandbox_root`/`selected_by` (I3A-1). |
| 19 | `GateDecision` HMAC-signed, verified, max-age, per-gate key | Confirmed, with gaps | Tamper/forge/stale refused; replay, weak binding, no key policy (I3A-3, I3A-4). |
| 20 | Deterministic-first, advisory cannot allow alone, independence fail-closed | Confirmed | Code + suite; Cyrillic family spoof passes (I3A-8, declared as trusted config). |
| 21 | Late verifier results are DENY | Confirmed | Probe. |
| 22 | Taint: nested/dict keys/empty containers fixed | Confirmed for those cases; incomplete | I3A-2. |
| 23 | `GuardSession` state read-only | Confirmed | Probe. |
| 24 | `authorize` re-validates against `model_construct`/`model_copy` NaN | Confirmed | Probe. |
| 25 | A7 per-task and per-tenant ledgers | Confirmed in the library; not effective in the backend | Probe P6; I3B-7. |
| 26 | Ungoverned orchestrator with attached registry is blocked | Confirmed | Probe. |
| 27 | Grant TTL/revoke makes agents non-executable | Confirmed | Probe P7. |
| 28 | `GuardSession.emit` only accepts `AGENT_NOTE` | Confirmed (read) | Not runtime-probed. |
| 29 | Persistence ports with in-memory defaults; DB stores not yet written | Confirmed at snapshot; PG stores now appearing (increment 4) | Not reviewed. |
| 30 | Test counts ("1 failed, 247 passed") | Superseded | Current tree: 296 passed, 6 skipped; the earlier single failure is gone. |
| 31 | Real Redis relay test and worker wiring | Unverified | `TEST_REDIS_URL` not set; the relay probe used a fake publisher. |

## Residual uncertainty
- Backend HTTP behaviour under a non-superuser DB role and RLS enforcement for `kernel_agent_executions` were not run by me.
- Redis behaviour (real `xadd` failures, stream growth) not exercised; relay probes used a fake client.
- Clock-skew ordering (I3B-5) and the BaseException escape (I3B-10) are code-confirmed only.
- The `PgBouncer` interaction (I3B-4) is reasoned, not tested.
- Everything in increment-4 files changed during this review (`kernel_stores.py`, 0027, compose, `provision_app_role.sql`, `agent_kernel.py` +44 lines) is out of scope and unreviewed.

## Late result
- Author backend tests, SQLite variants (`tests/test_kernel_integration.py tests/test_increment3_fixes.py tests/test_outbox_relay_redis.py -k "not postgres"`): `28 passed, 1 failed, 2 skipped` (27 s; skipped: PG-only advisory lock test, Redis test without `TEST_REDIS_URL`). The one failure, `test_default_kernel_runs_real_catalog_agent_governed[sqlite]`, is `UndefinedTable: relation "kernel_manifests" does not exist`: the in-flight increment-4 change to `build_default_kernel()` (`default_kernel_stores()` picks PostgreSQL stores because `DATABASE_URL` points at PostgreSQL while the test uses SQLite sessions and an unmigrated default database). It is caused by the concurrent edit of `agent_kernel.py` (09:25), not by increment-3 code; it shows that the test is not isolated from the environment's `DATABASE_URL` (set `AURORA_KERNEL_STORE=memory` in the test).
- All other increment-3 SQLite tests I ran passed, including the requester-denial, agent-denial, atomicity, ungoverned-unreachable, principal-spoof, relay-order and operator-parity tests.
