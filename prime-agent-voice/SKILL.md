---
name: prime-agent-voice
description: Use when Prime Agent must hear and speak: microphone → Shenava-Koochik ASR → Prime Agent → Chatterbox TTS, ending the utterance on hardware-mute silence.
version: 1.0.0
category: software-development
metadata:
  hermes:
    tags: [prime-agent, voice, asr, shenava, tts, chatterbox, pulseaudio, alsa, usb-mic, plugin]
    related_skills: [prime-agent-harness, prime-agent-bale, chatterbox-fa-tts, hermes-persian-stt]
---

# Prime Agent — voice gateway (microphone and speaker)

A local voice channel for Prime Agent with no chat platform in the loop:

```
mic (USB speakerphone or Bluetooth headset)
  -> 16 kHz mono frames -> energy gate (adaptive noise floor)
  -> live partials from Shenava-Koochik (streaming sherpa-onnx CTC)
  -> sustained silence (the mic's mute button) closes the utterance
  -> offline Shenava-Koochik pass -> prime-agent -p (persistent session)
  -> Chatterbox FA wav -> paplay -> speaker
```

The device's hardware mute button does not mute in software: a USB conference mic
(or a BT headset with source-side mute) simply emits digital silence. That is the
end-of-utterance signal — no wake word and no push-to-talk key needed.

Deliverables live in `scripts/` (the whole working implementation) and are
installed by `scripts/install.sh`. Default target `~/AI/prime-voice`; the Bale
side of Prime Agent is a separate skill, `prime-agent-bale`.

## Install

```bash
cd <this skill>/scripts
./install.sh                  # deps + code + models + config + self-test
./install.sh --skip-models    # models already downloaded
./install.sh --service        # plus systemd --user unit, enabled
./install.sh --source alsa:plughw:2,0
PREFIX=/opt/prime-voice ./install.sh
```

The installer never overwrites an existing `config.json`. It detects the capture
source with `scripts/detect_source.py` (USB speakerphone first, Bluetooth Pulse
source second) and prints the reason.

Model download only (also fetches the TTS GGUFs with `--tts`):

```bash
./download-models.sh --prefix ~/AI/prime-voice
./download-models.sh --tts
```

Exact repos, sizes and verification steps: `references/models.md`.

## Run

```bash
cd ~/AI/prime-voice
./run.sh run                 # the voice loop (prints [state]/[asr]/[you]/[agent])
./run.sh run --once          # one utterance, then exit
./run.sh run --source pulse:bluez_source.XX.handsfree_head_unit
./run.sh simulate file.wav   # end-to-end test with a wav standing in for the mic
./run.sh simulate --no-play --fast file.wav   # same, but silent (no speaker output)
./run.sh calibrate           # noise floor; says "source looks MUTED" when muted
./run.sh devices             # ALSA cards + Pulse sources
./run.sh test-asr x.wav | test-agent "متن" | test-tts "متن"
./check.sh                   # stage-by-stage diagnosis
```

Tests: `PYTEST_DISABLE_PLUGIN_AUTOLOAD=1 ~/miniconda3/envs/hermes/bin/python -m pytest tests -q`
(plugin autoload pulls `dash`/`flask` from the user site-packages and fails).

## Voice commands (handled locally)

Saying just **«از نو»** or **«جلسه جدید»** (and the listed variants) starts a fresh
Prime Agent session: the session directory is cleared, a short confirmation is
spoken, and the model is never called. It must be the whole utterance — any extra
words make it an ordinary sentence that goes to the agent:

```
"از نو"            -> reset
"جلسه جدید."       -> reset
"ازنو"             -> reset   (no space, ZWNJ and punctuation are normalised away)
"جلسهه جدید"       -> reset   (one typo on a phrase of 6+ characters)
"امروز از نو شروع کردیم" -> not a command, normal prompt
```

Matching lives in `prime_voice/commands.py` (`normalize` + `is_reset`): NFKC,
Persian letter folding (`ي→ی`, `ك→ک`), diacritics/ZWNJ/punctuation removed, then
exact match, or Levenshtein ≤ 1 for longer phrases. Override the phrases and the
spoken confirmation in the config:

```json
"agent": {
  "reset_phrases": ["از نو", "ازنو", "جلسه جدید", "جلسهی جدید"],
  "reset_reply": "جلسه جدید آماده است."
}
```

Add a command by extending `commands.py` (pure function, unit-tested) rather than
putting string checks in the capture loop.

## Denoising (Hush)

