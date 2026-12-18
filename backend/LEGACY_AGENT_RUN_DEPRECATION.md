# Deprecation: legacy agent run route

`POST /api/companies/{company_id}/agents/{agent_id}/run` (`app/api.py`, inventory row 59) is **deprecated, not removed**.
Behaviour, permission (`tasks.update`), responses and side effects are unchanged.

## Signalling (every response of the route, success and errors)
| Header | Value | Standard |
|---|---|---|
| `Deprecation` | `@1797552000` (2026-12-18T00:00:00Z, structured-field date) | RFC 9745 |
| `Sunset` | `Thu, 18 Mar 2027 00:00:00 GMT` | RFC 8594 |
| `Link` | `</api/v1/organizations/{id}/agent-executions>; rel="successor-version"` | RFC 8288 |

The **sunset date is a placeholder (today + 90 days)**; change `SUNSET_HTTP_DATE` in `app/legacy_deprecation.py`
(single place). Headers are added by middleware matching `POST /api/companies/{n}/agents/{n}/run`, so they also appear on
auth/permission errors. OpenAPI shows the operation as `deprecated`.

Each call logs one WARNING (`event="legacy.agent_run.deprecated_call"`, `organization_id`, `user_id`, `agent_id`; no goal or
payload) and increments the unlabeled counter `aurora_legacy_agent_run_calls_total`. Alert/track it to know when it is safe
to remove the route (zero calls over a full release cycle).

## Migration (old -> new)
| Legacy | Governed |
|---|---|
| `POST /api/companies/{company_id}/agents/{agent_id}/run` | `POST /api/v1/organizations/{id}/agent-executions` |
| `{"goal": "..."}` (agent plans and creates tasks itself) | a task id plus the governed agent id (a manifest-registered, ACTIVE agent) and `Idempotency-Key`; see `app/agent_executions_api.py` for the exact schema |
| numeric `agent_id` from the `agents` table | agent id from the manifest catalog (`AURORA_AGENT_CATALOG`) |
| `tasks.update` | the permission required by the governed route |

Result: governed runs get manifests, kill switch, audit chain, outbox events and idempotency. The legacy route has no
equivalent of "goal -> plan -> create tasks"; create the tasks first (`POST .../tasks`) then execute the agent on them.

## Security finding: kill switch is NOT honoured by the legacy routes
- `POST /api/companies/{id}/agents/{id}/run`: does not read the global or tenant kill switch. It only checks the
  production gate (`allow_legacy_agent_run`), agent enabled, and `plan.generate`/`task.create` in `allowed_tools_json`.
  An active kill switch does **not** stop it. Not fixed here (behaviour change); mitigation today: set
  `ALLOW_LEGACY_AGENT_RUN=false` (default in production) so it returns 403.
- `POST /api/companies/{id}/ai-ceo/agents/{id}/execute-assigned-tasks` (row 57): also bypasses the governed kernel (no
  kill switch, no manifest, no kernel audit chain); it executes allowlisted internal actions guarded only by
  `task.execute_internal` in `allowed_tools_json`. Unchanged, reported only.
