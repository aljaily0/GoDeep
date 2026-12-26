# AURORA design system: "Dark Sovereign + Cyan/Electric Blue"

Location: `frontend/app/_design-system/` (underscore prefix = not a route).

```
_design-system/
  tokens/tokens.css      CSS custom properties (--au-*), the runtime source
  tokens/tokens.ts       typed mirror (colors, spacing, radii, typography, zIndex, motion, focusRing)
  tokens/contrast.ts     WCAG maths + the list of every colour pairing the CSS relies on
  styles/aurora.css      component + shell styles, and the dark compatibility skin for legacy classes
  components/            Icon, Button/IconButton, Input/SearchInput, Badge/StatusIndicator, EmptyState/LoadingState/
                         ErrorState/UnavailableState, MetricCard, PageHeader/SectionHeader, Breadcrumbs, DataTable,
                         Dialog (focus trap, Esc), CommandPalette (+ pure palette-logic.ts, focus.ts)
  layouts/               AppShell, Sidebar, SectionPanel
  __tests__/             contrast + palette/focus-trap tests
  index.ts               barrel
```

`app/enterprise/_lib/ui.tsx` was evolved, not duplicated: its helpers keep their API; `PageHeader` now delegates to the design system and the legacy classes it emits (`ent-alert`, `badge ent-status-*`, ...) are re-skinned by `aurora.css`.

## 1. Design intent: not a recolour

The change from the light theme is structural:

- A **persistent command bar** (identity, search/palette, organisation, health, notifications, language, user) and a **grouped, collapsible sidebar** replace the old top strip + flat list.
- The **Command Center is organised by operational meaning, not by data type**, see section 8.
- Status is never colour-only (dot + text label, badges with text).
- Placeholders are labelled "not available yet" instead of looking like live modules.

## 2. Tokens

| Group | Tokens |
|---|---|
| Surfaces | `--au-bg-0 #080F1C` canvas, `--au-bg-1 #0D1929` panels/sidebar/header, `--au-bg-2 #142338` raised/inputs, `--au-bg-3 #1B3048` hover/selected |
| Brand | `--au-cyan #00D5F2` (primary action, active, focus), `--au-blue #168BFF` (info, secondary accent, graphics) |
| Text | `--au-text-1 #F1F7FC`, `--au-text-2 #A8B9CB`, `--au-text-3 #71869D` (captions/placeholders only, bg0/bg1 only) |
| Semantic | success `#35D6A0`, warning `#FFB84D`, error `#FF5C70`, info `#168BFF` |
| Derived | `--au-info-text #5DB1FF` (lighter blue for info *text*; see contrast), `--au-on-accent` (= bg0) for text on solid fills, border colours, 12-14% tints of semantic colours for badge/alert fills |
| Scales | spacing 4..64px, radii 6/10/14/20/pill, type scale xs..3xl, z-index layers, motion durations/easing (set to 0 by `prefers-reduced-motion`), focus ring (2px cyan, 2px offset) |

The only colours beyond the brief are `--au-info-text`, the border greys and the translucent tints, all derived and listed in the contrast table.

## 3. Contrast validation (WCAG 2.x)

`tokens/contrast.ts` holds the pairings; `__tests__/contrast.test.ts` asserts each meets its threshold (4.5 text, 3 for large text and UI graphics) and that the documented "forbidden" pairings really fail. Values below come from `evaluate()`.

Decisions that came out of it:

- **Primary buttons are cyan fill with dark text** (10.77). White on `#168BFF` is only 3.40, so blue is *not* used as a text-bearing fill.
- `--au-text-3` is 5.11 on bg0 and 4.71 on bg1 but 4.22 on bg2 and 3.58 on bg3: it is restricted to captions and placeholders on the two darkest surfaces; essential copy uses text-1/text-2.
- Error `#FF5C70` text is 4.49 on bg3 (fails), so error text is not placed on bg3.
- Info blue `#168BFF` as text is 3.82-4.33 on its own tint, so info text uses `#5DB1FF`.

| Pairing | Ratio | Needs | Result |
|---|---|---|---|
| text1 on bg0 (primary text) | 17.76:1 | 4.5 | pass |
| text2 on bg0 (secondary text, labels, table headers) | 9.56:1 | 4.5 | pass |
| cyan on bg0 (links, active nav, accents) | 10.77:1 | 4.5 | pass |
| blue on bg0 (info text, links) | 5.63:1 | 4.5 | pass |
| success on bg0 (status text) | 10.30:1 | 4.5 | pass |
| warning on bg0 (status text) | 11.15:1 | 4.5 | pass |
| error on bg0 (status text) | 6.41:1 | 4.5 | pass |
| text1 on bg1 (primary text) | 16.37:1 | 4.5 | pass |
| text2 on bg1 (secondary text, labels, table headers) | 8.81:1 | 4.5 | pass |
| cyan on bg1 (links, active nav, accents) | 9.93:1 | 4.5 | pass |
| blue on bg1 (info text, links) | 5.19:1 | 4.5 | pass |
| success on bg1 (status text) | 9.49:1 | 4.5 | pass |
| warning on bg1 (status text) | 10.28:1 | 4.5 | pass |
| error on bg1 (status text) | 5.91:1 | 4.5 | pass |
| text1 on bg2 (primary text) | 14.65:1 | 4.5 | pass |
| text2 on bg2 (secondary text, labels, table headers) | 7.89:1 | 4.5 | pass |
| cyan on bg2 (links, active nav, accents) | 8.89:1 | 4.5 | pass |
| blue on bg2 (info text, links) | 4.65:1 | 4.5 | pass |
| success on bg2 (status text) | 8.50:1 | 4.5 | pass |
| warning on bg2 (status text) | 9.20:1 | 4.5 | pass |
| error on bg2 (status text) | 5.29:1 | 4.5 | pass |
| text1 on bg3 (primary text) | 12.44:1 | 4.5 | pass |
| text2 on bg3 (secondary text, labels, table headers) | 6.70:1 | 4.5 | pass |
| cyan on bg3 (links, active nav, accents) | 7.55:1 | 4.5 | pass |
| blue on bg3 (non-text accents only) | 3.95:1 | 3 | pass |
| success on bg3 (status text) | 7.22:1 | 4.5 | pass |
| warning on bg3 (status text) | 7.82:1 | 4.5 | pass |
| error on bg3 (icons/borders only, not text) | 4.49:1 | 3 | pass |
| text3 on bg0 (captions, placeholders) | 5.11:1 | 4.5 | pass |
| text3 on bg1 (captions, placeholders) | 4.71:1 | 4.5 | pass |
| dark text on cyan fill (primary button) | 10.77:1 | 4.5 | pass |
| dark text on blue fill (info solid badge) | 5.63:1 | 4.5 | pass |
| dark text on success fill | 10.30:1 | 4.5 | pass |
| dark text on warning fill | 11.15:1 | 4.5 | pass |
| dark text on error fill (danger button) | 6.41:1 | 4.5 | pass |
| #35D6A0 text on its 12% tint over bg1 | 7.50:1 | 4.5 | pass |
| #35D6A0 text on its 12% tint over bg2 | 6.68:1 | 4.5 | pass |
| #FFB84D text on its 12% tint over bg1 | 8.16:1 | 4.5 | pass |
| #FFB84D text on its 12% tint over bg2 | 7.19:1 | 4.5 | pass |
| #FF5C70 text on its 12% tint over bg1 | 5.15:1 | 4.5 | pass |
| #FF5C70 text on its 12% tint over bg2 | 4.59:1 | 4.5 | pass |
| #168BFF text on its 14% tint over bg1 | 6.45:1 | 4.5 | pass |
| #168BFF text on its 14% tint over bg2 | 5.70:1 | 4.5 | pass |
| #00D5F2 text on its 12% tint over bg1 | 7.80:1 | 4.5 | pass |
| #00D5F2 text on its 12% tint over bg2 | 6.94:1 | 4.5 | pass |
| infoText on bg0 | 8.40:1 | 4.5 | pass |
| infoText on bg1 | 7.74:1 | 4.5 | pass |
| infoText on bg2 | 6.93:1 | 4.5 | pass |
| infoText on bg3 | 5.89:1 | 4.5 | pass |
| focus ring on bg0 | 10.77:1 | 3 | pass |
| focus ring on bg3 | 7.55:1 | 3 | pass |
| text3 on bg2 (do not use) | 4.22:1 | 4.5 | FAIL (forbidden) |
| text3 on bg3 (do not use) | 3.58:1 | 4.5 | FAIL (forbidden) |
| white text on blue fill (do not use) | 3.40:1 | 4.5 | FAIL (forbidden) |


