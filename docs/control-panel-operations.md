# Owner control panel: operations runbook

The control panel is the private, owner-only screen that runs Postzyo: settings and API keys, free access
grants, users, orders, leads, public pages and their text, legal pages, blog, connected accounts, the posts
queue, system health, security and the audit log. This runbook covers everything that is done on the server
rather than inside the panel.

Run every command below on the VPS from the app directory (`/opt/apps/postzyo`). The commands use this
shorthand for the production compose stack:

```bash
cd /opt/apps/postzyo
dc() { docker compose --env-file .env -f deploy/prod/docker-compose.prod.yml "$@"; }
```

## 1. Find the panel URL

The panel does not live at a fixed address. Print it with:

```bash
dc exec web python manage.py control_url
```

- If `CONTROL_PANEL_PATH` is set in `.env`, that value is the path.
- If it is not set, the path is derived from `SECRET_KEY`. It stays the same across restarts and deploys,
  but **changes if `SECRET_KEY` changes**. Run `control_url` again after rotating the secret key.
- Keep the URL private: do not bookmark it on shared machines, paste it in chats, or put it in docs.
  Every other path near it answers 404.

The stock Django `/admin/` is switched off (`DJANGO_ADMIN_ENABLED=False`). Leave it off; the panel replaces it.

## 2. First sign-in and authenticator setup

Only the owner Google accounts in `CONTROL_OWNER_EMAILS` can get past the sign-in, and that list is checked
again on every request.

1. Open the panel URL and choose **Sign in with Google**. Google may ask for your password again: the panel
   requires a fresh Google sign-in, not an old one.
2. On the very first sign-in for an owner email, the panel shows an authenticator setup page with a setup key.
   In Google Authenticator, Microsoft Authenticator, 1Password, Authy or similar, choose "enter a setup key",
   type the key (time based), then enter the 6-digit code to confirm.
3. The panel then shows **10 backup codes once**. Store them offline (password manager or printed copy). Each
   code works once, in place of an authenticator code.
4. Each owner email enrolls its own authenticator. Every later sign-in asks for Google, then a 6-digit code.

Each successful sign-in emails an alert to both owners (when email sending works, see section 7). If you get an
alert you did not cause, reset the authenticator for that email (section 4), rotate any keys you changed
recently, and review the audit log.

### Sessions and step-up

- A panel session ends after 15 minutes idle or 8 hours total, and is tied to the browser it was opened in.
- Changing data (saving a setting, granting access, deleting a user, editing pages) asks for a fresh 6-digit
  code if you have not entered one in the last 5 minutes.
- Secret values (API keys) are write-only in the panel: you only ever see a masked form such as
  `rzp_live_****abcd`. The audit log records that a key changed, never the value.

## 3. Backup codes

- Use a backup code on the code screen when the phone is not at hand. Each code is single use.
- When you run low, generate a fresh set from the panel's **Security** page (the old set stops working and
  both owners get an email). The same page re-enrolls the authenticator on a new phone (needs a code from the
  current one) and has **Sign out everywhere else**.
- If you have neither the phone nor a backup code, use the reset in section 4.

## 4. Lost phone: reset the authenticator

```bash
dc exec web python manage.py control_reset_totp <owner-email>
```

This deletes that owner's authenticator and backup codes, ends all of that owner's panel sessions and emails
both owners. The next sign-in with that Google account goes
through setup again (section 2). The reset needs shell access to the VPS, which is the recovery path by design;
nobody can do it from the web.

## 5. Locked out: clear the lockout

After `CONTROL_MAX_FAILURES` failed attempts (default 5) from one IP or for one email, sign-in is blocked for
`CONTROL_LOCKOUT_SECONDS` (default 30 minutes). Wait it out, or clear it:

```bash
dc exec web python manage.py control_unlock                      # clear every panel lockout
dc exec web python manage.py control_unlock --email <owner-email> --ip <your-ip>   # or only these
```

If the cache (Redis) is down, the panel refuses sign-in on purpose (it fails closed). Fix Redis first:
`dc ps redis` and `dc logs --tail=100 redis`.

## 6. `.env` settings for the panel

All are optional. Edit `/opt/apps/postzyo/.env`, then recreate the app containers so every process reads the
new values:

```bash
dc up -d web worker worker-insights beat
```

