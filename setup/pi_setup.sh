#!/bin/bash
# Sets up a Raspberry Pi (1, 2, 3 or newer) as the T7 stand computer.
#   bash setup/pi_setup.sh              # add --screen for the HDMI status screen,
#                                       # --weather for a BME280 on the I2C pins,
#                                       # --stand to start the stand program at every boot,
#                                       # --sim the same, but simulated (no T7 needed),
#                                       # --cable for a station on a USB or network cable
# Installs Python packages with apt, and LabJack's LJM driver (downloaded from
# files.labjack.com) if it is missing. Asks for your password (sudo).
# With the files of setup/fetch_offline.py in setup/offline, it needs no internet.
set -euo pipefail
cd "$(dirname "$0")/.."

tr -d '\0' < /proc/device-tree/model 2>/dev/null || true; echo
if ! python3 -c 'import sys; sys.exit(sys.version_info < (3, 11))'; then
  echo "Python 3.11 or newer is needed. Install a current Raspberry Pi OS (Bookworm or later)."
  exit 1
fi

offline="$PWD/setup/offline"; pip_from=()
if [ -d "$offline/debs" ]; then
  . /etc/os-release
  if [ "$(dpkg --print-architecture)" != arm64 ] || [ "${VERSION_CODENAME:-}" != trixie ]; then
    echo "setup/offline is for the 64-bit Raspberry Pi OS 'Trixie'. Remove it to use the internet."
    exit 1
  fi
  new=()
  for f in "$offline"/debs/*.deb; do      # not what is installed already, or newer
    have=$(dpkg-query -W -f '${Version}' "$(dpkg-deb -f "$f" Package)" 2>/dev/null || true)
    if [ -z "$have" ] || dpkg --compare-versions "$have" lt "$(dpkg-deb -f "$f" Version)"; then
      new+=("$f")
    fi
  done
  if [ ${#new[@]} -gt 0 ]; then
    # no package lists: apt would download a package it knows from there, not take ours
    empty=$(mktemp -d); mkdir "$empty/partial"
    sudo apt-get install -y --no-install-recommends -o Dir::State::lists="$empty" \
      -o Dir::Etc::sourcelist=/dev/null -o Dir::Etc::sourceparts=/dev/null \
      -o Dir::Cache::pkgcache= -o Dir::Cache::srcpkgcache= "${new[@]}"
    sudo rm -rf "$empty"
  fi
  pip_from=(--no-index --find-links "$offline/wheels")
else
  # numpy from apt: building it with pip takes hours on an old Pi
  sudo apt-get update
  sudo apt-get install -y python3-venv python3-numpy python3-serial libusb-1.0-0 unzip curl
fi
[ -d .venv ] || python3 -m venv --system-site-packages .venv
.venv/bin/pip install "${pip_from[@]}" -r requirements-stand-t7.txt

if ! ldconfig -p | grep -q libLabJackM; then
  base=https://files.labjack.com/installers/LJM/Linux
  # Use the architecture of the installed OS, not of the kernel: a 32-bit
  # Raspberry Pi OS can run a 64-bit kernel, and it calls ARMv6 "armhf" too.
  case "$(dpkg --print-architecture)" in
    arm64) url="$base/AArch64/release/LabJack-LJM_2025-05-07.zip" ;;
    armhf) if [ "$(uname -m)" = armv6l ]; then
             url="$base/ARMv6/release/LabJackM-1.1700-Raspbian-Linux-ARMv6.tar.gz"
           else
             url="$base/ARMv7:ARMhf/beta/LabJack-LJM_2023-11-21.zip"
           fi ;;
    *) echo "No LJM installer known for this system. See https://support.labjack.com"; exit 1 ;;
  esac
  tmp=$(mktemp -d); trap 'rm -rf "$tmp"' EXIT
  if [ -f "$offline/ljm.zip" ]; then
    cp "$offline/ljm.zip" "$tmp/ljm"
  else
    echo "Downloading $url"
    curl -fL "$url" -o "$tmp/ljm"
  fi
  case "$url" in *.zip) unzip -q "$tmp/ljm" -d "$tmp/x" ;;
                 *) mkdir "$tmp/x"; tar -xzf "$tmp/ljm" -C "$tmp/x" ;; esac
  run=$(find "$tmp/x" -name '*.run' | head -1)
  [ -n "$run" ] || { echo "No installer found in the download"; exit 1; }
  chmod +x "$run"
  case "$url" in *ARMv6*) (cd "$(dirname "$run")" && sudo "$run") ;;
                 *) (cd "$(dirname "$run")" && sudo "$run" -- --without-kipling) ;; esac
  sudo ldconfig
fi

# this program replaces any update from the station
rm -rf staticfire.old staticfire.bad update_tmp update_state.json

sudo usermod -aG dialout "$USER"          # serial radio access, after the next login
if [ ! -f config.toml ]; then
  cp config.t7.example.toml config.toml
  if [[ " $* " == *" --cable "* ]]; then      # no radio: the same settings as pi_usb.sh makes
    sed -i -e 's|^type  *= "serial"|type            = "udp"|' \
      -e 's|^max_bytes_per_s *=.*|max_bytes_per_s = 0|' \
      -e 's|^chunk_size  *=.*|chunk_size      = 1200|' config.toml
  fi
fi
if [[ " $* " == *" --weather "* ]]; then
  sudo raspi-config nonint do_i2c 0         # 0 = on
  sudo usermod -aG i2c "$USER"
  echo "I2C is on. Restart the Pi before using the BME280."
fi
if [[ " $* " == *" --screen "* ]]; then
  [ -d "$offline/debs" ] ||
    sudo apt-get install -y python3-pygame libegl1 libgles2 libgl1-mesa-dri
  sed -e "s|^User=.*|User=$USER|" -e "s|/home/pi/DAQ|$PWD|g" docs/staticfire-screen.service \
    | sudo tee /etc/systemd/system/staticfire-screen.service >/dev/null
  sudo systemctl daemon-reload
  sudo systemctl enable staticfire-screen
  sudo systemctl restart staticfire-screen
  echo "Status screen installed. Its log: journalctl -u staticfire-screen -f"
fi
if [[ " $* " == *" --stand "* || " $* " == *" --sim "* ]]; then
  sim=""; [[ " $* " == *" --sim "* ]] && sim=" --sim"
  sed -e "s|^User=.*|User=$USER|" -e "s|/home/pi/DAQ|$PWD|g" -e "/^ExecStart=/s|\$|$sim|" \
    ${sim:+-e /^ExecStartPre=.*t7clock/d} \
    docs/staticfire-stand.service | sudo tee /etc/systemd/system/staticfire-stand.service >/dev/null
  sudo systemctl daemon-reload
  sudo systemctl enable staticfire-stand
  if [ -z "$sim" ] && [ "${CLOCK_IS_RIGHT:-}" = 1 ]; then      # set by pi_usb.sh, from the Mac
    sudo systemctl stop staticfire-stand
    .venv/bin/python -m staticfire.t7clock --set || true
  fi
  sudo systemctl restart staticfire-stand
  echo "Stand program installed${sim:+ (SIMULATOR)}. Its log: journalctl -u staticfire-stand -f"
  [ -z "$sim" ] || exit 0
fi

echo
echo "Unplug and replug the T7, then check it with:"
echo "  .venv/bin/python -m staticfire.t7check"
