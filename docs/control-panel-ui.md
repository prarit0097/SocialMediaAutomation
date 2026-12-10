# Control panel UI reference

Design system for the owner control panel. Files: `static/control/control.css` (all styles),
`static/control/control.js` (shared behaviours), `templates/control/base.html` (app shell),
`templates/control/auth_base.html` (sign-in shell), `control/nav.py` (sidebar + shell context).

Direction: a calm, dense operator tool in Postzyo's palette (deep teal `#1d5f7a`, warm paper neutrals,
amber/sage status colours). System fonts only (no CDNs, CSP is `script-src 'self'`). Light and dark follow
the OS unless the owner picks one with the topbar toggle (saved in `localStorage`, key `ctl-theme`).

## Rules

- Use tokens, never raw colours: `var(--text)`, `--text-2`, `--muted`, `--panel`, `--panel-2`, `--bg`, `--line`,
  `--line-strong`, `--accent`, `--accent-soft`, `--accent-text`, `--ok/-soft`, `--warn/-soft`, `--danger/-soft`.
  They switch automatically in dark mode.
- No inline `<script>` or `onclick`. Put page JS in `static/control/<area>.js`, loaded in `{% block scripts %}`.
- Prefer classes over `style=""`. Inline style is allowed by CSP but use it only for data (`style="--value:42%"`).
- Every icon-only button needs `aria-label`. Every input needs a `<label>`.
- Destructive actions: POST + `@stepup_required` + one of the confirm patterns below.

## Shell (base.html)

Blocks: `title`, `page_title` (topbar h1), `content`, `head`, `scripts`, `body_class`, `shell`.
The shell gives you: sidebar (from `control/nav.py`, with icons and collapsible groups), topbar with
environment badge, idle-session countdown, theme toggle, owner initials, sign out. Django `messages`
render as toasts (top right; success/info auto-hide after 7 s, warning/error stay until dismissed).

Icons: an SVG sprite is in every page. Use `<svg class="ctl-icon" aria-hidden="true"><use href="#i-NAME"/></svg>`.
Names: `menu sun moon logout clock chevron check alert warn info x copy eye eye-off search plus external lock
shield key phone inbox logo`. Sidebar icons per section live in `control/nav.py` `ICONS` (add one there when you
add a section to `SECTIONS`).

## Page layout

```html
<div class="ctl-page-header">
  <div><h2>Users</h2><p>Everyone who has signed up.</p></div>
  <div class="ctl-page-actions"><a class="ctl-btn" href="...">Export CSV</a><a class="ctl-btn ctl-btn-primary" href="...">New</a></div>
</div>
```

| Class | Use |
|---|---|
| `ctl-page-header`, `ctl-page-actions` | Heading row with right-aligned actions (wraps on mobile) |
| `ctl-breadcrumbs` | Small trail above a heading on detail pages |
| `ctl-grid` | Auto-fill grid of cards (min 220px). Fixed: `ctl-grid-2`, `ctl-grid-3`, `ctl-grid-4`; `ctl-span-2` |
| `ctl-stack`, `ctl-row`, `ctl-between` | Vertical stack / inline row / space-between row |
| `ctl-toolbar` | Filters row above a table. Works on a `<form class="ctl-toolbar">` or a div holding a form. Inputs size themselves; no `style="max-width"` needed. `ctl-spacer` pushes the rest right |
| `ctl-divider` | Horizontal rule |

## Cards and stats

`ctl-card` (+ `ctl-card-header` > `ctl-card-title` / `ctl-card-sub`, `ctl-card-footer`). `ctl-card-flush` removes
padding (for a table edge to edge). `ctl-card-danger` red border for danger zones. Do not nest cards.

```html
<div class="ctl-card ctl-stat"><span class="ctl-stat-label">Active paid</span><span class="ctl-stat-value">128</span><span class="ctl-stat-delta ctl-stat-up">+4 this week</span></div>
```
`ctl-stat-value` and `ctl-stat-label` also work alone, in any order.

