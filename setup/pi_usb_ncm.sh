#!/bin/bash
# Runs once on the Pi, as root, started from the card by setup/fix_usb.sh.
# On macOS 27 the standard USB network of the Pi ("ECM", from rpi-usb-gadget) receives nothing from
# the Mac: https://github.com/raspberrypi/rpi-usb-gadget/issues/27. This replaces it by "NCM", for
# which macOS has another driver. The address stays 10.12.194.1. Nothing is downloaded.
boot="${BOOT:-/boot/firmware}"; root="${ROOT:-}"
exec > "$boot/usb_setup.txt" 2>&1
# first of all: never run a second time
sed -i 's| systemd\.[^ ]*||g' "$boot/cmdline.txt"
set -x
mkdir -p "$root"/usr/local/sbin "$root"/etc/{systemd/system,modprobe.d,NetworkManager/{system-connections,dnsmasq-shared.d,conf.d}}

# the old one, off
rm -f "$root/etc/modules-load.d/usb-gadget.conf"
echo 'install g_ether /bin/false' > "$root/etc/modprobe.d/burny-usb.conf"

cat > "$root/usr/local/sbin/burny-usb" <<'EOF'
#!/bin/bash
# Makes the Pi's USB-C socket a network connection (NCM)
set -e
modprobe -r g_ether 2>/dev/null || true
modprobe libcomposite
mountpoint -q /sys/kernel/config || mount -t configfs none /sys/kernel/config
g=/sys/kernel/config/usb_gadget/burny
[ -d $g ] && exit 0
for i in $(seq 50); do udc=$(ls /sys/class/udc | head -1); [ -n "$udc" ] && break; sleep 0.2; done
[ -n "$udc" ] || { echo "no USB device controller"; exit 1; }
id=$(sha256sum /etc/machine-id | cut -c1-10)
mac=$(sed 's/../:&/g' <<< "$id")
mkdir -p $g/strings/0x409 $g/configs/c.1/strings/0x409 $g/functions/ncm.usb0
echo 0x1d6b > $g/idVendor
echo 0x0103 > $g/idProduct
echo 0x0200 > $g/bcdUSB
echo 0xEF > $g/bDeviceClass
echo 0x02 > $g/bDeviceSubClass
echo 0x01 > $g/bDeviceProtocol
echo "$id" > $g/strings/0x409/serialnumber
echo "Raspberry Pi" > $g/strings/0x409/manufacturer
echo "Burny USB" > $g/strings/0x409/product
echo "NCM" > $g/configs/c.1/strings/0x409/configuration
echo 500 > $g/configs/c.1/MaxPower
echo "02$mac" > $g/functions/ncm.usb0/dev_addr
echo "06$mac" > $g/functions/ncm.usb0/host_addr
ln -s $g/functions/ncm.usb0 $g/configs/c.1/
echo "$udc" > $g/UDC
ip link set "$(cat $g/functions/ncm.usb0/ifname)" up || true
EOF
chmod 755 "$root/usr/local/sbin/burny-usb"

cat > "$root/etc/systemd/system/burny-usb.service" <<'EOF'
[Unit]
Description=USB network for the Mac (NCM)
After=systemd-modules-load.service sys-kernel-config.mount NetworkManager.service

[Service]
Type=oneshot
RemainAfterExit=yes
ExecStart=/usr/local/sbin/burny-usb
ExecStartPost=-/usr/bin/nmcli device set usb0 managed yes

[Install]
WantedBy=multi-user.target
EOF

# The Pi gives the Mac an address, but no way to the internet and no name server: otherwise the
# Mac could try to reach the internet through the Pi.
printf 'dhcp-option=3\ndhcp-option=6\n' > "$root/etc/NetworkManager/dnsmasq-shared.d/burny-usb.conf"
cat > "$root/etc/NetworkManager/system-connections/burny-usb.nmconnection" <<'EOF'
[connection]
id=burny-usb
type=ethernet
interface-name=usb0
autoconnect-priority=50

[ipv4]
method=shared
address1=10.12.194.1/28

[ipv6]
method=link-local
EOF
# a plain Ethernet cable to the Mac works too: ssh USERNAME@burny.local
cat > "$root/etc/NetworkManager/system-connections/burny-cable.nmconnection" <<'EOF'
[connection]
id=burny-cable
type=ethernet
interface-name=eth0
autoconnect-priority=50

[ipv4]
method=link-local

[ipv6]
method=link-local
EOF
# NetworkManager leaves USB networks alone (its 85-nm-unmanaged.rules) unless told otherwise
printf '[device-burny-usb]\nmatch-device=interface-name:usb0\nmanaged=1\n' \
  > "$root/etc/NetworkManager/conf.d/burny-usb.conf"
chmod 600 "$root"/etc/NetworkManager/system-connections/burny-*

# what happened, readable on the Mac, as long as the card has a file "usb_debug"
cat > "$root/etc/systemd/system/burny-usb-report.service" <<'EOF'
[Unit]
Description=Write the state of the USB network to the card
ConditionPathExists=/boot/firmware/usb_debug

[Service]
Type=simple
ExecStart=/bin/bash -c 'for i in 1 2 3 4 5 6; do sleep 20; { date; uptime; ip -s addr; nmcli device; nmcli -f NAME,DEVICE,STATE connection show --active; systemctl --no-pager status burny-usb ssh NetworkManager; ls /sys/class/udc; cat /sys/class/udc/*/state; dmesg | grep -iE "dwc2|gadget|usb0|under-voltage"; journalctl -b --no-pager -u NetworkManager -u burny-usb | tail -60; } > /boot/firmware/usb_report.txt 2>&1; sync; done'

[Install]
WantedBy=multi-user.target
EOF

if [ -z "$root" ]; then
  systemctl disable rpi-usb-gadget-ics
  systemctl mask rpi-usb-gadget-ics
  systemctl enable burny-usb burny-usb-report ssh
  grep -n dwc2 "$boot/config.txt"
fi
echo DONE
sync
