"""Configuration loading with path resolution relative to the project root."""
from __future__ import annotations

import json
import os
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parent.parent


def _resolve(p: str | None) -> str:
    """Relative paths in the config are relative to the project root."""
    if not p:
        return ""
    p = os.path.expanduser(p)
    return p if os.path.isabs(p) else str((ROOT / p).resolve())


def _merge(base: dict, override: dict) -> dict:
    out = dict(base)
    for k, v in override.items():
        if k in out and isinstance(out[k], dict) and isinstance(v, dict):
            out[k] = _merge(out[k], v)
        else:
            out[k] = v
    return out


DEFAULTS: dict[str, Any] = {
    "audio": {
        "source": "pulse:default",
        "sample_rate": 16000,
        "frame_ms": 30,
        "calibrate_ms": 900,
        "min_speech_db": -48.0,
        "speech_margin_db": 9.0,
        "speech_onset_frames": 3,
        "mute_confirm_ms": 350,
        "end_silence_ms": 900,
        "min_utterance_ms": 400,
        "max_utterance_s": 30,
        "echo_guard_ms": 450,
        "pre_roll_ms": 300,
    },
    "asr": {
        "streaming_dir": "",
        "offline_dir": "",
        "use_offline_final": True,
        "num_threads": 4,
        "partial_interval_ms": 400,
    },
    "agent": {
        "binary": "prime-agent",
        "provider": "avalai",
        "model": "deepseek-flash",
        "cwd": "work",
        "session_dir": "work/.sessions",
        "timeout_s": 180,
        "offline": True,
        "system_prompt": "",
    },
    "tts": {
        "command": "",
        "voice": "",
        "max_chars": 900,
        "chunk_chars": 220,
        "play_cmd": "paplay",
        "sink": "",
        "cache_dir": "cache/tts",
    },
    "log": {"file": "logs/prime-voice.log", "level": "INFO"},
}


@dataclass
class Config:
    raw: dict = field(default_factory=dict)
    path: str = ""

    @classmethod
    def load(cls, path: str | None = None) -> "Config":
        explicit = path or os.environ.get("PRIME_VOICE_CONFIG")
        path = explicit or str(ROOT / "config.json")
        data: dict = {}
        if explicit and not os.path.exists(path):
            raise SystemExit(f"[fatal] config file not found: {path}")
        if os.path.exists(path):
            data = json.loads(Path(path).read_text(encoding="utf-8"))
        cfg = cls(raw=_merge(DEFAULTS, data), path=path)
        cfg.apply_paths()
        return cfg

    def apply_paths(self) -> None:
        g = self.raw.setdefault("gallery", {})
        g.setdefault("enabled", True)
        g.setdefault("path", "gallery/speakers.json")
        g.setdefault("threshold", 0.55)
        g["path"] = _resolve(g["path"])
        sp = self.raw.setdefault("speaker", {})
        if sp.get("model"):
            sp["model"] = _resolve(sp["model"])
        self.raw.setdefault("prefix", str(ROOT))
        a = self.raw["agent"]
        a["cwd"] = _resolve(a["cwd"])
        a["session_dir"] = _resolve(a["session_dir"])
        self.raw["tts"]["cache_dir"] = _resolve(self.raw["tts"]["cache_dir"])
        self.raw["log"]["file"] = _resolve(self.raw["log"]["file"])
        self.raw["tts"]["command"] = (
            os.path.expanduser(self.raw["tts"]["command"]) if self.raw["tts"]["command"] else ""
        )

    def __getitem__(self, section: str) -> dict:
        return self.raw[section]

    def get(self, dotted: str, default=None):
        node: Any = self.raw
        for part in dotted.split("."):
            if not isinstance(node, dict) or part not in node:
                return default
            node = node[part]
        return node
