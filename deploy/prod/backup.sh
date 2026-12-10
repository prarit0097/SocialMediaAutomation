#!/usr/bin/env bash
# Postzyo production backup: PostgreSQL dump (pg_dump -Fc) + media volume tarball.
#
# Usage (from anywhere, as root on the VPS):
#   bash /opt/apps/postzyo/deploy/prod/backup.sh
#
# Env overrides:
#   APP_DIR=/opt/apps/postzyo  BACKUP_DIR=/var/backups/postzyo  BACKUP_KEEP_DAYS=14
#
# Nightly cron (03:15 server time), e.g. in /etc/cron.d/postzyo-backup:
#   15 3 * * * root bash /opt/apps/postzyo/deploy/prod/backup.sh >> /var/log/postzyo-backup.log 2>&1
#
# Backups on the same disk do not survive a lost VPS. Copy them offsite after each run, e.g.:
#   rclone copy /var/backups/postzyo remote:postzyo-backups --max-age 48h
#   rsync -a /var/backups/postzyo/ backup-user@backup-host:/srv/backups/postzyo/
#
# Restore (outline):
#   docker compose --env-file .env -f deploy/prod/docker-compose.prod.yml exec -T db \
#     sh -c 'pg_restore --clean --if-exists -U "$POSTGRES_USER" -d "$POSTGRES_DB"' < db-<stamp>.dump
#   docker run --rm -v postzyo_media_volume:/media -v "$BACKUP_DIR":/backup alpine \
#     tar -xzf /backup/media-<stamp>.tar.gz -C /media
set -euo pipefail

APP_DIR="${APP_DIR:-/opt/apps/postzyo}"
BACKUP_DIR="${BACKUP_DIR:-/var/backups/postzyo}"
BACKUP_KEEP_DAYS="${BACKUP_KEEP_DAYS:-14}"
COMPOSE_FILE="deploy/prod/docker-compose.prod.yml"
STAMP="$(date -u +%Y%m%dT%H%M%SZ)"

cd "${APP_DIR}"
# The compose file lives in deploy/prod, so point interpolation at the repo-root .env explicitly.
compose=(docker compose --env-file .env -f "${COMPOSE_FILE}")

trap 'echo "[ERROR] Backup failed (line ${LINENO}); partial files for ${STAMP} removed." >&2; rm -f "${BACKUP_DIR}/db-${STAMP}.dump" "${BACKUP_DIR}/media-${STAMP}.tar.gz"' ERR

umask 077
mkdir -p "${BACKUP_DIR}"

echo "[INFO] Dumping PostgreSQL to ${BACKUP_DIR}/db-${STAMP}.dump"
"${compose[@]}" exec -T db sh -c 'pg_dump -Fc -U "$POSTGRES_USER" -d "$POSTGRES_DB"' \
  > "${BACKUP_DIR}/db-${STAMP}.dump"
if [ ! -s "${BACKUP_DIR}/db-${STAMP}.dump" ]; then
  echo "[ERROR] Database dump is empty." >&2
  false
fi

media_container="$("${compose[@]}" ps -q web)"
if [ -z "${media_container}" ]; then
  echo "[ERROR] web container is not running; cannot read the media volume." >&2
  false
fi
echo "[INFO] Archiving media volume to ${BACKUP_DIR}/media-${STAMP}.tar.gz"
# Reuse the web image/volume mount so the named-volume prefix never has to be guessed.
docker run --rm --user 0:0 --volumes-from "${media_container}" -v "${BACKUP_DIR}:/backup" \
  --entrypoint tar "$(docker inspect --format '{{.Image}}' "${media_container}")" \
  -czf "/backup/media-${STAMP}.tar.gz" -C /app/media .

echo "[INFO] Removing backups older than ${BACKUP_KEEP_DAYS} days"
find "${BACKUP_DIR}" -maxdepth 1 -type f \( -name 'db-*.dump' -o -name 'media-*.tar.gz' \) \
  -mtime +"${BACKUP_KEEP_DAYS}" -delete

echo "[OK] Backup complete: db-${STAMP}.dump, media-${STAMP}.tar.gz in ${BACKUP_DIR}"
