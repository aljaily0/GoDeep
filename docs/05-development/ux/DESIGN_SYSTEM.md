# AURORA Design System (Increment B)

Location: `frontend/app/_design-system/`. Import from `_design-system/index.ts` or the component file.
Styles: `styles/aurora.css` (imports `tokens/tokens.css` and `styles/components.css`), loaded by the enterprise and auth frames.

## Themes

- Dark is the base. Light applies for `<html data-theme="light">`, or when the system prefers light and no theme is forced.
- `data-theme="dark"` forces dark. No attribute means "follow the system" (CSS does this live, without JavaScript).
- Stored preference: `localStorage["aurora.theme"]` = `light` | `dark`; no key = system.
- `theme/theme.ts` (pure): `parsePreference`, `resolveTheme`, `toggleTheme`, `readPreference`, `writePreference`,
  `applyTheme`, `themeInitScript`. `theme/use-theme.ts`: `useTheme()` -> `{ preference, theme, setPreference, toggle }`.
- `app/layout.tsx` runs `themeInitScript` in `<head>`, so a stored theme does not flash.

Until Increment C places `ThemeToggle` in the shell, the theme follows the system setting. A user whose system prefers
light therefore sees the light theme.

## Tokens

All names start with `--au-`. Colour and shadow values exist for both themes and are mirrored in `tokens/tokens.ts`
(a test enforces the match, including the two light blocks in the CSS).

| Group | Tokens | Use |
|---|---|---|
| Surfaces | `surface-canvas`, `surface-1`, `surface-2`, `surface-3` | canvas; panels/dialogs; inputs and raised cards; hover/selected/tracks |
| Text | `text-primary`, `text-secondary`, `text-muted` | body; labels and descriptions; captions and placeholders |
| Borders | `border`, `border-strong` | decorative separators only (below 3:1) |
| | `border-control` | boundaries of inputs and controls (3:1 or more) |
| Accent | `accent`, `accent-hover`, `accent-active`, `accent-alt`, `on-accent` | links, primary actions, focus; `accent-alt` is graphics only; `on-accent` is text on solid fills |
| Status | `success`, `warning`, `danger`, `danger-hover`, `info`, `info-text` | `info` is graphics only; use `info-text` for words |
| Tints | `{accent,success,warning,danger,info}-bg` and `-border` | badges, pills, banners, state boxes |
| Elevation | `scrim`, `shadow-1`, `shadow-2`, `shadow-pop` | modal backdrop; resting; raised; overlays |
| Focus | `focus-color`, `focus-width`, `focus-offset` | one visible ring everywhere |
| Spacing | `space-1,2,3,4,5,6,8,10,12,16` (4px to 64px) | |
| Radius | `radius-sm,md,lg,xl,pill` | |
| Type | `font-sans`, `font-mono`, `fs-xs`...`fs-3xl`, `fw-regular,medium,semibold,bold`, `lh-tight,snug,normal` | |
| Motion | `dur-fast,base,slow`, `ease` | durations become 0 with `prefers-reduced-motion` |
| Layering, layout | `z-*`, `header-h`, `sidebar-w`, `sidebar-w-rail` | |

Compatibility aliases for older stylesheets (do not use in new code): `bg-0..3`, `text-1..3`, `cyan`, `cyan-bg`, `blue`,
`error`, `error-bg`.

## Components

| Component | Notes |
|---|---|
| `Button`, `IconButton` | `IconButton` requires `label` |
| `Input`, `SearchInput` | visible or screen-reader label, linked hint and error |
| `Card`, `Panel` (= `SectionPanel`) | `Card`: `elevation` 0-2, `padding`, `as` |
| `Badge`, `StatusIndicator`, `StatusPill` | `StatusPill` = icon shape + text + colour; prefer it for record status |
| `Banner` / `Callout` | `live` only for content that appears after an action or data change |
| `EmptyState`, `LoadingState`, `ErrorState`, `UnavailableState` | `UnavailableState` takes `reason`; never show numbers in it |
| `Skeleton`, `SkeletonGroup` | the group announces `label` once |
| `Avatar` | initials; `decorative` when the name is beside it |
| `Tooltip` | supplementary text only; hover and focus; Esc dismisses |
| `SegmentedControl` | radiogroup; arrows follow `dir`; `iconOnly` keeps the accessible name |
| `ProgressSteps` + `stepStates` | journeys; `stateLabels` required; an unknown position shows no progress |
| `KeyValueList` | `emptyLabel` states a missing value |
| `ThemeToggle` | system/light/dark; stores and applies by itself |
| `LanguageToggle` | presentation only; the caller owns the language |
| Existing | `MetricCard`, `PageHeader`, `SectionHeader`, `Breadcrumbs`, `DataTable`, `Dialog`, `ConfirmDialog`, `Drawer`, `Tabs`, `FilterBar`, `Timeline`, `ToastProvider`, `CommandPalette`, `Icon`, `AppShell`, `Sidebar` |

