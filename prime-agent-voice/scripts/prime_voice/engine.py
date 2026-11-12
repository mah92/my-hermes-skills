"""The voice loop: capture -> VAD/mute -> ASR -> Prime Agent -> TTS -> speaker."""
from __future__ import annotations

import logging
import queue
import threading
import time
from dataclasses import dataclass, field
from typing import Callable

import numpy as np

from .agent import PrimeAgent
from .asr import AsrPipeline
from .audio import AudioSource, EnergyGate, SourceSpec, UtteranceSegmenter, dbfs
from .commands import RESET_PHRASES, is_reset
from .denoise import HushDenoiser
from .tts import ChatterboxTts

log = logging.getLogger("prime_voice.engine")


@dataclass
class Hooks:
    """Every state change of the loop goes through here (plugin surface)."""

    on_state: Callable[[str, dict], None] | None = None
    on_partial: Callable[[str], None] | None = None
    on_utterance: Callable[[str, dict], None] | None = None
    on_answer: Callable[[str], None] | None = None
    on_error: Callable[[str], None] | None = None

    def state(self, name: str, **info) -> None:
        if self.on_state:
            try:
                self.on_state(name, info)
            except Exception:  # noqa: BLE001
                log.exception("on_state hook failed")

    def partial(self, text: str) -> None:
        if self.on_partial:
            try:
                self.on_partial(text)
            except Exception:  # noqa: BLE001
                log.exception("on_partial hook failed")

    def utterance(self, text: str, info: dict) -> None:
        if self.on_utterance:
            try:
                self.on_utterance(text, info)
            except Exception:  # noqa: BLE001
                log.exception("on_utterance hook failed")

    def answer(self, text: str) -> None:
        if self.on_answer:
            try:
                self.on_answer(text)
            except Exception:  # noqa: BLE001
                log.exception("on_answer hook failed")

    def error(self, message: str) -> None:
        if self.on_error:
            try:
                self.on_error(message)
            except Exception:  # noqa: BLE001
                log.exception("on_error hook failed")


