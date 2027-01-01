#!/bin/bash
# Daily backup: the database and the project's settings, encrypted, to Oracle Object Storage and to Google Drive.
#   deploy/server/backup.sh
# BACKUP_REMOTE and SECOND_REMOTE are rclone "crypt" remotes: Oracle and Google see only encrypted files. The second one is
# for the day the Oracle account is gone; a server that does not have it makes only the first copy.
# To get everything back on a new server: deploy/server/restore.sh
set -euo pipefail

BACKUP_REMOTE="${BACKUP_REMOTE:-jusoor-backup:}"
SECOND_REMOTE="${SECOND_REMOTE:-jusoor-gdrive:}"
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

# The backup itself is good now: from here a problem with one place removes nothing, and the other place still gets its copy.
trap - ERR

# Reads the files back from the storage and compares them. Old copies go only after today's copy is safe there.
send() {
  rclone copy "$WORK" "$1daily/$STAMP" --retries 5 \
    && rclone check "$WORK" "$1daily/$STAMP" --download \
    && rclone delete "$1daily" --min-age "${KEEP_DAYS}d" --drive-use-trash=false \
    && rclone rmdirs "$1daily" --leave-root
}

FAILED=""
send "$BACKUP_REMOTE" || FAILED="$BACKUP_REMOTE"
if grep -qxF "$SECOND_REMOTE" <<< "$(rclone listremotes)"; then
  send "$SECOND_REMOTE" || FAILED="$FAILED $SECOND_REMOTE"
else
  echo "No $SECOND_REMOTE on this server: this backup is only at Oracle"
fi

ls -1d "$LOCAL_DIR"/20* | sort | head -n "-$KEEP_LOCAL" | xargs -r rm -rf

if [ -n "$FAILED" ]; then
  echo "Backup FAILED for $FAILED at $(date -u). The copy on this server: $WORK"
  exit 1
fi
echo "Backup $STAMP done: $TABLES tables, $(du -sh "$WORK" | cut -f1)"
