"""Tests for the optional Hush denoiser wrapper (no models needed)."""
from __future__ import annotations

import os
import stat
import sys

import numpy as np

from prime_voice.denoise import HushDenoiser, default_binary


def _fake_binary(tmp_path, body: str):
    path = tmp_path / "hush_fake.sh"
    path.write_text("#!/bin/sh\n" + body + "\n")
    path.chmod(path.stat().st_mode | stat.S_IEXEC)
    return str(path)


def test_disabled_returns_input():
    audio = np.zeros(160, np.float32)
    d = HushDenoiser({"enabled": False, "binary": "/bin/false"})
    assert d.enhance(audio) is audio


def test_missing_binary_returns_input():
    audio = np.ones(160, np.float32) * 0.1
    d = HushDenoiser({"enabled": True, "binary": "/nonexistent/hush"})
    out = d.enhance(audio)
    assert np.array_equal(out, audio)


def test_failing_binary_returns_input(tmp_path):
    audio = np.ones(160, np.float32) * 0.1
    binary = _fake_binary(tmp_path, "exit 3")
    d = HushDenoiser({"enabled": True, "binary": binary})
    out = d.enhance(audio)
    assert np.array_equal(out, audio)


def test_successful_binary_returns_processed_audio(tmp_path):
    # "denoiser" that halves the amplitude
    binary = _fake_binary(
        tmp_path,
        f'"{sys.executable}" - "$1" "$2" <<PY\n'
        "import sys, soundfile as sf, numpy as np\n"
        "a, sr = sf.read(sys.argv[1], dtype='float32')\n"
        "sf.write(sys.argv[2], a * 0.5, sr, subtype='PCM_16')\n"
        "PY",
    )
    audio = np.ones(1600, np.float32) * 0.2
    out = HushDenoiser({"enabled": True, "binary": binary}).enhance(audio)
    assert out.shape == audio.shape
    assert float(np.abs(out).max()) < 0.2


def test_output_length_is_preserved(tmp_path):
    binary = _fake_binary(
        tmp_path,
        f'"{sys.executable}" - "$1" "$2" <<PY\n'
        "import sys, soundfile as sf\n"
        "a, sr = sf.read(sys.argv[1], dtype='float32')\n"
        "sf.write(sys.argv[2], a[: len(a) // 2], sr, subtype='PCM_16')\n"
        "PY",
    )
    audio = np.ones(1600, np.float32) * 0.1
    out = HushDenoiser({"enabled": True, "binary": binary}).enhance(audio)
    assert out.size == audio.size


def test_default_binary_resolution_respects_env(monkeypatch, tmp_path):
    fake = _fake_binary(tmp_path, "exit 0")
    monkeypatch.setenv("HUSH_BIN", fake)
    assert default_binary() == fake
