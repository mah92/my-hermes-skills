#!/usr/bin/env bash
# Recover a Bluetooth adapter that enumerates but never initialises
# (hciconfig: BD Address 00:00:00:00:00:00, DOWN, `up` -> errno 110).
#
# Needs root:  sudo ./bt-recover.sh [usb-device]
# Example:     sudo ./bt-recover.sh 1-4
#
# It rebinds the USB device (authorized 0/1), reloads btusb and brings hci0 up.
# If this still leaves a zero BD address, power-cycle the machine: the firmware
# is wedged and a warm reboot does not always clear it.
set -uo pipefail

DEV="${1:-}"
if [[ -z "$DEV" ]]; then
  for d in /sys/bus/usb/devices/*/product; do
    if grep -qi "wireless_device\|bluetooth" "$d" 2>/dev/null; then
      DEV="$(basename "$(dirname "$d")")"
      break
    fi
  done
fi
if [[ -z "$DEV" || ! -d "/sys/bus/usb/devices/$DEV" ]]; then
  echo "no USB wireless device found; pass it explicitly (lsusb -t)" >&2
  exit 1
fi
echo "USB device: $DEV ($(cat "/sys/bus/usb/devices/$DEV/product" 2>/dev/null))"

echo "-- unloading btusb/btmtk"
modprobe -r btusb btmtk 2>/dev/null || true
sleep 1

echo "-- re-authorising $DEV"
echo 0 > "/sys/bus/usb/devices/$DEV/authorized"
sleep 2
echo 1 > "/sys/bus/usb/devices/$DEV/authorized"
sleep 2

echo "-- loading btusb"
modprobe btusb || { echo "modprobe btusb failed" >&2; exit 1; }
sleep 2

echo "-- bringing hci0 up"
hciconfig hci0 up 2>/dev/null || true
hciconfig -a | head -5
bluetoothctl list

echo
if hciconfig -a 2>/dev/null | grep -q "BD Address: 00:00:00:00:00:00"; then
  echo "still uninitialised: shut the machine down and power it on again" >&2
  exit 2
fi
echo "adapter ready. Pair a headset:"
echo "  bluetoothctl --timeout 40 scan on        # put the device in pairing mode"
echo "  bluetoothctl pair <MAC>; bluetoothctl trust <MAC>; bluetoothctl connect <MAC>"
echo "  pactl list short sources | grep bluez"