Scope of the claim: these are computed contrast ratios for the listed pairings. This is **not** a WCAG conformance audit: no screen-reader testing, no automated a11y tool (axe is not installed) and no full keyboard audit was performed beyond what is listed in section 7.

## 4. Typography and fonts (decision)

`next/font/google` downloads at build time and the build network is unreliable, so no web font is bundled: `--au-font-sans` is the system stack **"IBM Plex Sans Arabic", "Noto Sans Arabic", "Segoe UI", Tahoma, Inter, system-ui, sans-serif**. No dependency and no download are added.

Caveats:
- The legacy `globals.css` still `@import`s Google Fonts (pre-existing; untouched because it affects classic pages). Offline it simply fails and the stack falls through.
- Arabic quality differs by OS/browser. On this machine (Windows 10, `C:/Windows/Fonts`): **Segoe UI** and **Tahoma** (and Arial/Arial Unicode) are installed; **IBM Plex Sans Arabic, Noto Sans Arabic and Inter are NOT installed**, so the stack resolves to Segoe UI here (inferred from stack order and the installed list; the actually used face was not confirmed with `CSS.getPlatformFontsForNode`). Arabic text in the Chrome screenshots rendered legibly with correct shaping and RTL order.
- **Not tested here**: macOS Safari, iOS Safari, Android Chrome, Firefox, Linux. Test item for later.
- Proposal (not done): self-host a woff2 of IBM Plex Sans Arabic in `frontend/public/fonts` with `@font-face` + `font-display: swap`, after checking the SIL OFL licence terms. No font was downloaded.

## 5. Components

| Component | States / a11y |
|---|---|
| Button (primary/secondary/ghost/danger, sm/md) | default, hover, `:focus-visible` ring, active (press), disabled, `loading` (spinner, `aria-busy`, activation blocked) |
| IconButton | `label` prop is **required** (aria-label + tooltip) |
| Input / SearchInput | visible/sr-only label, hint + error linked by `aria-describedby`, `aria-invalid`, hover/focus/disabled |
| Badge, StatusIndicator | tones; indicator = dot + text (not colour-only), optional pulse (off under reduced motion) |
| EmptyState / LoadingState / ErrorState / UnavailableState | `role=status/alert`; Error has retry + meta lines (code, correlation id); Unavailable = "no backend source" |
| MetricCard | link card (drill-down) or static; states ready/loading/error/unavailable/forbidden (never a number unless ready) |
| PageHeader / SectionHeader / SectionPanel | heading structure, `aria-labelledby` regions |
| Breadcrumbs | `nav` + `ol`, `aria-current=page`, separators decorative and mirrored in RTL |
| DataTable | caption, `scope=col`, keyboard-scrollable region |
| Dialog | `role=dialog aria-modal`, labelled, focus moves in, Tab/Shift+Tab trapped, Esc closes, focus restored |
| CommandPalette | combobox + listbox, `aria-activedescendant`; Ctrl/Cmd+K, ArrowUp/Down (wrapping), Home/End, Enter, Esc; Arabic-aware search normalisation |
| Sidebar | `nav` landmark, groups are buttons with `aria-expanded`, `aria-current=page`, rail mode keeps accessible names |

Drawer, Tabs, FilterBar, Timeline, Toast and ConfirmDialog were added in checkpoint 2 (section 12). The mobile off-canvas sidebar remains separate (inside `AppShell`/CSS) and now has an explicit close button.

## 6. Layout capabilities (for varied page compositions)

The shell provides a main landmark with a workspace bar (breadcrumbs + organisation/role), and the primitives support compositions beyond metric cards: `SectionPanel` (any content), `DataTable` (tables/queues), `Dialog` (modal detail), `CommandPalette` (search), `.cc-cols`/`.cc-list`/`.cc-row` patterns (lists, queues, timelines), `StatusIndicator` rows. A side detail **drawer** (list + detail) and a **timeline** component are the next primitives to add; they are listed under the specialised layouts below, not implemented now.

## 7. Shell behaviour

