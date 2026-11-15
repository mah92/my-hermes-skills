"""Tests for the speaker layer: gallery maths, thresholds, and the no-retention promise.

These run without any model file or microphone: the embedder is replaced by a stub that
maps audio to a deterministic 4-dimensional vector.
"""
from __future__ import annotations

import json
import os
import sys

import numpy as np
import pytest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from prime_voice import gallery as gallery_mod      # noqa: E402
from prime_voice.speaker import cosine              # noqa: E402


def vec(*values) -> list[float]:
    return list(values)


# ------------------------------------------------------------------ cosine
def test_cosine_is_one_for_identical_vectors():
    assert cosine(vec(1, 2, 3), vec(1, 2, 3)) == pytest.approx(1.0)


def test_cosine_is_zero_for_orthogonal_vectors():
    assert cosine(vec(1, 0), vec(0, 1)) == pytest.approx(0.0)


def test_cosine_accepts_numpy_arrays():
    # used to raise "truth value of an array is ambiguous"
    a = np.array([0.6, 0.8], dtype=np.float32)
    b = np.array([0.6, 0.8], dtype=np.float32)
    assert cosine(a, b) == pytest.approx(1.0)
    assert cosine(a, np.zeros(2)) == pytest.approx(0.0)


def test_cosine_tolerates_bad_input():
    assert cosine(None, vec(1, 2)) == 0.0
    assert cosine(vec(1, 2), vec(1, 2, 3)) == 0.0
    assert cosine([], []) == 0.0


# ------------------------------------------------------------------ gallery
def test_add_sample_builds_a_normalised_centroid(tmp_path):
    path = str(tmp_path / "speakers.json")
    gallery_mod.add_sample(path, "a", vec(1, 0, 0, 0), audio="(microphone recording, deleted)")
    entry = gallery_mod.add_sample(path, "a", vec(0, 1, 0, 0), audio="(microphone recording, deleted)")
    assert len(entry["samples"]) == 2
    norm = sum(x * x for x in entry["centroid"]) ** 0.5
    assert norm == pytest.approx(1.0, abs=1e-6)


def test_add_sample_sets_mode_0600(tmp_path):
    path = str(tmp_path / "nested" / "speakers.json")
    gallery_mod.add_sample(path, "a", vec(1, 0))
    assert oct(os.stat(path).st_mode & 0o777) == oct(0o600)


def test_empty_name_and_empty_embedding_are_rejected(tmp_path):
    path = str(tmp_path / "speakers.json")
    with pytest.raises(ValueError):
        gallery_mod.add_sample(path, "  ", vec(1, 0))
    with pytest.raises(ValueError):
        gallery_mod.add_sample(path, "a", [])


def test_identify_applies_the_threshold(tmp_path):
    path = str(tmp_path / "speakers.json")
    gallery_mod.add_sample(path, "a", vec(1, 0, 0, 0))
    data = gallery_mod.load(path)

    confident = gallery_mod.identify(data, vec(1, 0, 0, 0), 0.55)
    assert confident["name"] == "a" and confident["matched"] is True

    # cosine 0.545 -> below the cut, so not matched (but still reported as nearest)
    borderline = gallery_mod.identify(data, vec(0.545, 0.838, 0, 0), 0.55)
    assert borderline["matched"] is False
    assert borderline["name"] == "a"

    # the same vector clears a lower cut
    assert gallery_mod.identify(data, vec(0.545, 0.838, 0, 0), 0.50)["matched"] is True


def test_identify_prefers_the_closest_speaker(tmp_path):
    path = str(tmp_path / "speakers.json")
    gallery_mod.add_sample(path, "a", vec(1, 0, 0, 0))
    gallery_mod.add_sample(path, "b", vec(0, 1, 0, 0))
    best = gallery_mod.identify(gallery_mod.load(path), vec(0.1, 0.99, 0, 0), 0.5)
    assert best["name"] == "b"


def test_identify_accepts_numpy_embeddings(tmp_path):
    """Used to raise 'truth value of an array is ambiguous' in identify()."""
    path = str(tmp_path / "speakers.json")
    gallery_mod.add_sample(path, "a", vec(1, 0, 0, 0))
    best = gallery_mod.identify(gallery_mod.load(path), np.array([1.0, 0, 0, 0]), 0.55)
    assert best["name"] == "a"
    assert isinstance(best["score"], float) and isinstance(best["matched"], bool)
    assert json.dumps(best)                      # JSON-serialisable
    assert gallery_mod.identify(gallery_mod.load(path), np.zeros(0), 0.55) is None


def test_identify_on_an_empty_gallery_is_none(tmp_path):
    assert gallery_mod.identify(gallery_mod.blank(), vec(1, 0)) is None
    assert gallery_mod.identify(gallery_mod.blank(), []) is None


def test_corrupt_gallery_is_preserved_not_overwritten(tmp_path):
    path = tmp_path / "speakers.json"
    path.write_text("{ this is not json", encoding="utf-8")
    data = gallery_mod.load(str(path))                      # degrades to an empty gallery
    assert data["speakers"] == {}
    kept = [p for p in tmp_path.iterdir() if ".corrupt-" in p.name]
    assert kept, "the unreadable file must be kept aside"
    assert kept[0].read_text(encoding="utf-8").startswith("{ this is not json")


