"""Speaker embeddings for the voice gateway.

An embedding is computed in memory for every utterance and thrown away — the gateway
keeps **no** audio and **no** vector on disk. The only persisted voice data is the
enrolment gallery (`gallery.py`), which holds one centroid per named speaker.

The model is a sherpa-onnx speaker-embedding ONNX file (3D-Speaker CAM++ by default,
192-dimensional, language-agnostic enough for Persian). Embeddings are L2-normalised,
so the cosine similarity of two vectors is just their dot product.
"""
from __future__ import annotations

import math
import os
import time
from typing import Sequence

import numpy as np

DEFAULT_MODEL = "3dspeaker_speech_campplus_sv_zh_en_16k-common_advanced.onnx"


def _l2(vec: Sequence[float]) -> list[float]:
    norm = math.sqrt(sum(v * v for v in vec)) or 1.0
    return [v / norm for v in vec]


def cosine(a, b) -> float:
    """Cosine similarity of two embeddings (accepts lists or numpy arrays)."""
    if a is None or b is None:
        return 0.0
    try:
        a, b = np.asarray(a, dtype=np.float64).ravel(), np.asarray(b, dtype=np.float64).ravel()
    except (TypeError, ValueError):
        return 0.0
    if a.size == 0 or b.size == 0 or a.size != b.size:
        return 0.0
    dot = float(np.dot(a, b))
    na = float(np.linalg.norm(a)) or 1.0
    nb = float(np.linalg.norm(b)) or 1.0
    return dot / (na * nb)


class SpeakerEmbedder:
    """Thin wrapper over sherpa-onnx's SpeakerEmbeddingExtractor."""

    def __init__(self, model_path: str, num_threads: int = 1, provider: str = "cpu"):
        self.model_path = os.path.expanduser(model_path)
        self._extractor = None
        self._num_threads = max(1, int(num_threads))
        self._provider = provider

    @property
    def available(self) -> bool:
        return os.path.isfile(self.model_path)

    def _load(self):
        if self._extractor is not None:
            return self._extractor
        import sherpa_onnx

        cfg = sherpa_onnx.SpeakerEmbeddingExtractorConfig(
            model=self.model_path,
            num_threads=self._num_threads,
            provider=self._provider,
            debug=False,
        )
        self._extractor = sherpa_onnx.SpeakerEmbeddingExtractor(cfg)
        return self._extractor

    @property
    def dim(self) -> int:
        return int(self._load().dim)

    def embed(self, samples: "np.ndarray", sample_rate: int) -> list[float]:
        """Embedding for float32 mono samples in [-1, 1]."""
        ex = self._load()
        stream = ex.create_stream()
        stream.accept_waveform(sample_rate, np.asarray(samples, dtype=np.float32))
        stream.input_finished()
        if not ex.is_ready(stream):
            return []
        # sherpa-onnx >= 1.12 names it compute(); older builds had compute_embedding()
        fn = getattr(ex, "compute", None) or getattr(ex, "compute_embedding")
        return _l2(list(fn(stream)))
