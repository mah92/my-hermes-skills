"""Microphone capture (USB via ALSA, Bluetooth via PulseAudio) and energy VAD.

The hardware mute button on a USB conference mic (e.g. Anker PowerConf) makes the
device emit digital silence, so "muted" is detectable as a sustained drop to the
noise floor.  Same for a Bluetooth headset that mutes at the source.
"""
from __future__ import annotations

import math
import shutil
import subprocess
import sys
import threading
import time
from collections import deque
from dataclasses import dataclass

import numpy as np


# --------------------------------------------------------------------------- #
# source specification
# --------------------------------------------------------------------------- #
@dataclass
class SourceSpec:
    kind: str  # "alsa" | "pulse"
    target: str

    @classmethod
    def parse(cls, spec: str) -> "SourceSpec":
        if ":" not in spec:
            raise ValueError(f"bad audio.source {spec!r}: use 'alsa:<device>' or 'pulse:<name>'")
        kind, target = spec.split(":", 1)
        kind = kind.strip().lower()
        if kind not in ("alsa", "pulse"):
            raise ValueError(f"unknown audio backend {kind!r}")
        return cls(kind, target.strip() or "default")

    def __str__(self) -> str:
        return f"{self.kind}:{self.target}"


def capture_command(spec: SourceSpec, rate: int) -> tuple[list[str], bytes]:
    """Return (argv, stderr_target) for streaming raw s16le mono audio."""
    if spec.kind == "alsa":
        if not shutil.which("arecord"):
            raise RuntimeError("arecord not found (package alsa-utils)")
        argv = [
            "arecord", "-q", "-D", spec.target, "-f", "S16_LE",
            "-r", str(rate), "-c", "1", "-t", "raw", "--buffer-time=200000",
        ]
    else:
        if not shutil.which("parecord"):
            raise RuntimeError("parecord not found (package pulseaudio-utils)")
        argv = [
            "parecord", f"--device={spec.target}", f"--rate={rate}",
            "--channels=1", "--format=s16le", "--raw",
            "--latency-msec=100", "--process-time-msec=20",
        ]
    return argv, subprocess.DEVNULL


class AudioSource:
    """Streams fixed-size s16le frames from a capture subprocess."""

    def __init__(self, spec: SourceSpec, rate: int = 16000, frame_ms: int = 30):
        self.spec = spec
        self.rate = rate
        self.frame_ms = frame_ms
        self.frame_bytes = int(rate * frame_ms / 1000) * 2
        self._proc: subprocess.Popen | None = None
        self._lock = threading.Lock()

    def start(self) -> None:
        argv, err = capture_command(self.spec, self.rate)
        self._proc = subprocess.Popen(argv, stdout=subprocess.PIPE, stderr=err, bufsize=0)

    def read_frame(self) -> np.ndarray | None:
        proc = self._proc
        if proc is None or proc.stdout is None:
            return None
        buf = b""
        while len(buf) < self.frame_bytes:
            chunk = proc.stdout.read(self.frame_bytes - len(buf))
            if not chunk:
                return None
            buf += chunk
        return np.frombuffer(buf, dtype="<i2").astype(np.float32) / 32768.0

    def stop(self) -> None:
        proc, self._proc = self._proc, None
        if proc and proc.poll() is None:
            proc.terminate()
            try:
                proc.wait(timeout=2)
            except subprocess.TimeoutExpired:
                proc.kill()

    def __enter__(self) -> "AudioSource":
        self.start()
        return self

    def __exit__(self, *exc) -> None:
        self.stop()


