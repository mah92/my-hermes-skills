"""Optional speech enhancement with the Hush C++ denoiser.

Hush (facebook/hush) runs as a tiny ONNX binary:
    hush_enhance_onnx <in.wav> <out.wav>      # 16 kHz mono PCM16

It is used to clean the utterance before the offline ASR pass. Denoising the
streaming partials is pointless (they are display-only) and would add latency to
every 30 ms frame, so only the final pass pays the cost (~0.1 s per 5 s of audio).
"""
from __future__ import annotations

import logging
import os
import shutil
import subprocess
import tempfile
import threading

import numpy as np

log = logging.getLogger("prime_voice.denoise")

_CANDIDATES = (
    os.path.expanduser("~/hermes_files/hermes-persian-stt/models/hush_cpp/build/hush_enhance_onnx"),
    os.path.expanduser("~/hermes_files/hush_cpp/build/hush_enhance_onnx"),
    os.path.expanduser("~/Basir/SpeakerSeparation/Hush/hush_cpp/build/hush_enhance_onnx"),
    "/usr/local/bin/hush_enhance_onnx",
)


def default_binary() -> str:
    """First existing hush binary, or empty string. HUSH_BIN overrides."""
    env = os.environ.get("HUSH_BIN", "").strip()
    if env:
        return os.path.expanduser(env)
    for cand in _CANDIDATES:
        if os.path.isfile(cand) and os.access(cand, os.X_OK):
            return cand
    return ""


DEFAULT_BINARY = default_binary()


class HushDenoiser:
    def __init__(self, cfg: dict, sample_rate: int = 16000):
        self.cfg = cfg or {}
        self.sample_rate = sample_rate
        self.binary = os.path.expanduser(self.cfg.get("binary") or default_binary())
        self.timeout = float(self.cfg.get("timeout_s", 15))
        self.enabled = bool(self.cfg.get("enabled", False))
        self._warned = False
        self._lock = threading.Lock()

    # ------------------------------------------------------------------ #
    def available(self) -> bool:
        return bool(self.binary) and os.path.isfile(self.binary) and os.access(self.binary, os.X_OK)

    def _warn_once(self, message: str) -> None:
        if not self._warned:
            log.warning("%s (denoising disabled for this utterance)", message)
            self._warned = True

    def enhance(self, audio: np.ndarray) -> np.ndarray:
        """Return denoised audio, or the input unchanged if anything fails."""
        if not self.enabled or audio.size == 0:
            return audio
        if not self.available():
            self._warn_once(f"hush binary not found/executable: {self.binary}")
            return audio

        import soundfile as sf

        tmpdir = tempfile.mkdtemp(prefix="hush-")
        in_wav = os.path.join(tmpdir, "in.wav")
        out_wav = os.path.join(tmpdir, "out.wav")
        try:
            sf.write(in_wav, audio.astype(np.float32), self.sample_rate, subtype="PCM_16")
            with self._lock:  # the binary is cheap; avoid concurrent temp storms
                proc = subprocess.run(
                    [self.binary, in_wav, out_wav],
                    capture_output=True, text=True, timeout=self.timeout,
                )
            if proc.returncode != 0 or not os.path.exists(out_wav):
                self._warn_once(f"hush failed rc={proc.returncode}: {proc.stderr[-200:]}")
                return audio
            clean, sr = sf.read(out_wav, dtype="float32")
            if clean.ndim == 2:
                clean = clean[:, 0]
            if sr != self.sample_rate or clean.size == 0:
                self._warn_once(f"hush returned unexpected audio (sr={sr}, n={clean.size})")
                return audio
            # keep the original length so energy bookkeeping stays consistent
            if clean.size < audio.size:
                clean = np.pad(clean, (0, audio.size - clean.size))
            return clean[: audio.size].astype(np.float32)
        except subprocess.TimeoutExpired:
            self._warn_once(f"hush timed out after {self.timeout}s")
            return audio
        except Exception as exc:  # noqa: BLE001
            self._warn_once(f"hush error: {exc}")
            return audio
        finally:
            shutil.rmtree(tmpdir, ignore_errors=True)
