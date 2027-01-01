#!/bin/bash
# Puts one commit of the main branch live on the server.
#   deploy/server/deploy.sh <commit>
# GitHub Actions calls it over SSH after the tests pass. When the website does not answer, the last version comes back.
# The database is not rolled back: setup only adds to the schema.
set -euo pipefail

# With a forced SSH command, what the caller asked for is in SSH_ORIGINAL_COMMAND.
COMMIT="${1:-${SSH_ORIGINAL_COMMAND:-}}"
if ! [[ "$COMMIT" =~ ^[0-9a-f]{40}$ ]]; then
  echo "Give a full commit id."
  exit 1
fi

cd /srv/jusoor

# One deploy at a time.
exec 9> /tmp/jusoor-deploy.lock
if ! flock -w 900 9; then
  echo "Another deploy is still running."
  exit 1
fi

# Each step runs only when the one before it worked (bash ignores "set -e" inside an "if").
start_version() {
  git checkout --quiet --force --detach "$1" \
    && docker compose -f deploy/docker-compose.yml build --quiet \
    && docker compose -f deploy/docker-compose.yml run --rm setup \
    && docker compose -f deploy/docker-compose.yml up -d $SERVICES \
    && restart_code
}

# The code is mounted, not copied into the image: running services read it only after a restart.
restart_code() {
  docker compose -f deploy/docker-compose.yml restart $(echo "$SERVICES" | grep -v -E '^(postgres|searxng)$')
}

website_answers() {
  for try in $(seq 1 30); do
    if curl -fs --max-time 3 http://127.0.0.1:8000/health/live > /dev/null; then
      return 0
    fi
    sleep 3
  done
  return 1
}

git fetch --quiet origin main
if ! git merge-base --is-ancestor "$COMMIT" origin/main; then
  echo "$COMMIT is not on the main branch."
  exit 1
fi

PREVIOUS=$(git rev-parse HEAD)
# What runs now is updated. A service that never ran is not in that list, so the ones in ALWAYS are started too: the signal
# collector was missing for its first days. Any other new service: docker compose -f deploy/docker-compose.yml up -d <service>
ALWAYS="signal-collector judge"
SERVICES=$( (docker compose -f deploy/docker-compose.yml ps --services --status running; echo "$ALWAYS" | tr ' ' '\n') | sort -u)
echo "Deploying $COMMIT (now: $PREVIOUS)"

if start_version "$COMMIT" && website_answers; then
  echo "Live: $COMMIT"
  docker image prune -f > /dev/null
  # Every build leaves about 2.5 GB: 16 GB after a few days, on a disk of 48 GB. The newest 5 GB keep builds fast.
  docker builder prune -f --max-used-space 5GB > /dev/null || echo "The build cache was not cleaned."
  exit 0
fi

echo "The new version does not answer. Going back to $PREVIOUS"
if start_version "$PREVIOUS" && website_answers; then
  echo "Back on $PREVIOUS"
else
  echo "The old version does not answer either: look at the server."
fi
exit 1
