"""The voice loop: capture -> VAD/mute -> ASR -> Prime Agent -> TTS -> speaker."""
from __future__ import annotations

import json
import logging
import os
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
from . import denoise as denoise_mod
from . import gallery as gallery_mod
from . import speaker as speaker_mod
from .denoise import HushDenoiser
from .tts import ChatterboxTts

log = logging.getLogger("prime_voice.engine")

DEFAULT_SPEAKER = {
    "enabled": True,
    "model": "",              # empty -> <prefix>/models/speaker/<DEFAULT_MODEL>
    "num_threads": 1,
    "prefix_text": True,      # put the recognised name at the start of the transcript
}


DEFAULT_NARRATION = {
    "enabled": True,
    "min_interval_s": 6.0,
    "max_updates": 15,
    "thinking": "دارم فکر می‌کنم.",
    "still": "هنوز دارم کار می‌کنم.",
    "still_rotation": [
        "دارم کار می‌کنم.",
        "کمی بیشتر طول می‌کشد.",
        "دارم اطلاعات را جمع می‌کنم.",
        "نزدیک پایان کارم.",
    ],
    "tool_done": "نتیجه را گرفتم.",
    "tool_failed": "آن مرحله خطا داد، راه دیگری امتحان می‌کنم.",
    "done": "",
    "tools": {
        "python_repl": "دارم کد را اجرا می‌کنم.",
        "bash": "دارم دستور را در ترمینال اجرا می‌کنم.",
        "terminal": "دارم دستور را در ترمینال اجرا می‌کنم.",
        "edit": "دارم فایل را ویرایش می‌کنم.",
        "write": "دارم فایل را می‌نویسم.",
    },
    "default_tool": "دارم ابزار لازم را اجرا می‌کنم.",
}