## Tables

```html
<div class="ctl-table-wrap">            <!-- horizontal scroll on small screens -->
  <table class="ctl-table" id="users-table">...</table>
</div>
```
- Header row sticks under the topbar when the table is not in a wrapper; add `ctl-table-scroll` to the wrapper
  for a fixed-height box with its own sticky header (long logs).
- Zebra rows and hover are automatic. `ctl-table-compact` for dense data. Cells: `ctl-num` (right, tabular),
  `ctl-actions` (right, no wrap, inline forms), `ctl-truncate`, `ctl-mono`, `ctl-masked`.
- Client filter: `<input class="ctl-input" type="search" data-filter-input="#users-table" aria-label="Filter rows">`.
- Inside a `ctl-card` the wrapper loses its own border/shadow automatically.

## Forms

```html
<div class="ctl-field">
  <label class="ctl-label" for="id_email">Email</label>
  <input class="ctl-input" id="id_email" name="email" aria-describedby="email-help">
  <span class="ctl-help" id="email-help">They get access when they sign in.</span>
  <span class="ctl-error">Enter a valid email.</span>   <!-- or <ul class="ctl-errorlist"> -->
</div>
```
| Class | Use |
|---|---|
| `ctl-input`, `ctl-select`, `ctl-textarea` | Controls (add `ctl-mono` for code/JSON) |
| `ctl-field`, `ctl-field-error` | Field wrapper; error variant turns the control red (or set `aria-invalid="true"`) |
| `ctl-label`, `ctl-help`, `ctl-error`/`ctl-errorlist` | Label, hint, error text |
| `ctl-form-row` | Responsive multi-column fields |
| `ctl-form-actions` | Button row under a form |
| `ctl-fieldset` | Bordered group with `<legend>` |
| `ctl-check` | `<label class="ctl-check"><input type="checkbox"> Text</label>` |
| `ctl-switch` | `<label class="ctl-switch"><input type="checkbox" name="on"> <span>Maintenance mode</span></label>` |

Behaviours (control.js, no markup work needed unless noted):
- Every `input[type=password]` gets a show/hide button (opt out with `data-no-reveal`).
- `<select data-autosubmit>` submits its form on change.
- Submit buttons show a spinner after submit (opt out with `data-no-loading`).

## Buttons

`ctl-btn` (neutral) + one of `ctl-btn-primary`, `ctl-btn-secondary` (soft accent), `ctl-btn-danger` (outlined red),
`ctl-btn-danger-solid`, `ctl-btn-ghost`. Sizes `ctl-btn-sm`, `ctl-btn-lg`; `ctl-btn-icon` (square, needs
`aria-label`); `ctl-btn-block` (full width). `ctl-link-btn` makes a `<button>` look like a link (POST links).
One primary button per view.

## Status

- Badges: `ctl-badge` + `ctl-badge-ok | -warn | -danger | -info | -accent | -neutral`, optional `ctl-badge-dot`.
  (A bare `ctl-badge-ok` without `ctl-badge` only colours text, for numbers.)
- Inline alerts: `ctl-alert` + `ctl-alert-error | -success | -warning | -info`. Add `role="alert"` for errors.
- Toasts from JS: `window.ctlToast("Saved", "success")` (kinds `success|error|warning|info`).
- Text colours: `ctl-ok`, `ctl-warn`, `ctl-danger`, `ctl-muted`; sizes `ctl-small`, `ctl-xs`; `ctl-strong`.

## Empty states

```html
<div class="ctl-empty">
  <svg class="ctl-icon" aria-hidden="true"><use href="#i-inbox"/></svg>
  <h3>No leads yet</h3>
  <p>Leads from the landing page assistant appear here.</p>
  <a class="ctl-btn" href="...">Open landing page</a>
</div>
```

## Tabs and pagination

