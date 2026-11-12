"""Gateway plugin entry point.

A tiny plugin contract so this voice loop can be hosted by a gateway process
(or imported by another Python service) instead of running as its own daemon.
`create_plugin(config_path)` returns an object with start()/stop()/status().
"""
from __future__ import annotations

import threading
from dataclasses import asdict

from .config import Config
from .engine import Hooks, VoiceEngine, setup_logging


class PrimeVoicePlugin:
    name = "prime-voice"
    version = "0.1.0"

    def __init__(self, config_path: str | None = None, hooks: Hooks | None = None):
        self.config_path = config_path
        self.external_hooks = hooks
        self._engine: VoiceEngine | None = None
        self._thread: threading.Thread | None = None
        self._status: dict = {"state": "stopped"}

    # -- lifecycle ---------------------------------------------------------- #
    def start(self) -> dict:
        cfg = Config.load(self.config_path)
        setup_logging(cfg)
        hooks = self.external_hooks or Hooks()
        base_state = hooks.on_state
        base_error = hooks.on_error

        def _state(name: str, info: dict) -> None:
            self._status = {"state": name, **asdict_safe(info)}
            if base_state:
                base_state(name, info)

        def _error(message: str) -> None:
            self._status = {"state": "error", "error": message}
            if base_error:
                base_error(message)

        hooks.on_state = _state
        hooks.on_error = _error
        self._engine = VoiceEngine(cfg, hooks=hooks)
        self._thread = threading.Thread(target=self._engine.run, name="prime-voice", daemon=True)
        self._thread.start()
        return self.status()

    def stop(self) -> dict:
        if self._engine:
            self._engine.stop()
        if self._thread:
            self._thread.join(timeout=5)
        self._status = {"state": "stopped"}
        return self.status()

    def status(self) -> dict:
        return dict(self._status)


def asdict_safe(info: dict) -> dict:
    return {k: v for k, v in info.items() if isinstance(v, (str, int, float, bool, type(None)))}


def create_plugin(config_path: str | None = None, hooks: Hooks | None = None) -> PrimeVoicePlugin:
    return PrimeVoicePlugin(config_path=config_path, hooks=hooks)
