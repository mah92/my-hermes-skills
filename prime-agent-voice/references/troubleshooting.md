# Troubleshooting the voice loop

Work in this order: source alive → noise floor → ASR → agent → TTS → echo.
`./check.sh` reports each stage.

| symptom | cause | fix |
|---|---|---|
| `calibrate` prints `zero_frames == frames` / `source looks MUTED` | hardware mute is on, or the source is wrong | press the mute button; `amixer -c <card>` must show `Mic ... [on]`; re-run `detect_source.py` |
| Pulse capture all zeros, ALSA fine | PulseAudio/PowerConf quirk on this box | use `alsa:plughw:<card>,0` |
| `cannot open ... no audio frames (device busy…)` | another process holds the ALSA device | stop the running `prime_voice run`; `plughw` is exclusive |
| states go `speech` → `processing` but transcript empty | wrong model dir / tokens mismatch | `./run.sh test-asr <wav>` |
| transcript misses the first word | calibration ate the start (file replay) or onset too slow | rewind after calibration; raise `pre_roll_ms`, lower `speech_onset_frames` |
| utterance splits mid-sentence | `end_silence_ms` too short | raise to 900–1200 ms |
| one long run per phrase, never triggers | noise floor learned too high in a loud room | raise `speech_margin_db`, lower `min_speech_db`, or calibrate in silence |
| agent answers the middle of a question | partial text leaked into the prompt | only `AsrPipeline.finish()` may build prompts; partials are display-only |
| `prime-agent exited 1` / empty answer | provider key, model id, or context budget | `./run.sh test-agent "سلام"`; check `prime-agent model list` |
| answer is a wall of markdown read aloud | `agent.system_prompt` stripped | keep the "spoken answers" append-system-prompt |
| TTS typos / repeated words | chunk longer than ~240 chars | keep `tts.chunk_chars` ≤ 220 |
| TTS 10 s per sentence | GPU busy (local LLM, training) | `nvidia-smi`; stop the sibling model |
| `chatterbox failed (…)` | engine/backend/models missing | verify `crispasr --version` shows `cuda`, models in `~/Basir/TTS/ChatterboxFA/models` |
| answer echoed back as a new question | speaker bleed | headphones, raise `echo_guard_ms`, lower playback volume |
| service restarts in a loop | wrong python/paths in the unit | `journalctl --user -u prime-voice -n 50`; unit `ExecStart` must use the installed `run.sh` |
| service is not running after a reboot | unit never enabled, or no linger | `./install.sh --service` and `loginctl enable-linger "$USER"`; check `systemctl --user is-enabled prime-voice` |
| Bluetooth source never appears | adapter not initialised | `bluetoothctl show`; `hciconfig` address `00:00:00:00:00:00` means driver/firmware trouble (needs root reset), not a config problem |
| Bluetooth headset sounds like a phone call | HFP/HSP profile instead of A2DP for capture | expected: capture uses `...handsfree_head_unit`; output can stay on the speakerphone |

## Quick manual checks

```bash
# what does the raw device actually deliver?
timeout 3 arecord -D plughw:2,0 -f S16_LE -r 16000 -c 1 -t raw /tmp/a.raw
python -c "import numpy as np;d=np.fromfile('/tmp/a.raw',dtype='<i2');print(abs(d).max())"

# noise floor and mute state
~/AI/prime-voice/run.sh calibrate --seconds 3

# end-to-end without a microphone
~/AI/prime-voice/run.sh simulate /tmp/question.wav
```

`abs(d).max() == 0` over several seconds means the device is emitting digital
silence — either muted or not streaming at all. Compare `arecord -l` with the
configured card index first: USB re-enumeration can move `PowerConf` from card 2
to another number.
