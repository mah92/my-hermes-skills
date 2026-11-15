"""Prime Agent one-shot invocation with a persistent session per voice channel."""
from __future__ import annotations

import logging
import os
import re
import subprocess
import time
import urllib.request
from pathlib import Path

log = logging.getLogger("prime_voice.agent")

ANSI = re.compile(r"\x1b\[[0-9;?]*[a-zA-Z]")
NOISE = (
    "setting up python kernel",
    "+ pip==",
    "Activate with:",
    "python kernel ready",
)


def clean_output(text: str) -> str:
    text = ANSI.sub("", text)
    lines = []
    for line in text.splitlines():
        stripped = line.strip()
        if not stripped:
            continue
        if any(stripped.lower().startswith(n.lower()) for n in NOISE):
            continue
        if stripped.startswith("+ ") and "pip" in stripped:
            continue
        lines.append(stripped)
    return "\n".join(lines).strip()


def _has_session(session_dir: str) -> bool:
    p = Path(session_dir)
    if not p.is_dir():
        return False
    return any(f.is_file() for f in p.rglob("*"))


class PrimeAgent:
    def __init__(self, cfg: dict):
        self.cfg = cfg
        self.cwd = cfg["cwd"]
        self.session_dir = cfg["session_dir"]
        Path(self.cwd).mkdir(parents=True, exist_ok=True)
        Path(self.session_dir).mkdir(parents=True, exist_ok=True)

    def build_command(self, prompt: str, json_mode: bool = False) -> list[str]:
        cmd = [
            self.cfg["binary"],
            "--offline" if self.cfg.get("offline", True) else "--verbose",
            "-p",
            "--provider", self.cfg["provider"],
            "--model", self.cfg["model"],
            "--cwd", self.cwd,
            "--session-dir", self.session_dir,
        ]
        if json_mode:
            cmd += ["--mode", "json"]
        if self.cfg.get("system_prompt"):
            cmd += ["--append-system-prompt", self.cfg["system_prompt"]]
        if _has_session(self.session_dir):
            cmd.append("-c")
        cmd += ["--", prompt]
        return [c for c in cmd if c]

    def ensure_model(self) -> str:
        """Make sure the model server answers; start it when it is down.

        The voice loop must not fail an utterance because a local model was not
        resident. A cold 9B start takes tens of seconds, so the caller's timeout
        has to allow for it.
        """
        health = (self.cfg.get("model_health") or "").strip()
        if not health:
            return "no health url"
        if self._healthy(health):
            return "up"
        start = self.cfg.get("model_start") or []
        if not start:
            return "down (no start command configured)"
        log.info("model server down at %s - starting %s", health, " ".join(start))
        try:
            subprocess.run(start, capture_output=True, text=True, timeout=300)
        except Exception as exc:                            # noqa: BLE001
            log.warning("model start failed: %s", exc)
            return f"start failed: {exc}"
        for _ in range(120):
            if self._healthy(health):
                log.info("model server is up")
                return "up"
            time.sleep(1)
        return "down after start"

    @staticmethod
    def _healthy(url: str) -> bool:
        try:
            with urllib.request.urlopen(url, timeout=4) as resp:
                return b"ok" in resp.read()
        except Exception:                                   # noqa: BLE001
            return False

    def ask(self, prompt: str, on_event=None) -> str:
        """Run one turn.

        With ``on_event`` the run streams ``--mode json`` events and each event
        dict is handed to the callback, so the caller can say something out loud
        while the work is still going. Without it the behaviour is unchanged.
        """
        state = self.ensure_model()
        if state.startswith("down") or state.startswith("start failed"):
            raise RuntimeError(
                f"local model server is not answering ({state}); "
                f"start it with: {self.cfg.get('model_start')}")
        try:
            return self._ask_once(prompt, on_event)
        except RuntimeError as exc:
            # The server can die between the health probe and the request
            # ("prime-agent exited 1: Connection error."). Restart it and retry once
            # instead of dropping the user's utterance.
            if "Connection error" not in str(exc):
                raise
            log.warning("model endpoint dropped (%s) - restarting and retrying once", exc)
            if not self._healthy((self.cfg.get("model_health") or "").strip()):
                self.ensure_model()
            return self._ask_once(prompt, on_event)

    def _ask_once(self, prompt: str, on_event=None) -> str:
        if on_event is not None:
            return self._ask_streaming(prompt, on_event)
        cmd = self.build_command(prompt)
        start = time.time()
        try:
            proc = subprocess.run(
                cmd, capture_output=True, text=True,
                timeout=float(self.cfg.get("timeout_s", 180)),
            )
        except subprocess.TimeoutExpired:
            raise RuntimeError(f"prime-agent timed out after {self.cfg.get('timeout_s')}s") from None
        out = clean_output(proc.stdout)
        if proc.returncode != 0 and not out:
            err = clean_output(proc.stderr)[-500:]
            raise RuntimeError(f"prime-agent exited {proc.returncode}: {err}")
        log.info("agent answered in %.1fs (%d chars)", time.time() - start, len(out))
        return out

    def _ask_streaming(self, prompt: str, on_event) -> str:
        import json as _json

        cmd = self.build_command(prompt, json_mode=True)
        start = time.time()
        timeout = float(self.cfg.get("timeout_s", 180))
        try:
            proc = subprocess.Popen(cmd, stdout=subprocess.PIPE,
                                    stderr=subprocess.PIPE, text=True, bufsize=1)
        except Exception as exc:                            # noqa: BLE001
            raise RuntimeError(f"prime-agent failed to start: {exc}") from exc

        answers: list[str] = []
        plain: list[str] = []
        assert proc.stdout is not None
        for line in iter(proc.stdout.readline, ""):
            if time.time() - start > timeout:
                proc.kill()
                raise RuntimeError(f"prime-agent timed out after {timeout}s")
            line = line.strip()
            if not line:
                continue
            try:
                ev = _json.loads(line)
            except _json.JSONDecodeError:
                plain.append(ANSI.sub("", line))
                continue
            try:
                on_event(ev)
            except Exception:                               # noqa: BLE001
                log.exception("event callback failed")
            if ev.get("type") in ("message_end", "turn_end"):
                msg = ev.get("message") or {}
                if msg.get("role") == "assistant":
                    chunk = "".join(
                        b.get("text", "") for b in (msg.get("content") or [])
                        if isinstance(b, dict) and b.get("type") == "text").strip()
                    if chunk:
                        answers.append(chunk)
        try:
            proc.wait(timeout=30)
        except subprocess.TimeoutExpired:
            proc.kill()
        err = clean_output(proc.stderr.read() if proc.stderr else "")
        if proc.returncode not in (0, None) and not answers:
            raise RuntimeError(f"prime-agent exited {proc.returncode}: {err[-500:]}")
        out = answers[-1] if answers else clean_output("\n".join(plain))
        log.info("agent answered in %.1fs (%d chars, streamed)",
                 time.time() - start, len(out))
        return out

    def reset(self) -> None:
        import shutil

        shutil.rmtree(self.session_dir, ignore_errors=True)
        Path(self.session_dir).mkdir(parents=True, exist_ok=True)
