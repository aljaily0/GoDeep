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
