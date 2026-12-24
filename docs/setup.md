# Setup

Station and stand each have a `config.toml` with the same content; only the radio port names differ.
The app's is in `Documents/StaticFire` (**Settings → Open config file**). Its comments explain every
setting.

## Raspberry Pi at the stand
Follow `INSTALL.txt` in `Burny-Pi.zip` ([here](../packaging/install_pi.txt)). It covers a Pi with and
without internet. A Pi 5 with 64-bit Raspberry Pi OS Lite is what we use.

Over its USB cable the Pi is always at `10.12.194.1`: set `type = "udp"` and `stand_host =
"10.12.194.1"` under `[radio]` on the laptop. **This cable is for the desk only**: never fire within
its length.

| Problem | Try |
|---|---|
| Pi doesn't answer over USB | a cable that carries data; switch off any VPN; wait a few minutes at its first start |
| Still nothing, on macOS 27 | Pi off, its card in the Mac, `bash setup/fix_usb.sh`, card back in the Pi |
| Pi restarts by itself | a stronger supply: 5 V / 5 A if it also powers the T7, a screen and a radio |
| What is the stand doing? | on the Pi: `journalctl -u staticfire-stand -f` |

The Pi forgets the time without power. It takes it from a T7-Pro, a GPS or the station.

## Updating
Install the new app, connect the stand by cable, and press **Update the stand** in **Test setup and
runs**. The stand tests the new program first, and goes back to the old one if it doesn't work.
Recordings and settings stay.

By default this works only over the Pi's USB cable. `[update] from = "network"` allows any computer
on the network, `"off"` nobody.

## Radio
Anything that looks like a serial port or a network works. Check what is legal where you are; in
Europe, use 2.4 GHz or 868 MHz, not 915 MHz.

| Radio | Notes |
|---|---|
| **XBee 3** (2.4 GHz) | the example config is made for it; about 1 km line of sight |
| RFD868x / RFD900x, Holybro SiK | `baud = 57600`, `max_bytes_per_s = 4000` |
| Wi-Fi bridge | fastest; `type = "udp"` |
| LoRa | slow: lower `telemetry.rate_hz` to 5–10 |

**XBee 3**, with an external antenna and a USB adapter each. Set both in Digi's XCTU, then press Write:

| Setting | Value |
|---|---|
| Firmware | **802.15.4**, not Zigbee |
| `CH`, `ID` | the same on both; pick your own `ID` |
| `MY` | `FFFE` |
| `DH`, `DL` | the **other** module's `SH`, `SL` |
| `AP`, `BD` | `0`, `7` |
| `EE`, `KY` | `1`, the same secret key on both, so that no other radio can talk to your stand |

Test the range before the first fire: arm **without an igniter** and walk to the station's place.

## T7 straight on the laptop
Install [LabJack's driver](https://support.labjack.com/docs/ljm-software-installer-downloads-t4-t7-t8-digit),
close Kipling, then open **DAQ → Local DAQ**. It only records and never fires, so use it with a
separate ignition system or as a backup.

- USB reaches 5 m. During a firing, use the T7's Ethernet (100 m; set `connection` and `device` under
  `[daq]`), or start the recording and walk away.
- Closing the laptop's lid stops it. A recording ends after 30 minutes at the latest.

## Maps without internet
Save your site in **Settings → Offline maps** before you go.
