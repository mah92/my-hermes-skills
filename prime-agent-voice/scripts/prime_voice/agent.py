"""Prime Agent one-shot invocation with a persistent session per voice channel."""
from __future__ import annotations

import logging
import os
import re
import subprocess
import time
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

    def build_command(self, prompt: str) -> list[str]:
        cmd = [
            self.cfg["binary"],
            "--offline" if self.cfg.get("offline", True) else "--verbose",
            "-p",
            "--provider", self.cfg["provider"],
            "--model", self.cfg["model"],
            "--cwd", self.cwd,
            "--session-dir", self.session_dir,
        ]
        if self.cfg.get("system_prompt"):
            cmd += ["--append-system-prompt", self.cfg["system_prompt"]]
        if _has_session(self.session_dir):
            cmd.append("-c")
        cmd += ["--", prompt]
        return [c for c in cmd if c]

    def ask(self, prompt: str) -> str:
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

    def reset(self) -> None:
        import shutil

        shutil.rmtree(self.session_dir, ignore_errors=True)
        Path(self.session_dir).mkdir(parents=True, exist_ok=True)
