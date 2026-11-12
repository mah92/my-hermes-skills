"""Unit tests for the parts that do not need a microphone or GPU."""
from __future__ import annotations

import numpy as np
import pytest

from prime_voice.agent import PrimeAgent, clean_output
from prime_voice.audio import EnergyGate, UtteranceSegmenter, dbfs
from prime_voice.tts import clean_for_speech, split_chunks


def cfg(**over):
    base = {
        "frame_ms": 30,
        "end_silence_ms": 300,
        "min_utterance_ms": 120,
        "max_utterance_s": 3,
        "mute_confirm_ms": 120,
        "pre_roll_ms": 60,
        "min_speech_db": -48.0,
        "speech_margin_db": 9.0,
        "speech_onset_frames": 2,
    }
    base.update(over)
    return base


def frame(level_linear=0.0):
    return np.full(480, level_linear, dtype=np.float32)


def test_dbfs_silence_is_floor():
    assert dbfs(np.zeros(480, np.float32)) <= -170


def test_dbfs_full_scale_is_zero_db():
    assert dbfs(np.ones(480, np.float32)) == pytest.approx(0.0, abs=1e-6)


def test_gate_calibrates_from_muted_source():
    gate = EnergyGate(cfg())
    gate.calibrate([-180.0] * 20)
    assert gate.muted is True
    assert gate.threshold_db == pytest.approx(-48.0)


def test_gate_calibrates_from_noise_floor():
    gate = EnergyGate(cfg())
    gate.calibrate([-62.0] * 20)
    assert gate.muted is False
    assert gate.threshold_db == pytest.approx(-48.0)  # min_speech_db is the floor


def test_segmenter_emits_on_sustained_silence():
    gate = EnergyGate(cfg())
    gate.calibrate([-70.0] * 20)
    seg = UtteranceSegmenter(cfg(), gate)
    events = []
    for level in [-70, -20, -20, -20, -20] + [-70] * 14:
        events.append(seg.feed(frame(10 ** (level / 20)), level))
    done = [e for e in events if e]
    assert len(done) == 1
    assert done[0]["reason"] == "mute"
    assert done[0]["audio"].size > 0


def test_segmenter_ignores_short_blip():
    gate = EnergyGate(cfg())
    gate.calibrate([-70.0] * 20)
    seg = UtteranceSegmenter(cfg(min_utterance_ms=300), gate)
    out = None
    for level in [-70, -20, -20, -70] + [-70] * 12:
        out = seg.feed(frame(10 ** (level / 20)), level)
        if out:
            break
    assert out is None


def test_segmenter_forces_max_length():
    gate = EnergyGate(cfg())
    gate.calibrate([-70.0] * 20)
    seg = UtteranceSegmenter(cfg(max_utterance_s=0.3, end_silence_ms=5000), gate)
    out = None
    for _ in range(40):
        out = seg.feed(frame(0.5), -10.0)
        if out:
            break
    assert out is not None and out["reason"] == "max_length"


def test_clean_for_speech_strips_markup():
    text = "## عنوان\n**مهم**: `کد` و [لینک](http://x.y) 🎉\n```py\nprint(1)\n```"
    out = clean_for_speech(text)
    assert "**" not in out and "```" not in out and "http" not in out
    assert "🎉" not in out
    assert "عنوان" in out


def test_clean_for_speech_truncates_on_sentence():
    text = ("این یک جمله کوتاه است. " * 40).strip()
    out = clean_for_speech(text, max_chars=100)
    assert len(out) <= 100
    assert out.endswith(".")


def test_split_chunks_respects_limit():
    text = "یک. دو. سه. " * 40
    chunks = split_chunks(text, chunk_chars=40)
    assert chunks and all(len(c) <= 40 for c in chunks)
    assert "".join(chunks).replace(" ", "") .startswith("یک")


def test_split_chunks_empty():
    assert split_chunks("   ") == []


def test_agent_command_uses_configured_model(tmp_path):
    base = {
        "binary": "prime-agent", "provider": "avalai", "model": "deepseek-flash",
        "cwd": str(tmp_path / "w"), "session_dir": str(tmp_path / "s"),
        "timeout_s": 5, "offline": True, "system_prompt": "short",
    }
    cmd = PrimeAgent(base).build_command("سلام")
    assert "--provider" in cmd and "avalai" in cmd
    assert "--model" in cmd and "deepseek-flash" in cmd
    assert cmd[-2:] == ["--", "سلام"]
    assert "-c" not in cmd  # no session yet
    (tmp_path / "s").mkdir(exist_ok=True)
    (tmp_path / "s" / "session.json").write_text("{}")
    assert "-c" in PrimeAgent(base).build_command("دوباره")


def test_clean_output_drops_kernel_noise():
    raw = "\x1b[32msetting up python kernel\x1b[0m\n+ pip==24.0\nhello\n"
    assert clean_output(raw) == "hello"


def test_reset_keyword_exact_variants():
    from prime_voice.commands import is_reset

    for phrase in ("از نو", "از نو.", "ازنو", "جلسه جدید", "جلسهٔ جدید.",
                   "جلسهی نو", "شروع از نو"):
        assert is_reset(phrase), phrase


def test_reset_keyword_near_match():
    from prime_voice.commands import is_reset

    assert is_reset("جلسهه جدید")      # one typo on a long phrase
    assert is_reset("از نو ")          # trailing space


def test_reset_keyword_ignores_sentences():
    from prime_voice.commands import is_reset

    for phrase in ("امروز از نو شروع کردم", "جلسه جدید چطور بود؟",
                   "از نون سنگک خریدم", "سلام"):
        assert not is_reset(phrase), phrase


def test_loud_room_threshold_is_capped():
    gate = EnergyGate(cfg())
    gate.calibrate([-20.0] * 20)
    assert gate.threshold_db <= -17.0          # capped near max_threshold_db
    assert gate.threshold_db > gate.noise_floor_db


def test_quiet_room_threshold_unchanged():
    gate = EnergyGate(cfg())
    gate.calibrate([-55.0] * 20)
    assert gate.threshold_db == pytest.approx(-46.0)   # floor + margin