The utterance is denoised before the offline ASR pass with Meta's Hush, run as a
small ONNX binary (`hush_enhance_onnx <in.wav> <out.wav>`, 16 kHz mono PCM16,
~0.13 s for 4 s of audio). Only the final pass is denoised: streaming partials
are display-only and per-frame denoising would add latency for nothing.

```json
"denoise": {"enabled": true, "required": true, "binary": "", "timeout_s": 15}
```

Hush is **mandatory**: with `required: true` (the default) the loop refuses to
start when the binary is missing, and a denoise failure drops the utterance with
an error instead of transcribing raw audio. That is deliberate — a half-working
voice channel that silently degrades is worse than a loud failure. Set
`"required": false` only for experiments.

`binary: ""` resolves `$HUSH_BIN`, then the usual local builds
(`~/hermes_files/hermes-persian-stt/models/hush_cpp/build/hush_enhance_onnx`,
`~/hermes_files/hush_cpp/...`, `~/Basir/SpeakerSeparation/Hush/...`,
`/usr/local/bin/hush_enhance_onnx`). If none exists, startup prints one line and
exits 1:

```
[fatal] hush denoiser is required but not usable: <path>. Build hush_cpp ...
```

The systemd unit counts those failures (`StartLimitBurst=5` in 120 s) so a broken
install stops retrying instead of looping forever.

Build it (needs ONNX Runtime dev files):

```bash
cd <hush_cpp>
mkdir -p build && cd build
cmake .. -DONNX_RUNTIME_LIB=/usr/local/lib/libonnxruntime.so \
         -DONNX_RUNTIME_INCLUDE=/usr/local/include/onnxruntime
make -j"$(nproc)"
./hush_enhance_onnx ../test_audios/sample_00006_raw.wav /tmp/out.wav; echo $?
```

Measured on a Persian sentence with added white noise: at 0 dB SNR raw ASR
produced gibberish and the Hush-cleaned utterance was mostly readable; at 5 dB
SNR both were correct. Do not claim a fixed WER gain — it is noise-type dependent.

Denoising does not fix the segmenter: the energy gate still decides *where*
speech is. `max_threshold_db` (-18 dBFS) clamps the threshold in loud rooms so
speech can trigger it, but at ~0 dB SNR speech barely rises above noise and the
whole utterance is missed or merged — no amount of post-denoising recovers
audio that was never segmented. Use a quieter room, the device's own noise
suppression, or a spectral/ML VAD before expecting Hush to help there.

## Start on boot (survives reboot)

The loop is meant to be a service, not a foreground script: enable the unit once
and it comes back after every reboot/login on its own.

```bash
./install.sh --service            # writes ~/.config/systemd/user/prime-voice.service,
                                  # daemon-reload + enable --now
systemctl --user is-enabled prime-voice   # -> enabled
systemctl --user is-active  prime-voice   # -> active
```

Manual equivalent (installing into another prefix):

```bash
sed "s#__PREFIX__#$PWD#g; s#__PYTHON__#$(command -v python3)#g" \
  scripts/systemd/prime-voice.service > ~/.config/systemd/user/prime-voice.service
systemctl --user daemon-reload
systemctl --user enable --now prime-voice.service
loginctl enable-linger "$USER"     # required: start at boot without a login session
```

`loginctl show-user "$USER" -p Linger` must print `Linger=yes`, otherwise the
user unit only starts after an interactive login. After enabling, a reboot is the
test: `systemctl --user is-active prime-voice` and
`journalctl --user -u prime-voice -n 20` should show `calibrated ... listening`.

The unit deliberately uses `Restart=on-failure` (not `always`): a clean exit from
`run --once` stays exited, while a crashed source or a device that disappears is
retried every 3 s. Audio devices are not systemd dependencies — if the USB mic or
the Bluetooth headset is missing at boot, the engine cycles through
`audio.sources` and starts listening as soon as one appears.

## Configuration (`config.json`)

| key | meaning |
|---|---|
| `audio.source` | `alsa:<arecord -D>` or `pulse:<source name>` |
| `audio.sources` | ordered fallbacks; USB first, then `pulse:default` |
| `audio.min_speech_db` | absolute speech floor, default -48 dBFS |
| `audio.speech_margin_db` | dB above the learned noise floor |
| `audio.end_silence_ms` | silence that closes an utterance (the mute press), 900 |
| `audio.max_threshold_db` | ceiling for the speech threshold (-18 dBFS) so a loud room cannot lock the gate |
| `audio.pre_roll_ms` | audio kept before onset detection (300) |
| `audio.echo_guard_ms` | discard window after the answer finishes |
| `asr.streaming_dir` / `asr.offline_dir` | model dirs with `model.int8.onnx` + `tokens.txt` |
| `asr.use_offline_final` | re-decode the utterance with the non-streaming model (accurate) |
| `agent.provider` / `agent.model` | must exist in `~/.prime/agent/models.json` |
| `agent.session_dir` | one session = one conversation; delete to reset |
| `agent.system_prompt` | "answers are spoken": short, no markdown, Persian |
| `tts.command` | Chatterbox FA CLI; `tts.chunk_chars` 220 (model degrades past ~240) |
| `tts.sink` | optional `paplay --device` (default sink otherwise) |

