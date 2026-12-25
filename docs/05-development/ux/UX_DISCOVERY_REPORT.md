# AURORA ENTERPRISE — Master UX/UI Transformation: Increment A Discovery Report

Status: discovery complete, no source changes made in this increment.
Baseline commit: `e1ad20e` (Phase 7) on `feature/aurora-enterprise`.

## 1. Owner decisions that bound this programme

1. Phase 7 committed first (done, local only).
2. Mobile = responsive web only. No Flutter/native project exists in the repo; a native app is NOT EXECUTED.
3. The AI Assistant is a unified UI over existing endpoints only (AI-CEO plans/preview, planning generate,
   knowledge public-query prepare/confirm, engineering requests). Free chat is shown as unavailable; no new
   backend chat endpoint without separate authorization.
4. Purely frontend defects found here are fixed with tests; backend defects are documented only.

Binding UI conditions: a real redesign (not recolouring); a specialised interface per center; no route,
permission or behaviour change without necessity and owner approval; real screenshots on desktop and mobile in
Arabic RTL and English LTR.

Out of scope (directive): backend rewrite, schema changes, authorization/tenant/AI-gateway/execution/approval/
emergency-stop changes, new credentials, external AI providers, production deployment, trust-root changes,
removing legacy paths or features, commit/push without authorization.

## 2. Current frontend architecture

| Area | Finding |
|---|---|
| Stack | Next.js 15.5.29 (App Router), React 18.3.1, TypeScript. No UI, icon or chart libraries. |
| Rendering | All pages are client components. Token in `sessionStorage`. |
| API access | `app/enterprise/_lib/api-client.ts` via the `/backend-proxy` rewrite; sign-in uses a raw fetch to `NEXT_PUBLIC_API_URL`. |
| Design system | `app/_design-system`: tokens (`tokens.ts`, `tokens.css`, contrast helpers), `aurora.css` (~760 lines), self-hosted IBM Plex Sans Arabic, 17 components (Badge, Breadcrumbs, Button, CommandPalette, ConfirmDialog, DataTable, Dialog, Drawer, Field, FilterBar, Header, Icon, MetricCard, States, Tabs, Timeline, Toast) and 3 layouts (AppShell, Sidebar, SectionPanel). |
| Theme | Dark only. No light theme, no theme switch, no `prefers-color-scheme` handling. |
| Navigation | Hardcoded in `app/enterprise/_lib/nav.ts` (7 groups); items filtered by server permissions from `GET /api/companies/{id}/iam/permissions`. Nine items are "unavailable" placeholders (`/enterprise/unavailable/[slug]`). |
| i18n | Per-area dictionaries in `app/enterprise/_lib/i18n*.ts` (ar/en); RTL/LTR handled by `dir`. |
| Legacy UI | `/` (ops), `/customers`, `/products`, `/projects`, `/finance`, `/software-factory`, auth pages; legacy `globals.css` loaded globally; hardcoded role gating (`canBiz`, `legacy-ops-logic`). |
| Inline styles | 17 files use `style={{…}}` (~58 occurrences). |
| Tests | 14 vitest files, ~270 logic tests (node environment, no DOM rendering tests). |
| Real-time | None (no SSE/WebSocket); pages poll or reload. |
| Global search | None (CommandPalette navigates routes only). |

Routes (19 pages): `/`, `/auth/sso`, `/reset-password`, `/invitations/accept`, `/customers`, `/products`,
`/projects`, `/finance`, `/software-factory`, `/enterprise`, `/enterprise/tasks`, `/enterprise/approvals`,
`/enterprise/engineering`, `/enterprise/engineering/[taskId]`, `/enterprise/agents`, `/enterprise/members`,
`/enterprise/audit`, `/enterprise/ai-governance`, `/enterprise/unavailable/[slug]`.

## 3. Backend capabilities available to the UI (read-only discovery)

- Available: tasks and lifecycle, approvals (including `/approvals/summary`), engineering journey with
  `available_actions`, agents, members/IAM, audit, AI governance (usage requires `security.read`), egress
  policy, business modules (CRM, products, projects, finance), AI-CEO plans/preview, planning generate,
  knowledge public-query prepare/confirm.
- Not available: chat endpoint, global search, real-time stream, served `center_manifest`, system status beyond
  the database health check.
- Consequence: assistant, search and live-status UI must show honest "unavailable" states where no endpoint
  exists; no simulated data.

## 4. Contract cross-check — defects

No route used by the frontend is missing in the backend.

| Id | Defect | Side | Action |
|---|---|---|---|
| D1 | Egress policy save drops `ports` / `license_hint` from the payload | Frontend | Fix with test |
| D2 | Pending approvals counted from an ascending list capped at 600 → wrong count | Frontend | Use `/approvals/summary`, test |
| D3 | Suspended membership can be picked at sign-in | Frontend | Filter, test |
| D4 | Policy `updated_by` / `updated_at` never returned | Backend | Document only |
| D5 | Legacy panels call endpoints some roles cannot use (hardcoded role gating) | Frontend | Gate by server permissions, test |
| D6 | Self-review gating relies on client logic | Frontend (display) | Keep backend authority; align display |
| D7 | Audit filters applied client-side only | Backend/frontend | Document; no behaviour change |
| D8 | Pagination gaps on some lists | Mixed | Fix where frontend-only |
| D9 | CORS `allow_methods` lacks PUT | Backend | Document only |

## 5. Gaps against the directive

| Directive area | Current state | Increment |
|---|---|---|
| Design system, dark + light, semantic tokens | Dark only, partial tokens | B |
| Shell (sidebar, header, theme/language switch, mobile nav) | Desktop-oriented shell | C |
| Command Center | Overview page exists, limited | D |
| AI Assistant (ASK / PLAN / ACT) | Absent | E |
| Unified Task Journey Workspace | Engineering journey only | F |
| Center templates (specialised per center) | Generic pages | G |
| Security / governance UX | Members, audit, AI governance pages | H |
| Real-time | None — polling with honest freshness indicators | H/I |
| Mobile, RTL/LTR, WCAG 2.2 AA | Partial | I |
| Screenshots AR/EN, desktop/mobile | Not yet | J |

## 6. Delivery plan

- B: design system (light theme, semantic tokens, missing components, contrast tests). One agent.
- C: shell. Then D+E and F+G+H in parallel with disjoint folder ownership.
- I: accessibility and responsive pass. J: screenshots from the running stack, final report.
- Testing: incremental per `CLAUDE.md` (plan/run via `scripts/testing/aurora_tests.py`), no full-suite runs.
- Constraint: dependency installs happen in an isolated copy, never in the `frontend/node_modules` used by the
  running dev server.
