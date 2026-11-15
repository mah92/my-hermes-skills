"""Named speaker gallery: enrol a voice once, then label it by name.

A gallery is one JSON file (default `<prefix>/gallery/speakers.json`, mode 0600)
holding, per speaker, the individual embeddings of the enrolment recordings and
their L2-normalised centroid. Matching is a cosine comparison against every
centroid, so adding a sample only costs a dot product per speaker.

Voiceprints are biometric data: the file is created with mode 0600, is expected to
live outside any git repository, and is never sent anywhere.
"""
from __future__ import annotations

import json
import os
import tempfile
import time
from typing import Iterable, Sequence

from .speaker import cosine

VERSION = 1
DEFAULT_PATH = "gallery/speakers.json"
# A phonetically dense sentence, ~8-12 s at normal speed, for enrolment recordings.
ENROL_TEXT = (
    "سلام، من {name} هستم. امروز هوا آفتابی است و با آرامش صحبت می‌کنم. "
    "شمارهٔ سه، چهار، پنج، شش، هفت، هشت، نُه و ده. "
    "لطفاً صدای من را به خاطر بسپار."
)
MASK = 0o600
# Read out once, before the first take: what is about to happen and what to do.
ENROL_INTRO = (
    "سلام. می‌خواهم صدای شما را ثبت کنم تا در گفتگو بشناسمتان. "
    "سه بار جمله‌ای را که می‌گویم، با صدای معمولی و آرام بخوانید. "
    "بعد از هر بار می‌گویم پذیرفته شد یا نه."
)


def default_path(prefix: str) -> str:
    return os.path.join(os.path.expanduser(prefix), DEFAULT_PATH)


def blank(model: str = "", dim: int = 0) -> dict:
    return {"version": VERSION, "model": model, "dim": dim, "speakers": {}}


def load(path: str) -> dict:
    """Read the gallery; a corrupt file is set aside as <path>.corrupt-<stamp>, not lost."""
    path = os.path.expanduser(path)
    try:
        with open(path, encoding="utf-8") as f:
            data = json.load(f)
    except FileNotFoundError:
        return blank()
    except (OSError, json.JSONDecodeError):
        try:
            aside = f"{path}.corrupt-{time.strftime('%Y%m%d-%H%M%S')}"
            os.replace(path, aside)
            print(f"[warn] gallery was unreadable, kept a copy at {aside}")
        except OSError:
            pass
        return blank()
    data.setdefault("version", VERSION)
    data.setdefault("speakers", {})
    return data


def save(path: str, data: dict) -> None:
    path = os.path.expanduser(path)
    os.makedirs(os.path.dirname(path) or ".", exist_ok=True)
    fd, tmp = tempfile.mkstemp(dir=os.path.dirname(path) or ".", suffix=".tmp")
    try:
        os.fchmod(fd, MASK)
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            json.dump(data, f, ensure_ascii=False, indent=1)
        os.replace(tmp, path)
    finally:
        if os.path.exists(tmp):
            os.remove(tmp)
    os.chmod(path, MASK)


def centroid(vectors: Iterable[Sequence[float]]) -> list[float]:
    vecs = [list(v) for v in vectors if v]
    if not vecs:
        return []
    dim = len(vecs[0])
    acc = [0.0] * dim
    for v in vecs:
        if len(v) != dim:
            continue
        for i, x in enumerate(v):
            acc[i] += x
    norm = sum(x * x for x in acc) ** 0.5 or 1.0
    return [x / norm for x in acc]


def add_sample(path: str, name: str, embedding: Sequence[float], model: str = "",
               audio: str = "", duration_s: float = 0.0) -> dict:
    """Add one enrolment sample for `name`; the centroid is recomputed."""
    data = load(path)
    name = name.strip()
    if not name:
        raise ValueError("speaker name is empty")
    if not embedding:
        raise ValueError("empty embedding")
    entry = data["speakers"].setdefault(
        name, {"samples": [], "centroid": [], "created": time.strftime("%Y-%m-%dT%H:%M:%S%z")})
    entry["samples"].append({
        "embedding": [round(float(x), 6) for x in embedding],
        "audio": audio,
        "duration_s": round(float(duration_s), 3),
        "created": time.strftime("%Y-%m-%dT%H:%M:%S%z"),
    })
    entry["centroid"] = [round(x, 6) for x in centroid(s["embedding"] for s in entry["samples"])]
    entry["updated"] = time.strftime("%Y-%m-%dT%H:%M:%S%z")
    data["model"] = model or data.get("model", "")
    data["dim"] = len(embedding)
    save(path, data)
    return entry


def identify(data: dict, embedding, threshold: float = 0.55) -> dict | None:
    """Best matching named speaker, or None. Never raises (numpy input included)."""
    if embedding is None:
        return None
    size = getattr(embedding, "size", None)
    if size == 0 or (size is None and len(embedding) == 0):
        return None
    best = None
    for name, entry in (data.get("speakers") or {}).items():
        score = cosine(embedding, entry.get("centroid") or [])
        if not score:
            continue
        if best is None or score > best["score"]:
            best = {"name": name, "score": round(float(score), 4),
                    "samples": len(entry.get("samples") or []),
                    "matched": bool(score >= threshold)}
    return best


def remove(path: str, name: str) -> bool:
    data = load(path)
    if name not in data.get("speakers", {}):
        return False
    del data["speakers"][name]
    save(path, data)
    return True


def summary(data: dict) -> list[dict]:
    out = []
    for name, entry in sorted((data.get("speakers") or {}).items()):
        samples = entry.get("samples") or []
        out.append({
            "name": name,
            "samples": len(samples),
            "seconds": round(sum(s.get("duration_s", 0) for s in samples), 1),
            "updated": entry.get("updated") or entry.get("created"),
            "consistency": round(_consistency(samples), 3) if len(samples) > 1 else None,
        })
    return out


def _consistency(samples: list[dict]) -> float:
    """Mean pairwise cosine between the samples of one speaker (higher = tighter)."""
    vecs = [s.get("embedding") or [] for s in samples]
    scores = []
    for i in range(len(vecs)):
        for j in range(i + 1, len(vecs)):
            scores.append(cosine(vecs[i], vecs[j]))
    return sum(scores) / len(scores) if scores else 0.0
