#!/bin/bash
# Run on the Mac: sets up the Raspberry Pi through its USB cable. Neither needs internet.
#   bash setup/pi_usb.sh USERNAME             # copy the program, install it, run the simulator
#   bash setup/pi_usb.sh USERNAME --t7        # the same with the real T7 instead of the simulator
#   bash setup/pi_usb.sh USERNAME --clock     # only set the clocks of the Pi and the T7-Pro. The Pi
#                                             # forgets the time without power, the T7-Pro doesn't
# Run it again after changing the program or config.usb.toml. Recordings on the Pi are kept.
# Get the files for the Pi first, once, with internet:  python3 setup/fetch_offline.py
set -euo pipefail
cd "$(dirname "$0")/.."
host="${PI_HOST:-10.12.194.1}"             # the Pi's own address on the USB cable
user="${1:-}"; what="${2:-}"

make_config() {                            # the same file for the Pi and the station app
  [ -f config.usb.toml ] && return
  sed -e 's|^type  *= "serial"|type            = "udp"|' \
      -e "s|^stand_host  *=.*|stand_host      = \"$host\"|" \
      -e 's|^max_bytes_per_s *=.*|max_bytes_per_s = 0             # no limit: the cable is fast|' \
      -e 's|^chunk_size  *=.*|chunk_size      = 1200          # still fits in one network packet|' \
      config.t7.example.toml > config.usb.toml
  echo "Made config.usb.toml"
}
if [ "$user" = --config ]; then make_config; exit; fi
case "$user$what" in ""|-*) sed -n '2,9p' "$0"; exit 1 ;; esac
case "$what" in ""|--t7|--clock) ;; *) sed -n '2,9p' "$0"; exit 1 ;; esac

if ! nc -z -G 5 "$host" 22 2>/dev/null; then
  echo "The Pi does not answer at $host. Its first start takes a few minutes, and it restarts"
  echo "by itself once. Check that the cable is in its USB-C socket and can carry data. If a VPN"
  echo "or Tailscale is on, switch it off while you do this."
  exit 1
fi
zone=$(readlink /etc/localtime | sed 's|.*/zoneinfo/||')      # recordings are named in local time
clock='{ sudo timedatectl set-timezone "ZONE" || true; } && sudo date -u -s "@NOW" >/dev/null && { sudo hwclock -w 2>/dev/null || true; } && echo "Clock: $(date)"'
clock=${clock/ZONE/$zone}
if [ "$what" = --clock ]; then
  t7='cd DAQ && on=$(systemctl is-active staticfire-stand); sudo systemctl stop staticfire-stand
    .venv/bin/python -m staticfire.t7clock --set
    [ "$on" != active ] || sudo systemctl start staticfire-stand'
  ssh -t "$user@$host" "${clock/NOW/$(date +%s)}; $t7"
  exit
fi
[ -f setup/offline/ljm.zip ] || { echo "First run:  python3 setup/fetch_offline.py"; exit 1; }
make_config
run=--sim; [ "$what" = --t7 ] && run=--stand
rsync -a --exclude .venv --exclude .git --exclude build --exclude dist --exclude screenshots \
  --exclude 'runs_*' --exclude '/config*.toml' --exclude '/config*.json' --exclude __pycache__ --exclude .pytest_cache \
  --exclude .DS_Store ./ "$user@$host:DAQ/"
rsync -a config.t7.example.toml "$user@$host:DAQ/"
rsync -ab --suffix=.old config.usb.toml "$user@$host:DAQ/config.toml"
# asks for the Pi's password if its sudo needs one
ssh -t "$user@$host" "${clock/NOW/$(date +%s)} && CLOCK_IS_RIGHT=1 bash DAQ/setup/pi_setup.sh --screen $run"
echo
echo "Now start the station app with the same config:"
echo "  .venv/bin/python -m staticfire.app --config config.usb.toml --open station"