| Variable | Default | Purpose |
| --- | --- | --- |
| `CONTROL_OWNER_EMAILS` | built-in owner list | Comma-separated Google accounts allowed into the panel. These accounts also always have full app access. |
| `CONTROL_PANEL_PATH` | derived from `SECRET_KEY` | Fixed panel path, if you prefer to choose it. Use a long random value. |
| `CONTROL_IP_ALLOWLIST` | empty (any IP) | Comma-separated IPs that may reach the panel; everyone else gets 404. Only use with a static IP, or you lock yourself out (remove the line and recreate the containers to undo). |
| `CONTROL_BIND_IP` | `False` | End the panel session if the client IP changes. Off by default because mobile IPs change often. |
| `CONTROL_IDLE_SECONDS` | `900` | Idle timeout of a panel session. |
| `CONTROL_MAX_SESSION_SECONDS` | `28800` | Absolute session length. |
| `CONTROL_STEPUP_SECONDS` | `300` | How long one step-up code covers data changes. |
| `CONTROL_GOOGLE_MAX_AGE` | `0` (off) | Seconds; if set, require a Google sign-in this recent. Google often keeps an older sign-in, so turning it on can refuse the owner. |
| `CONTROL_MAX_FAILURES` | `5` | Failed attempts before lockout. |
| `CONTROL_LOCKOUT_SECONDS` | `1800` | Lockout length. |
| `CONTROL_LOGIN_ALERTS` | `True` | Email both owners on every panel sign-in. |
| `DJANGO_ADMIN_ENABLED` | `False` | Re-enables the stock `/admin/`. Keep it off. |

The IP allowlist and the lockout use the real client IP, which in production needs `TRUST_REVERSE_PROXY=True`
and `TRUSTED_PROXY_HOPS=2` (host nginx plus container nginx). Without them every request looks like it comes
from the proxy.

## 7. What stays in `.env` only

These values cannot be changed from the panel. The panel shows them read-only (or not at all) because the app
needs them before it can read its own database, or because changing them from the web would be unsafe:

- `SECRET_KEY` (also decides the default panel URL)
- `FERNET_KEY` / `FERNET_KEYS` (they encrypt the API keys the panel stores; losing them makes stored keys
  unreadable)
- `DATABASE_URL`, `REDIS_URL`
- `ALLOWED_HOSTS`, `CSRF_TRUSTED_ORIGINS`
- `DEBUG`, every `CONTROL_*` value and `DJANGO_ADMIN_ENABLED`

A second group is also `.env`-only because Django or Celery bakes it in at start (time zone, cache backend,
Celery rate and time limits, the daily insights and snapshot-prune schedule, cookie and SSL flags,
`TRUST_REVERSE_PROXY`). The Settings page lists both groups read-only; change them in `.env` and redeploy.

Email for sign-in alerts uses the normal `EMAIL_*` settings (`EMAIL_HOST`, `EMAIL_PORT`, `EMAIL_HOST_USER`,
`EMAIL_HOST_PASSWORD`, `EMAIL_USE_TLS`, `DEFAULT_FROM_EMAIL`). If they are not set, alerts silently do not send;
sign-in still works.

## 8. Panel overrides versus `.env`

For every setting the panel can edit (API keys, plan limits, feature switches and the like):

1. A value saved in the panel wins over `.env`. Secrets are stored encrypted in the database.
2. If the panel has no value for a setting, the `.env` value is used, exactly as before the panel existed.
3. To go back to the `.env` value, use **Reset to .env value** on that setting in the panel's Settings page. The
   override is deleted and the `.env` value takes effect again.

Changes saved in the panel reach the web app (next request) and the Celery workers (next task) without a
redeploy. The exception is settings the panel marks as read at startup (the security HTTP headers, such as HSTS): run
`dc restart web` after changing one. Editing `.env`
still needs the container recreate from section 6.

## 9. Google sign-in setup

The panel signs in through the same Google OAuth client and the same redirect URI the public site already uses
for "Sign up with Google" (`/signup/google/callback/`). **No change in Google Cloud Console is needed.** It only
needs `GOOGLE_OAUTH_CLIENT_ID`, `GOOGLE_OAUTH_CLIENT_SECRET` and `GOOGLE_OAUTH_REDIRECT_URI` to be set, which
production already has. If they are missing, the panel sign-in page reports that Google sign-in is not
configured.

## 10. After a deploy

`deploy/prod/update_on_vps.sh` already backs up the database, runs migrations and `collectstatic`, and restarts
web, both workers and beat, so the panel's database tables, styles and settings reach every process. After the
first deploy that includes the panel:

1. `dc exec web python manage.py control_url` and open the URL.
2. Sign in with each owner account and set up the authenticator; store the backup codes.
3. Check that the sign-in alert email arrived.
4. Confirm `https://postzyo.com/admin/` answers 404.

Backups made by `deploy/prod/backup.sh` include the panel's data (settings, grants, audit log, authenticator
secrets). The stored API keys in a backup can only be read with the same `FERNET_KEY`, so keep a copy of the
`.env` somewhere safe and separate from the backups.
