#!/usr/bin/env bash
# Install prime-voice: the local voice gateway for Prime Agent.
#
#   ./install.sh                     # install to ~/AI/prime-voice, download models
#   ./install.sh --skip-models       # code only (models already present)
#   ./install.sh --service           # also install + enable the systemd user unit
#   PREFIX=/opt/prime-voice ./install.sh
#
# Safe to re-run: an existing config.json is never overwritten.
set -euo pipefail

HERE="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
PREFIX="${PREFIX:-$HOME/AI/prime-voice}"
PY="${PRIME_VOICE_PYTHON:-$HOME/miniconda3/envs/hermes/bin/python}"
SKIP_MODELS=0
INSTALL_SERVICE=0
FORCE_SOURCE=""

while [[ $# -gt 0 ]]; do
  case "$1" in
    --prefix) PREFIX="$2"; shift 2 ;;
    --python) PY="$2"; shift 2 ;;
    --source) FORCE_SOURCE="$2"; shift 2 ;;
    --skip-models) SKIP_MODELS=1; shift ;;
    --service) INSTALL_SERVICE=1; shift ;;
    -h|--help) sed -n '2,12p' "$0"; exit 0 ;;
    *) echo "unknown option: $1" >&2; exit 2 ;;
  esac
done

say() { printf '\n\033[1m== %s\033[0m\n' "$*"; }
warn() { printf '  ! %s\n' "$*" >&2; }

say "1/6 prerequisites"
for bin in arecord parecord paplay; do
  command -v "$bin" >/dev/null || warn "missing $bin (alsa-utils / pulseaudio-utils)"
done
command -v prime-agent >/dev/null || warn "prime-agent not on PATH (agent.provider/model must exist in ~/.prime/agent/models.json)"
[[ -x "$PY" ]] || { echo "python not found: $PY (use --python)" >&2; exit 1; }
echo "  python: $PY"

say "2/6 python dependencies"
"$PY" - <<'EOF'
import importlib, subprocess, sys
missing = [m for m in ("sherpa_onnx", "numpy", "soundfile", "scipy")
           if importlib.util.find_spec(m) is None]
if missing:
    print("  installing:", " ".join(missing))
    subprocess.check_call([sys.executable, "-m", "pip", "install", "--quiet", *missing])
else:
    print("  all present (sherpa-onnx, numpy, soundfile, scipy)")
EOF

say "2b/6 hush denoiser (optional)"
HUSH=""
for c in "$HOME/hermes_files/hermes-persian-stt/models/hush_cpp/build/hush_enhance_onnx" \
         "$HOME/hermes_files/hush_cpp/build/hush_enhance_onnx" \
         "$HOME/Basir/SpeakerSeparation/Hush/hush_cpp/build/hush_enhance_onnx" \
         /usr/local/bin/hush_enhance_onnx; do
  [[ -x "$c" ]] && HUSH="$c" && break
done
if [[ -n "$HUSH" ]]; then echo "  found: $HUSH"
else warn "not found; transcription still works, just without denoising (see references/models.md)"; fi

say "3/6 code -> $PREFIX"
mkdir -p "$PREFIX"/{logs,cache/tts,work/.sessions,models}
cp -r "$HERE/prime_voice" "$PREFIX/"
cp "$HERE/tests" "$PREFIX/" 2>/dev/null || true
cp "$HERE/plugin.yaml" "$HERE/config.schema.json" "$PREFIX/"
install -m 0755 "$HERE/detect_source.py" "$PREFIX/detect_source.py"
install -m 0755 "$HERE/run.sh" "$PREFIX/run.sh" 2>/dev/null || true
find "$PREFIX" -type d -name __pycache__ -prune -exec rm -rf {} + 2>/dev/null || true
# stale modules from an older install would shadow the new ones
find "$PREFIX/prime_voice" -name '*.pyc' -delete 2>/dev/null || true
echo "  copied $(find "$PREFIX/prime_voice" -name '*.py' | wc -l) modules"

if [[ $SKIP_MODELS -eq 0 ]]; then
  say "4/6 ASR models (Shenava-Koochik, ~270 MB)"
  "$HERE/download-models.sh" --prefix "$PREFIX"
else
  say "4/6 ASR models skipped"
fi

say "5/6 configuration"
if [[ -n "$FORCE_SOURCE" ]]; then
  SOURCE="$FORCE_SOURCE"
else
  SOURCE="$("$PY" "$HERE/detect_source.py" 2>/dev/null || echo pulse:default)"
  echo "  detected source: $SOURCE"
  echo "  ($("$PY" "$HERE/detect_source.py" --why 2>/dev/null | cut -f2))"
fi

TTS_CMD=""
for cand in "$HOME/Basir/TTS/ChatterboxFA/chatterbox-fa" /opt/ChatterboxFA/chatterbox-fa; do
  [[ -x "$cand" ]] && TTS_CMD="$cand" && break
done
[[ -z "$TTS_CMD" ]] && warn "Chatterbox FA CLI not found; set tts.command manually (see the chatterbox-fa-tts skill)"

if [[ -f "$PREFIX/config.json" ]]; then
  echo "  keeping existing $PREFIX/config.json (not overwritten)"
else
  "$PY" - "$HERE/config.template.json" "$PREFIX/config.json" "$PREFIX" "$SOURCE" "${TTS_CMD:-/path/to/chatterbox-fa}" <<'EOF'
import json, sys
tpl, out, prefix, source, tts = sys.argv[1:6]
raw = open(tpl, encoding="utf-8").read()
raw = raw.replace("__PREFIX__", prefix).replace("__SOURCE__", source).replace("__TTS_CMD__", tts)
data = json.loads(raw)
with open(out, "w", encoding="utf-8") as f:
    json.dump(data, f, ensure_ascii=False, indent=2)
print("  wrote", out)
EOF
fi

say "6/6 self test"
WAV="$PREFIX/models/shenava-streaming/test_wavs/1.wav"
if [[ -f "$WAV" ]]; then
  ( cd "$PREFIX" && ./run.sh test-asr "$WAV" 2>&1 | tail -2 )
else
  warn "no test wav; run: $PREFIX/run.sh test-asr <file.wav>"
fi

if [[ $INSTALL_SERVICE -eq 1 ]]; then
  say "systemd user unit"
  mkdir -p "$HOME/.config/systemd/user"
  sed "s#__PREFIX__#$PREFIX#g; s#__PYTHON__#$PY#g" \
    "$HERE/systemd/prime-voice.service" > "$HOME/.config/systemd/user/prime-voice.service"
  systemctl --user daemon-reload
  systemctl --user enable --now prime-voice.service
  echo "  enabled; logs: journalctl --user -u prime-voice -f"
fi

cat <<EOF

Installed to $PREFIX

  $PREFIX/run.sh run              # start listening (Ctrl-C to stop)
  $PREFIX/run.sh calibrate        # is the mic muted? what is the noise floor?
  $PREFIX/run.sh simulate x.wav   # end-to-end test without speaking
  $PREFIX/run.sh test-agent "سلام"

Press the microphone's mute button when you finish a sentence; that silence is
what sends the transcript to Prime Agent.
EOF
