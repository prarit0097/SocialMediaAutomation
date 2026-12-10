# Postzyo (Django + Celery)

Django-based internal admin app to connect Facebook + Instagram accounts, schedule posts, and view insights from one dashboard.

## Related project overview

Read the [Postzyo engineering overview](https://praritsidana.com/projects/postzyo) for the publishing workflow, background jobs and AI insight architecture. More work by [Prarit Sidana](https://praritsidana.com/) is available in his portfolio.

## What this app includes
- Meta OAuth connect flow for Facebook Pages + linked Instagram Business accounts
- Connected accounts listing API and dashboard table
- Post scheduling API and dashboard form
- Celery worker + beat for automatic scheduled publishing
- Daily automated heavy insights snapshot refresh for all connected profiles
- Profile-wise AI insights generation from stored snapshots (OpenAI)
- Insights API with snapshot caching and refresh throttling
- Single-admin auth using Django sessions
- Encrypted token storage at rest using Fernet-backed model field
- Owner-only control panel (Google sign-in + authenticator code) for settings, keys, users, grants, pages and operations; the stock `/admin/` is off. See [docs/control-panel-operations.md](docs/control-panel-operations.md)

## Stack
- Django 5.2 LTS
- PostgreSQL
- Celery + Redis + Celery Beat
- Django templates + lightweight JavaScript
- Gunicorn + Nginx deployment via Docker Compose

## Project layout
- `social_automation/` project settings + celery app
- `accounts/` login/logout
- `integrations/` Meta OAuth + connected accounts
- `publishing/` scheduled posts + Celery publishing tasks
- `analytics/` insights snapshot + rate-limited refresh
- `dashboard/` template pages
- `core/` constants, exceptions, encrypted field, Meta client

## 1) Prerequisites
- Python 3.12 (the Docker image uses 3.12; 3.10+ works locally)
- PostgreSQL
- Redis
- Meta developer app with required permissions

## 2) Setup
```bash
python -m venv .venv
. .venv/Scripts/activate   # Windows PowerShell: .\.venv\Scripts\Activate.ps1
pip install -r requirements.txt
copy .env.example .env
```

Update `.env` values:
- `SECRET_KEY`
- `DATABASE_URL`
- `REDIS_URL`
- `CELERY_TIMEZONE` (default: `Asia/Kolkata` for 5:00 AM daily insights automation)
- `META_APP_ID`
- `META_APP_SECRET`
- `META_REDIRECT_URI` (default: `http://localhost:8000/auth/meta/callback`)
- `FERNET_KEY` (optional locally; **required in production** — the app refuses to boot with `DEBUG=False` and no `FERNET_KEY`/`FERNET_KEYS`)
- optional automation tuning:
  - `DAILY_INSIGHTS_ENABLED=True`
  - `DAILY_INSIGHTS_SCHEDULE_HOUR=5`
  - `DAILY_INSIGHTS_SCHEDULE_MINUTE=0`
- `DAILY_INSIGHTS_POST_LIMIT=100`
- `DAILY_INSIGHTS_POST_STATS_LIMIT=15` (one Meta Graph call per post per account — the dominant quota driver; raise only if you need deeper post history and have quota headroom)
- `OPENAI_API_KEY` (required for AI Insights page)
- `OPENAI_MODEL` (default: `gpt-4o-mini`)
- `OPENAI_TIMEOUT_SECONDS` (default: `45`)
- production security (with `DEBUG=False` the app refuses to boot unless the secure-cookie settings are on):
  - `SESSION_COOKIE_SECURE=True` (mandatory in production)
  - `CSRF_COOKIE_SECURE=True` (mandatory in production)
  - `TRUST_REVERSE_PROXY=True` (required behind the nginx TLS proxy)
  - `SECURE_SSL_REDIRECT=True` (only together with `TRUST_REVERSE_PROXY=True`, otherwise boot fails to prevent a redirect loop)
  - `CACHE_BACKEND=redis` (mandatory in production)
  - `SESSION_COOKIE_AGE=2592000` (30 days persistent login)
  - `SESSION_EXPIRE_AT_BROWSER_CLOSE=False`
  - `SESSION_SAVE_EVERY_REQUEST=True`
  - `SESSION_COOKIE_HTTPONLY=True`
  - `SESSION_COOKIE_SAMESITE=Lax`
  - `CSRF_COOKIE_SAMESITE=Lax`
  - `SECURE_HSTS_SECONDS=31536000`
  - `SECURE_HSTS_INCLUDE_SUBDOMAINS=True`
  - `SECURE_HSTS_PRELOAD=True`
  - `SECURE_REFERRER_POLICY=same-origin`
  - `SECURE_CROSS_ORIGIN_OPENER_POLICY=same-origin`
  - `SECURE_CROSS_ORIGIN_RESOURCE_POLICY=same-origin`

## 3) Database and admin user
```bash
python manage.py migrate
python manage.py createsuperuser
```

## 4) Run (local)
Terminal 1:
```bash
python manage.py runserver
```

On Windows the default prefork pool does not work; add `--pool=threads` (or `--pool=solo`) to the
worker commands, as `start_celery_cluster.ps1` does. Note the threads pool does not enforce
Celery task time limits.

Terminal 2:
```bash
celery -A social_automation worker -l info -Q publish -n publish@%h
```

Terminal 3:
```bash
celery -A social_automation worker -l info -Q insights -n insights@%h
```

Terminal 4:
```bash
celery -A social_automation beat -l info
```

Open:
- Login: `http://127.0.0.1:8000/login/`
- Dashboard: `http://127.0.0.1:8000/dashboard/`

## 5) Meta app configuration
Required scopes:
- `pages_show_list`
- `pages_read_engagement`
- `pages_manage_posts`
- `read_insights`
- `instagram_basic`
- `instagram_content_publish`
- `instagram_manage_insights`

Important:
- Instagram publish requires `media_url` (publicly accessible image URL)
- Your IG account must be Professional and linked to FB Page

## 6) Core endpoints
Auth / Integration:
- `GET /auth/meta/start` -> returns `{ auth_url }`
- `GET /auth/meta/callback` -> exchanges code, syncs accounts, redirects to dashboard

APIs (authenticated):
- `GET /api/accounts/`
- `POST /api/posts/schedule/`
- `GET /api/posts/scheduled/`
- `GET /api/insights/<account_id>/`
- `GET /api/insights/<account_id>/?refresh=1` (rate-limited)
- `POST /api/ai-insights/<account_id>/` (profile-wise AI report)

Sample schedule payload:
```json
{
  "account_id": 1,
  "platform": "facebook",
  "message": "Hello from Django scheduler",
  "scheduled_for": "2026-03-10T15:30:00Z"
}
```

Instagram example needs `media_url`.

## 7) Celery behavior
- Beat triggers `publishing.tasks.process_due_posts` every minute
- Beat triggers `analytics.tasks.queue_daily_heavy_insight_refresh` every day at `05:00` in `CELERY_TIMEZONE`
- Due posts move from `pending` to `processing`
- Per-post task publishes to Meta Graph
- Daily heavy insights refresh queues one task per connected account, stores fresh `InsightSnapshot` rows, and lets the dashboard use the latest cached snapshot by default
- Status transitions:
  - `pending -> processing -> published`
  - `processing -> failed` on final error
- Retry policy for transient errors:
  - exponential backoff
  - max 3 retries

## 8) Token health check command
```bash
python manage.py check_meta_tokens
```

## 9) Docker deployment
```bash
docker compose up --build
```

Services:
- web (Gunicorn)
- worker (Celery)
- beat (Celery Beat)
- db (PostgreSQL)
- redis
- nginx

### Production on VPS (recommended for KVM4+)
Use the production compose file that keeps app services internal and exposes only one local app port for host Nginx:

```bash
docker compose -f deploy/prod/docker-compose.prod.yml up -d --build
```

The production compose file now pins the project name to `postzyo`, so direct commands target the same live container set (`postzyo-web-1`, `postzyo-worker-1`, etc.).

Quick one-time VPS bootstrap (Ubuntu, root):

```bash
mkdir -p /opt/apps
cd /opt/apps
git clone https://github.com/prarit0097/SocialMediaAutomation.git postzyo
cd postzyo
bash deploy/prod/install_on_vps.sh postzyo.com
```

Routine update after new commits:

```bash
bash deploy/prod/update_on_vps.sh
```

The update script records the current commit, builds the new image, runs `deploy/prod/backup.sh`
(skip with `SKIP_BACKUP=1`), stops web/workers, migrates, collects static, starts everything and
polls `http://127.0.0.1:${APP_INTERNAL_PORT}/login/`. If any step fails it checks out the previous
commit (detached HEAD), rebuilds and restarts; migrations are not reverted, so restore the latest
dump if the old code cannot run on the new schema.

Backups (Postgres `pg_dump -Fc` + media tarball into `/var/backups/postzyo`, 14-day retention):

```bash
bash deploy/prod/backup.sh
# nightly: /etc/cron.d/postzyo-backup
# 15 3 * * * root bash /opt/apps/postzyo/deploy/prod/backup.sh >> /var/log/postzyo-backup.log 2>&1
```

Copy the backup directory offsite (rclone/rsync); see the header of `backup.sh`.

The installer only manages the host Nginx site while it matches a rendered template. After a template
change in `deploy/nginx/render_host_proxy.sh`, apply it by hand:

```bash
bash deploy/nginx/render_host_proxy.sh production postzyo.com 18010 > /tmp/postzyo.conf
cp /etc/nginx/sites-available/postzyo /root/postzyo.conf.bak
install -m 0644 /tmp/postzyo.conf /etc/nginx/sites-available/postzyo
nginx -t && systemctl reload nginx || cp /root/postzyo.conf.bak /etc/nginx/sites-available/postzyo
```

## 10) Notes
- For production, complete Meta App Review for required permissions.
- Keep `DEBUG=False` and strong secrets in production.
- Owner control panel: print its URL with `python manage.py control_url`; setup, recovery and `.env` options are in [docs/control-panel-operations.md](docs/control-panel-operations.md).

## 11) Codex MCP helpers
This repo now includes project-local MCP launchers and custom monitoring servers under `mcp_servers/`.

Included MCPs:
- `social-filesystem` for project files and temporary local logs
- `social-playwright` for browser-based Accounts / Scheduler / Insights validation
- `social-redis-celery` for Redis queue, Celery worker, daily-heavy refresh, and publishing pipeline monitoring
- `social-meta-insights` for cached snapshot summaries, stale profile detection, posting-gap detection, and FB vs IG comparison

Register them in the local Codex config with:

```powershell
powershell -ExecutionPolicy Bypass -File .\mcp_servers\setup_codex_mcp.ps1
```