class FileSource:
    """Replays a wav file as if it came from the microphone (tests, demos).

    The file is followed by `tail_silence_s` of digital silence so the energy
    segmenter can finish the utterance exactly like a mute press.
    """

    def __init__(self, path: str, rate: int = 16000, frame_ms: int = 30,
                 realtime: bool = True, tail_silence_s: float = 1.2):
        import soundfile as sf

        samples, sr = sf.read(path, dtype="float32")
        if samples.ndim == 2:
            samples = samples[:, 0]
        if sr != rate:
            import scipy.signal

            samples = scipy.signal.resample(samples, int(len(samples) * rate / sr))
        tail = np.zeros(int(tail_silence_s * rate), dtype=np.float32)
        self._data = np.concatenate([samples.astype(np.float32), tail])
        self.frame_samples = int(rate * frame_ms / 1000)
        self.realtime = realtime
        self._pos = 0

    def start(self) -> None:
        self._pos = 0

    def read_frame(self) -> np.ndarray | None:
        end = self._pos + self.frame_samples
        if end > self._data.size:
            return None
        frame = self._data[self._pos:end]
        self._pos = end
        if self.realtime:
            time.sleep(self.frame_samples / 16000.0)
        return frame

    def stop(self) -> None:
        pass

    def __enter__(self) -> "FileSource":
        self.start()
        return self

    def __exit__(self, *exc) -> None:
        self.stop()


def probe(spec: SourceSpec, seconds: float = 2.0, rate: int = 16000) -> dict:
    """Open the source briefly and report energy statistics (used by --calibrate)."""
    frame_ms = 30
    n = int(seconds * 1000 / frame_ms)
    src = AudioSource(spec, rate, frame_ms)
    src.start()
    levels: list[float] = []
    zeros = 0
    try:
        for _ in range(n):
            frame = src.read_frame()
            if frame is None:
                break
            levels.append(dbfs(frame))
            if float(np.abs(frame).max()) == 0.0:
                zeros += 1
    finally:
        src.stop()
    if not levels:
        return {"ok": False, "error": "no audio frames returned"}
    arr = np.array(levels)
    return {
        "ok": True,
        "frames": len(levels),
        "zero_frames": zeros,
        "min_db": round(float(arr.min()), 1),
        "p50_db": round(float(np.percentile(arr, 50)), 1),
        "p95_db": round(float(np.percentile(arr, 95)), 1),
        "max_db": round(float(arr.max()), 1),
    }


def dbfs(frame: np.ndarray) -> float:
    if frame.size == 0:
        return -180.0
    rms = float(np.sqrt(np.mean(np.square(frame, dtype=np.float64))))
    return 20.0 * math.log10(max(rms, 1e-9))


# --------------------------------------------------------------------------- #
# energy gate / mute detector
# --------------------------------------------------------------------------- #
class EnergyGate:
    """Adaptive noise floor + hysteresis.

    - calibrate() learns the noise floor (muted or ambient) from the first frames.
    - level_db above `threshold` counts as live speech.
    - a sustained silence is what finalises an utterance ("mute pressed").
    """

    def __init__(self, cfg: dict):
        self.min_speech_db = float(cfg["min_speech_db"])
        self.margin_db = float(cfg["speech_margin_db"])
        self.onset_frames = int(cfg["speech_onset_frames"])
        # a loud room must not push the threshold above speech peaks
        self.max_threshold_db = float(cfg.get("max_threshold_db", -18.0))
        self.noise_floor_db = self.min_speech_db
        self.threshold_db = self.min_speech_db
        self._above = 0

    def calibrate(self, levels_db: list[float]) -> None:
        if not levels_db:
            return
        # 20th percentile resists a few loud frames during calibration
        floor = float(np.percentile(np.array(levels_db), 20))
        if floor <= -170:  # digital silence: source is muted
            floor = -90.0
        self.noise_floor_db = floor
        self.threshold_db = self._threshold(floor)

    def update_noise(self, level_db: float, speaking: bool) -> None:
        if speaking or level_db <= -170:
            return
        if level_db < self.threshold_db:
            self.noise_floor_db = 0.98 * self.noise_floor_db + 0.02 * level_db
            self.threshold_db = self._threshold(self.noise_floor_db)

    def _threshold(self, floor_db: float) -> float:
        wanted = max(self.min_speech_db, floor_db + self.margin_db)
        capped = min(wanted, self.max_threshold_db)
        # never sit at/below the measured noise floor
        return max(capped, floor_db + 3.0)

    def is_voice(self, level_db: float) -> bool:
        if level_db >= self.threshold_db:
            self._above += 1
        else:
            self._above = 0
        return self._above >= self.onset_frames

    def reset(self) -> None:
        self._above = 0

    @property
    def muted(self) -> bool:
        return self.noise_floor_db <= -85.0


