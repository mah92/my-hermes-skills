"""Shenava-Koochik ASR through sherpa-onnx: streaming partials + offline final."""
from __future__ import annotations

import logging
import os
import time

import numpy as np

log = logging.getLogger("prime_voice.asr")


def _model_file(directory: str) -> str:
    int8 = os.path.join(directory, "model.int8.onnx")
    if os.path.exists(int8):
        return int8
    plain = os.path.join(directory, "model.onnx")
    if os.path.exists(plain):
        return plain
    raise FileNotFoundError(f"no model.int8.onnx / model.onnx in {directory}")


class StreamingAsr:
    """NeMo-CTC streaming recognizer used while the mic is live."""

    def __init__(self, model_dir: str, num_threads: int = 4, sample_rate: int = 16000):
        import sherpa_onnx

        model = _model_file(model_dir)
        tokens = os.path.join(model_dir, "tokens.txt")
        t0 = time.time()
        self._rec = sherpa_onnx.OnlineRecognizer.from_nemo_ctc(
            model=model, tokens=tokens, num_threads=num_threads, sample_rate=sample_rate
        )
        self.sample_rate = sample_rate
        self._stream = None
        self._last_text = ""
        self._last_emit = 0.0
        log.info("streaming ASR loaded in %.2fs (%s)", time.time() - t0, os.path.basename(model))

    def begin(self) -> None:
        self._stream = self._rec.create_stream()
        self._last_text = ""
        self._last_emit = 0.0

    def feed(self, audio: np.ndarray) -> None:
        if self._stream is None:
            self.begin()
        self._stream.accept_waveform(self.sample_rate, audio)
        while self._rec.is_ready(self._stream):
            self._rec.decode_stream(self._stream)

    def partial(self, min_interval_s: float = 0.4) -> str | None:
        if self._stream is None:
            return None
        now = time.time()
        if now - self._last_emit < min_interval_s:
            return None
        text = " ".join(self._rec.get_result(self._stream).split())
        if text and text != self._last_text:
            self._last_text = text
            self._last_emit = now
            return text
        return None

    def final(self) -> str:
        if self._stream is None:
            return ""
        while self._rec.is_ready(self._stream):
            self._rec.decode_stream(self._stream)
        text = " ".join(self._rec.get_result(self._stream).split())
        self._stream = None
        return text or self._last_text


class OfflineAsr:
    """Non-streaming CTC model used for the accurate final transcript."""

    def __init__(self, model_dir: str, num_threads: int = 4, sample_rate: int = 16000):
        import sherpa_onnx

        model = _model_file(model_dir)
        tokens = os.path.join(model_dir, "tokens.txt")
        t0 = time.time()
        self._rec = sherpa_onnx.OfflineRecognizer.from_nemo_ctc(
            model=model, tokens=tokens, num_threads=num_threads, sample_rate=sample_rate
        )
        self.sample_rate = sample_rate
        log.info("offline ASR loaded in %.2fs (%s)", time.time() - t0, os.path.basename(model))

    def transcribe(self, audio: np.ndarray) -> str:
        stream = self._rec.create_stream()
        stream.accept_waveform(self.sample_rate, audio)
        self._rec.decode_stream(stream)
        return " ".join(stream.result.text.split())


class AsrPipeline:
    """Streaming for live partials; offline model for the final transcript."""

    def __init__(self, cfg: dict):
        self.streaming: StreamingAsr | None = None
        self.offline: OfflineAsr | None = None
        self.use_offline = bool(cfg.get("use_offline_final", True))
        threads = int(cfg.get("num_threads", 4))
        sdir = (cfg.get("streaming_dir") or "").strip()
        odir = (cfg.get("offline_dir") or "").strip()
        if sdir:
            self.streaming = StreamingAsr(sdir, threads)
        if self.use_offline and odir:
            try:
                self.offline = OfflineAsr(odir, threads)
            except Exception as exc:  # noqa: BLE001
                log.warning("offline ASR unavailable (%s); falling back to streaming", exc)
        if not self.streaming and not self.offline:
            raise RuntimeError("no ASR model configured: set asr.streaming_dir/asr.offline_dir")

    # -- utterance lifecycle ------------------------------------------------ #
    def begin(self) -> None:
        if self.streaming:
            self.streaming.begin()

    def feed(self, audio: np.ndarray) -> None:
        if self.streaming:
            self.streaming.feed(audio)

    def partial(self) -> str | None:
        return self.streaming.partial() if self.streaming else None

    def finish(self, audio: np.ndarray) -> str:
        streaming_text = self.streaming.final() if self.streaming else ""
        if self.offline is not None and audio.size:
            text = self.offline.transcribe(audio)
            if text:
                return text
        return streaming_text
