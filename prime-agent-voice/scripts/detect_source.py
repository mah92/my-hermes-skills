#!/usr/bin/env python3
"""Pick the best capture source on this machine.

Priority: a USB speakerphone/conference mic (ALSA direct) -> PulseAudio default
source (Bluetooth headsets land here) -> nothing.

The USB device is preferred because on this box PulseAudio returns digital
silence for the Anker PowerConf while ALSA returns real audio.

Usage:
  ./detect_source.py                # prints a spec for config.json
  ./detect_source.py --why          # prints the reason too
"""
from __future__ import annotations

import argparse
import re
import subprocess


def arecord_cards() -> list[tuple[int, str]]:
    try:
        out = subprocess.run(["arecord", "-l"], capture_output=True, text=True, timeout=10).stdout
    except Exception:  # noqa: BLE001
        return []
    cards = []
    for line in out.splitlines():
        m = re.match(r"card (\d+): (\S+) \[([^\]]+)\]", line)
        if m:
            cards.append((int(m.group(1)), f"{m.group(2)} {m.group(3)}"))
    return cards


def pulse_sources() -> list[str]:
    try:
        out = subprocess.run(
            ["pactl", "list", "short", "sources"], capture_output=True, text=True, timeout=10
        ).stdout
    except Exception:  # noqa: BLE001
        return []
    names = []
    for line in out.splitlines():
        parts = line.split("\t")
        if len(parts) >= 2 and "monitor" not in parts[1]:
            names.append(parts[1])
    return names


USB_HINTS = ("powerconf", "usb audio", "conference", "microphone", "headset")

BEST = ("powerconf", "conference", "usb audio")


def pick() -> tuple[str, str]:
    cards = arecord_cards()
    for hint in BEST:
        for card, label in cards:
            if hint in label.lower() or hint in label.lower().replace(" ", ""):
                return f"alsa:plughw:{card},0", f"USB capture device matched {hint!r} ({label})"
    sources = pulse_sources()
    for name in sources:
        if "bluez" in name:  # Bluetooth headset
            return f"pulse:{name}", f"Bluetooth source {name}"
    if sources:
        return "pulse:default", f"PulseAudio default source (sources: {', '.join(sources[:3])})"
    if cards:
        card, label = cards[0]
        return f"alsa:plughw:{card},0", f"first ALSA capture card ({label})"
    return "pulse:default", "nothing detected, falling back to PulseAudio default"


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--why", action="store_true")
    args = ap.parse_args()
    spec, why = pick()
    print(spec if not args.why else f"{spec}\t{why}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
