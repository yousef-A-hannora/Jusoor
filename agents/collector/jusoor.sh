#!/usr/bin/env bash
# Run a harness command inside the Docker image (Linux/macOS/Git Bash).
#   ./jusoor.sh list
#   ./jusoor.sh run wuzzuf_jobs --max-pages 2
# Keys: put them in agents/collector/.env (one KEY=value per line). Never commit .env.
HERE="$(cd "$(dirname "$0")" && pwd)"
if command -v cygpath >/dev/null 2>&1; then HOST_DIR="$(cygpath -w "$HERE")"; else HOST_DIR="$HERE"; fi
ENV_ARGS=()
if [ -f "$HERE/.env" ]; then ENV_ARGS=(--env-file "$HOST_DIR/.env"); fi
MSYS_NO_PATHCONV=1 docker run --rm -i "${ENV_ARGS[@]}" -v "$HOST_DIR:/work" jusoor/harness:1.0 "$@"