- **Command bar**: AURORA identity, search button that opens the palette (Ctrl/Cmd+K anywhere), organisation switcher (existing session data), health indicator (real `/health` + `/health/ready`, polled every 60 s), notifications (real endpoint, unread count, list), language toggle, user menu with logout (same behaviour as the classic app: `POST /api/auth/logout` best effort, clear `abos_*` keys, go to `/`).
- **Sidebar**: groups Enterprise Command, Operations, Engineering, Intelligence, Security & Infrastructure, Assets & Continuity, Business Operations. Live links = existing pages only (enterprise pages, plus classic `/software-factory /customers /products /projects /finance` badged "Classic UI"). Everything else is badged "Unavailable" and goes to `/enterprise/unavailable/[slug]`. Items are filtered with the existing `can()` from `_lib/permissions.ts` (unchanged); the frontend is not a security boundary.
- **Responsive**: desktop = full sidebar (collapsible to an icon rail, preference saved); tablet 721-1024 px = rail by default; mobile <= 720 px = off-canvas drawer (hamburger, backdrop, Esc, closes on navigation, hidden from AT when closed).
- **Keyboard/focus**: skip link, visible focus ring everywhere (`:focus-visible`), popovers close on Esc and return focus.
- **Motion**: `prefers-reduced-motion` zeroes duration tokens and disables spinner/skeleton/pulse animation.
- **Localisation**: Arabic RTL default, English LTR; `dir`/`lang` set on the shell and on `<html>` (restored when leaving); all spacing via logical properties; directional icons use `.au-mirror`; numbers and dates via `Intl` (`formatNumber`, `formatDate`, `formatTime`, locale `ar` / `en`). Digit shapes follow the browser's ICU data for `ar`.

## 8. Command Center: hierarchy decisions

Order = what a person should do, then how things are running, then evidence:

1. **Needs action** (first, severity ordered): integrity failure, agent kill switch active, failed/blocked executions (critical); pending approvals, overdue tasks (warning). Each row names the problem in words and has a Review link. When nothing is urgent it says so; if some sources failed it says the picture may be incomplete (it never claims "all clear" from missing data).
2. **Decision queue** (pending approvals, oldest first, with requester/expiry) next to **Workflow** (task counts by status as proportional bars, each linking to Tasks, overdue called out). Actionable work is above passive totals.
3. **Agents** (kill-switch state first, because it changes the meaning of everything else; then status counts and the five latest executions) and **Evidence & integrity** (on-demand chain verification; latest audit events).
4. **Platform**: real liveness/readiness probes, then three explicit "unavailable: no backend source" cards (infrastructure health, model availability, resource utilisation). No numbers are drawn for them.

There is deliberately no row of identical stat cards. `MetricCard` exists in the system but the Command Center does not use it; counts appear inside the sections where they have meaning.

Data honesty: workflow totals are server totals; execution counts are labelled "latest N only"; approval counts are computed from up to 600 loaded approvals and marked "N+" when truncated. Every section has loading, empty, error (with retry and correlation id), forbidden (no permission) states.

## 9. API integration used by the shell and Command Center

| Endpoint | Used for | Status |
|---|---|---|
| `GET /api/me` | session, organisations, user menu | real (existing) |
| `GET /health` | API liveness (command bar, platform panel) | real |
| `GET /health/ready` | database readiness | real |
| `GET /api/companies/{id}/notifications` | notification bell | real |
| `POST /api/auth/logout` | user-menu logout | real |
| `GET /api/companies/{id}/workflow/overview` | tasks by status, overdue count | real |
| `GET /api/v1/organizations/{id}/approvals` | decision queue, pending count (paged, max 3 x 200) | real |
| `GET /api/v1/organizations/{id}/agent-executions` | execution summary, recent list (latest 100) | real |
| `GET /api/v1/organizations/{id}/agent-kill-switch` | kill-switch state | real |
| `GET /api/v1/organizations/{id}/audit-events` | latest events | real |
| `GET /api/v1/organizations/{id}/audit-events/verify` | integrity check (on demand) | real |
| infrastructure health, model availability, resource utilisation | Platform panel | **unavailable: no backend source** |
| SOC, NOC, deployment, evolution, verification, models, assets, continuity | sidebar placeholders | **unavailable** |

## 10. Intended specialised layouts for future centres (not implemented now)

Each centre gets an interface shaped by its job, not a copy of the Command Center:

| Centre | Layout |
|---|---|
| Approvals | **Decision queue**: list on one side, selected request in a detail drawer with the bound operation/target/digest, grant/reject with reason, keyboard triage (j/k, a/r) |
| Audit | **Timeline** with time/actor/action filters, event detail drawer, persistent chain-verification banner |
| Agents | **Registry + detail**: executions table, run detail panel (trace, outputs, result digest), kill-switch control prominent |
| Tasks | **Board or list** switchable by status, quick create, overdue lane |
| Security (SOC) / Network (NOC) | **Incident queue** and **topology/status map** respectively, once backends exist |
| Engineering (Software Factory, Deployment) | **Pipeline / run timeline** with stage status |
| Intelligence (Models, Verification) | **Registry table** with capability and health columns |
| Assets & Continuity | **Inventory table** and **recovery-point timeline** |
| Business (customers, projects, products, finance) | **Records tables** with filters and side-panel edit; finance with per-currency summaries |

Primitives still needed for these: Drawer, Timeline, Tabs, filter bar, Toast.

## 11. Known limitations

- The legacy compatibility skin is a bridge; sub-pages still use global classes.
- No jsdom/testing-library: components are verified by pure-logic unit tests plus real browser screenshots, not component tests.
- Only Chrome on Windows 10 was exercised (see the report for what was run).

## 12. Checkpoint 2: the four existing centres on the design system

New primitives (`_design-system/components/`, all tested logic in `tabs-logic.ts`, `toast-logic.ts`, `focus.ts`):

| Primitive | Behaviour |
|---|---|
| Drawer | side panel on the inline-end edge (left in RTL), full screen on mobile; `role=dialog aria-modal`, always-visible close button, Esc, Tab trap, focus enters on open and returns to the opener, page scroll locked, scrim click closes |
| Tabs / TabPanel | WAI-ARIA tabs, roving tabindex, Arrow/Home/End (arrows mirrored in RTL) |
| FilterBar, FilterSelect, FilterSearch, FilterChips | labelled group; chips are `aria-pressed` buttons with text + count (never colour alone) |
| TimelineGroup / TimelineItem | day heading + rail; each row is a real button; time is an LTR-isolated `<bdi>` |
| ToastProvider / useToast | polite live region, 5 s (errors 9 s), max 4; errors that need action stay inline (`ProblemAlert`) |
| ConfirmDialog | built on Dialog; Cancel is first in DOM so initial focus is the safe choice |

