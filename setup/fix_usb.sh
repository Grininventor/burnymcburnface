#!/bin/bash
# Run on the Mac, with the card of a Pi that has ALREADY started once in the card reader:
# for a Pi that shows up on USB but can't be reached (macOS 27). See pi_usb_ncm.sh.
#   bash setup/fix_usb.sh
set -euo pipefail
cd "$(dirname "$0")"
card="${1:-/Volumes/bootfs}"
if [ ! -f "$card/cmdline.txt" ]; then
  echo "No Raspberry Pi card found at $card."
  exit 1
fi
if ! grep -q '^dtoverlay=dwc2' "$card/config.txt"; then
  echo "USB gadget mode is not set up on this card yet: run prepare_card.sh, start the Pi once with it"
  echo "for 5 minutes, then try again."
  exit 1
fi
cp pi_usb_ncm.sh "$card/usb_ncm.sh"
touch "$card/usb_debug"
rm -f "$card/usb_setup.txt" "$card/usb_report.txt"
line=$(head -1 "$card/cmdline.txt" | sed 's| systemd\.[^ ]*||g')
echo "$line systemd.run=/boot/firmware/usb_ncm.sh systemd.run_success_action=reboot systemd.run_failure_action=reboot systemd.unit=kernel-command-line.target" > "$card/cmdline.txt"
echo "Ready. Eject the card, put it in the Pi and connect it. It restarts once by itself."
