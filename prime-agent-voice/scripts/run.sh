#!/usr/bin/env bash
# Launcher for the voice gateway.
set -euo pipefail
DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
if [[ -n "${PRIME_VOICE_PYTHON:-}" ]]; then
  PY="$PRIME_VOICE_PYTHON"
elif [[ -x "$HOME/miniconda3/envs/hermes/bin/python" ]]; then
  PY="$HOME/miniconda3/envs/hermes/bin/python"
else
  PY="$(command -v python3)"
fi
export PYTHONPATH="$DIR:${PYTHONPATH:-}"
exec "$PY" -m prime_voice "$@"