Shell fixes: (1) the mobile navigation drawer has an explicit close button (focus moves to it on open and returns to the hamburger on close). (2) Flash of Arabic: the SSR HTML is Arabic and the saved language is only readable on the client, so the shell chrome is `visibility:hidden` (dark canvas stays) until `SessionProvider` has read `localStorage` (`langReady`). Chosen over an inline `<script>` because it touches no root layout/classic pages and cannot cause a hydration mismatch; cost: chrome appears after hydration instead of at first paint. (3) Arabic ordering: identifiers, ids, hashes and timestamps are wrapped in `<bdi dir="ltr">`; the whole `type / id` pair is one LTR unit; Arabic strings that embed `#id` carry LRI/PDI marks (test-enforced); timeline rows show digits-only `HH:mm:ss` and the date moves to the day heading.

### Design decisions per centre

- **Approvals = decision queue.** Order is the job: "Needs a decision" (oldest first, longest wait on top), "Granted, waiting to be used", then "Closed". State chips with counts replace a status dropdown. A row shows what is being approved, who asked, wait time and expiry. The drawer leads with the human-decision panel (reason + Grant/Reject), then the exact binding being approved (operation, target, digest, policy version), then a lifecycle built only from real timestamps. Grant/Reject/Consume now go through a confirm dialog that says it is a human decision written to the audit log (stricter than before: grant/reject had no confirm). States shown are only those the data carries: pending, granted, consumed (consumed_at), rejected, expired (derived from `expires_at`, labelled as derived). There is no recommendation/proposed stage in the data, so none is shown. The queue auto-loads up to 600 requests because ordering a queue needs the full set (the API has no status filter).
- **Audit = evidence timeline.** Chain integrity is a persistent banner at the top (idle / running / intact / broken + sealed/last-seq when the API returns them); events are grouped by day; filters (type, action, actor, resource type, free text) work on loaded events only because the API has no filters (stated on screen). Drawer tabs: Summary, Payload, Chain (hashes, with an honest note that this page does not recompute them).
- **Agents = registry + detail.** Kill-switch state is the first thing on the page, in words and colour, with the global switch and storage mode when reported; it is read-only (no control existed before). There is no agent catalog endpoint, so the registry is derived from loaded executions and says so; it shows no permissions or autonomy because the API reports none. Agent drawer: execution history + facts. Execution drawer tabs: Overview, Result and approval (digest, approved, approval id on record, the unchanged approve flow), Output.
- **Tasks = work board / list.** Board lanes follow the workflow (pending, approved, in progress, completed, rejected), cards sorted by priority then due date, overdue called out, Start/Complete on the card where the API offers them; a list view (stacked cards on mobile) is one toggle away. The status filter is still applied by the server; priority, search, overdue and "assigned to me" apply to loaded tasks. Drawer: progress path, full description, people and dates.

### Action / API inventory (before = checkpoint-1 pages, after = this checkpoint)

| Centre | Action | Endpoint | Permission gate | Before | After |
|---|---|---|---|---|---|
| Approvals | list | `GET /approvals?limit&cursor` (limit 25 -> 100, auto-paged) | `tasks.read` | yes | yes |
| Approvals | request (Idempotency-Key, same key reuse rule, prefill via query) | `POST /approvals` | button `tasks.create` | yes | yes (in a drawer; prefill link opens it) |
| Approvals | grant / reject (binding + reason) | `POST /approvals/{id}/grant|reject` | `tasks.approve` and not own request | yes | yes, plus confirm dialog |
| Approvals | consume (binding, reason "") | `POST /approvals/{id}/consume` | `tasks.update`, not `agent.result.*` | yes (window.confirm) | yes (ConfirmDialog, same text) |
| Audit | list | `GET /audit-events?limit=50&cursor` | `audit.read` | yes | yes |
| Audit | verify chain | `GET /audit-events/verify` | `audit.read` | yes | yes |
| Tasks | list with server status filter | `GET /tasks?limit&cursor&status` (limit 25 -> 100, auto-paged to 400) | `tasks.read` | yes | yes |
| Tasks | create (idempotent) | `POST /tasks` | `tasks.create` + title >= 2 | yes | yes |
| Tasks | start / complete | `POST /tasks/{id}/start|complete` | `tasks.update` | yes | yes (card, list row, drawer) |
| Agents | list executions | `GET /agent-executions` (limit 25 -> 100, auto-paged to 400) | `agents.read` | yes | yes |
| Agents | run (idempotent, validation) | `POST /agent-executions` | `agents.manage` | yes | yes (drawer) |
| Agents | execution detail | `GET /agent-executions/{id}` | `agents.read` | yes | yes |
| Agents | approve result | `POST /agent-executions/{id}/approve-result` | `tasks.approve` | yes | yes |
| Agents | kill-switch state | `GET /agent-kill-switch` | `agents.read` | no (Command Center only) | read-only display |

Not present before and still not offered: task comments/assignment/rejection, kill-switch change, approval detail fetch (`GET /approvals/{id}` returns the list shape). Added, additive and URL-compatible: `?q=` on Audit and `?execution=` on Agents (deep links from the Approvals drawer). Route paths, `permissions.ts`, `api-client.ts` and the idempotency rules are unchanged; each form's idempotency-key state moved from the form component to the page (`use-idem.ts`) so closing the drawer cannot change the key.

### Verification
Screenshots of the running app against the real backend (1440x900 and 390x844, Arabic RTL and English LTR, drawers, dialogs, mobile nav) were inspected and the problems found were fixed (bidi order of `#id`, `type / id`, drawer header margin and mobile wrapping, tab strip collapsing on mobile, board width). Fonts: still system stack; only Chrome on Windows was exercised.

## 13. Checkpoint 3: the classic business pages on the design system

`/customers`, `/projects`, `/products`, `/finance` (all previously one generic light-theme `business-page.tsx`) and `/software-factory` now render inside the same AURORA shell as `/enterprise`. Routes are unchanged. Each route folder has a tiny `layout.tsx` that wraps the page in `EnterpriseFrame` (`enterprise/_shell/EnterpriseFrame.tsx`, extracted from `enterprise/layout.tsx`, which now only delegates to it). The classic login keeps working (same sessionStorage keys). The "Classic UI" badge was removed from these five sidebar links. `business-page.tsx` was deleted because it was imported only by the four pages above and no longer has any user (`business-modules.tsx` and `agent-console.tsx` are used by the classic `/` page and are untouched).

