#!/bin/bash
# Run on the Mac, after Raspberry Pi Imager has written the card and BEFORE its first start in
# the Pi: turns on "USB gadget mode", so that a USB cable to the Pi is a network connection, and SSH.
#   bash setup/prepare_card.sh
set -euo pipefail
card="${1:-/Volumes/bootfs}"
f="$card/user-data"
if [ ! -f "$f" ]; then
  echo "No Raspberry Pi card found at $card."
  echo "Take the card out, put it back in, then try again."
  exit 1
fi
if ! head -1 "$f" | grep -q '^#cloud-config' || ! grep -Eq '^(user|users):' "$f"; then
  echo "This card has no user yet. In Raspberry Pi Imager, choose Raspberry Pi OS Lite (64-bit)"
  echo "and fill in the hostname, the username with password, and SSH. Then write it again."
  exit 1
fi
if grep -Eq '^ +enable_usb_gadget: *true' "$f"; then
  echo "USB gadget mode is already on."
else
  cp "$f" "$card/user-data.bak"
  if grep -q '^rpi:' "$card/user-data.bak"; then
    awk '/^ +enable_usb_gadget:/ {next} {print} /^rpi:/ {print "  enable_usb_gadget: true"}' \
      "$card/user-data.bak" > "$f"
  else
    printf '\nrpi:\n  enable_usb_gadget: true\n' >> "$f"
  fi
  echo "USB gadget mode is on."
fi
# SSH, in case it was not chosen in the Imager. Raspberry Pi OS starts it if it finds a file "ssh".
grep -Eq '^ssh_pwauth:|ssh_authorized_keys|ssh_import_id' "$f" || printf '\nssh_pwauth: true\n' >> "$f"
touch "$card/ssh"
echo "SSH is on."
echo "Eject the card, put it in the Pi, and connect the Pi's USB-C socket to this Mac."
