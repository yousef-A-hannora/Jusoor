#!/bin/bash
# Brings the database back from a backup in Oracle Object Storage.
#   deploy/server/restore.sh                      lists the backups
#   deploy/server/restore.sh <backup> --test      loads it into a second database, checks it and removes it
#   deploy/server/restore.sh <backup> --replace   replaces the live database (a copy of it is made first)
# From Google Drive, when Oracle is gone: BACKUP_REMOTE=jusoor-gdrive: deploy/server/restore.sh ...
# The settings of the backup are put in ./restored-config/ for a person to look at.
set -euo pipefail

BACKUP_REMOTE="${BACKUP_REMOTE:-jusoor-backup:}"
PROJECT_DIR="${PROJECT_DIR:-/srv/jusoor}"
cd "$PROJECT_DIR"
umask 077

compose() {
  docker compose -f deploy/docker-compose.yml "$@"
}
sql() {
  compose exec -T postgres psql -U jusoor -v ON_ERROR_STOP=1 -At "$@"
}

if [ $# -eq 0 ]; then
  rclone lsf "${BACKUP_REMOTE}daily" --dirs-only | sort
  exit 0
fi

NAME="${1%/}"
MODE="${2:-}"
if [ "$MODE" != "--test" ] && [ "$MODE" != "--replace" ]; then
  echo "Say --test or --replace."
  exit 1
fi

WORK=$(mktemp -d)
trap 'rm -rf "$WORK"' EXIT
rclone copy "${BACKUP_REMOTE}daily/$NAME" "$WORK"
(cd "$WORK" && sha256sum -c SHA256SUMS)

load_into() {
  sql -d postgres -c "DROP DATABASE IF EXISTS $1" -c "CREATE DATABASE $1"
  compose exec -T postgres pg_restore -U jusoor -d "$1" --no-owner --exit-on-error < "$WORK/jusoor.dump"
  echo "companies: $(sql -d "$1" -c 'SELECT count(*) FROM core.companies')"
  echo "users: $(sql -d "$1" -c 'SELECT count(*) FROM app.users')"
}

if [ "$MODE" = "--test" ]; then
  load_into jusoor_restore_test
  sql -d postgres -c "DROP DATABASE jusoor_restore_test"
  echo "Backup $NAME is good."
  exit 0
fi

mkdir -p restored-config
tar -xzf "$WORK/config.tar.gz" -C restored-config
echo "Settings are in $PROJECT_DIR/restored-config. The backup was made from commit $(cat "$WORK/commit.txt")."

load_into jusoor_new
# Everything that uses the database stops, and only that starts again.
SERVICES=$(compose ps --services --status running | grep -v -E '^(postgres|searxng)$' || true)
if [ -n "$SERVICES" ]; then
  compose stop $SERVICES
fi
OLD="jusoor_before_$(date -u +%Y%m%d%H%M%S)"
sql -d postgres -c "ALTER DATABASE jusoor RENAME TO $OLD" -c "ALTER DATABASE jusoor_new RENAME TO jusoor"
compose run --rm setup
if [ -n "$SERVICES" ]; then
  compose up -d $SERVICES
fi
echo "Restored. The old database is still there as $OLD."
