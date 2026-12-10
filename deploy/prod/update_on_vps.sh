#!/usr/bin/env bash
set -euo pipefail

APP_DIR="${APP_DIR:-/opt/apps/postzyo}"
APP_INTERNAL_PORT="${APP_INTERNAL_PORT:-18010}"
DOMAIN="${POSTZYO_DOMAIN:-postzyo.com}"
STOP_TIMEOUT_SECONDS="${POSTZYO_STOP_TIMEOUT_SECONDS:-660}"
COMPOSE_FILE="deploy/prod/docker-compose.prod.yml"
export APP_INTERNAL_PORT

cd "${APP_DIR}"
# The compose file lives in deploy/prod; without --env-file, compose would look for
# deploy/prod/.env when interpolating ${POSTGRES_*} etc. Use the repo-root .env.
compose=(docker compose --env-file .env -f "${COMPOSE_FILE}")

PREV="$(git rev-parse HEAD)"
echo "[INFO] Current revision: ${PREV}"

# Back up DB + media first, while the old code and stack are untouched (SKIP_BACKUP=1 to bypass).
# The new backup.sh may not exist yet on the very first run of this version, so check.
if [ "${SKIP_BACKUP:-0}" != "1" ] && [ -f deploy/prod/backup.sh ]; then
  bash deploy/prod/backup.sh
fi

git pull --rebase
echo "[INFO] Updating to: $(git rev-parse HEAD)"

# Prepare the image before taking traffic offline.
"${compose[@]}" build

rollback() {
  local status=$?
  trap - ERR
  echo "" >&2
  echo "[ERROR] Update failed (exit ${status}). Rolling web + workers back to ${PREV}." >&2
  echo "[ERROR] Migrations that already ran are NOT reverted; if the old code cannot use" >&2
  echo "[ERROR] the new schema, restore the latest dump from ${BACKUP_DIR:-/var/backups/postzyo}." >&2
  git checkout --detach "${PREV}" \
    && "${compose[@]}" build \
    && "${compose[@]}" up -d \
    && echo "[WARN] Rolled back to ${PREV} (detached HEAD). Fix the issue, then 'git checkout main' and rerun." >&2 \
    || echo "[ERROR] Rollback also failed. Inspect: ${compose[*]} ps / logs" >&2
  exit "${status}"
}
trap rollback ERR

# Quiesce all writers, including legacy web dispatch and any drain worker, while the
# queue schema is migrated.
"${compose[@]}" --profile legacy-drain stop --timeout "${STOP_TIMEOUT_SECONDS}" web beat worker worker-insights worker-legacy
"${compose[@]}" run --rm --no-deps web python manage.py migrate --noinput
"${compose[@]}" run --rm --no-deps web python manage.py collectstatic --noinput

"${compose[@]}" up -d

# Health check: any non-5xx answer from Django through the container nginx counts as up.
healthy=false
for _ in {1..30}; do
  code="$(curl -s -o /dev/null -w '%{http_code}' -H "Host: ${DOMAIN}" -H 'X-Forwarded-Proto: https' \
    "http://127.0.0.1:${APP_INTERNAL_PORT}/login/" || true)"
  if [[ "${code}" =~ ^[234][0-9][0-9]$ ]]; then
    healthy=true
    break
  fi
  sleep 2
done
running="$("${compose[@]}" ps --status running --services)"
for svc in web worker worker-insights beat; do
  if ! grep -qx "${svc}" <<<"${running}"; then
    echo "[ERROR] Service ${svc} is not running." >&2
    healthy=false
  fi
done
if [ "${healthy}" != true ]; then
  echo "[ERROR] Health check failed (last HTTP status: ${code:-none})." >&2
  false
fi

trap - ERR
echo "[OK] Updated to $(git rev-parse HEAD)"
