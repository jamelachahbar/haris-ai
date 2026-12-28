---
name: widget-design
description: "Required rendering/sandbox contract before authoring custom HTML with render_widget. Not for routine cost questions, standard chart tools, built-in anomaly charts, or generic show/visualize wording."
version: 1.2.0
category: visualization
---

# Widget Design Skill

Use `render_widget(title, widget_html, description)` only when custom interactivity
or comparison materially adds value. Prefer an existing chart tool or markdown table.

## Workflow

1. Get data with tools. Never draw invented values.
2. Aggregate monthly totals or top 10 plus Other.
3. Build complete, self-contained HTML/SVG/JS and call `render_widget`.
4. If it reports `rendered=false`, fix every returned problem and resend complete HTML.
5. Reply with one insight; do not paste or explain all widget internals.

## Size and Layout

- Hard limit: 60,000 characters. Aim under 15,000.
- Frame is the chat-bubble width: about 360px on phones, up to 760px desktop. Design mobile-first.
- Fluid only: `width:100%`/`max-width`, flex or grid with `flex-wrap` or
  `repeat(auto-fit,minmax(140px,1fr))`; at most two columns. No fixed widths above 340px.
- Height grows with content automatically. Never set `html`/`body` height, `100vh`,
  `position:fixed`, or `overflow:auto|scroll` containers; no inner scrollbars.
- Charts: SVG with `viewBox` and `width:100%`, or a canvas in a `position:relative`
  wrapper with a fixed height (180-320px) and `maintainAspectRatio:false`.
- Long labels wrap or truncate with `text-overflow:ellipsis` and a `title`; controls
  get `max-width:100%`. Tiny treemap/bar cells hide labels rather than overflow.
- One widget per idea; maximum three widgets per answer.

## Sandboxed

- No network calls, storage, cookies, forms, nested iframe, popup or fullscreen.
- Keep state in JavaScript variables.
- Libraries: cdnjs, jsDelivr or unpkg over HTTPS only.
- Prefer plain SVG for simple bars, diagrams and gauges.

## Theme

Default to Haris theme variables; they follow the user's light/dark toggle:

| Variable | Use |
|---|---|
| `--color-text-primary` / `--color-text-secondary` | Text, numbers / labels, captions, axes |
| `--color-background-secondary` | Cards, tiles, treemap cells |
| `--color-border-primary` | Hairlines, gridlines |
| `--haris-chart-1` … `--haris-chart-6` | Data series, in order |
| `--haris-good` / `--haris-bad` / `--haris-warn` | Under budget / overspend / at risk |
| `--font-sans`, `--border-radius-sm`/`-md` | Text, controls / cards |

- Keep the page background transparent; the chat bubble is the surface.
- Without an explicit user color request, never hardcode surface or text colors
  (`#111`, `#333`, `white`) and never let a library pick its default palette.
- If the user asks for specific colors or a brand palette, use them, but keep text
  readable in both themes (pick text color per `haris.theme()` or use variables for text).
- Do not choose the mode with `prefers-color-scheme`; use `haris.theme()` in script.
- Canvas libraries cannot read CSS variables: read them with
  `getComputedStyle(document.documentElement).getPropertyValue('--haris-chart-1').trim()`
  and re-apply plus redraw on `document.addEventListener('haris:theme', ...)`.

## Accessibility

- Add a visually hidden one-sentence summary.
- SVG roots use `role="img"`, `<title>` and `<desc>`.
- Text at least 12px; controls show `aria-pressed` state.
- Include at least one meaningful control unless static.
- Never display subscription/tenant IDs, keys or personal data.

## FinOps Conventions

- Use data currency and `Intl.NumberFormat`.
- Show period and scope in a caption.
- Actuals solid; forecasts dashed; budgets flat dashed.
- Overspend uses bad/warn colors and an explicit sign or label.
- Round display numbers and state assumptions for estimates.
