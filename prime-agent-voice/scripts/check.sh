#!/usr/bin/env bash
# Diagnose a prime-voice installation stage by stage.
set -uo pipefail
PREFIX="${PREFIX:-$HOME/AI/prime-voice}"
PY="${PRIME_VOICE_PYTHON:-$HOME/miniconda3/envs/hermes/bin/python}"

ok()   { printf '  \033[32mok\033[0m   %s\n' "$*"; }
bad()  { printf '  \033[31mFAIL\033[0m %s\n' "$*"; }
info() { printf '  --   %s\n' "$*"; }

echo "== python & dependencies"
[[ -x "$PY" ]] && ok "python $PY" || bad "python missing ($PY)"
"$PY" - <<'EOF'
import importlib
for m in ("sherpa_onnx", "numpy", "soundfile", "scipy"):
    print(("  ok   " if importlib.util.find_spec(m) else "  FAIL ") + m)
EOF

echo "== audio backends"
for b in arecord parecord paplay; do
  command -v "$b" >/dev/null && ok "$b" || bad "$b missing"
done

echo "== capture devices"
"$PY" "$PREFIX/detect_source.py" --why 2>/dev/null || info "run: $PREFIX/run.sh devices"

echo "== models"
for d in shenava-streaming shenava-offline; do
  if [[ -f "$PREFIX/models/$d/model.int8.onnx" && -f "$PREFIX/models/$d/tokens.txt" ]]; then
    ok "$d ($(du -h "$PREFIX/models/$d/model.int8.onnx" | cut -f1))"
  else
    bad "$d missing -> scripts/download-models.sh --prefix $PREFIX"
  fi
done

echo "== hush denoiser (optional)"
HUSH="$("$PY" - <<'PY'
import os, sys
sys.path.insert(0, os.getcwd())
try:
    from prime_voice.denoise import default_binary
    print(default_binary())
except Exception as exc:
    print("")
PY
)"
[[ -n "$HUSH" ]] && ok "$HUSH" || bad "hush binary not found (voice loop runs without it)"

echo "== prime-agent"
command -v prime-agent >/dev/null && ok "$(command -v prime-agent)" || bad "prime-agent not on PATH"
[[ -f "$HOME/.prime/agent/models.json" ]] && ok "~/.prime/agent/models.json" || bad "no ~/.prime/agent/models.json"

echo "== tts"
TTS_CMD="$("$PY" -c "import json;print(json.load(open('$PREFIX/config.json'))['tts']['command'])" 2>/dev/null)"
if [[ -n "$TTS_CMD" && -x "$TTS_CMD" ]]; then ok "$TTS_CMD"; else bad "tts.command not executable: ${TTS_CMD:-unset}"; fi
command -v nvidia-smi >/dev/null && info "$(nvidia-smi --query-gpu=memory.used,memory.total --format=csv,noheader | head -1)"

echo "== process"
if pgrep -f "python -m prime_voice run" >/dev/null; then
  info "prime-voice is running (state is in logs/prime-voice.log)"
else
  info "not running -> $PREFIX/run.sh run"
fi

echo
echo "Microphone mute check:"
echo "  $PREFIX/run.sh calibrate   # 'source looks MUTED' means press the mute button"
