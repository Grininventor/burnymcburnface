# Wiring

Pull the arm key and disconnect the igniter before you touch any of this.

| T7 terminal | Connected to |
|---|---|
| AIN0–AIN3 | sensors and the igniter check: you choose which in the app |
| FIO0 | igniter relay |
| FIO1 | buzzer, or feedback of the arming switch |
| FIO2 | servo of the arming switch |
| FIO3 | SHIFT relay |

More inputs, such as for thermocouples, need LabJack's CB37 board. An input with nothing connected
shows random values.

## Sensors
Made for amplified **0–10 V** load cells and pressure sensors.

- The sensors need their own supply, often 24 V; the T7 can't power them. Join the supply's minus, the
  sensors' ground and the T7's **GND**.
- **Calibration:** the config has nominal values. Enter those of your calibration sheets, or measure
  them in the **Calibration** tab. It is stored per sensor name, so give two sensors of the same type
  two names in `[sensors]`.
- Pick the smallest load cell that covers your peak thrust with some margin.
- **4–20 mA:** 250 Ω from the input to GND, never without it; `offset_v = 1.0`, `scale = range / 4`.
- **0.5–4.5 V:** `offset_v = 0.5`, `scale = range / 4`.
- **Thermocouples:** type K with an AD8495 board each, powered from the T7's VS (up to about 700 °C),
  with insulated probes. The example config has them commented out.

## Igniter
```
 battery (+) ── ARM KEY ── relay contact (NO) ──┬── igniter ── battery (−) ── T7 GND
                                                │
 +5 V ── 2.2 kΩ ──●── 2.2 kΩ ───────────────────┘
                  └── input chosen for the igniter check (AIN3)

 T7 FIO0 ── relay module IN          T7 VS, GND ── relay module power
```
- Use a separate igniter battery of **12 V at most**: more would exceed the input's range.
- The check reads about 2.5 V with a good igniter, 5 V when open and 0 V when shorted. Its 1 mA is far
  below what lights an igniter.
- The relay module is active-low; the T7 pulls the line down to fire and lets it float otherwise.
  **Watch it with a lamp or meter** while the T7 powers up, reconnects, and the program starts and
  stops, before you ever connect an igniter.

**Separate ignition system:** set `igniter.mode = "external"`. The program then drives nothing and starts
the clock on the thrust rise. For the exact moment, give it the firing voltage on an input
(`ignition_sense_channel`): 12 V through 10 kΩ / 3.3 kΩ, or an opto-coupler to keep both isolated. A lost radio
link doesn't stop the recording in this mode.

## Optional

### Arming switch and SHIFT relay
```
 battery (+) ── ARM KEY ── toggle switch ── SHIFT relay ── igniter relay ── igniter
                            (servo, FIO2)     (FIO3)          (FIO0)
```
- The servo flips the switch when you arm and disarm; you can always flip it by hand. Give it its own
  5–6 V supply with shared ground. Find its positions with `python -m staticfire.arming`.
- With a two-pole switch, wire the second pole from `switch_line` to GND: the stand then refuses to
  fire if the switch didn't move.
- Both relays are driven by the same T7 and program: two contacts help if one welds shut, not against
  a fault in either.
- **It is not fail-safe:** without power it stays where it is, and a servo can twitch at power-up. If
  the program or its computer crashes, the T7 keeps its outputs as they were. The key comes last when
  setting up, and first when approaching.

### Buzzer
An active buzzer, between its supply's plus and the drain of a logic-level MOSFET (FIO1 → 100 Ω → gate,
10 kΩ from gate to GND, source to GND). Set `line` in `[buzzer]`. It beeps every
2 s when armed and each second of the countdown, with triple beeps at 3, 2 and 1. The long tone starts
at ignition: use it to sync video. **Silence doesn't mean safe.**

### Screen on the Pi
Any 800×480 HDMI display, installed with `setup/pi_setup.sh --screen`. If it stays black, use the HDMI
socket next to the power plug, and add `video=HDMI-A-1:800x480@60` to the end of the line in
`/boot/firmware/cmdline.txt`. It is information only, not a safety indicator.

### Weather and GPS
Connected to the Pi and set up in `[weather]`. Each firing saves the weather and position in a
`_fire.csv`. No wind limit is checked: that decision is yours.

| Sensor | Connection |
|---|---|
| BME280 (air) | Pi pins 1, 6, 3, 5 = 3.3 V, GND, SDA, SCL; run `setup/pi_setup.sh --weather` |
| DFRobot SEN0657 / SEN0658 (wind, air) | USB-RS485: yellow A, blue B; brown 10–30 V, black GND |
| Pico weather station, or any NMEA wind sensor | USB |
| NMEA GPS | USB |

- Use the port names from `/dev/serial/by-id/`; `/dev/ttyUSB0` can change.
- Point the wind sensor's mark at true north, or set `wind_offset_deg`.
- Check them, with the stand program stopped: `python -m staticfire.weather --config config.toml`

**Pico weather station** (3D-printed): an AS5600 with a diametric magnet for the vane, a hall sensor or
reed switch for the cups, and a BME280. The wiring is at the top of
[main.py](../weather_station/main.py). To calibrate, point the vane north and set `wind_offset_deg` to 360
minus the direction shown. Then compare the speed with a car's on a calm day, driving both
directions, and set `wind_factor` to real ÷ shown.
