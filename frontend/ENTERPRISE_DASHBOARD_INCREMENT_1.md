# Enterprise Command Center - Increment 1

Status: code written, NOT yet verified. `npm install` was refused by the execution environment's permission
classifier, so `typecheck`, `build` and `test` have not been run. Run the commands below before relying on this.

## What exists

Extension of the existing Next.js 14.2 / React 18 / TypeScript 5.5 app (App Router, Arabic RTL, no i18n library).
Nothing in the legacy pages was changed. New route tree: `/enterprise`.

| Route | Backend (real) | Permission shown/required (UI mirror) |
|---|---|---|
| `/enterprise` | none (availability cards only, no numbers) | - |
| `/enterprise/tasks` | `GET/POST /api/v1/organizations/{id}/tasks`, `POST .../{task}/start`, `.../complete` | `tasks.read`, create `tasks.create`, start/complete `tasks.update` |
| `/enterprise/approvals` | `GET/POST .../approvals`, `POST .../approvals/{id}/grant\|reject\|consume` | `tasks.read`, request `tasks.create`, decide `tasks.approve`, consume `tasks.update` |
| `/enterprise/audit` | `GET .../audit-events` (cursor), `GET .../audit-events/verify` | `audit.read` |
| `/enterprise/agents` | `GET/POST .../agent-executions`, `GET .../{id}`, `POST .../{id}/approve-result` | `agents.read`, run `agents.manage`, approve `tasks.approve` |
| `/enterprise/unavailable/{soc,noc,evolution,deployment,verification}` | NONE | placeholders, badge "Unavailable / under development", no data |

Cross-cutting: organization switcher (from `/api/me` memberships, persisted to `abos_company`/`abos_role`
like the legacy app); role-aware navigation (items hidden when the role lacks the permission; backend still enforces);
Arabic-first with an English toggle (`abos_lang` in localStorage; `dir`/`lang` set on the shell); loading / empty /
error states; skip link, labelled inputs, table captions, focus-visible rings, responsive layout.

Code layout (`frontend/app/enterprise/`): `_lib/api-client.ts` (typed client), `_lib/types.ts`, `_lib/permissions.ts`,
`_lib/i18n.ts`, `_lib/session.tsx`, `_lib/use-paged-list.ts`, `_lib/ui.tsx`, one `page.tsx` per route, `enterprise.css`.

## API client behaviour

- Token: read from `sessionStorage["abos_token"]` (the key the legacy login writes). The enterprise area has no login
  form; unauthenticated users are sent to `/`. A 401 clears the token and shows the sign-in prompt.
- Errors: every non-2xx becomes `ApiProblemError` (status, title, detail, code, `correlation_id` from body, falling back to
  the `X-Correlation-ID` header, field `errors`). Non-JSON bodies (502 HTML) and network failures are handled. UI shows
  title + detail + code + correlation id.
- POSTs that create things send `Idempotency-Key` (`ui-<uuid>`, matches `^[A-Za-z0-9._:-]{8,200}$`). The forms keep the
  same key across retries of an unchanged body and rotate it after success or when the body changes.
- Pagination: `{items,next_cursor}`; `usePagedList` (load more, stale-response guard) and `fetchAllPages` helper.
- Base URL: `/backend-proxy` (rewrite in `next.config.mjs` to `BACKEND_INTERNAL_URL`, default `NEXT_PUBLIC_API_URL`
  or `http://127.0.0.1:8000`). The rewrite is resolved at build time; set the env var when building (the Dockerfile
  currently passes only `NEXT_PUBLIC_API_URL`, which is used as the fallback). `NEXT_PUBLIC_ENTERPRISE_API_BASE` bypasses it.
- No secrets in code or env.

## Types

Written by hand in `_lib/types.ts` from the Pydantic models and `*_json()` serializers (file header lists sources).
OpenAPI generation was not attempted (the app import pulls in DB/config setup owned by other agents). If shapes
change, update `types.ts`.

## Assumptions needing backend confirmation

1. **CORS**: `backend/app/api.py` allows only `Authorization` and `Content-Type` headers and exposes none. A direct browser
   call with `Idempotency-Key` fails preflight. Mitigated here with the same-origin proxy; for direct calls the backend must
   add `Idempotency-Key` to `allow_headers` and `X-Correlation-ID` to `expose_headers`.
2. `/api/v1` accepts the same legacy JWT (Bearer) as `/api/*`, and `/api/me` returns `companies:[{id,name,role}]`
   (organization id == company id, as `task_v1_json` implies).
3. Role -> permission map is mirrored from `backend/app/iam.py` (no permissions endpoint for v1). Drift only affects what
   is shown/enabled, never authorization.
4. Policy version default `iam.v1` (`CURRENT_POLICY_VERSION`); editable in the approval form. Agent-result approval
   binding: operation `agent.result.approve`, target type `agent_execution`, target id = execution id, digest = `result_digest`.
5. Approvals list has no status filter server-side; the status filter is client-side over loaded pages. Approver/requester
   ids are numeric user ids (no name lookup endpoint), so "own request" is detected by `requested_by === me.id`.
6. No agent catalog endpoint: the agent id is typed by the user. Task `status` filter values are the five lifecycle states.
7. Agents run inline in the request; the UI warns and shows a busy state, with no cancellation.
8. Moving a task pending -> approved has no `/api/v1` endpoint in the files read, so the UI states this is done in the legacy app.

## Not yet available (placeholders)

SOC, NOC, Evolution, Deployment, Verification: dedicated pages that state they are unavailable and display nothing else.
Also not done: kill switch / autonomy console, notifications, member names, task detail page, component (DOM) tests.

## How to run

```
cd frontend
npm install --no-audit --no-fund     # adds vitest (devDependency 2.1.8, declared in package.json)
npm run typecheck
npm test                             # vitest, pure unit tests: app/enterprise/_lib/__tests__
npm run build
npm run dev                          # http://localhost:3000 ; sign in at /, then open /enterprise
```
Backend must be running at `BACKEND_INTERNAL_URL` (default http://127.0.0.1:8000).
