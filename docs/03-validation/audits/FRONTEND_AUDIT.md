# Frontend audit (Phase 0)

Scope: `frontend/` as found on branch `feature/aurora-enterprise`, before the AURORA checkpoint changes. Backend was read only, to establish which endpoints the UI may really call. Statements below were checked in the code unless marked "not verified".

## 1. Existing architecture

- Next.js 14.2.35 App Router, React 18.3.1, TypeScript strict, vitest 2.1.8. Runtime dependencies: `next`, `react`, `react-dom` only. No UI library, no icon library, no i18n library, no state library.
- `app/layout.tsx` (5 lines): hard-coded `<html lang="ar" dir="rtl">`, imports `globals.css`.
- `app/globals.css`: one light theme (CSS variables `--ink/--muted/--line/--brand...`, element selectors for `button`, `input`, `table`, `label`, `.card`, `.badge`, `.grid`, ...). It starts with `@import url('https://fonts.googleapis.com/...IBM+Plex+Sans+Arabic')`, a network font download at page load.
- Two UI generations side by side:
  1. **Classic app** (`app/page.tsx` 218 lines, `business-page.tsx`, `business-modules.tsx`, `agent-console.tsx`, `customers|finance|products|projects|software-factory|reset-password`). State, fetch, forms and rendering live in single very long lines of JSX/TS; many `any`s; Arabic strings inline; each page re-implements its own `api()` fetch wrapper against `NEXT_PUBLIC_API_URL` (direct, cross-origin) and reads `sessionStorage` keys `abos_token / abos_company / abos_role`.
  2. **Enterprise area** (`app/enterprise/`, Increment 1): typed API client, RFC 9457 problem handling, idempotency keys, cursor pagination hook, session context, ar/en dictionary, permission mirror, one page per route. Calls the backend through the same-origin rewrite `/backend-proxy/*` (`next.config.mjs`).
- Enterprise routes: `/enterprise` (overview), `/tasks`, `/approvals`, `/audit`, `/agents`, `/unavailable/[slug]`.
- Session: no login form in the enterprise area; it reuses the classic login's `sessionStorage` token, loads `/api/me`, and picks the organisation (company) from memberships.

## 2. Existing functional capabilities

| Area | Capability (real) |
|---|---|
| Classic `/` | Login/registration/reset, MFA, dashboard stats, task CRUD + workflow, AI CEO briefing, agents, members, invitations, audit, notifications... |
| Classic `/customers /projects /products /finance` | CRUD lists with search, pagination, per-role edit/delete |
| Classic `/software-factory` | Software projects, plans, runs, repair attempts |
| `/enterprise/tasks` | List (cursor, status filter), create (idempotent), start, complete |
| `/enterprise/approvals` | List, request, grant, reject, consume (idempotent, binding restated) |
| `/enterprise/audit` | Cursor list, chain verification |
| `/enterprise/agents` | List, run, detail, approve result |
| Enterprise shell | Org switcher, role-aware nav, ar/en toggle, skip link |

## 3. Problems and inconsistencies (found)

1. Two visual systems and two data layers (direct `NEXT_PUBLIC_API_URL` fetch vs `/backend-proxy` client). Different error handling (string `detail` vs problem+json).
2. `html lang/dir` is fixed to `ar/rtl`; the enterprise English mode only set `dir` on an inner div, so the document language and scrollbar side stayed Arabic.
3. Enterprise overview showed only availability cards and no data at all ("no numbers"). Placeholder centres were mixed in with live ones with no hierarchy.
4. `app/enterprise/layout.tsx` exported a non-layout constant (`UNAVAILABLE`), which Next flags as an invalid layout export.
5. Light-only palette, hard-coded colours in `enterprise.css` (alerts, badges) with no token layer.
6. Directional CSS in classic styles (`text-align:right`, `margin-left` in `.auth-points`), so English/LTR is not supported there.
7. Increment-1 doc says CORS does not allow `Idempotency-Key`; `backend/app/api.py` now lists it in `allow_headers`. The proxy remains valid either way. Whether `X-Correlation-ID` is exposed was not verified.
8. Increment-1 doc says it was never built or tested (`npm install` refused at that time). It now builds (see verification in the report).
9. Permission mirror in `_lib/permissions.ts` is hand-synced with `backend/app/iam.py`. The backend does expose `GET /api/companies/{id}/iam/permissions` (iam.read), which could replace the mirror later (proposal only; not changed).

## 4. Components worth preserving

- `_lib/api-client.ts` (typed client, `ApiProblemError`, idempotency, `fetchAllPages`) and its 9 tests.
- `_lib/session.tsx` contract (`useSession`) and its sessionStorage keys, which keep the classic login working.
- `_lib/use-paged-list.ts`, `_lib/types.ts`, `_lib/permissions.ts` (semantics unchanged).
- The four enterprise pages' behaviour and forms (tasks, approvals, audit, agents).
- `_lib/ui.tsx` helper API (`ProblemAlert`, `Loading`, `Empty`, `Notice`, `StatusBadge`, `PageHeader`, `PagerFooter`, `RequirePermission`, `Table`); kept, with `PageHeader` now delegating to the design system.

## 5. Components requiring refactoring (not done now)