Supporting code: `_lib/business-logic.ts` (pure, tested: role gating lists, grouping, overdue, per-currency summaries, amount conversion, dependency/progress), `_lib/use-offset-list.ts` (limit/offset paging with auto-load), `_lib/use-action.ts`, `_lib/biz-ui.tsx` (localised error display for `{detail}` errors, `Money`), `_lib/i18n-business.ts` (`bz_*` keys, ar + en, parity test), `ApiClient.patch/del` and `companyPath()` in `api-client.ts`, `bz-*` styles at the end of `aurora.css`.

### Design decisions per page

- **Customers = sales pipeline.** A stage distribution bar and legend (counts, shares) first, then lanes lead > qualified > proposal > customer, with "lost" de-emphasised (dashed); board/list toggle; stage chips (server filter) and server search. Drawer: stage stepper (quick move), contact facts incl. phone/source/notes (read-only; these exist in the API but the classic form never edited them), edit form, delete confirm.
- **Projects = portfolio by status.** Summary tiles (active, planned, on hold, overdue), then groups in the order active > planned > on hold; completed and cancelled are collapsed. Inside a group overdue first, then earliest due date. Cards show owner id, due date, overdue flag. Overdue = past due date and status planned/active/on hold (stated on screen).
- **Products = lifecycle rail.** A vertical rail idea > discovery > development > beta > launched > retired (empty stages stay visible), stage and type chips, cards with type and the recorded monthly price (free text, no currency; shown only when not 0, stated on screen).
- **Finance = ledger + per-currency summaries.** One card per currency (net, income, expense, split bar, expense share). Currencies are never added together (test-enforced). Summaries come from the server's `totals_by_currency` over all matching entries (not just loaded rows) and say so. Ledger has separate income/expense columns, currency and entry-type chips, search. Entries are read-only (no endpoint exists for edit/delete).
- **Software factory = project list + engineering board.** Execution-gate banner first (no worker is connected; nothing runs). Project list, then the selected project's objective, requirements, progress (done / loaded tasks) and a board backlog / in progress / blocked / done sorted by priority; cards show unfinished dependencies (computed from loaded tasks) and run counts. Task drawer: dependencies with their status, status select, execution requests with approve (dialog) and test result.

### Action / API inventory (before = classic `business-page.tsx` / old software-factory, after = this checkpoint)

| Page | Action | Endpoint | Gate (UI mirror, backend decides) | Before | After |
|---|---|---|---|---|---|
| Customers | list (search, stage) | `GET /api/companies/{id}/customers?limit&offset&stage&search` | `crm.read` | limit 25 pages | limit 100, auto-loaded to 500 |
| Customers | create `{name,email,stage}` | `POST .../customers` | owner/admin/manager/operator | yes | yes (drawer) |
| Customers | edit `{name,email,stage}` | `PATCH .../customers/{id}` | same | yes | yes (drawer) |
| Customers | move stage `{stage}` | `PATCH .../customers/{id}` | same | via edit form | stepper in drawer (subset body) |
| Customers | delete | `DELETE .../customers/{id}` | owner/admin/manager | window.confirm | ConfirmDialog, same text |
| Projects | list / create / edit / delete | `GET/POST .../projects`, `PATCH/DELETE .../projects/{id}` (body name, description, status) | read all; create/edit/delete owner/admin/manager | yes | yes |
| Products | list / create / edit / delete | `GET/POST .../products`, `PATCH/DELETE .../products/{id}` (name, product_type, description, status) | same | yes | yes |
| Finance | list + `totals_by_currency` (search, currency) | `GET .../finance` | `finance.read` | limit 25 | limit 100, "load more" |
| Finance | create `{entry_type,description,amount_minor=round(amount*100),currency,category}` | `POST .../finance` | owner/admin | yes | yes |
| Software | list projects / create `{name,objective,requirements:[]}` | `GET/POST .../software-projects` | read all; create owner/admin/manager | yes | yes |
| Software | tasks + runs | `GET .../software-projects/{id}/tasks`, `.../runs` | read | yes | yes |
| Software | generate plan / create task / change status | `POST .../plan`, `POST .../tasks`, `PATCH .../tasks/{id}` | owner/admin/manager | yes | yes |
| Software | request run `{request_id}` / approve `{approval_note}` / test result | `POST .../tasks/{id}/runs`, `POST .../runs/{id}/approve`, `GET .../runs/{id}/test-result` | manage / manage / read | yes | yes |

### Behaviour changes (all minimal, none touch endpoints, bodies or authorisation)