```html
<nav class="ctl-tabs" aria-label="User sections"><a href="?tab=a" aria-current="page">Profile</a><a href="?tab=b">Posts <span class="ctl-badge">3</span></a></nav>

<nav class="ctl-pagination" aria-label="Pages">
  <span>Showing 1-50 of 312</span>
  <ul><li><a href="?page=1" aria-current="page">1</a></li><li><a href="?page=2">2</a></li><li><span class="ctl-page is-disabled">Next</span></li></ul>
</nav>
```
Active tab/page: `aria-current="page"` or `is-active` / `is-current`.

## Simple charts

Horizontal bars (labels left, values right):
```html
<ul class="ctl-bars">
  <li class="ctl-bar" style="--value:72%"><span class="ctl-bar-label">Instagram</span><span class="ctl-bar-track"><span class="ctl-bar-fill"></span></span><span class="ctl-bar-value">72</span></li>
</ul>
```
Columns (daily series): add `ctl-bars-columns` to the list; same children. Colour variants on `.ctl-bar`:
`ctl-bar-ok`, `ctl-bar-warn`, `ctl-bar-danger`. Compute `--value` server-side as a percentage of the max.
Always also show the number (value span or `<title>`), never colour alone.

## Code, secrets, key/value

| Class | Use |
|---|---|
| `ctl-code-block` / `pre.ctl-pre` | Multi-line code or JSON |
| `ctl-masked` | Masked secret like `rzp_live_****abcd` (inline or on a `<td>`) |
| `ctl-secret` | A secret that must be shown once (setup keys) |
| `ctl-copyable` | Box with value + copy button: `<div class="ctl-copyable"><code id="k">VALUE</code><button class="ctl-btn ctl-btn-sm" type="button" data-copy-target="#k">Copy</button></div>` |
| `data-copy="text"` | Any button copies the given text and shows a toast |
| `ctl-dl` | Two-column `<dl>` of label/value (stacks on mobile) |
| `ctl-kbd` | Keyboard key |

## Confirming dangerous actions (no modals)

1. Quick confirm: `<form method="post" data-confirm="Revoke free access for a@example.com?">` (or put
   `data-confirm` on the submit button). Uses the browser's confirm dialog.
2. Inline disclosure:
```html
<details class="ctl-confirm">
  <summary class="ctl-btn ctl-btn-danger ctl-btn-sm">Delete user</summary>
  <div class="ctl-confirm-body">
    <p>This deletes a@example.com and all their posts. It cannot be undone.</p>
    <form method="post" action="...">{% csrf_token %}
      <label class="ctl-label" for="confirm">Type the email to confirm</label>
      <input class="ctl-input" id="confirm" name="confirm" data-confirm-match="a@example.com" autocomplete="off">
      <div class="ctl-form-actions"><button class="ctl-btn ctl-btn-danger-solid" type="submit">Delete permanently</button></div>
    </form>
  </div>
</details>
```
`data-confirm-match` keeps the form's submit buttons disabled until the typed value matches (the server must
still check the `confirm` field). `ctl-danger-zone` wraps a page's destructive section.

## Sign-in pages (auth_base.html)

Blocks `auth` and `auth_foot`. Classes: `ctl-auth-card`, `ctl-auth-icon` (+ `ctl-auth-icon-danger`),
`ctl-google-btn` (Google-branded button; keep the official "G" SVG and the label "Continue with Google"),
`ctl-assurances` (icon list of security cues), `ctl-code` (one-time code input), `ctl-codes` (numbered
backup-code grid), `ctl-steps` (numbered setup steps).

## Shell context (control/nav.py)

`control_nav` (groups with `title`, `active`, `links[name,label,url,active,icon]`), `control_initials`,
`control_env` (`Development` when DEBUG, else `Production`), `control_idle_seconds` (drives the countdown;
the page reloads at 0 so the server can send the owner to sign-in).
