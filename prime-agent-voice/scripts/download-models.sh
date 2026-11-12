#!/usr/bin/env bash
# Download the sherpa-onnx Shenava-Koochik models used by prime-voice.
#
#   ./download-models.sh                 # into ~/AI/prime-voice/models
#   ./download-models.sh --prefix DIR
#   ./download-models.sh --tts           # also fetch the Chatterbox GGUFs
set -euo pipefail

PREFIX="${PREFIX:-$HOME/AI/prime-voice}"
WITH_TTS=0
while [[ $# -gt 0 ]]; do
  case "$1" in
    --prefix) PREFIX="$2"; shift 2 ;;
    --tts) WITH_TTS=1; shift ;;
    -h|--help) sed -n '2,8p' "$0"; exit 0 ;;
    *) echo "unknown option: $1" >&2; exit 2 ;;
  esac
done

HF="${HF_BIN:-}"
if [[ -z "$HF" ]]; then
  for cand in hf "$HOME/.hermes/hermes-agent/venv/bin/hf" huggingface-cli; do
    if command -v "$cand" >/dev/null 2>&1 || [[ -x "$cand" ]]; then HF="$cand"; break; fi
  done
fi
[[ -z "$HF" ]] && { echo "hf CLI not found: pip install -U huggingface_hub" >&2; exit 1; }

STREAM_REPO="mah92/sherpa-onnx-nemo-ctc-fa-shenava-koochik-v1.0-streaming-int8-2026-06-26"
OFFLINE_REPO="mah92/sherpa-onnx-nemo-ctc-fa-shenava-koochik-v1.0-non-streaming-int8-2026-06-26"

fetch() {  # repo dir patterns...
  local repo="$1" dir="$2"; shift 2
  if [[ -f "$dir/model.int8.onnx" && -f "$dir/tokens.txt" ]]; then
    echo "  $dir already complete"
    return 0
  fi
  mkdir -p "$dir"
  echo "  $repo -> $dir"
  "$HF" download "$repo" --local-dir "$dir" "$@" >/dev/null
}

mkdir -p "$PREFIX/models"
echo "ASR models:"
fetch "$STREAM_REPO"  "$PREFIX/models/shenava-streaming" model.int8.onnx tokens.txt test_wavs/1.wav test_wavs/0.wav README.md
fetch "$OFFLINE_REPO" "$PREFIX/models/shenava-offline"   model.int8.onnx tokens.txt README.md

if [[ $WITH_TTS -eq 1 ]]; then
  echo "TTS models (Chatterbox FA, GGUF):"
  TTS_DIR="${TTS_DIR:-$HOME/Basir/TTS/ChatterboxFA/models}"
  mkdir -p "$TTS_DIR"
  [[ -f "$TTS_DIR/t3-fa-q4k.gguf" ]] || \
    "$HF" download mah92/Chatterbox-FA-T3-Q4_K-GGUF --local-dir "$TTS_DIR" chatterbox-t3-fa-q4k.gguf >/dev/null

  if [[ ! -f "$TTS_DIR/chatterbox-s3gen-q8_0.gguf" ]]; then
    "$HF" download Xenna/chatterbox-s3gen-GGUF --local-dir "$TTS_DIR" chatterbox-v3-s3gen-q8_0.gguf >/dev/null
    mv -f "$TTS_DIR/chatterbox-v3-s3gen-q8_0.gguf" "$TTS_DIR/chatterbox-s3gen-q8_0.gguf"
  fi
  [[ -f "$TTS_DIR/t3-fa-q4k.gguf" ]] || { echo "expected t3-fa-q4k.gguf; rename the downloaded file to it" >&2; }
  echo "  models in $TTS_DIR (engine build: see the chatterbox-fa-tts skill)"
fi

echo
ls -lh "$PREFIX/models"/shenava-*/model.int8.onnx
