# SYNAPTIX Frontend Layout Audit & Precision Correction

**Audit baseline:** `main` at `f757e7a9904fbfd56984a44db78afe2c28361224`  
**Correction branch:** `fix/frontend-layout-audit`  
**Scope:** Layout-only corrections. No backend, API, authentication, database, color, typography, theme, shadow, border-style, or animation redesign.

## Project inventory

The supplied archive identifies the same root commit as the live repository. The frontend contains 16 HTML pages, 8 CSS stylesheets, 35 JavaScript files, 14 inline `<style>` blocks, approximately 750 inline `style` attributes, and 109 total files under `frontend/`.

The README documents the static frontend launch command: `cd frontend && python -m http.server 3000`.

## Corrections applied

### `frontend/css/copilot.css`
- Restricted the 768px Copilot panel rule to 481px–768px. The later tablet media query previously overrode the dedicated max-480px full-screen panel geometry.
- Explicitly constrained the mobile panel to the viewport width and height and prevented inherited left offsets from affecting its slide-in position.

### `frontend/css/care.css`
- Changed `#care-app` from viewport width to parent-relative width and added `min-width:0`, preventing the flex shell from growing beyond its parent.
- Changed Care grid tracks to bounded `minmax(0, 1fr)` columns and allowed grid children to shrink.
- Bounded split-view columns and child minimum widths.
- Kept the Care table at a usable minimum width inside its existing horizontal-scroll wrapper, instead of compressing every table column.

### `frontend/css/profile-premium.css`
- Bounded the three citizen-layout grid tracks and allowed direct children to shrink, preventing long text from forcing the grid beyond its available width.

### `frontend/css/map-premium.css`
- Constrained Leaflet popup content to the available viewport width while retaining the existing desktop/mobile popup maximum widths.

### `frontend/submit.html`
- Added responsive layout handling for inline two-column form rows, wizard footer controls, priority score details and progress labels.
- The narrow-screen grid override is deliberately scoped to form rows because the original inline grid declaration takes precedence over normal stylesheet rules.

### `frontend/intelligence.html`
- Corrected the actual loaded inline stylesheet (the separate `js/intelligence/styles.css` file is not linked by this page).
- Replaced the bottom controls' 100%-width-plus-left-offset geometry with bounded left/right positioning.
- Made the top-right exit control use intrinsic width.
- Added responsive bounds and wrapping for the header, exit control and statistic cards at 768px and 480px.

## Findings intentionally not changed

- `frontend/css/styles.css` applies document-level `overflow-x:hidden`. This can conceal overflow rather than resolve its source. A global alteration was not made without rendered per-page proof.
- `frontend/admin.html` implements its own sidebar/layout and responsive breakpoints. No speculative changes were made.
- Generic `.timeline-*` selectors exist in both `styles.css` and `care.css`. Their cascade and page ownership need browser regression before scoping changes.
- `frontend/js/intelligence/styles.css` is not referenced by `intelligence.html`; it was not edited.
- A template expression for the resolution proof image in `issue.html` is dynamic and was not treated as a missing static asset.

## Pages reviewed

`index.html`, `admin.html`, `authority.html`, `citizen.html`, `care.html`, `dashboard.html`, `intelligence.html`, `issue.html`, `ngo.html`, `submit.html`, `signup.html`, `forgot-password.html`, `pass-reset.html`, `reset-password.html`, `offline.html`, and `twitter-callback.html`.

## Static validation

- All 8 CSS stylesheets parsed without stylesheet-level syntax errors.
- All 14 inline CSS blocks parsed without errors.
- All 35 JavaScript files passed `node --check`.
- Color-related CSS declaration comparison for all six modified source files found no changed color declarations.
- No JavaScript, backend, API, auth, or database files were modified.

## Browser verification limitation

Chromium is installed and launches. The documented static server starts and responds successfully to `curl`. However, Playwright navigation is blocked by the execution environment with `ERR_BLOCKED_BY_ADMINISTRATOR` for both local HTTP and `file://` pages.

Therefore no valid browser screenshots, DOM bounding-rectangle checks, element-intersection checks, or interactive-state tests were completed. The 16-page × 11-viewport visual regression matrix remains **not verified**. These changes are source-justified corrections, not a claim of 100% visual correctness.

## Modified source files

1. `frontend/css/copilot.css`
2. `frontend/css/care.css`
3. `frontend/css/profile-premium.css`
4. `frontend/css/map-premium.css`
5. `frontend/submit.html`
6. `frontend/intelligence.html`

This report is added at repository root as `FRONTEND_LAYOUT_AUDIT.md`.

## Not claimed

This work does not claim zero visual overlap in every runtime state, full accessibility conformance, backend-dependent functionality passing, or a completed browser regression suite. Those require rendered browser testing that this execution environment blocked.
