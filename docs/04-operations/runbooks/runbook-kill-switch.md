# Runbook: kill-switch activation (agent tool gateway)

IMPORTANT facts established from the code:
- The kill switch lives in the aurora `ToolGateway` (`aurora/aurora/tool_gateway.py:147-168` `kill_global/kill_tenant` and lift counterparts). It is checked **first** on every tool call and denies with code `kill_switch` (`:185-200`). Agents cannot operate it (`PermissionError`).
- State is persisted in `kernel_kill_switches (scope, tenant_id, active, updated_at)` (`backend/app/kernel_stores.py:58-61`; global row = scope `global`, `tenant_id = ''`) and read from the database on every call (`kernel_stores.py:197-215`), so a change takes effect on the next tool call in every API replica without restart.
- **There is no HTTP endpoint, CLI or alert for it in `backend/`.** No metric or log line is produced on activation; the gateway only emits an `AgentExecutionEvent(KILL_SWITCH)` to its in-process sink (`tool_gateway.py:142-145`). `required-instrumentation.md` K3-K6 describe what must be built.
So this runbook is a break-glass procedure and carries risk: it has not been exercised in a deployed environment.

## When to activate
Suspected agent misbehavior, runaway cost, data exfiltration through a tool, or a compromised agent manifest. Prefer **tenant scope** when one tenant is affected; **global** only when the cause is not isolated. Decision owner: the on-call incident commander with the security owner (two people).

## Activate (break-glass, privileged database role; the application role cannot see these rows without RLS context)
```sql
-- global
INSERT INTO kernel_kill_switches (scope, tenant_id, active, updated_at) VALUES ('global', '', true, now())
ON CONFLICT (scope, tenant_id) DO UPDATE SET active = true, updated_at = now();
-- one tenant (tenant_id is the organization id as text)
INSERT INTO kernel_kill_switches (scope, tenant_id, active, updated_at) VALUES ('tenant', '42', true, now())
ON CONFLICT (scope, tenant_id) DO UPDATE SET active = true, updated_at = now();
```
Alternative with the library (same effect, uses the same store): in the backend environment call `PgKillSwitchStore.set_global(True)` / `set_tenant('42', True)`; the SQL above is the verified-by-reading equivalent of `_set` (`kernel_stores.py:204-209`).

Then, **manually** (nothing does it for you):
1. Write down who/why/when/scope in the incident record.
2. Add an audit record of the decision through your change process (no API creates it today).
3. Confirm effect: run a harmless agent execution for an affected tenant and expect a refused/blocked outcome (`POST /api/v1/organizations/{id}/agent-executions` -> HTTP 409). Check `kernel_agent_executions` for `status='blocked'` and the `agent_kernel` WARNING log `agent execution blocked`.
4. Dashboard `AURORA / Agent kernel` shows the 409 share rising (upper bound; it includes non-kernel 409s).

## While active
Already-running executions are not interrupted by a database flag (the check is per tool call; in-flight runs hit it on their next call). Queued approvals remain valid until they expire (24h default, `enterprise_core.py:347`). Communicate to tenants.

## Lift
```sql
UPDATE kernel_kill_switches SET active = false, updated_at = now() WHERE scope = 'global' AND tenant_id = '';
UPDATE kernel_kill_switches SET active = false, updated_at = now() WHERE scope = 'tenant' AND tenant_id = '42';
```
Lift only after root cause is addressed and the incident commander and security owner agree; re-run a canary execution; record it.

## Check current state at any time
`SELECT scope, tenant_id, active, updated_at FROM kernel_kill_switches ORDER BY updated_at DESC;`
