#!/usr/bin/env bash
# Run the Bale <-> Prime Agent bridge in the foreground.
# The bot token comes from .env (mode 600), never from this script.
set -uo pipefail
DIR="$(cd "$(dirname "$0")" && pwd)"
cd "$DIR"

if [[ ! -f .env ]]; then
  echo "missing $DIR/.env  (copy .env.example and fill BALE_TOKEN)" >&2
  exit 1
fi
chmod 600 .env 2>/dev/null || true
set -a
# shellcheck disable=SC1091
. ./.env
set +a

export PA_WORKDIR="${PA_WORKDIR:-$HOME/AI/prime-work}"
export PA_BIN="${PA_BIN:-$HOME/.local/bin/prime-agent}"
export PA_PROVIDER="${PA_PROVIDER:-lfm3}"
export PA_MODEL="${PA_MODEL:-lfm3-1.7b}"
export PA_HEALTH="${PA_HEALTH:-http://127.0.0.1:1250/health}"

exec "${PA_PYTHON:-python3}" "$DIR/bridge.py"