# --------------------------------------------------------------------------- #
# utterance state machine
# --------------------------------------------------------------------------- #
IDLE, SPEECH, TRAILING = "idle", "speech", "trailing"


class UtteranceSegmenter:
    """Converts a stream of (frame, level_db) into speech segments."""

    def __init__(self, cfg: dict, gate: EnergyGate):
        self.gate = gate
        self.frame_ms = int(cfg["frame_ms"])
        self.end_silence_ms = int(cfg["end_silence_ms"])
        self.min_utterance_ms = int(cfg["min_utterance_ms"])
        self.max_utterance_ms = int(float(cfg["max_utterance_s"]) * 1000)
        self.mute_confirm_ms = int(cfg["mute_confirm_ms"])
        pre_roll_frames = int(int(cfg["pre_roll_ms"]) / self.frame_ms)
        self._preroll: deque = deque(maxlen=max(1, pre_roll_frames))
        self.reset()

    def reset(self) -> None:
        self.state = IDLE
        self._frames: list[np.ndarray] = []
        self._speech_ms = 0
        self._silence_ms = 0
        self._last_len = 0
        self._muted_reported = False
        if hasattr(self, "_preroll"):
            self._preroll.clear()

    def feed(self, frame: np.ndarray, level_db: float) -> dict | None:
        """Return an event dict when an utterance completes, else None."""
        self.gate.update_noise(level_db, self.state == SPEECH)

        if self.state == IDLE:
            if level_db <= self.gate.threshold_db and not self._preroll:
                pass
            self._preroll.append(frame)
            if self.gate.is_voice(level_db):
                self.state = SPEECH
                self._frames = list(self._preroll)
                self._speech_ms = self.frame_ms * len(self._frames)
                self._silence_ms = 0
                self._last_len = 0
                self._muted_reported = False
            return None

        # SPEECH / TRAILING
        self._frames.append(frame)
        if level_db >= self.gate.threshold_db:
            self.state = SPEECH
            self._speech_ms += self.frame_ms
            self._silence_ms = 0
            self._muted_reported = False
        else:
            self._silence_ms += self.frame_ms
            self.state = TRAILING

        if self._silence_ms >= self.mute_confirm_ms and not self._muted_reported:
            self._muted_reported = True
            # informational: mic has gone quiet (mute or pause)

        total_ms = len(self._frames) * self.frame_ms
        if self._silence_ms >= self.end_silence_ms or total_ms >= self.max_utterance_ms:
            return self._finish()

        return None

    def _finish(self) -> dict | None:
        audio = np.concatenate(self._frames) if self._frames else np.zeros(0, np.float32)
        speech_ms = self._speech_ms
        reason = "mute" if self._silence_ms >= self.end_silence_ms else "max_length"
        self.reset()
        self.gate.reset()
        if speech_ms < self.min_utterance_ms or audio.size == 0:
            return None
        return {"audio": audio, "speech_ms": speech_ms, "reason": reason}


def list_devices() -> str:
    """Human-readable list of capture options (ALSA cards + Pulse sources)."""
    out = []
    try:
        cards = subprocess.run(["arecord", "-l"], capture_output=True, text=True, timeout=10).stdout
        out.append("ALSA capture devices (use as 'alsa:plughw:<card>,<device>'):\n" + cards.strip())
    except Exception as exc:  # noqa: BLE001
        out.append(f"arecord unavailable: {exc}")
    try:
        res = subprocess.run(
            ["pactl", "list", "short", "sources"], capture_output=True, text=True, timeout=10
        )
        lines = ["PulseAudio sources (use as 'pulse:<name>'):"]
        for line in res.stdout.strip().splitlines():
            parts = line.split("\t")
            if len(parts) >= 2:
                lines.append(f"  {parts[1]}")
        out.append("\n".join(lines))
    except Exception as exc:  # noqa: BLE001
        out.append(f"pactl unavailable: {exc}")
    return "\n\n".join(out)


if __name__ == "__main__":
    print(list_devices())
