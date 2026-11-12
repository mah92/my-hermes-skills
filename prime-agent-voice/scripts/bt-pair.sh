#!/usr/bin/env bash
# Pair a Bluetooth headset/speakerphone and print the PulseAudio source name.
#
#   ./bt-pair.sh                  # scan 40 s and list what was found
#   ./bt-pair.sh AA:BB:CC:DD:EE:FF   # pair, trust, connect, show the source
#
# Put the device in pairing mode first (usually hold its Bluetooth button until
# the LED flashes). Requires bluetoothd + pulseaudio-module-bluetooth.
set -uo pipefail

MAC="${1:-}"

if ! bluetoothctl list 2>/dev/null | grep -q Controller; then
  echo "no Bluetooth controller: run bt-recover.sh (root), or boot a kernel with btmtk" >&2
  exit 1
fi

bluetoothctl power on >/dev/null 2>&1 || true
bluetoothctl agent on >/dev/null 2>&1 || true
bluetoothctl default-agent >/dev/null 2>&1 || true

if [[ -z "$MAC" ]]; then
  echo "-- scanning 40 s; put the device in pairing mode now"
  bluetoothctl --timeout 40 scan on >/dev/null 2>&1
  echo "-- known devices:"
  bluetoothctl devices | sed 's/^Device /  /'
  echo
  echo "re-run with a MAC: $0 <MAC>"
  exit 0
fi

echo "-- pairing $MAC"
bluetoothctl pair "$MAC" || true
bluetoothctl trust "$MAC" || true
bluetoothctl connect "$MAC" || true
sleep 2

echo "-- card/source:"
pactl list short cards | grep -i bluez || true
pactl list short sources | grep -i bluez || \
  echo "  no bluez source yet; if audio is dead run: systemctl --user restart pulseaudio"

echo
echo "Use it as audio.source in the config, e.g.:"
echo "  pulse:bluez_source.AA_BB_CC_DD_EE_FF.handsfree_head_unit"
