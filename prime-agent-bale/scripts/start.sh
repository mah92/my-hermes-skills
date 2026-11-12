#!/usr/bin/env bash
# Bring the stack up: the local model server (if configured) and the bridge.
set -uo pipefail
DIR="$(cd "$(dirname "$0")" && pwd)"

if [[ -f "$DIR/.env" ]]; then
  set -a; . "$DIR/.env"; set +a
fi

HEALTH="${PA_HEALTH:-}"
if [[ -n "$HEALTH" ]] && command -v curl >/dev/null 2>&1; then
  if ! curl -s -m 3 "$HEALTH" | grep -q '"ok"'; then
    echo "model server not answering on $HEALTH"
    if command -v lfm3 >/dev/null 2>&1; then
      lfm3 start || { echo "lfm3 start failed" >&2; exit 1; }
    else
      echo "start your model server yourself, or point PA_PROVIDER/PA_MODEL at a cloud provider" >&2
      exit 1
    fi
  fi
fi

exec "$DIR/run.sh"