Every event is a hook: `on_state` (`starting|listening|speech|processing|
transcribing|thinking|speaking|error`), `on_partial`, `on_utterance`, `on_answer`,
`on_error`. `prime_voice.plugin.create_plugin(config_path, hooks)` gives
`start()/stop()/status()` for embedding in a gateway host.

## Defaults

- Speakerphone: a USB conference mic such as the Anker PowerConf →
  `alsa:plughw:<card>,0` (card index may move; re-run `detect_source.py`).
- Model pair: `mah92/...shenava-koochik-v1.0-streaming-int8...` +
  `...non-streaming-int8...`; ~132 MB each.
- Agent: `avalai` / `deepseek-flash`, session in `work/.sessions`.
- TTS: `~/Basir/TTS/ChatterboxFA/chatterbox-fa` (GGUF q4_k T3 + q8_0 S3Gen, CUDA).

## Pitfalls

- **PulseAudio returns digital silence for the PowerConf on this box** while
  `arecord -D plughw:<card>,0` returns real audio, even with `Mute: no`, volume
  100 % and no `source-output` holder. Prefer the ALSA path for USB and keep
  Pulse only for Bluetooth.
- **ALSA `plughw` is exclusive.** A second reader (e.g. `./run.sh calibrate`
  while the service runs) gets "no audio frames". Stop the service before probing,
  or read through Pulse — never both.
- **Calibration consumes real audio.** `Engine._calibrate` reads ~0.9 s from the
  source. In file-replay mode rewind (`source.start()`) after calibrating or the
  first words vanish from the transcript.
- **Silence is ambiguous.** A muted mic and a dead/unplugged device both read as
  zeros. Distinguish them by the source staying alive: `_source_alive()` requires
  frames, and `audio.sources` rotates to the next candidate only on that check —
  never on "all zeros" (muted is a legal state).
- **Never mark the end of speech by the first quiet frame.** Use
  `end_silence_ms` (~900 ms); a 300 ms pause mid-sentence otherwise splits the
  utterance and the agent answers half a question.
- **Echo.** The capture loop discards frames while the agent/TTS is busy plus
  `echo_guard_ms`. On a loud speakerphone use headphones or raise the guard,
  otherwise the tail of the answer is transcribed as a new question.
- **The streaming model is weak; the offline model is the transcript.** Partials
  are for feedback only (they mishear names). Always set `use_offline_final`.
- **GPU contention**: Chatterbox runs on the same card as local LLMs; one model
  at a time. Check `nvidia-smi` if TTS suddenly takes 10 s per sentence.
- **A stale `.pyc`/module copy shadows the new code** after reinstalling: delete
  `prime_voice/__pycache__` (install.sh does) before debugging "the fix is not
  applied".
- **Do not `pkill -f <pattern>`** from a shell whose command line contains the
  pattern; it kills the shell. Iterate PIDs or use a tracked background process.
- **Bluetooth fallback**: an internal adapter can be present but broken
  (`hciconfig` shows BD address `00:00:00:00:00:00`, `up` times out with errno
  110). That needs a USB/module reset with root, not config changes. Verify with
  `bluetoothctl show` before promising BT support.
- **Bale/Telegram delivery is a different product.** This gateway produces audio
  locally; do not route answers into a chat unless asked.

## Extending

- Different ASR: point `asr.*_dir` at any sherpa-onnx NeMo-CTC export
  (`model.int8.onnx` + `tokens.txt`); `AsrPipeline` uses
  `OnlineRecognizer.from_nemo_ctc` / `OfflineRecognizer.from_nemo_ctc`.
- Different TTS: keep the `tts.command "<text> <out.wav>"` contract and
  `play_cmd`; `clean_for_speech` + `split_chunks` stay useful.
- Push-to-talk instead of mute: replace `UtteranceSegmenter` end condition with
  an external key event that calls `engine._queue.put(...)`.
- One voice channel per session: `agent.session_dir` per user/room, exactly like
  the Bale bridge's per-chat dirs.
