# Runbook: API outage or degradation

Alerts: `AuroraApiTargetDown`, `AuroraAllApiInstancesDown`, `AuroraDatabaseReadinessFailing`, `AuroraApiAvailabilityBurn_*`, `AuroraApiLatencyBurn_*` (`observability/prometheus/rules/`).
Status: procedures are derived from the code and compose files; they were not exercised against a live production-like stack.

## 1. Triage (first 5 minutes)
1. Which signal? `up{job="ai-business-os-api"}` = 0 means the process is down/unreachable. Readiness 503 means the process is up but cannot run `SELECT 1` (`backend/app/api.py:712-720`). Burn-rate alerts mean it answers but with 5xx or slowly; the alert label `route_group` (`v1_enterprise`, `v1_tasks`, `v1_agent_executions`, `legacy_api`) narrows the area.
2. Liveness / readiness from the host or container:
   - `curl -fsS http://<api>:8000/health` (process alive) and `curl -fsS http://<api>:8000/health/ready` (database reachable).
   - Single-node compose: `docker compose ps`, `docker compose logs --tail 200 backend`.
3. Grafana: dashboard `AURORA / Platform overview` (status classes, p95, top routes) and `AURORA / Enterprise core`.
4. Take a failing request's `X-Correlation-ID` (response header / RFC 9457 `correlation_id`) and search the logs for it. Note: API log lines do **not** include the correlation id except `agent execution ... correlation_id=` lines (`agent_kernel.py:219`); for 5xx use the timestamp + `exception` field instead. The id is stored on `enterprise_audit_events.correlation_id` for audited actions.

## 2. Decision tree
- Container restarting / exits at startup: read the first error. `Row-Level Security is not enforced` or `Could not verify the database role` means the strict RLS startup check refused to start: go to `runbook-rls-role-misconfiguration.md`. `All environments require PostgreSQL via DATABASE_URL` / production secret checks (`backend/app/config.py:33-55`) mean configuration, not code.
- Readiness 503 `database_unavailable`: check PostgreSQL. Single node: `docker compose ps postgres`, `docker compose logs --tail 100 postgres`. HA: `curl --cacert /etc/aurora-tls/ca.crt https://patroni1:8008/cluster` (Patroni REST, TLS only, see `HA_TLS.md`; `ha/patroni/patroni1.yml:6-8`) to see the leader, then HAProxy. If data is lost or corrupt: `runbook-database-restore.md`.
- 5xx on `/api/v1/...` only: unhandled errors return problem+json `internal_error` (`problem.py:110-121`); find the traceback in the API logs (`exception` field) near the time of the alert.
- 5xx on one route group, DB healthy: look at the dependency of that group (Redis for workers/outbox, agent kernel for `v1_agent_executions`), and at recent deploys.
- High latency, no errors: check database load (no PostgreSQL exporter exists; use `SELECT * FROM pg_stat_activity WHERE state <> 'idle' ORDER BY query_start LIMIT 20;`) and API CPU/RSS (`process_*` on the overview dashboard).

## 3. Mitigation
- Restart the API only after capturing logs: `docker compose restart backend` (single node). Do not delete volumes.
- Roll back the last deploy (follow the deployment process; there is no automated rollback in this repository).
- If a single tenant is flooding: block at the proxy/WAF; there is no application-level per-tenant rate limit beyond `auth_rate_limit.py`.
- Never "fix" an RLS failure by running the API as the table owner or a superuser; that silently disables tenant isolation.

## 4. Verify recovery
`/health/ready` returns 200; `up` = 1; 5xx ratio for the affected `route_group` back under the budget for 30 minutes; no new `AuroraApiAvailabilityBurn_*` firing. Check that the outbox drains (`runbook-outbox-relay-stuck.md`, SQL in section 2) because a DB or Redis outage stalls it.

## 5. After the incident
Record timeline, root cause, impact (error budget consumed: see `aurora:http_error_ratio:rate*` series) and follow-ups. If telemetry was missing for any step, add it to `required-instrumentation.md`.