def test_remove_and_summary(tmp_path):
    path = str(tmp_path / "speakers.json")
    gallery_mod.add_sample(path, "a", vec(1, 0), duration_s=2.0)
    gallery_mod.add_sample(path, "a", vec(0, 1), duration_s=3.0)
    rows = gallery_mod.summary(gallery_mod.load(path))
    assert rows[0]["name"] == "a" and rows[0]["samples"] == 2
    assert rows[0]["seconds"] == pytest.approx(5.0)
    assert rows[0]["consistency"] == pytest.approx(0.0)     # orthogonal samples: no agreement
    assert gallery_mod.remove(path, "a") is True
    assert gallery_mod.summary(gallery_mod.load(path)) == []
    assert gallery_mod.remove(path, "a") is False


def test_samples_never_store_microphone_audio_paths(tmp_path):
    path = str(tmp_path / "speakers.json")
    entry = gallery_mod.add_sample(path, "a", vec(1, 0), audio="(microphone recording, deleted)")
    stored = json.dumps(entry["samples"])
    assert ".wav" not in stored and "/tmp/" not in stored


# ------------------------------------------------------------------ retention
def test_denoiser_keeps_its_scratch_in_ram():
    """Utterance audio must not land on the disk: prefer a tmpfs scratch root."""
    from prime_voice import denoise

    root = denoise._scratch_root()
    assert root in ("/dev/shm", os.environ.get("XDG_RUNTIME_DIR"), "/tmp") or os.path.isdir(root)
    if os.path.isdir("/dev/shm"):
        assert root == "/dev/shm"


def test_stale_denoiser_scratch_is_swept():
    from prime_voice import denoise

    root = denoise._scratch_root()
    stale = os.path.join(root, "hush-stale-test")
    os.makedirs(stale, exist_ok=True)
    open(os.path.join(stale, "in.wav"), "wb").write(b"x")
    assert denoise.sweep_stale_scratch() >= 1
    assert not os.path.exists(stale)


def test_speaker_module_cannot_write_utterance_files():
    """The old save_utterance() writer is gone; nothing else may reappear."""
    from prime_voice import speaker

    for banned in ("save_utterance", "load_last", "prune", "label"):
        assert not hasattr(speaker, banned), f"speaker.{banned} must not exist"
    source = open(speaker.__file__, encoding="utf-8").read()
    assert "soundfile" not in source and "sf.write" not in source


def test_engine_does_not_reference_a_session_voice_directory():
    source = open(os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))),
                               "prime_voice", "engine.py"), encoding="utf-8").read()
    for banned in ("last.json", "save_utterance", "voice_dir", "<stamp>"):
        assert banned not in source, f"engine.py must not reference {banned}"


def test_engine_prefixes_the_transcript_only_when_the_gallery_matches(tmp_path, monkeypatch):
    """Drive _handle with faked ASR/agent and confirm the exact text each side receives."""
    from prime_voice import engine as engine_mod

    seen = {}

    class FakeAsr:
        def finish(self, audio):
            return "سلام"

    class FakeAgent:
        def ask(self, text, on_event=None):
            seen["to_agent"] = text
            return "جواب"

    class FakeSpeaker:
        def __init__(self, embedding):
            self.embedding = embedding

        def embed(self, samples, rate):
            return self.embedding

    class FakeTts:
        def speak(self, text):
            seen["spoken"] = text

    def make_engine(embedding, matched):
        eng = engine_mod.VoiceEngine.__new__(engine_mod.VoiceEngine)   # no audio devices
        eng.cfg = {"agent": {}, "audio": {"sample_rate": 16000, "frame_ms": 30},
                   "speaker": {"enabled": True, "prefix_text": True},
                   "gallery": {"enabled": True, "path": str(tmp_path / "g.json")},
                   "narration": {"enabled": False}}
        eng.acfg = eng.cfg["audio"]
        eng.agent_cfg = eng.cfg["agent"]
        eng.speaker_cfg = eng.cfg["speaker"]
        eng.narration = {"enabled": False}
        eng.prefix = str(tmp_path)
        eng.asr = FakeAsr()
        eng.agent = FakeAgent()
        eng.tts = FakeTts()
        eng.play = False
        eng.speaker_embedder = FakeSpeaker(embedding)
        eng.denoiser = type("D", (), {"enhance": staticmethod(lambda x: x)})()
        calls = []

        class Hooks:
            def state(self, *a, **k): pass
            def utterance(self, text, meta): calls.append(("utterance", text, meta))
            def answer(self, text): pass
            def error(self, text): pass

        eng.hooks = Hooks()
        eng._reset_narration = lambda: None
        eng._is_social = lambda text: True       # keep narration quiet and paths short
        eng._is_reset = lambda text: False
        eng._narration_keeper = None
        return eng, calls

    gallery_mod.add_sample(str(tmp_path / "g.json"), "sara", [1.0, 0.0, 0.0, 0.0])
    item = {"audio": np.zeros(16000, dtype=np.float32), "speech_ms": 1000, "reason": "mute"}

    eng, calls = make_engine([1.0, 0.0, 0.0, 0.0], True)
    eng._handle(item)
    assert seen["to_agent"] == "sara: سلام"
    assert calls[0][1] == "سلام"                  # the hook still gets the bare transcript
    assert calls[0][2]["speaker"] == "sara"

    eng, calls = make_engine([0.0, 1.0, 0.0, 0.0], False)
    eng._handle(item)
    assert seen["to_agent"] == "سلام"             # unknown voice: untouched transcript
    assert calls[0][2]["speaker"] is None
