#!/usr/bin/env bash
# Install the Bale <-> Prime Agent bridge.
#
#   ./install.sh                # into ~/AI/prime-bale
#   ./install.sh --service      # also install + enable the systemd user unit
#   PREFIX=/opt/prime-bale ./install.sh
#
# The bot token is never written by this script; .env is created from
# .env.example with empty values and mode 600.
set -euo pipefail

HERE="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
PREFIX="${PREFIX:-$HOME/AI/prime-bale}"
WITH_SERVICE=0
while [[ $# -gt 0 ]]; do
  case "$1" in
    --prefix) PREFIX="$2"; shift 2 ;;
    --service) WITH_SERVICE=1; shift ;;
    -h|--help) sed -n '2,9p' "$0"; exit 0 ;;
    *) echo "unknown option: $1" >&2; exit 2 ;;
  esac
done

say() { printf '\n== %s\n' "$*"; }

say "1/3 prerequisites"
command -v python3 >/dev/null || { echo "python3 required" >&2; exit 1; }
command -v prime-agent >/dev/null || echo "  ! prime-agent not on PATH (set PA_BIN)"
[[ -f "$HOME/.prime/agent/models.json" ]] || echo "  ! ~/.prime/agent/models.json not found (provider/model must exist there)"

say "2/3 files -> $PREFIX"
mkdir -p "$PREFIX"
install -m 0755 "$HERE/bridge.py" "$PREFIX/bridge.py"
install -m 0755 "$HERE/run.sh"    "$PREFIX/run.sh"
install -m 0755 "$HERE/start.sh"  "$PREFIX/start.sh"
install -m 0644 "$HERE/models.json" "$PREFIX/models.json"
if [[ -f "$PREFIX/.env" ]]; then
  echo "  keeping existing $PREFIX/.env"
else
  install -m 0600 "$HERE/.env.example" "$PREFIX/.env"
  echo "  created $PREFIX/.env (mode 600) -- fill BALE_TOKEN and BALE_OWNER_ID"
fi

python3 - "$PREFIX" <<'EOF'
import json, os, sys
path = os.path.join(sys.argv[1], "models.json")
data = json.load(open(path, encoding="utf-8"))
print("  registry default:", data.get("default"),
      "| models:", ", ".join(m["id"] for m in data.get("models", [])))
EOF

say "3/3 checks"
python3 -m py_compile "$PREFIX/bridge.py" && echo "  bridge.py compiles"

if [[ $WITH_SERVICE -eq 1 ]]; then
  mkdir -p "$HOME/.config/systemd/user"
  sed "s#__PREFIX__#$PREFIX#g" "$HERE/systemd/prime-agent-bale.service" \
    > "$HOME/.config/systemd/user/prime-agent-bale.service"
  systemctl --user daemon-reload
  systemctl --user enable --now prime-agent-bale.service
  echo "  enabled; logs: journalctl --user -u prime-agent-bale -f"
fi

cat <<EOF

Installed to $PREFIX

  1. edit $PREFIX/.env      BALE_TOKEN=<token>  BALE_OWNER_ID=<your numeric id>
  2. $PREFIX/run.sh         foreground
     or: $PREFIX/start.sh   (also starts the local model server)

Commands in the chat: /help /new /model /status
EOF
