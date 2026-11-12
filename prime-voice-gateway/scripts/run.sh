#!/usr/bin/env bash
# Launcher for prime-voice (copied into $PREFIX by install.sh).
set -euo pipefail
DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
PY="${PRIME_VOICE_PYTHON:-/home/oem/miniconda3/envs/hermes/bin/python}"
export PYTHONPATH="$DIR:${PYTHONPATH:-}"
exec "$PY" -m prime_voice "$@"
