# AURORA Enterprise — Phase 7 report: runtime, infrastructure, SRE and business continuity

**Outcome: PASS WITH DOCUMENTED ISSUES.** The production readiness assessment is separate (item 26). The verdict is
**not production-ready**.

All evidence below comes from a single-node development run: Docker Desktop with 4 GB RAM and 4 CPUs, compose project
`aurora-p7`, `docker-compose.yml` plus a local override that binds every port to 127.0.0.1. Kubernetes and the HA
stack were **not executed**. No cluster exists, and the HA stack does not fit in 4 GB; the owner decided on
single-node.

## 1. Scope executed
| Work package | Status |
|---|---|
| WP1 real event consumer | done; real end-to-end runs |
| WP2 real Redis + failure tests | done (real Redis 7.4) |
| WP3 real Docker builds and compose run, DB roles | done (single node) |
| WP4 observability and SRE | done with gaps (no OpenTelemetry SDK, null alert receiver) |
| WP5 backup and DR | done (real encrypted backup and isolated restore) |
| Section 11 supply chain | done; the vulnerability gate **fails** for the base images (see 11) |

## 2. Event runtime (WP1, scenario A)
- `python -m app.event_consumer_worker` (`backend/app/event_consumer_worker.py`):
  - inbox `processed_events` plus per-aggregate cursor, with the handler, inbox row and cursor in one transaction
    and the ACK after commit;
  - XAUTOCLAIM redelivery, a poison stream, and health/ready endpoints on 9203;
  - metrics on 9202;
  - exit codes 2, 3, 4, 5 and **6** (RLS not enforced; new in this phase).
- Handler: `aurora.approval.requested.v1` creates an in-app notification for the active owners and admins
  (`event_handlers.py`). Migration `0051_notifications_rls` adds FORCE RLS on `notifications`.
- Real run: an API approval request goes through the outbox, the relay, the Redis stream and the consumer, and ends
  as a notification. The notification was created **1.02 s** after the request (publish 0.52 s, consume 0.45 s). The
  correlation id was identical in the response header, the outbox row and the consumer log.

## 3. Worker failure (scenario B)
- 200 events were produced while the consumer was down, then the consumer received SIGKILL **mid-batch** (13
  committed).
- After restart (ready in 6.6 s): 200 notifications for 200 events, **0 duplicates**, 0 lost, 0 poison, 7
  redeliveries; drained in 55 s, bounded by the claim min-idle window.
- Graceful stop (`docker stop -t 30`): every service exits 0 in 2.3 to 7.8 s.

## 4. Redis (WP2, scenario C)
Measured against real Redis (`test_redis_real.py`, 14 tests, 0 skipped):

| Case | Result |
|---|---|
| Wrong auth | rejected in under 0.1 s |
| Restart | 9 to 18 s, AOF data survived |
| Stopped | first error in 0.34 to 2.05 s; backoff 1/2/4/8/16/30 s |
| Pause | 5 s timeout; the duplicate stream entry was absorbed by the inbox |
| maxclients | clear error |
| `noeviction` OOM | transient, no loss |

Also in this phase: `REDIS_MAX_CONNECTIONS` (default 50), and `--maxmemory 512mb --maxmemory-policy noeviction` in
compose. Documented in `docs/04-operations/redis/REDIS_RUNTIME.md`.

## 5. Containers (WP3, scenario D)
- Images build from the repository root:
  - the backend installs `aurora` (non-editable);
  - base images are digest-pinned;
  - PGDG `postgresql-client-16`;
  - every service runs as non-root uid 100.
- Frontend: Next standalone output. In this phase it was **upgraded to Next.js 15.5.29** (owner-approved), and npm
  and corepack were dropped from the runtime image.
- Compose run: migrations to 0051, `db-provision`, backend, worker, distributed-worker, event-consumer,
  worker-metrics-exporter, Prometheus, Alertmanager, Grafana, redis-exporter and frontend. All are healthy.
- Persistence: after `down` and then `up` without `-v`, 231 notifications, processed events, outbox rows and the
  Redis stream were identical, and nothing was reprocessed.
- The Docker engine itself crashed twice under memory pressure (host about 0.9 GB free). The stack recovered with its
  data intact. Recovery after a host restart counts as scenario J.