1. List page size 25 -> 100 (the API maximum), boards auto-load up to 500 records so lanes/groups are complete; beyond that a visible note says more exist. Finance pages manually by 100.
2. Search is applied while typing (350 ms debounce) and stage/status/currency chips apply immediately, instead of an "apply" button. Currency filter is chips of currencies present in the data instead of a free 3-letter box.
3. `window.confirm` / `window.prompt` replaced by ConfirmDialog / a dialog with a textarea (approval reason still needs >= 5 characters, note sent untrimmed as before).
4. Requests go through the same-origin `/backend-proxy` (as `/enterprise` does) instead of `NEXT_PUBLIC_API_URL` directly; same backend routes.
5. Role comes from `/api/me` (as in `/enterprise`) instead of the cached `abos_role`; page-level permission gate uses the existing `can()` mirror (finance needs `finance.read`, so operator/viewer see a "no permission" note instead of the server's 403 text).
6. Finance create validates amount > 0 and a 3-letter currency in the UI before sending.
7. Customers: stage stepper in the drawer (additive; `PATCH {stage}` is a subset of the edit body).
8. The old tables showed a `created_at` column for projects and finance although those endpoints do not return it; the new views show `due_at` / `entry_date` instead.

### Known limitations and backend proposals (not implemented)

- Stage/status counts and the overdue count are computed from loaded records (labelled when partial). A counts-by-stage / by-status endpoint would make them exact beyond 500.
- Finance: amounts assume 2 decimals for every currency (as the classic form did; wrong for JPY/KWD); needs a currency exponent. No server filter on `entry_type`; `start_date`/`end_date` filters exist but were never in the UI. Entries cannot be edited or deleted.
- Projects have no `created_at`/`updated_at` in the list and show owner as an id only; customers have no deal value or owner; product `monthly_price` is free text without currency and is not editable here (same as before).
- Software: server caps (100 projects, 200 tasks per project, 50 runs); no pagination UI for runs; repair-attempt and quality-metric endpoints have no UI (none before).
- The shell remounts when moving between `/enterprise/*` and the business pages (separate layouts), refetching `/api/me`.
- Verified in Chrome on Windows only (desktop 1440x900 and mobile 390x844, ar RTL and en LTR, owner and manager); no horizontal overflow, correct `lang`/`dir`, no console errors, drawers trap focus and close with Esc.

## 14. Checkpoint 4: sign-in, password reset and the classic operations workspace

`/` and `/reset-password` (the last classic pages, one 39 KB monolith plus `business-modules.tsx` and `agent-console.tsx`) now use the design system. Routes, permission gating and every endpoint/request body are unchanged. `business-modules.tsx` and `agent-console.tsx` were imported only by `app/page.tsx`; they were replaced by typed panels and deleted.

### Structure

- **Logged out: `/` is a dedicated sign-in screen outside the shell** (`app/_auth/`). A brand panel (identity, three real product facts) beside the form; language toggle (ar/en) at the top; password show/hide; optional two-factor code; "forgot password" switches the same card to the reset request. Failures are classified (`auth-logic.ts`): 401 credentials, 429 rate limit, 5xx, network, no company, 422/400, with the status and the problem `correlation_id` when present; validation arrays are never shown raw. `/reset-password` uses the same frame (`AuthLayout`). Classes use the `sgn-` prefix because `globals.css` still defines the old `.auth-*` rules.
- **How `/` switches between sign-in and the workspace:** `app/page.tsx` renders `EnterpriseFrame` with a new optional `anonFallback` prop. With no session the frame shows the sign-in (no chrome); a token that expires while using the workspace (401) shows it too; signing in remounts the frame (`key`), which reads the same `abos_*` keys. `enterprise/_shell/EnterpriseFrame.tsx` is otherwise unchanged and the other routes are unaffected.
- **Logged in: "Operations desk" (`app/_ops/`)**, a new sidebar entry (`nav_ops`, `/`, `tasks.read`). Four sections as tabs; the old anchors (`#tasks`, `#ceo`, `#agents`, `#business-modules`) still select the matching tab.
  - **Tasks = legacy task workbench.** Company snapshot strip (the numbers the old dashboard showed, plus rejected, which the API already returned), status chips with server counts where the dashboard has them (all/pending/approved/rejected), server search, a dense selectable list, paging by 50, CSV of the current page, execution-history drawer. Selecting tasks raises a sticky bulk bar grouped by intent: *Move* (start), *Preview* (routing, internal actions, lifecycle; they change nothing and open in a dialog), *Execute* (internal reports, explicit ACTION directives, run by type, AI outputs; role gated, confirm dialogs carry the old confirm text), *Export* (ZIP). A "ACTION directive format" help dialog replaces the paragraph that sat above the list. Task drawer: description, people, saved outputs/comments, Markdown download, approve/reject (same rule as before) and "approve completion after review".
  - **Planning and AI CEO** (distinct panels): a goal composer (owner/admin/manager) listing the created tasks and the plan source, and the read-only briefing as a report (figures, numbered priorities, safety line).
  - **Agents:** run form (owner/admin/manager/operator), roster with enabled state and allowed tools (data `GET /agents` already returned), latest executions with created tasks.
  - **Company records:** the nine modules of the old panel as a rail, generic table (plus expandable raw JSON), create drawer with the old bodies (`buildRecordBody`), link to the dedicated page for customers/projects/products/finance.
- Pure logic: `_lib/legacy-ops-logic.ts`, `_lib/auth-logic.ts`; strings: `_lib/i18n-ops.ts` (`auth_*`, `ops_*`, ar + en, parity and "every key used exists" tests); `ApiClient.postBlob` for the ZIP download.

### Action / API inventory (before = classic `page.tsx`, after = this checkpoint)

| Area | Action | Endpoint | Gate (UI mirror, backend decides) | Before | After |
|---|---|---|---|---|---|
| Auth | login (form-encoded `username`, `password`; `mfa_code` only if typed) then `GET /api/me`, then keys `abos_token/abos_company/abos_role` | `POST /api/auth/login` | public | yes | yes (same keys, same body; optional MFA field is additive) |
| Auth | logout | `POST /api/auth/logout` | session | yes | yes (shell user menu / palette) |
| Auth | reset request `{email}` / confirm `{token,new_password}` | `POST /api/auth/password-reset/request|confirm` | public | yes | yes |
| Header | dashboard numbers | `GET .../dashboard` | `tasks.read` | yes | yes |
| Tasks | list `limit=50&offset&status&search` | `GET .../tasks` | `tasks.read` | yes | yes |
| Tasks | create `{title,description,priority:"medium"}` | `POST .../tasks` | not viewer | yes | yes (drawer) |
| Tasks | approve / reject | `POST .../tasks/{id}/approve|reject` | pending, reviewer role, not own unless owner | row | drawer |
| Tasks | start selected | `POST .../tasks/start-bulk` | any | yes | yes |
| Tasks | preview routing / internal actions / lifecycle summary | `POST .../tasks/preview-routing|preview-internal-actions|lifecycle-summary` | any | window.alert | dialog |
| Tasks | run internal reports / explicit actions / by type / AI outputs | `POST .../tasks/run-internal-reports|run-internal-actions|execute-bulk` (batches of 20 for "by type") | owner/admin/manager/operator | yes | yes |
| Tasks | export ZIP | `POST .../tasks/export-bulk` | any | yes | yes (`postBlob`) |
| Tasks | execution history (`limit=100`), outputs `GET .../tasks/{id}/comments`, complete after review | `GET .../tasks/execution-history`, `POST .../tasks/{id}/complete-after-review` | run roles for completion | yes | yes |
| AI | plan `{goal}` / CEO briefing | `POST .../planning/generate`, `GET .../ai-ceo/briefing` | owner/admin/manager for planning | yes | yes |
| Agents | roster, executions `limit=20`, run `{goal}` | `GET .../agents`, `GET .../agent-executions`, `POST .../agents/{id}/run` | run roles | yes | yes |
| Records | list (paged 50 for customers/projects/products/finance) and create | `GET/POST .../{customers,projects,products,finance,knowledge,automations}`, `GET .../{agent-executions,notifications,audit}` | create: finance owner/admin; projects/products/automations owner/admin/manager; customers/knowledge plus operator | yes | yes |

Every endpoint above exists in `backend/app/api.py` (checked); none of the old calls fails by design.

### Behaviour changes (all minimal)

1. Logged-in requests go through the same-origin `/backend-proxy` (as `/enterprise` and checkpoint 3). Login and reset requests still go straight to `NEXT_PUBLIC_API_URL`, as before.
2. Role and user id come from `/api/me` (not the cached `abos_role`); the company is chosen with the shell's selector, which writes the same two keys.
3. `window.alert` previews became a dialog with structured rows; `window.confirm` became ConfirmDialog with the same text. "Generate AI outputs" had no confirm and still has none.
4. **Bug fix:** the old "run explicit internal actions" pre-check upper-cased the task text but compared it with lower-case terms (`ACTION: create_customer`), so it could never match and always answered "no ACTION directive found". Both sides are now upper-cased; the backend still validates every directive.
5. Status chips apply immediately (search still applies on submit); approve/reject moved from the row into the drawer; selection is cleared on filter/page change and pruned to rows still on screen.
6. Outputs/comments load when the drawer opens (was a button); the CEO briefing and the first records list load when their tab opens (were buttons).
7. Additive: optional two-factor field on sign-in (the backend already accepted `mfa_code`; accounts with MFA could not sign in at all before), `tasks_rejected` in the snapshot, agent roster/tools, raw-JSON expander and dedicated-page link in Records.
8. The reset-request confirmation text is the localised dictionary string instead of the server's `message`. `/reset-password` is wrapped in `SessionProvider` (reads language; calls `/api/me` only if a token already exists).
9. A sidebar item "Operations desk" (`/`) was added; the footer note no longer prints a hard-coded version number.

### Known limitations

- Dev DB: Docker was not running during this checkpoint, so verification used a throw-away PostgreSQL 18 cluster created in the scratch folder and seeded only through the real API.
- The task list is paged by the server (50) and the status counts come from `/dashboard` (only pending/approved/rejected/total exist there); no counts for in-progress/completed.
- Records tables are generic (field fallbacks of the old panel); notifications/audit/agent-executions are read-only; no edit/delete there (none before).
- Backend proposals (not implemented): a per-status count in the dashboard (`tasks_in_progress`, `tasks_completed`); a structured result for `lifecycle-summary` text fields; `Retry-After` exposed in CORS so the rate-limit message can show a countdown; a single preview endpoint response shared by routing/internal actions.
- Verified in Chrome on Windows only (desktop 1440x900 and mobile 390x844, ar RTL and en LTR; logged out, owner, manager).

## 15. Checkpoint 5: backend permissions, kill-switch control, records enum translation

### What changed
1. **Permissions come from the backend.** The hand-kept role->permission table in `permissions.ts` is deleted. `SessionProvider` fetches `GET /api/companies/{id}/iam/permissions` (needs `iam.read`, which every role has) once per company (and again on company switch or an explicit retry) and `can(permission)` answers from that list. `permissions.ts` now holds only pure helpers (`parsePermissions`, `hasPermission`, state constructors). The session also exposes `permStatus` (`loading | ready | error`), `permError`, `reloadPermissions`.
   - **Fail closed, no fallback.** While loading, on a network/HTTP error, on a malformed body, or when the answer is for a different company than the current one, `can()` is `false` for everything. Privileged actions are therefore hidden/disabled and navigation shows only permission-free items. There is no local fallback table. `RequirePermission` and the Command Center sections show "loading your permissions" / "your permissions could not be loaded" instead of the misleading "no permission"; the shell shows a warning banner with a retry button on error.
   - The backend stays the only authority: every action is still enforced server-side (403 problem+json). UI gating is cosmetic.
2. **Kill-switch control on `/enterprise/agents`.** The existing status banner (tenant state, read-only global state, persistence mode, exactly as `GET` returns them) now has, only for users whose permission list contains `agents.manage`, a button: "Activate" (danger style) or "Deactivate". It opens a `ConfirmDialog` with a mandatory reason (3..500 chars, trimmed, validated client-side like the backend). Activation wording states that new agent runs will be refused and in-flight runs stop at their next tool call. It calls the existing `PUT /api/v1/organizations/{org}/agent-kill-switch` `{active, reason}`, shows a success/info/error Toast (RFC 9457 problem also shown inline in the dialog, which stays open on error), and re-reads the state with `GET`. Users without `agents.manage` see a lock note instead of a button.
3. **Records table enum translation** (Operations desk, company records tab): the "state" cell now translates customer stage, project status, product status (+ product type), finance entry type, automation action type and agent-execution status through the existing ar/en dictionaries (`recordStateText`). Unknown values and unmapped modules show the raw value as before. The raw JSON `<details>` is unchanged.

### Action / API inventory (before -> after)
| Item | Before | After |
|---|---|---|
| Permission source | frontend role table (manual sync) | `GET /api/companies/{id}/iam/permissions` |
| New API calls | - | `iam/permissions` (1 per company per session); `PUT .../agent-kill-switch` (existing endpoint, now used) |
| Kill switch | read-only banner, "change via API" note | read + activate/deactivate with reason for `agents.manage` |
| Records state cell | raw enum (`lost`, `on_hold`, `income`) | translated, raw fallback |
| Endpoints invented / routes changed | - | none |

### Behaviour changes (explicit)
- A new request after sign-in and on every company switch; the nav and gated buttons appear only after it succeeds (a short delay compared with the old instant role lookup).
- If that request fails, privileged actions that used to appear based on role are hidden/disabled, with an error banner and retry. Previously they showed regardless.
- The agents page note "Read-only here / no control" was replaced; the kill switch can now be changed from the UI by owner/admin.
- `ApiClient` gained `put()`.
- Products rows in the records table show `status · type` (the type was previously only in the raw JSON).
- Not changed: the classic business pages and the operations desk still gate with their older role lists (`canBiz`, `canCreateRecord`, `canRun`, ...), which mirror the legacy `/api/companies/...` endpoints' role rules rather than `iam` permissions. They are not driven by the permissions response and may drift; the backend still enforces.

### Limitations
- The permission list is read once per company; a role change made while a session is open is picked up on reload or company switch.
- The kill-switch dialog reads the reason as typed; the audit trail of changes is the backend's (this UI shows no kill-switch history).
- The global kill switch is display-only (the endpoint offers no write for it).
- Tests: vitest (env node) covers parsing/fail-closed logic, reason validation, body shape and enum mapping; the dialog, banners and layouts were checked in headless Chrome (Windows) against the local backend: owner and manager, desktop 1440x900 and mobile 390x844, ar RTL and en LTR (activate and deactivate round trip, empty-reason validation, no horizontal overflow, no console errors). The permission-error banner (failed `iam/permissions`) was not exercised in the browser.

## 16. Checkpoint 6: members & invitations centre, invitation accept page, self-hosted font

### Members centre (`/enterprise/members`, nav: Security & Infrastructure)
Why a specialised centre: membership is a governance surface (who may act in this organisation), so it sits with Security, is gated by the backend permission list (`members.read`, fail closed) and keeps every consequential step behind an explicit dialog: three stacked panels instead of one generic table (members with role/status, the invite form, pending invitations). Nothing is mocked; every button calls a real endpoint.

| UI action | Endpoint (existing) | Gate in the UI (backend still enforces) |
|---|---|---|
| Members list (role, active/suspended) | `GET /api/companies/{id}/members` | `members.read` |
| Suspend / reactivate (ConfirmDialog) | `PATCH /api/companies/{id}/members/{user}/status` `{is_active}` | `members.suspend` (owner); not self, not the owner row |
| Invite (email, role, validity 1-30 days) | `POST /api/companies/{id}/invitations` | `members.manage`; role `admin` only with `members.manage_admin`; `owner` is never offered |
| Pending invitations | `GET /api/companies/{id}/invitations` | `members.read` |
| Revoke (ConfirmDialog) | `DELETE /api/companies/{id}/invitations/{id}` | `members.manage` (+ `members.manage_admin` for admin invitations) |
| Accept | `POST /api/invitations/accept` `{token}` | any signed-in user whose e-mail matches |

- **One-time link.** There is no mailer; the create response carries the raw token once. It is shown in a dialog with the full acceptance link (`<origin>/invitations/accept#token=...`), copy buttons, and a warning that it will not be shown again and must be sent over a secure channel. Esc/backdrop/Close are inert until the user ticks "I copied the link", so an accidental click cannot destroy the only copy. The token is kept only in component state; it is not written to storage, logs or the URL query.
- **Accept page (`/invitations/accept`).** The token is read from the URL **fragment** (never sent to any server), validated (32-200 chars, token_urlsafe alphabet) and removed from the address bar with `history.replaceState` immediately; afterwards it lives only in memory. Signed out: the full-screen sign-in is shown on the same page and, after signing in, the same page continues with the in-memory token. Signed in: one "Accept" button. Result states (ar/en): success (button opens the workspace for the new company), 404 unknown token or e-mail mismatch, 410 expired/revoked/used, 409 already a member, 401, 422, 5xx, network. No token in the link: explanatory message.

### Self-hosted Arabic font
The Google Fonts `@import` in `app/globals.css` is removed. IBM Plex Sans Arabic (Arabic + Latin in one file per weight) is served from `/fonts` via `app/_design-system/styles/fonts.css` (`@font-face`, `font-display: swap`; no unicode-range split because one file already holds both scripts). `--au-font-sans` keeps its system fallbacks. Weight 800 requests resolve to 700.

- Licence: SIL Open Font License 1.1, `public/fonts/OFL.txt` (upstream `LICENSE.txt`, Copyright 2017 IBM Corp., Reserved Font Name "Plex"; line endings normalised to LF here: upstream SHA-256 `7e6b2818edbd8f6a01ae80641cc8f16a51080d08fb4e532be3a0b6f74adb07da`, stored file `37784b44044a4ffd9256702b7c0982c37e5c8887ba90c6dca0479aea93dc898d`).
- Source: github.com/IBM/plex, tag `@ibm/plex-sans-arabic@1.1.0` (commit `e3bbb5c4aab541927866f09a146fc38b8c708662`), path `packages/plex-sans-arabic/fonts/complete/woff2/`, e.g. `https://raw.githubusercontent.com/IBM/plex/%40ibm/plex-sans-arabic%401.1.0/packages/plex-sans-arabic/fonts/complete/woff2/IBMPlexSansArabic-Regular.woff2`. The same bytes were downloaded from `master` and from the tag.

| File | Weight | Bytes | SHA-256 |
|---|---|---|---|
| IBMPlexSansArabic-Regular.woff2 | 400 | 71,904 | 74112e1b7bf2e2c547989a4e947a60cba6cd1f9156e0065670134636e717199d |
| IBMPlexSansArabic-Medium.woff2 | 500 | 75,936 | c72f6986f50ded745d06e71e508096209c52a55a6b3a81029954e33c52ba1dd2 |
| IBMPlexSansArabic-SemiBold.woff2 | 600 | 76,408 | 869b2acd0a9660607a2025f0fe1c640110bf23d33417509328f07722922b8063 |
| IBMPlexSansArabic-Bold.woff2 | 700 | 73,788 | db6650a05969c144ab5ab9bb6c3beca6ca4dbb3537bb5f2311c878dd293875b4 |

Total 298,036 bytes (~291 KiB); browsers fetch only the weights a page uses (400/600/700 on the members page; 500 stayed unloaded). Verified in Chrome: `document.fonts` reports the faces loaded, `document.fonts.check` is true for Arabic and Latin text, no request to `fonts.googleapis.com` / `fonts.gstatic.com`. This supersedes the "no font was downloaded" caveats of section 4.

### Also fixed
- `.au-toast` had no text colour, so toasts (rendered outside `.aurora`) inherited the legacy dark ink and the message was unreadable on the dark card; it now sets `color: var(--au-text-1)`.

### Limitations
- The invitee must already have an account that can sign in (the sign-in requires membership in at least one company; the backend has no self-registration), and must use the invited e-mail.
- A page reload or a single-sign-on redirect on the accept page drops the in-memory token by design; open the original link again.
- No bulk actions, no member role change and no member removal in this centre (those endpoints exist but were out of scope); invitation e-mail delivery does not exist.
- Members list is not paged (the backend returns the whole list).
- Not tested: Safari/Firefox, clipboard permission denial (the fallback message is implemented but was not triggered).