- Classic `page.tsx` / `business-page.tsx` / `business-modules.tsx` / `agent-console.tsx`: split, type, adopt the client and design system. Out of scope for this checkpoint ("no mass migration"). **Update (UI checkpoint 4):** done for `/` and `/reset-password`; `business-page.tsx`, `business-modules.tsx` and `agent-console.tsx` no longer exist (see AURORA_DESIGN_SYSTEM.md section 14).
- Enterprise sub-pages use global classes (`.card`, `button`, `.ent-*`). They are re-skinned dark by a compatibility layer in `aurora.css` and should be moved to the design-system components one centre at a time.
- Hand-written Arabic strings in the classic app should move to the dictionary. (Done for `/` and `/reset-password` in checkpoint 4: `auth_*` and `ops_*` keys.)

## 6. Missing design infrastructure (at audit time)

Design tokens, a typography/spacing/radius/z-index/motion scale, dark theme, focus-ring standard, shared Button/Input/Badge/Dialog/Table/Empty/Loading/Error states, command palette, breadcrumbs, responsive shell with off-canvas navigation, contrast validation, and direction-aware icon handling. All added in Phase 1/2 (see `AURORA_DESIGN_SYSTEM.md`).

## 7. API dependencies

Real endpoints in `backend/app/api.py` (decorator grep) and the routers it mounts:

| Router | Mounted from | Endpoints |
|---|---|---|
| `enterprise_api.py` | `api.py` (`create_enterprise_router`) | `GET /api/v1/organizations/{id}/audit-events`, `GET .../audit-events/verify`, `POST/GET .../approvals`, `GET .../approvals/{id}`, `POST .../approvals/{id}/grant|reject|consume` |
| `tasks_api.py` | `create_tasks_router` | `GET/POST .../tasks`, `GET .../tasks/{id}`, `POST .../tasks/{id}/start|complete` |
| `agent_executions_api.py` | `create_agent_executions_router` | `GET/POST .../agent-executions`, `GET .../{id}`, `POST .../{id}/approve-result` |
| `kill_switch_api.py` | `create_kill_switch_router` | `GET/PUT .../agent-kill-switch` |
| `api.py` (legacy `/api`) | - | `/api/me`, `/api/auth/login|logout`, `/api/companies/{id}/dashboard`, `/workflow/overview`, `/workflow/overdue`, `/notifications` (+`/read`), `/iam/permissions`, customers, projects, products, finance, tasks, agents, members, software-projects ... |
| probes | `api.py` | `GET /health` (liveness), `GET /health/ready` (database), `GET /metrics` (Prometheus, optional bearer) |

Not found anywhere: infrastructure health, model availability/registry, resource utilisation, SOC/NOC, deployment, evolution, verification, assets, backup/continuity. The UI therefore shows them as unavailable.

Used by the new shell and Command Center: see the integration table in the final report and `AURORA_DESIGN_SYSTEM.md` section 9.

## 8. Migration risks

- Dark skin applies to the legacy classes only inside `.aurora` (the enterprise layout); classic pages are untouched. Risk: a legacy class not covered by the compatibility layer shows light-theme colours in an enterprise page (checked on tasks/approvals/audit/agents markup by reading; visual check done for approvals, audit and the placeholder page only).
- `html lang/dir` is mutated at runtime by the enterprise layout and restored on leave; navigating to a classic page restores `ar/rtl`.
- Arabic-first default with the language read from `localStorage` after hydration: English users see a short flash of Arabic.
- The `legacy` sidebar links leave the shell to light-theme classic pages (no shell there). Intentional for now.
- `workflow/overview` and `notifications` are legacy `/api` routes (offset-based, not `/api/v1`); they may be superseded.
- Command Center approval counts are computed client-side from up to 3 x 200 approvals (the list is oldest-first and has no status filter or count endpoint). Marked as truncated when more exist.

## 9. Recommended implementation sequence

1. Shell + design system + Command Center (this checkpoint).
2. Approvals as a decision queue with detail drawer.
3. Audit as a timeline with filters and chain-verification panel.
4. Agents as registry + execution detail.
5. Tasks as board/list.
6. Migrate classic business pages (customers, projects, products, finance) behind the shell.
7. Replace the permission mirror with `iam/permissions`; add a count/summary endpoint for approvals (backend proposal).
8. Self-hosted fonts; cross-platform Arabic rendering tests.

## 10. Technical debt, accessibility, performance, RTL, tests

- **Debt**: monolithic classic pages; `any`; duplicated fetch wrappers; Google Fonts `@import`.
- **Accessibility** (before): enterprise area had a skip link, labelled inputs, table captions and focus rings; classic pages are inconsistent (colour-only status, `window.confirm`, no landmarks audit). Icon-only buttons did not exist. No automated a11y tooling (no axe) is installed; none was run.
- **Performance**: external Google Fonts `@import` blocks first paint on slow or offline networks; entire enterprise area is client-rendered (`"use client"`), so first paint is the loading state; no code-splitting beyond Next's per-route chunks.
- **RTL**: Arabic default with enterprise ar/en toggle; classic pages RTL only.
- **Tests (before)**: one file, `api-client.test.ts` (9 tests; client, query, idempotency, `fetchAllPages`, `can`). No component or layout tests; vitest environment is `node` and no jsdom/testing-library exists in `node_modules`, so only pure logic is unit-testable.

> Status note (checkpoint 4): this audit describes the state before the migration. `/` (sign-in + operations desk) and `/reset-password` now use the AURORA design system; no classic light-theme page remains except the global `globals.css` that the root layout still loads.
