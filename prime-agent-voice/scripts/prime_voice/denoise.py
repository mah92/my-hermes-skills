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


def _scratch_root() -> str:
    """Directory for the denoiser's temporary wavs: RAM-backed when the box has it."""
    for cand in ("/dev/shm", os.environ.get("XDG_RUNTIME_DIR") or ""):
        if cand and os.path.isdir(cand) and os.access(cand, os.W_OK):
            return cand
    return tempfile.gettempdir()


def sweep_stale_scratch() -> int:
    """Remove hush-* scratch dirs left behind by a killed process; returns how many."""
    removed = 0
    root = _scratch_root()
    try:
        names = os.listdir(root)
    except OSError:
        return 0
    for name in names:
        if not name.startswith("hush-"):
            continue
        path = os.path.join(root, name)
        try:
            shutil.rmtree(path)
            removed += 1
        except OSError:
            pass
    return removed


class DenoiseError(RuntimeError):
    """Raised when denoising is mandatory but cannot run."""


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
        self.enabled = bool(self.cfg.get("enabled", True))
        self.required = bool(self.cfg.get("required", True))
        self._lock = threading.Lock()
        if self.enabled and self.required and not self.available():
            raise DenoiseError(
                f"hush denoiser is required but not usable: {self.binary or '<not found>'}. "
                "Build hush_cpp (see references/models.md) or set denoise.binary / HUSH_BIN."
            )

    # ------------------------------------------------------------------ #
    def available(self) -> bool:
        return bool(self.binary) and os.path.isfile(self.binary) and os.access(self.binary, os.X_OK)

    def enhance(self, audio: np.ndarray) -> np.ndarray:
        """Return denoised audio, or the input unchanged if anything fails."""
        if not self.enabled:
            return audio
        if audio.size == 0:
            return audio
        if not self.available():
            raise DenoiseError(f"hush binary not found/executable: {self.binary or '<not found>'}")

        import soundfile as sf

        # tmpfs (RAM) when available: utterance audio must not land on the disk at all
        tmpdir = tempfile.mkdtemp(prefix="hush-", dir=_scratch_root())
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
                raise DenoiseError(f"hush failed rc={proc.returncode}: {proc.stderr[-300:]}")
            clean, sr = sf.read(out_wav, dtype="float32")
            if clean.ndim == 2:
                clean = clean[:, 0]
            if sr != self.sample_rate or clean.size == 0:
                raise DenoiseError(f"hush returned unexpected audio (sr={sr}, n={clean.size})")
            # keep the original length so energy bookkeeping stays consistent
            if clean.size < audio.size:
                clean = np.pad(clean, (0, audio.size - clean.size))
            return clean[: audio.size].astype(np.float32)
        except subprocess.TimeoutExpired as exc:
            raise DenoiseError(f"hush timed out after {self.timeout}s") from exc
        except DenoiseError:
            raise
        except Exception as exc:  # noqa: BLE001
            raise DenoiseError(f"hush error: {exc}") from exc
        finally:
            shutil.rmtree(tmpdir, ignore_errors=True)
