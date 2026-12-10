# Postzyo owner control panel: design and build brief

Status: approved by the owner on 10-11 Dec 2026 (answers given in the project thread).

## Intent

The owner wants one private panel that controls the whole Postzyo app: every setting (including API keys),
every public page (on/off and text), customers, free plan grants, payments and operations. Only the owner's
two Google accounts can ever open it, protected by many security layers. Anyone granted access from the panel
gets the full paid plan for free (not admin access). Both owner emails always have lifetime full app access.

Non-goals: multi-admin roles, a public API for the panel, editing code or templates from the panel.
Anti-goals: anything that lets a non-owner reach the panel, ever shows a stored secret in full, or locks the
owner out of their own panel with no recovery path.

## Owner decisions

1. Grants = complimentary full plan for N days / months / years / lifetime, also for emails that have not signed up yet.
2. Every setting is editable from the panel, API keys included. Secrets are encrypted at rest (Fernet,
   `core.fields.EncryptedTextField`), write-only in the UI (shown masked, e.g. `rzp_live_****abcd`), changing one needs a
   fresh Authenticator code (step-up), and every change is audit-logged without the value. `.env` stays the fallback.
   Bootstrap values that physically cannot live in the database stay in `.env` only and are shown read-only:
   `SECRET_KEY`, `FERNET_KEY(S)`, `DATABASE_URL`, `REDIS_URL`, `CONTROL_*` and `ALLOWED_HOSTS`.
3. All features now, including page text editing for landing, pricing, help, login/signup, footer, legal pages and blog.
4. UI must look professional (ui-ux-pro-max + impeccable skills).

## Architecture (built: foundation)

New Django app `control/`. Panel lives at `/<settings.CONTROL_PANEL_PATH>/` (obscure, derived from SECRET_KEY unless
set). The stock `/admin/` is off (`DJANGO_ADMIN_ENABLED=False`).

Security layers (`control/security.py`, `control/auth_views.py`):
1. Obscure URL; optional `CONTROL_IP_ALLOWLIST` (404 otherwise).
2. Google sign-in through the existing redirect URI (`accounts.views.google_signup_callback` hands off when the
   cached OAuth state has `purpose=control`); id_token checked for issuer, audience, expiry, nonce, verified email,
   and fresh `auth_time` (`max_age`).
3. Server-side allowlist `settings.CONTROL_OWNER_EMAILS`, re-checked on every request. Not editable from the panel.
4. TOTP (RFC 6238, stdlib, replay-protected) + 10 hashed one-time backup codes. First sign-in enrolls.
5. Lockout after `CONTROL_MAX_FAILURES` failures per IP and per email (fails closed).
6. Panel session: idle 15 min, absolute 8 h, bound to the browser's user agent, session id rotated on sign-in.
7. Step-up: `@stepup_required` views need a code entered within `CONTROL_STEPUP_SECONDS` for POSTs.
8. `AuditLog` for every attempt and change; email alert to both owners on each sign-in.
9. no-store, noindex, frame-deny, strict CSP on every panel response.

Models (`control/models.py`, migration 0001, already created; do NOT add migrations to `control` without the manager):
`OwnerTOTP`, `OwnerBackupCode`, `AuditLog`, `RuntimeSetting(key, value encrypted, updated_by)`,
`AccessGrant(email, expires_on null=lifetime, note, created_by, revoked_at, revoked_by)`,
`ContentOverride(key unique, data JSON, updated_by)` with key conventions `text:<key>`, `legal:<page_key>`, `blog:<slug>`.

## Conventions for every team

- Views: decorate with `@control_required` (read pages) or `@stepup_required` (anything that changes data).
  `request.control_email` is the signed-in owner. Call `security.audit(request, "<area>.<verb>", target, **details)`
  for every change; never put secret values in details.
- Each section module `control/views_<area>.py` exports `urlpatterns`; URL names must match `control/nav.py`
  (`control:users`, `control:grants`, ...). Extra pages use names like `control:users_detail`.
- Templates: `templates/control/<area>/*.html`, extending `control/base.html`, blocks `title`, `page_title`,
  `content`. Use the CSS vocabulary in `static/control/control.css` (`ctl-card`, `ctl-table`, `ctl-btn`, `ctl-btn-primary`,
  `ctl-btn-danger`, `ctl-input`, `ctl-select`, `ctl-textarea`, `ctl-label`, `ctl-badge(-ok|-danger|-warn)`, `ctl-grid`,
  `ctl-stat-value`, `ctl-stat-label`, `ctl-toolbar`, `ctl-alert(-error|-success)`, `ctl-muted`). No inline scripts
  (CSP is `script-src 'self'`); put JS in `static/control/<area>.js`.
- Destructive actions (delete user, revoke) need a POST with a confirm field and step-up.
- Tests: `control/tests/test_<area>.py`, subclass `control.tests.helpers.ControlTestCase`, use `self.sign_in()`;
  use example.com emails only. Run: `DEBUG=True SECURE_SSL_REDIRECT=False CACHE_BACKEND=locmem
  DATABASE_URL=sqlite:///test_local.sqlite3 venv/Scripts/python manage.py test control.tests.test_<area>`.
  Do not use `--parallel` (fails on Windows).
- Only edit files your team owns (see the ownership table in the manager's brief). For a shared file, use
  small exact `Edit`s, never rewrite it.
- No git commits by teams; the manager commits.
