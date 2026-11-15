"""Chatterbox Persian TTS + local playback with an echo guard."""
from __future__ import annotations

import logging
import os
import re
import signal
import subprocess
import time
import wave
from pathlib import Path

log = logging.getLogger("prime_voice.tts")

CODE_FENCE = re.compile(r"```.*?```", re.S)
INLINE_CODE = re.compile(r"`([^`]*)`")
MD_LINK = re.compile(r"\[([^\]]+)\]\([^)]*\)")
URL = re.compile(r"https?://\S+")
EMOJI = re.compile(
    "[" "\U0001F300-\U0001FAFF" "\U00002600-\U000027BF" "\U0001F1E6-\U0001F1FF" "\u200d\ufe0f" "]"
)
MD_MARKS = re.compile(r"(\*\*|__|~~|^#+\s*|^\s*[-*+]\s+)", re.M)


def clean_for_speech(text: str, max_chars: int = 900) -> str:
    """Turn a chat-style answer into something worth hearing."""
    text = CODE_FENCE.sub(" ", text)
    text = MD_LINK.sub(r"\1", text)
    text = URL.sub(" ", text)
    text = INLINE_CODE.sub(r"\1", text)
    text = MD_MARKS.sub("", text)
    text = EMOJI.sub("", text)
    text = text.replace("|", " ").replace(">", " ")
    text = re.sub(r"[ \t]+", " ", text)
    text = re.sub(r"\n{2,}", "\n", text).strip()
    if len(text) <= max_chars:
        return text
    cut = text[:max_chars]
    for sep in ("۔", ".", "!", "?", "؛", "\n"):
        idx = cut.rfind(sep)
        if idx > max_chars * 0.6:
            return cut[: idx + 1].strip()
    return cut.strip()


def split_chunks(text: str, chunk_chars: int = 220) -> list[str]:
    """Chatterbox degrades past ~240 chars, so split on sentence boundaries."""
    text = re.sub(r"\s+", " ", text).strip()
    if not text:
        return []
    sentences = re.split(r"(?<=[.!?؟۔؛:])\s+", text)
    chunks: list[str] = []
    current = ""
    for sentence in sentences:
        if len(sentence) > chunk_chars:  # hard split very long sentence
            words = sentence.split()
            buf = ""
            for w in words:
                if len(buf) + len(w) + 1 > chunk_chars:
                    if buf:
                        chunks.append(buf.strip())
                    buf = w
                else:
                    buf = f"{buf} {w}".strip()
            if buf:
                chunks.append(buf.strip())
            continue
        if len(current) + len(sentence) + 1 > chunk_chars and current:
            chunks.append(current.strip())
            current = sentence
        else:
            current = f"{current} {sentence}".strip()
    if current:
        chunks.append(current.strip())
    return chunks


def wav_duration(path: str) -> float:
    try:
        with wave.open(path, "rb") as f:
            return f.getnframes() / float(f.getframerate() or 1)
    except Exception:  # noqa: BLE001
        return 0.0


class ChatterboxTts:
    def __init__(self, cfg: dict):
        self.cfg = cfg
        self.cache_dir = Path(cfg["cache_dir"])
        self.cache_dir.mkdir(parents=True, exist_ok=True)

    def synthesize(self, text: str, out_path: str | None = None) -> str:
        out_path = out_path or str(self.cache_dir / f"say-{int(time.time()*1000)}.wav")
        cmd = [self.cfg["command"], text, out_path]
        if self.cfg.get("voice"):
            cmd += ["--voice", self.cfg["voice"]]
        t0 = time.time()
        proc = subprocess.run(cmd, capture_output=True, text=True, timeout=300)
        if proc.returncode != 0 or not os.path.exists(out_path):
            raise RuntimeError(f"chatterbox failed ({proc.returncode}): {proc.stderr[-400:]}")
        log.info("tts %.1fs for %d chars -> %s", time.time() - t0, len(text), os.path.basename(out_path))
        return out_path

    def play(self, path: str) -> float:
        """Play one wav, keeping the process handle so it can be paused."""
        cmd = [self.cfg.get("play_cmd") or "paplay"]
        if self.cfg.get("sink"):
            cmd.append(f"--device={self.cfg['sink']}")
        cmd.append(path)
        proc = subprocess.Popen(cmd, stdout=subprocess.DEVNULL,
                                stderr=subprocess.PIPE, text=True)
        self._player = proc
        self._paused = False
        try:
            _, err = proc.communicate(timeout=300)
        except subprocess.TimeoutExpired:
            proc.kill()
            raise RuntimeError("playback timed out") from None
        finally:
            self._player = None
            self._paused = False
        if proc.returncode not in (0, -signal.SIGSTOP if self._paused else 0):
            if proc.returncode != 0:
                raise RuntimeError(f"playback failed: {(err or '')[-300:]}")
        return wav_duration(path)

    # --- pause / resume while the user mutes the microphone ---------------
    def pause(self) -> bool:
        """Freeze the current playback (SIGSTOP); returns True if it acted."""
        proc = getattr(self, "_player", None)
        if proc is None or proc.poll() is not None or getattr(self, "_paused", False):
            return False
        try:
            os.kill(proc.pid, signal.SIGSTOP)
        except OSError as exc:
            log.warning("cannot pause playback: %s", exc)
            return False
        self._paused = True
        log.info("playback paused")
        return True

    def resume(self) -> bool:
        """Continue a frozen playback (SIGCONT)."""
        proc = getattr(self, "_player", None)
        if proc is None or not getattr(self, "_paused", False):
            return False
        try:
            os.kill(proc.pid, signal.SIGCONT)
        except OSError as exc:
            log.warning("cannot resume playback: %s", exc)
            return False
        self._paused = False
        log.info("playback resumed")
        return True

    @property
    def is_paused(self) -> bool:
        return bool(getattr(self, "_paused", False))

    _player = None
    _paused = False

    def speak(self, text: str, on_chunk=None) -> list[str]:
        """Synthesize + play sentence by sentence; returns played files."""
        spoken = clean_for_speech(text, int(self.cfg.get("max_chars", 900)))
        played: list[str] = []
        for chunk in split_chunks(spoken, int(self.cfg.get("chunk_chars", 220))):
            path = self.synthesize(chunk)
            played.append(path)
            if on_chunk:
                on_chunk(path)
            self.play(path)
        return played
