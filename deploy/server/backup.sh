#!/bin/bash
# Daily backup: the database and the project's settings, encrypted, to Oracle Object Storage.
#   deploy/server/backup.sh
# BACKUP_REMOTE is an rclone "crypt" remote: Oracle sees only encrypted files.
# To get everything back on a new server: deploy/server/restore.sh
set -euo pipefail

BACKUP_REMOTE="${BACKUP_REMOTE:-jusoor-backup:}"
KEEP_DAYS="${KEEP_DAYS:-14}"
KEEP_LOCAL="${KEEP_LOCAL:-2}"
LOCAL_DIR="${LOCAL_DIR:-/var/backups/jusoor}"
PROJECT_DIR="${PROJECT_DIR:-/srv/jusoor}"

STAMP=$(date -u +%Y-%m-%d_%H%M%S)
WORK="$LOCAL_DIR/$STAMP"
umask 077
mkdir -p "$WORK"
cd "$PROJECT_DIR"

# A backup that stopped half way must not look like a good one.
trap 'echo "Backup FAILED at $(date -u)"; rm -rf "$WORK"' ERR

compose() {
  docker compose -f deploy/docker-compose.yml "$@"
}

echo "Backup $STAMP"
compose exec -T postgres pg_dump -U jusoor -d jusoor -Fc -Z 6 > "$WORK/jusoor.dump"

# pg_restore reads the whole list only when the file is complete.
compose exec -T postgres pg_restore --list < "$WORK/jusoor.dump" > "$WORK/jusoor.dump.list"
TABLES=$(grep -c "TABLE DATA" "$WORK/jusoor.dump.list")
if [ "$TABLES" -lt 10 ]; then
  echo "Only $TABLES tables in the dump"
  false
fi

git rev-parse HEAD > "$WORK/commit.txt"
crontab -l > "$WORK/crontab.txt" 2> /dev/null || true

# Settings that are not in git: keys, the collector's own files.
tar -czf "$WORK/config.tar.gz" --ignore-failed-read \
  deploy/.env \
  $(ls -d .env agents/collector/.env agents/collector/sources.agent.yaml deploy/server/Caddyfile 2> /dev/null)

(cd "$WORK" && sha256sum jusoor.dump config.tar.gz commit.txt > SHA256SUMS)

rclone copy "$WORK" "${BACKUP_REMOTE}daily/$STAMP" --retries 5
# Reads the files back from the storage and compares them.
rclone check "$WORK" "${BACKUP_REMOTE}daily/$STAMP" --download

# Old copies go only after today's copy is safe.
rclone delete "${BACKUP_REMOTE}daily" --min-age "${KEEP_DAYS}d"
rclone rmdirs "${BACKUP_REMOTE}daily" --leave-root
ls -1d "$LOCAL_DIR"/20* | sort | head -n "-$KEEP_LOCAL" | xargs -r rm -rf

echo "Backup $STAMP done: $TABLES tables, $(du -sh "$WORK" | cut -f1)"
