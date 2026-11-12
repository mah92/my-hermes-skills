# Models and dependencies

Everything below is what `scripts/install.sh` does; this file is the manual
version and the reference for versions.

## 1. ASR — Shenava-Koochik v1.0 (sherpa-onnx NeMo-CTC, int8)

Both models are needed: the streaming one produces live partials, the
non-streaming one produces the final transcript.

| role | HuggingFace repo | files | size |
|---|---|---|---|
| streaming (partials) | `mah92/sherpa-onnx-nemo-ctc-fa-shenava-koochik-v1.0-streaming-int8-2026-06-26` | `model.int8.onnx`, `tokens.txt` | ≈126 MiB |
| non-streaming (final) | `mah92/sherpa-onnx-nemo-ctc-fa-shenava-koochik-v1.0-non-streaming-int8-2026-06-26` | `model.int8.onnx`, `tokens.txt` | ≈126 MiB |

```bash
pip install -U huggingface_hub          # provides the `hf` CLI
PREFIX=~/AI/prime-voice
hf download mah92/sherpa-onnx-nemo-ctc-fa-shenava-koochik-v1.0-streaming-int8-2026-06-26 \
  --local-dir "$PREFIX/models/shenava-streaming" \
  model.int8.onnx tokens.txt test_wavs/0.wav test_wavs/1.wav README.md
hf download mah92/sherpa-onnx-nemo-ctc-fa-shenava-koochik-v1.0-non-streaming-int8-2026-06-26 \
  --local-dir "$PREFIX/models/shenava-offline" \
  model.int8.onnx tokens.txt README.md
```

Verify (offline recognizer, no mic needed):

```bash
cd "$PREFIX"
./run.sh test-asr models/shenava-streaming/test_wavs/1.wav
# expect: "و چنانچه به آن ها اعتماد شود"  (2.5 s audio, decode ~0.05 s)
```

The fp32 variants (`...-streaming-2026-06-26`, `...-non-streaming-2026-06-26`,
`model.onnx`) exist in the same account if int8 accuracy is ever insufficient;
they are ~4x larger and slower with marginal Persian WER gains.

Python side: `sherpa-onnx` (1.12.11 is what this box runs), `numpy`,
`soundfile`, `scipy` (resampling in file-replay mode). The install uses
`~/miniconda3/envs/hermes/bin/python`; any Python 3.10+ with those wheels works.

## 2. TTS — Chatterbox FA (GGUF, CUDA via CrispASR)

| part | HuggingFace repo | file | size |
|---|---|---|---|
| T3 Persian, q4_k | `mah92/Chatterbox-FA-T3-Q4_K-GGUF` | `chatterbox-t3-fa-q4k.gguf` → rename to `t3-fa-q4k.gguf` | ≈369 MiB |
| S3Gen, q8_0 | `Xenna/chatterbox-s3gen-GGUF` | `chatterbox-v3-s3gen-q8_0.gguf` → rename to `chatterbox-s3gen-q8_0.gguf` | ≈348 MiB |

```bash
TTS=~/Basir/TTS/ChatterboxFA/models
hf download mah92/Chatterbox-FA-T3-Q4_K-GGUF   --local-dir "$TTS" chatterbox-t3-fa-q4k.gguf
hf download Xenna/chatterbox-s3gen-GGUF        --local-dir "$TTS" chatterbox-v3-s3gen-q8_0.gguf
mv "$TTS/chatterbox-t3-fa-q4k.gguf"      "$TTS/t3-fa-q4k.gguf"
mv "$TTS/chatterbox-v3-s3gen-q8_0.gguf"  "$TTS/chatterbox-s3gen-q8_0.gguf"
```

The runtime is **CrispASR 0.8.50 with the CUDA backend** (verifies its ABI, but
the cpu-only public build lies in the log about "T3 → GPU" and runs at RTF ≈ 4.7).
The built tree is `~/Basir/TTS/ChatterboxFA/` (`chatterbox-fa`, `tts.py`,
`engine/`, `models/`). The engine is a local build, not a HF artifact — build or
copy it per the `chatterbox-fa-tts` skill and check:

```bash
LD_LIBRARY_PATH=~/Basir/TTS/ChatterboxFA/engine \
  ~/Basir/TTS/ChatterboxFA/engine/crispasr --version   # backends: cpu,cuda
```

If the engine is missing, the voice loop still transcribes and answers; only the
spoken reply fails (`tts.command` error), and the text answer is logged.

## 2b. Denoiser — Hush (optional, ONNX)

Meta's Hush speech enhancer, run as a tiny C++/ONNX binary before the final ASR
pass. Three models plus a config:

| file | size |
|---|---|
| `enc.onnx` | ~1.9 MiB |
| `erb_dec.onnx` | ~1.9 MiB |
| `df_dec.onnx` | ~5.4 MiB |
| `config.ini`, `version.txt` | small |

Source: `facebookresearch/hush` (reference) and `facebook/hush` (weights); the
C++ runner is `hush_cpp` (bundled in the `hermes-persian-stt` skill under
`models/hush_cpp/`). Build:

```bash
cd <hush_cpp>
mkdir -p build && cd build
cmake .. -DONNX_RUNTIME_LIB=/usr/local/lib/libonnxruntime.so \
         -DONNX_RUNTIME_INCLUDE=/usr/local/include/onnxruntime
make -j"$(nproc)"
./hush_enhance_onnx ../test_audios/sample_00006_raw.wav /tmp/out.wav; echo $?
```

Prerequisite: ONNX Runtime (`ldconfig -p | grep libonnxruntime`) plus the C++
headers. Set `HUSH_BIN` or `denoise.binary` if the build lives elsewhere. Hush is
required by default: with a missing binary the voice loop exits at startup
(`[fatal] hush denoiser is required but not usable`), it does not fall back to
transcribing raw audio.

Cost: ~0.13 s for 4 s of audio, single-threaded, CPU.

## 3. Prime Agent

`prime-agent` on PATH plus a provider/model in `~/.prime/agent/models.json`.
The gateway calls:

```
prime-agent --offline -p --provider avalai --model deepseek-flash \
  --cwd work --session-dir work/.sessions -c \
  --append-system-prompt "<spoken answer rules>" -- "<transcript>"
```

Check the pair exists: `prime-agent model list`. A custom provider needs its key
inside `models.json` (`chmod 600`), not on the command line.

## 4. System packages

```bash
sudo apt install alsa-utils pulseaudio-utils     # arecord, aplay/pacat, parecord, paplay
```

Bluetooth capture additionally needs `bluez` + `pulseaudio-module-bluetooth`
(package names differ on Ubuntu 22.04: `libspa-0.2-bluetooth` for PipeWire).
Verify the source exists in `pactl list short sources` before configuring it.

## Disk footprint

| item | size |
|---|---|
| ASR models | ~252 MiB |
| TTS GGUF models | ~717 MiB |
| CrispASR engine | ~313 MiB |
| TTS wav cache | ~1 MB per answer (safe to delete) |
