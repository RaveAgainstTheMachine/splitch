# Splitch Dashboard Design System

Authoritative UI/UX contract for `dashboard/src/`. All new or modified components must follow these rules so no tab or panel diverges from Splitch's visual language.

## 1. Color & Surface Tokens
- Always use CSS custom properties defined in `dashboard/src/styles/base.css`:
  - Surfaces: `--bg`, `--surface`, `--surface-2`, `--bg-card`, `--bg-elevated`
  - Borders & text: `--border`, `--text`, `--muted`
  - Semantic accents: `--accent`, `--ok`, `--warn`, `--danger`
- **No raw hardcoded `#rrggbb` hex colors** in `dashboard/src/components/*.tsx` (only theme/accent palette pickers in Settings may enumerate hex swatches).

## 2. Geometry & Control Sizing
- **Zero pill shapes:** Never use `999px`, `9999px`, or `rounded-full` (enforced by `scripts/preflight.sh`). Use `4px`–`8px` radii (`4px` tags, `6px` compact controls/pills, `8px` buttons/cards).
- **Control heights:** Compact header/toolbar controls = `1.75rem`; standard form inputs/buttons = `2rem`.
- **Opaque overlays:** Floating popovers, menus, and dialogs must use solid opaque `--surface` / `--surface-2` backgrounds with explicit `1px solid var(--border)`.

## 3. Zero-Overflow Data Tables & Long Identifiers
- **No horizontal scrolling on desktop (`1280px+`):** Tables displaying model IDs, filenames, or paths MUST use `table-layout: fixed; width: 100%;` with explicit column widths (`<colgroup>`) and `.table-wrapper--fit` where appropriate so action columns never clip off-screen.
- **Middle-truncation for technical IDs:** Use `truncateMiddle(id, maxChars)` from `dashboard/src/utils/paths.ts` + `.code-truncate` + `title={fullId}` so both the model family prefix and quantization suffix (`Q4_K_M`, `4bit`) remain readable.
- **Stack related targets instead of adding wide columns:** Prefer fewer columns with stacked sub-rows (e.g., Primary on line 1, `↳` Fallback on line 2) over 6+ cramped horizontal columns.
- **Progressive disclosure:** Secondary telemetry (scores, skip reasons, full paths) belongs in tooltips or expandable drawers — never inflating single rows unevenly.

## 4. Styling Hygiene
- Put reusable layout, spacing, and typography rules in `dashboard/src/styles/*.css` (`base.css`, `panels.css`, `chat.css`, etc.) rather than ad-hoc JSX `style={{ ... }}` attributes.
- Use `pathBasename()` and `trimPathSlashes()` from `dashboard/src/utils/paths.ts` for all cross-OS path formatting.