## 6. Tenant isolation (scenario E)
- Runtime role `aurora_app`: NOSUPERUSER and NOBYPASSRLS. Migrations run under the separate owner role `aurora`.
- Real SQL as `aurora_app` (in a rolled-back transaction):

| Check | Result |
|---|---|
| No tenant set | 0 rows |
| Tenant A | sees only its own rows |
| Cross-tenant UPDATE / DELETE | 0 rows affected |
| Cross-tenant INSERT | rejected by the RLS policy |

- The API returned 404 for a foreign organisation's approvals.
- Documented risk, not a breach: `departments`, `agents`, `automation_rules` and `knowledge_documents` have a tenant
  column but no RLS. They are app-level filtered by design, see `TASK_LIFECYCLE_PERSISTENCE.md`.
  `outbox_requeue_events` is platform-wide by design.

## 7. Observability (WP4, scenario F)
- Prometheus has 5 targets up (api, event-consumer, relay, workers, redis) and 145 rules loaded.
- Grafana has 5 dashboards provisioned and querying live data.
- An alert reaches Alertmanager: `AuroraApiTargetDown` fired 2 minutes after the API was stopped.
- Measured baseline and proposed targets: `docs/04-operations/observability/MEASURED_BASELINE_PHASE7.md`.
- No production SLA is claimed.
- Gaps:
  - Alertmanager receiver is `null` (owner decision pending);
  - Loki is not run, so the log panels show errors;
  - **no OpenTelemetry traces** (new dependency, needs approval); traceparent and correlation id are propagated and
    logged.

## 8. Backup and DR (WP5, scenarios G and J)
- `backup_database.py`:
  - AES-256-GCM encryption (key file or env);
  - **fails closed** in production without a key;
  - SHA-256 sidecar checked before restore;
  - the GCM tag is authenticated before `pg_restore` reads anything;
  - the password is passed through PGPASSWORD, never argv.
- Real restore into an isolated PostgreSQL had an **empty diff** against the source: 67 tables, alembic 0051, 45/45
  forced RLS, 48 policy hashes. Role re-provisioning was verified (NOBYPASSRLS), and an isolation check ran on the
  restored DB.
- Measured on this dataset only:

| Step | Time |
|---|---|
| Backup | 6 to 43 s |
| Restore | 89 s |
| Re-provision | 10 s |
| Validation | 19 s |
| **Data-layer RTO** | **about 131 s** |

- RPO from configuration: up to 24 h plus the backup duration.
- 10 real failure cases all exit 1: wrong key, no key, corrupted archive, rewritten checksum, missing checksum,
  missing archive, DB stopped, bad host, connection refused, and `run_once` with the DB down.
- Retention was verified on real files.
- Documented in `docs/04-operations/backup/BACKUP_AND_RESTORE.md`.

## 9. Offline and degraded operation (scenario H)
- **NOT EXECUTED** as a dedicated network-isolation scenario.
- Covered partially:
  - Redis down and paused (WP2);
  - DB down for backup (WP5);
  - consumer down with backlog (B);
  - the local-only AI policy (external egress disabled by default).

## 10. Recovery (scenario J)
- Consumer crash recovery (B).
- Docker engine crash with host-level restart: the stack self-restarted (`unless-stopped`), all services were
  healthy, and the data was intact.
- Isolated database restore (8).

## 11. Supply chain (scenario I)
- SBOM (syft, SPDX) for backend, frontend and engineering-worker.
- cosign sign by digest and verify against a local 127.0.0.1 registry with no transparency-log upload:
  - correct key: pass;
  - wrong key, unsigned image, modified digest, re-pushed tag and signature moved to another digest: **all
    rejected** (exit 1, 10 or 12).
- Local, registry and running digests match.
- The repository gate (`DeploymentPipeline` / `CosignCliVerifier`) fails closed with real cosign.
- Vulnerability scan (trivy 0.58.1). The gate fails:

| Image | CRITICAL | HIGH |
|---|---|---|
| backend | 2 (no fix in Debian 12) | 94 (3 fixable) |
| engineering-worker | 3 (1 fixable: Go stdlib in the docker CLI) | 134 (32 fixable) |
| frontend, before | 5 | 68 |
| frontend, Next 15.5.29 | 2 | 59 |
| frontend, npm and corepack removed (final) | **0** | **22**: 20 Alpine base packages + 2 `postcss`; all have fixed versions |

  - Upgrading to Next 15.5.29 removed **all Next.js vulnerabilities**.
  - Remaining frontend items: Alpine base packages (fixed by a base-image bump) and `postcss` 8.4.31, which is
    pinned exactly by Next.