class VoiceEngine:
    def __init__(self, cfg, hooks: Hooks | None = None, once: bool = False,
                 wav: str | None = None, realtime: bool = True, play: bool = True):
        self.cfg = cfg.raw
        self.acfg = cfg["audio"]
        self.hooks = hooks or Hooks()
        self.once = once
        self.wav = wav
        self.realtime = realtime
        self.play = play
        self.spec = SourceSpec.parse(self.acfg["source"])
        extra = [s for s in (self.acfg.get("sources") or []) if s]
        ordered = [str(self.spec)] + [s for s in extra if s != str(self.spec)]
        self.specs = [SourceSpec.parse(s) for s in ordered]
        self.rate = int(self.acfg["sample_rate"])
        self.gate = EnergyGate(self.acfg)
        self.segmenter = UtteranceSegmenter(self.acfg, self.gate)
        self.asr = AsrPipeline(cfg["asr"])
        self.agent = PrimeAgent(cfg["agent"])
        self.tts = ChatterboxTts(cfg["tts"])
        self.denoiser = HushDenoiser(cfg.get("denoise") or {}, self.rate)
        if self.denoiser.enabled:
            log.info("hush denoiser: %s", self.denoiser.binary if self.denoiser.available()
                     else "enabled but binary not found -- running without denoising")
        self._queue: queue.Queue = queue.Queue()
        self._busy = threading.Event()
        self._stop = threading.Event()
        self._worker: threading.Thread | None = None
        self._source: AudioSource | None = None

    # ------------------------------------------------------------------ #
    # worker: final ASR -> agent -> speech
    # ------------------------------------------------------------------ #
    def _start_worker(self) -> None:
        self._worker = threading.Thread(target=self._worker_loop, name="agent-worker", daemon=True)
        self._worker.start()

    def _worker_loop(self) -> None:
        while not self._stop.is_set():
            try:
                item = self._queue.get(timeout=0.5)
            except queue.Empty:
                continue
            self._busy.set()
            try:
                self._handle(item)
            except Exception as exc:  # noqa: BLE001
                log.exception("utterance failed")
                self.hooks.error(str(exc))
                self.hooks.state("listening")
            finally:
                self._busy.clear()
                if self.once:
                    self._stop.set()

    def _is_reset(self, text: str) -> bool:
        phrases = tuple(self.cfg["agent"].get("reset_phrases") or RESET_PHRASES)
        return is_reset(text, phrases)

    def _handle(self, item: dict) -> None:
        audio: np.ndarray = item["audio"]
        audio = self.denoiser.enhance(audio)
        self.hooks.state("transcribing", speech_ms=item["speech_ms"], reason=item["reason"])
        text = self.asr.finish(audio)
        if not text:
            log.info("empty transcript, ignored")
            self.hooks.state("listening")
            return
        log.info("utterance (%s, %.1fs speech): %s", item["reason"], item["speech_ms"] / 1000, text)
        self.hooks.utterance(text, {"speech_ms": item["speech_ms"], "reason": item["reason"]})

        if self._is_reset(text):
            reply = self.cfg["agent"].get("reset_reply") or "جلسه جدید آماده است."
            log.info("reset keyword recognised; starting a new session")
            self.agent.reset()
            self.hooks.state("reset")
            self.hooks.answer(reply)
            try:
                if self.play:
                    self.tts.speak(reply)
                else:
                    log.info("playback skipped (--no-play)")
            except Exception as exc:  # noqa: BLE001
                log.exception("tts failed")
                self.hooks.error(f"TTS: {exc}")
            time.sleep(float(self.acfg.get("echo_guard_ms", 450)) / 1000.0)
            self.hooks.state("listening")
            return

        self.hooks.state("thinking")
        answer = self.agent.ask(text)
        if not answer:
            self.hooks.error("prime-agent returned an empty answer")
            self.hooks.state("listening")
            return
        self.hooks.answer(answer)

        self.hooks.state("speaking")
        try:
            if self.play:
                self.tts.speak(answer)
            else:
                log.info("playback skipped (--no-play)")
        except Exception as exc:  # noqa: BLE001
            log.exception("tts failed")
            self.hooks.error(f"TTS: {exc}")
        # let the room settle so the tail of the speaker output is not transcribed
        time.sleep(float(self.acfg.get("echo_guard_ms", 450)) / 1000.0)
        self.hooks.state("listening")

    # ------------------------------------------------------------------ #
    # capture loop
    # ------------------------------------------------------------------ #
    def _calibrate(self, source: AudioSource) -> None:
        frames_needed = max(5, int(int(self.acfg["calibrate_ms"]) / int(self.acfg["frame_ms"])))
        levels = []
        for _ in range(frames_needed):
            frame = source.read_frame()
            if frame is None:
                break
            levels.append(dbfs(frame))
        self.gate.calibrate(levels)
        log.info(
            "calibrated: floor=%.1f dBFS threshold=%.1f dBFS%s",
            self.gate.noise_floor_db, self.gate.threshold_db,
            " (source looks MUTED)" if self.gate.muted else "",
        )

    def run(self) -> None:
        self._start_worker()
        backoff = 1.0
        if self.wav:
            from .audio import FileSource

            source = FileSource(self.wav, self.rate, int(self.acfg["frame_ms"]),
                                realtime=self.realtime)
            self.hooks.state("starting", source=f"file:{self.wav}")
            self._source = source
            try:
                self._calibrate(source)
                source.start()  # rewind: calibration consumed the first frames
                self.hooks.state("listening")
                try:
                    self._capture_loop(source)
                except RuntimeError as exc:
                    if "capture stream ended" not in str(exc):
                        raise
            finally:
                source.stop()
                self._source = None
            self._stop.wait(timeout=float(self.cfg["agent"]["timeout_s"]) + 60)
            return
        self.hooks.state("starting", sources=", ".join(str(s) for s in self.specs))
        backoff = 1.0
        idx = 0
        while not self._stop.is_set():
            spec = self.specs[idx % len(self.specs)]
            source = AudioSource(spec, self.rate, int(self.acfg["frame_ms"]))
            try:
                source.start()
                time.sleep(0.15)
                if not self._source_alive(source):
                    raise RuntimeError("no audio frames (device busy, missing, or unplugged)")
            except Exception as exc:  # noqa: BLE001
                log.error("cannot open source %s: %s", spec, exc)
                self.hooks.error(f"cannot open {spec}: {exc}")
                idx += 1
                if idx % len(self.specs) == 0:
                    if self.once:
                        return
                    log.warning("no usable source; retrying in %.1fs", backoff)
                    time.sleep(backoff)
                    backoff = min(backoff * 2, 15.0)
                continue
            self._source = source
            try:
                self._calibrate(source)
                self.hooks.state("listening", source=str(spec))
                backoff = 1.0
                self._capture_loop(source)
            except Exception as exc:  # noqa: BLE001
                log.warning("capture from %s ended: %s", spec, exc)
            finally:
                source.stop()
                self._source = None
            if self._stop.is_set() or self.once:
                break
            idx += 1  # USB first, then Bluetooth / other sources
            time.sleep(0.3)

    def _source_alive(self, source: AudioSource) -> bool:
        for _ in range(20):  # ~0.6 s
            frame = source.read_frame()
            if frame is not None:
                return True
        return False

    def _capture_loop(self, source: AudioSource) -> None:
        speaking_state = False
        partial_seen = ""
        while not self._stop.is_set():
            frame = source.read_frame()
            if frame is None:
                raise RuntimeError("capture stream ended")

            # agent/TTS turn in progress: keep draining, never transcribe the speaker
            if self._busy.is_set():
                if speaking_state:
                    speaking_state = False
                    self.segmenter.reset()
                    partial_seen = ""
                continue

            level = dbfs(frame)
            event = self.segmenter.feed(frame, level)

            if self.segmenter.state == "speech" and not speaking_state:
                speaking_state = True
                partial_seen = ""
                self.asr.begin()
                self.hooks.state("speech", level_db=round(level, 1))
            elif self.segmenter.state == "idle":
                speaking_state = False

            if self.segmenter.state in ("speech", "trailing"):
                self.asr.feed(frame)
                partial = self.asr.partial()
                if partial and partial != partial_seen:
                    partial_seen = partial
                    self.hooks.partial(partial)

            if event is not None:
                speaking_state = False
                partial_seen = ""
                self.hooks.state("processing", speech_ms=event["speech_ms"])
                self._queue.put(event)

    def stop(self) -> None:
        self._stop.set()
        if self._source:
            self._source.stop()


def setup_logging(cfg) -> None:
    from pathlib import Path

    log_cfg = cfg["log"]
    path = Path(log_cfg["file"])
    path.parent.mkdir(parents=True, exist_ok=True)
    handlers: list[logging.Handler] = [logging.StreamHandler()]
    handlers.append(logging.FileHandler(path, encoding="utf-8"))
    logging.basicConfig(
        level=getattr(logging, str(log_cfg.get("level", "INFO")).upper(), logging.INFO),
        format="%(asctime)s %(levelname)-7s %(name)s: %(message)s",
        handlers=handlers,
    )