Components hold no dictionaries. Every label is a prop, supplied from the caller's Arabic/English dictionary
(`LanguageToggle` shows each language's own name).

## Usage rules

- Use semantic tokens. No literal colours in component or page CSS.
- Use logical properties (`margin-inline`, `padding-inline`, `inset-inline`, `border-inline-start`, `text-align: start`).
- Components live inside an `.aurora` container; the legacy skin targets `.aurora button`, so new button-based styles
  need the `.aurora button.x` form as well.
- Isolate identifiers and user content inside RTL text (`<bdi>`, `.au-mono`, `.au-bdi-ltr`).
- State unavailable capabilities honestly; do not simulate data or progress.

## Accessibility rules (WCAG 2.2 AA)

- Text 4.5:1; large text, control boundaries, graphics and focus ring 3:1. Every pairing is listed in
  `tokens/contrast.ts` and tested in both themes. Add the pairing there before using a new combination.
- Never convey status by colour alone.
- Keep the focus ring visible; do not remove `outline` without an equivalent.
- Every control is reachable and operable by keyboard; icon-only controls have a name.
- Motion respects `prefers-reduced-motion`.

## Testing

`__tests__/`: `contrast` (both themes and CSS/TS sync), `theme`, `ui-logic`, `palette`, `primitives`. Logic only (node
environment): rendering, layout and screen-reader behaviour need the browser checks planned for Increments I and J.

## Wiring for Increment C

1. Put `<ThemeToggle labels={{group, system, light, dark}} dir={dir} />` in the command bar (add the four strings to the
   dictionaries). Optionally add a command-palette entry calling `useTheme().toggle`.
2. Replace the current language buttons with `<LanguageToggle value={lang} onChange={setLang} label={...} />`.
3. No further theme setup is needed: layout script and CSS are in place.

## Shell (Increment C)

Every signed-in page (`/enterprise/*`, `/`, `/customers`, `/products`, `/projects`, `/finance`, `/software-factory`,
`/invitations/accept`) renders inside `EnterpriseFrame`. `/auth/sso`, `/reset-password` and the signed-out `/` keep their
own authentication chrome. This section supersedes "Wiring for Increment C" above.

- Parts: `layouts/AppShell` (skip link, header slot, sidebar/drawer, `main`), `layouts/Sidebar`, `layouts/shell.css`,
  `layouts/shell-logic.ts` (pure), `layouts/use-media-query.ts`, `enterprise/_shell/CommandBar`.
- Command bar: a tool row (menu/rail button, brand, navigation palette, health, notifications, preferences, account)
  and a context row (breadcrumbs, organisation selector, role).
- The palette (Ctrl/Cmd+K) navigates pages and runs actions. There is no data search; the label says so.
- Theme and language: inline from 1200px, otherwise in the account menu. Theme uses the design-system theme module;
  language uses the session (`setLang`, stored as `abos_lang`).
- Sidebar: `NAV_GROUPS` unchanged and permission-filtered; all groups start open; unavailable items are listed and
  marked. Icon rail above 720px (saved choice, default on 721-1024px). Arrow Up/Down, Home and End move between entries.
- At 720px and below the sidebar is a modal drawer (focus trap, Escape, scrim, focus return), the breadcrumbs show the
  current page only, the organisation selector moves to the account menu and targets are at least 44px.
- Remaining for later increments: inner layouts of the business and operations pages, the authentication pages, and
  browser verification (screen readers, 360px, RTL/LTR screenshots).