- Defects reported, not fixed (out of scope):
  - nothing in production code calls the deploy gate;
  - compose runs images by tag without signature verification;
  - the gate verifies a blob signature, not a registry image signature;
  - CI has no SBOM, scan or signing step;
  - the referenced `docs/TRUST_DEPLOY_PHASE7.md` does not exist.

## 12. Defects found by real execution and fixed in this phase
1. The API crashed at import against a migrated DB (`DuplicateTimeseries`). Test: `test_metrics_registry.py`.
2. Three worker services inherited the API health check and were always unhealthy. They now have real checks.
3. `worker-metrics-exporter` ignored SIGTERM as PID 1. Test: `test_worker_metrics_exporter_shutdown.py`.
4. `AuroraAllApiInstancesDown` could never fire. A promtool test proves the old rule fails.
5. False `AuroraRlsCheckNotOk` from the consumer's default gauge. The consumer now runs the startup RLS check.
6. Grafana phoned home to grafana.com. This is now disabled.
7. The compose `backup` service could never write its volume. Fixed in both compose files.
8. `backup_database.py`: `+psycopg` driver suffix, and the password in argv.
9. `provision_app_role.sql`: `\quit 3` exited 0. It now raises under ON_ERROR_STOP.
10. Frontend image: a silently skipped optional SWC download made the build fetch the compiler from the network. The
    Dockerfile now fails closed.

## 13. Tests executed in this phase (engine evidence; the five-label policy applies)
**SQLite**

| Test | Run id |
|---|---|
| test_event_consumer_worker | 20261225T045400Z-4bde67 |
| test_metrics_registry (new) | 20261225T015626Z-73afbe |
| test_worker_metrics_exporter_shutdown (new) | 20261225T022845Z-93be86 |
| test_outbox_ordering | 20261225T020329Z-30694d |
| test_increment5_operations | 20261225T024521Z-f2849d; 20261225T034824Z-d183fe |
| test_engineering_worker_deployment | 20261225T045252Z-2103a8 |
| test_backup_database_url | 20261225T034613Z-b00af7 |
| test_backup_restore (new) | 20261225T034717Z-682931 |
| test_scheduled_backup | 20261225T034753Z-3a6e85 |

Plus the WP1, WP2 and WP3a units (run ids in the session evidence store, `.aurora-test-data/`).

**PostgreSQL**

| Test | Run id |
|---|---|
| test_phase6_acceptance | 20261225T052631Z-1001d8 |

Plus the WP1 PG units (event_consumer_worker 4dd683, event_inbox_pg, event_inbox, strict_rls, migration_chain).

**Real infrastructure**
- `test_redis_real` (14) and `test_outbox_relay_redis` against real Redis.
- promtool: rules check SUCCESS (145 rules). Tests pass for `aurora-platform-alerts-tests.yml` (new),
  `aurora-domain-alerts-tests.yml` and `slo-burn-tests.yml`.

**Frontend**
- In an isolated copy with Next 15.5.29: `tsc --noEmit` OK, vitest 271/271, `next build` 20/20 pages.

**Labels:** TARGETED TESTS PASSED, IMPACTED REGRESSION TESTS PASSED, REAL INFRASTRUCTURE TESTS PASSED. FULL
REGRESSION was **not** run, because no architectural trigger called for it.

## 14. Not executed
- Kubernetes (no cluster).
- HA stack (resources).
- Dedicated offline/network-isolation scenario H.
- OpenTelemetry tracing (needs approval).
- Real alert receiver (owner decision).
- Keyless signing, Rekor, KMS.
- PITR and offsite backup.
- Audit-chain verification on the restored DB.

## 15. Known engine gaps
- Dockerfiles and compose YAML read by tests are not tracked as test inputs.
- `TEST_REDIS_URL` is not part of the fingerprint.
- A local `backend/.env` is auto-loaded by pydantic during tests; it must not exist in the tree while tests run.

## 26. Production readiness: NOT READY
Blocking:
- vulnerability gate failures in the base images;
- the deploy path does not enforce signatures;
- no alert receiver;
- no HA or Kubernetes evidence;
- no traces;
- RTO measured only on a small dataset.