def fa_digits(value) -> str:
    """123 -> ۱۲۳ so spoken step numbers match Persian text."""
    return str(value).translate(str.maketrans("0123456789", "۰۱۲۳۴۵۶۷۸۹"))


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
        self.prefix = cfg.get("prefix") or os.getcwd()
        self.agent_cfg = cfg["agent"]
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
        # fail fast: a required denoiser is validated before the heavy models load
        try:
            swept = denoise_mod.sweep_stale_scratch()
            if swept:
                log.info("removed %d stale denoiser scratch dir(s) from a previous run", swept)
        except Exception:                                   # noqa: BLE001
            pass
        self.denoiser = HushDenoiser(cfg.get("denoise") or {}, self.rate)
        self.asr = AsrPipeline(cfg["asr"])
        self.agent = PrimeAgent(cfg["agent"])
        self.tts = ChatterboxTts(cfg["tts"])
        if self.denoiser.enabled:
            log.info("hush denoiser: %s", self.denoiser.binary)
        self._queue: queue.Queue = queue.Queue()
        self._busy = threading.Event()
        self._stop = threading.Event()
        self._worker: threading.Thread | None = None
        self._source: AudioSource | None = None
        # spoken narration while the agent works
        ncfg = dict(DEFAULT_NARRATION)
        ncfg.update((self.cfg.get("agent") or {}).get("narration") or {})
        self.narration = ncfg
        # speaker embeddings: computed in memory per utterance, never written to disk
        scfg = dict(DEFAULT_SPEAKER)
        scfg.update((self.cfg.get("speaker") or {}))
        self.speaker_cfg = scfg
        self.speaker_embedder = None
        if scfg.get("enabled", True):
            model = scfg.get("model") or ""
            if not model:
                model = os.path.join(os.path.dirname(os.path.dirname(
                    os.path.abspath(__file__))), "models", "speaker",
                    speaker_mod.DEFAULT_MODEL)
            self.speaker_embedder = speaker_mod.SpeakerEmbedder(
                model, num_threads=int(scfg.get("num_threads", 1)))
            if not self.speaker_embedder.available:
                log.warning("speaker model not found at %s; embeddings are skipped", model)
                self.speaker_embedder = None
        self._narration_count = 0
        self._narration_last = 0.0
        self._plan_said = False
        self._steps = 0
        self._current_intent = ""
        self._narration_muted_turn = False
        self._narration_lock = threading.Lock()
        # mute detection while the speaker is playing: muting the mic pauses the
        # audio, unmuting continues it (a single toggle).
        self._quiet_frames = 0
        self._loud_frames = 0
        self.mute_margin_db = float(self.acfg.get("mute_margin_db", 6))
        self.mute_hold_ms = float(self.acfg.get("mute_hold_ms", 300))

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

    def _is_social(self, text: str) -> bool:
        """Greetings and one-word replies deserve an answer, not a running commentary."""
        words = text.strip().strip(".!؟?").split()
        if len(words) <= int(self.narration.get("social_max_words", 3)):
            return True
        low = text.strip()
        social = tuple(self.narration.get("social_phrases") or (
            "سلام", "خداحافظ", "خدا حافظ", "بدرود", "ممنون", "مرسی", "متشکرم",
            "خسته نباشی", "خسته نباشید", "حال شما", "حالت چطور", "چطوری",
            "بله", "نه", "باشه", "اوکی", "درست است", "ممنونم"))
        return any(low.startswith(w) for w in social)

    # ------------------------------------------------------------------ #
    # spoken narration (so the user hears what is happening, not only the end)
    # ------------------------------------------------------------------ #
    def _reset_narration(self) -> None:
        with self._narration_lock:
            self._narration_count = 0
            self._narration_last = 0.0
        self._plan_said = False
        self._steps = 0
        self._current_intent = ""

    def _speaker_name(self, raw, text: str) -> str | None:
        """Name the speaker of this utterance from the enrolment gallery.

        Nothing is written to disk: the embedding is computed in memory, compared with
        the gallery centroids, and dropped. Utterance audio is never retained.
        """
        if not self.speaker_cfg.get("enabled", True) or self.speaker_embedder is None:
            return None
        try:
            vec = self.speaker_embedder.embed(raw, int(self.acfg["sample_rate"]))
        except Exception as exc:                            # noqa: BLE001
            log.warning("speaker embedding failed: %s", exc)
            return None
        match = self._gallery_labeler(vec)
        if not match:
            return None
        if match.get("matched"):
            log.info("speaker: %s (%.3f)", match["name"], match["score"])
            return match["name"]
        log.info("speaker unknown; nearest %s (%.3f)", match.get("name"), match.get("score", 0.0))
        return None

    def _gallery_labeler(self, embedding):
        """Name the voice from the enrolment gallery, if one exists."""
        cfg = self.cfg.get("gallery") or {}
        if not cfg.get("enabled", True) or not embedding:
            return None
        data = gallery_mod.load(cfg.get("path") or gallery_mod.default_path(self.prefix))
        if not data.get("speakers"):
            return None
        return gallery_mod.identify(data, embedding, float(cfg.get("threshold", 0.55)))

    def _say_progress(self, text: str, force: bool = False) -> None:
        if not text or not self.narration.get("enabled", True):
            return
        if getattr(self, "_narration_muted_turn", False):
            log.info("narration suppressed (social turn): %s", text)
            return
        now = time.time()
        with self._narration_lock:
            if self._narration_count >= int(self.narration.get("max_updates", 5)):
                return
            gap = float(self.narration.get("min_interval_s", 10))
            if not force and now - self._narration_last < gap:
                return
            self._narration_last = now
            self._narration_count += 1
            n = self._narration_count
        log.info("narration %d: %s", n, text)
        self.hooks.state("progress", text=text, index=n)
        try:
            if self.play:
                self.tts.speak(text)
            else:
                log.info("narration not played (--no-play)")
        except Exception as exc:                            # noqa: BLE001
            log.exception("narration tts failed")
            self.hooks.error(f"TTS: {exc}")

    def _mute_watch(self, level: float) -> None:
        """Pause/resume playback when the microphone is muted and unmuted."""
        hold = max(1, int(self.mute_hold_ms / max(1, int(self.acfg["frame_ms"]))))
        threshold = self.gate.threshold_db - self.mute_margin_db
        if level < threshold:
            self._quiet_frames += 1
            self._loud_frames = 0
        else:
            self._loud_frames += 1
            self._quiet_frames = 0
        if self._quiet_frames == hold and self.tts.pause():
            self.hooks.state("playback_paused", level_db=round(level, 1))
        elif self._loud_frames == hold and self.tts.resume():
            self.hooks.state("playback_resumed", level_db=round(level, 1))

    # what the agent is actually doing: matched against the tool name and, for the
    # python REPL, against the code it is about to run. Order matters (first hit wins).
    INTENT_PATTERNS = (
        ("weather", ("live.weather", "weather(", "open-meteo", "open_meteo")),
        ("headlines", ("live.headlines", "headlines(", "rss")),
        ("search", ("live.search", "web_search", "searx")),
        ("fetch", ("live.fetch", "fetch_url", "urlopen", "requests.get")),
        ("image", ("attach_image", "vision", "mmproj")),
        ("ocr", ("xiaomiocr", "ocr", "pdftoppm")),
        ("translate", ("mt_service", "translate")),
        ("diagram", ("excalidraw", "diagram")),
        ("notes", ("obsidian", "vault")),
        ("file_write", ("write_text", "open(", ">>", "tee ")),
        ("shell", ("subprocess", "bash(", "os.system")),
        ("calc", ("print(", "math.", "sum(", "round(")),
    )

    def _intent(self, ev: dict) -> str:
        """A short Persian phrase for what this tool call is doing."""
        tool = str(ev.get("toolName") or "")
        args = ev.get("args") or {}
        code = " ".join(str(v) for v in args.values()) if isinstance(args, dict) else ""
        haystack = f"{tool} {code}"
        labels = self.narration.get("intents") or {}
        for key, needles in self.INTENT_PATTERNS:
            if any(n in haystack for n in needles):
                if labels.get(key):
                    return labels[key]
        if labels.get(tool):
            return labels[tool]
        return (self.narration.get("tools") or {}).get(tool) \
            or self.narration.get("default_tool") or "کار لازم را انجام می‌دهم"

    def _on_agent_event(self, ev: dict) -> None:
        """Decide what to say out loud from a prime-agent event.

        The first spoken line carries the plan ("first I do X, then I summarise"),
        because the user asked to always hear what is going on and what comes next;
        later tool calls are numbered steps and the last one announces the summary.
        """
        kind = ev.get("type")
        if kind == "tool_execution_start":
            intent = self._intent(ev)
            self._current_intent = intent
            if not self._plan_said:
                self._plan_said = True
                tmpl = self.narration.get("plan") or "باشه. اول {intent}، بعد جمع‌بندی می‌کنم."
                self._say_progress(tmpl.format(intent=intent), force=True)
            else:
                self._steps += 1
                tmpl = self.narration.get("step") or "مرحلهٔ {n_fa}: {intent}."
                self._say_progress(tmpl.format(n=self._steps + 1,
                                              n_fa=fa_digits(self._steps + 1),
                                              intent=intent))
        elif kind == "tool_execution_end":
            if ev.get("isError"):
                self._say_progress(self.narration.get("tool_failed") or "")
            else:
                tmpl = self.narration.get("intent_done") or "انجام شد."
                self._say_progress(tmpl.format(intent=self._current_intent or ""))
        elif kind == "turn_start":
            # the plan line is spoken on the first tool call, so stay quiet here
            if not self.narration.get("speak_thinking_on_start", False):
                return
            self._say_progress(self.narration.get("thinking") or "", force=True)

    def _narration_keeper(self, stop: threading.Event, started: float) -> None:
        """If nothing has been said for a while, say that work is still going."""
        gap = float(self.narration.get("min_interval_s", 6))
        rotation = [words for words in
                    (self.narration.get("still_rotation") or []) if words]
        idx = 0
        warmup = float(self.narration.get("still_after_s", 12))
        while not stop.wait(gap):
            if time.time() - started < gap:
                continue
            if not getattr(self, "_plan_said", False) and time.time() - started < warmup:
                continue
            line = (self.narration.get("still") or "")
            if rotation:
                line = rotation[idx % len(rotation)]
                idx += 1
            self._say_progress(line)

    def _handle(self, item: dict) -> None:
        raw: np.ndarray = item["audio"]
        audio = self.denoiser.enhance(raw)
        self.hooks.state("transcribing", speech_ms=item["speech_ms"], reason=item["reason"])
        text = self.asr.finish(audio)
        if not text:
            log.info("empty transcript, ignored")
            self.hooks.state("listening")
            return
        log.info("utterance (%s, %.1fs speech): %s", item["reason"], item["speech_ms"] / 1000, text)
        name = self._speaker_name(raw, text)
        if name and self.speaker_cfg.get("prefix_text", True):
            text_for_agent = f"{name}: {text}"
        else:
            text_for_agent = text
        self.hooks.utterance(text, {"speech_ms": item["speech_ms"], "reason": item["reason"],
                                    "speaker": name})
        self._reset_narration()
        self._narration_muted_turn = self._is_social(text)
        if self._narration_muted_turn:
            log.info("short/social utterance: narration stays quiet this turn")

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
        self._quiet_frames = 0
        self._loud_frames = 0
        self._narration_count = 0
        self._narration_last = 0.0
        self._plan_said = False
        self._steps = 0
        self._current_intent = ""
        started = time.time()
        stop_narration = threading.Event()
        if self.narration.get("enabled", True):
            threading.Thread(target=self._narration_keeper,
                             args=(stop_narration, started), daemon=True).start()
        try:
            answer = self.agent.ask(text_for_agent, on_event=self._on_agent_event)
        finally:
            stop_narration.set()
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
                self._mute_watch(dbfs(frame))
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
