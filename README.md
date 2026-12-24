# Burny McBurnface: static fire DAQ with a LabJack T7 + radio ignition

Records solid-motor static fires with a LabJack T7 on a Raspberry Pi
(or a laptop) at the stand, fires the igniter over a radio
link from a ground station at a safe distance, shows live graphs, keeps a backup copy
of the data on the station, and works out total impulse, Isp, thrust, pressure, c\*
and Cf for each run.

```
 ┌──────────── STAND (near the motor) ───────────┐        radio        ┌────── STATION (safe distance) ──────┐
 │ load cell ─ amp ─┐                             │                     │                                     │
 │ pressure xducer ─┼─── T7 ─── USB ─ Pi/laptop ─┼── RFD900x / Wi-Fi ──┼─ laptop: staticfire.station (GUI)   │
 │ continuity sense ┘   DIO ─ relay ─ igniter     │  ◄── commands       │   live plots · ARM/FIRE/ABORT       │
 │                    staticfire.stand            │  ──► telemetry,     │   live backup · download · analysis │
 │  (records full rate to disk, enforces safety)  │      run files      │                                     │
 └────────────────────────────────────────────────┘                     └─────────────────────────────────────┘
```

| ![live](docs/station_live.png) | ![analysis](docs/station_analysis.png) |
|---|---|

## What it does

**Stand node** (`python -m staticfire.stand`), on the computer next to the stand:
- Streams all channels continuously from the LabJack T7 (hardware-timed stream mode).
- Writes every sample straight to disk as it arrives, so a crash or a motor CATO
  that cuts power to the laptop loses at most the last 50 ms. Interrupted files are
  repaired the next time the stand node starts.
- Runs the firing state machine and **all the safety checks**. The station can only
  send requests; the stand decides whether to act on them.
- Sends decimated live data (default 50 Hz) and status to the station.
- Serves the full-rate run files to the station over the radio after the test.

**Ground station** (`python -m staticfire.station`): one window with a side menu.

| Page | What it does |
|---|---|
| **Launch** | launch control: ignition, wind, weather, GPS position and map on one page, then the rocket's telemetry in flight. No test data is recorded |
| **DAQ** | records a test. Choose **Remote DAQ** (the stand records and fires, over the radio) or **Local DAQ** (a T7 connected to this computer; no radio, no firing) |
| **Ignition** | fires motors, launches, fireworks and more over the radio, **no test data is recorded** |
| **Altimeter** | set up an Altus Metrum flight computer, test its igniters, download its flights |
| **Analysis** | results, graphs and reports of recorded tests |
| **Weather** | wind, air, GPS position and map of the stand, live, with the last hour of wind |
| **Settings** | metric / imperial, light / dark, live graph colour, event log shown or hidden, voice, start page, offline maps |

There is one connection at a time, opened when you choose a page. The menu locks while the
stand is armed, so the page with ABORT can't be left.

- The live page has the state, firing controls, event log and radio quality on the left, on every tab, and:
  - **Dashboard:** thrust, pressure, temperature and impulse in big figures, the **test
    clock** (down to ignition, then up), and one graph of thrust and pressure.
  - **Thrust, Pressure, Temperature:** one tab per kind of measurement, made from the
    channels in the config file. **All graphs** shows them above each other.
  - **Test setup and runs:** test data, what is connected to each input, files on the stand computer.
  - **Calibration:** measure a sensor's scale with known weights or pressures.
- Under a value you see its peak, or in colour what is wrong with the sensor: **no signal**,
  **at limit** (overload or a wiring fault) or **check zero**. An input with nothing connected
  can look normal, so check the value itself.
- Live peaks come from the radio data, which has fewer samples than the recording. The
  live impulse is added up at the stand from every sample, but with a simpler baseline than
  the analysis. Use the analysis for the real values.
- Live graphs with the newest data at two thirds of the width. Zoom or drag them and they
  stay there; the **A** in a graph's lower left corner makes them follow again.
  **↺ Reset graphs** clears them and restarts their time at 0 (recordings are not affected).
- Stand state, radio link health, igniter continuity, recording status.
- Motor info form (name, propellant mass, throat Ø, …) saved inside each run file.
- Tare, ARM, FIRE (countdown), and ABORT (the big button, or **Esc** at any time).
- **Live backup:** while the stand is recording, every telemetry packet is written to
  `runs_station/<run>_live.csv`, so you keep a 50 Hz copy even if the stand is destroyed.
- **Full-rate backup:** when the test ends, the full-rate `.npz` file is downloaded
  automatically over the radio, checked with a CRC32, and opened on the Analysis page.
- Analysis page: results table and plot, plus export to PNG/JSON/Markdown reports,
  CSV, and a RASP `.eng` thrust curve for OpenRocket/RockSim.

**Analysis** (`python -m staticfire.analysis run.npz --prop-g 120 --throat-mm 8`, plus
`--throat-after-mm 8.3` if the nozzle eroded):

| Output | How it's computed |
|---|---|
| Zero offset | Mean of the 1.5 s before the ignition command is subtracted from tare channels |
| Burn window | Continuous region above *threshold* % of peak (default 5 %), bridging short chuffs |
| Total impulse | ∫F dt over the burn (trapezoidal) |
| Average thrust, peak, time to peak, burn time, action time (10 %) | from the thrust curve |
| Isp | It / (m_prop · g₀), plus effective exhaust velocity It / m_prop |
| Motor class | NAR letter + class fill %, designation e.g. `H150` |
| Ignition delay | Time from the stand energising the igniter to the start of thrust |
| Pressure | Peak, burn-average, ∫P dt |
| c\* | ∫Pc dt · A_t / m_prop, Pc absolute (needs the throat diameter and propellant mass) |
| Cf | It / (∫Pc dt · A_t), Pc absolute |

The pressure unit for c\*/Cf is taken from the channel unit (`Pa`, `kPa`, `bar`, `MPa`, `psi`).

## Safety design

Firing sequence: **SAFE → ARMED → COUNTDOWN → FIRING → POSTFIRE → SAFE**

- **ARM** only works if the radio link is up, the DAQ is healthy and continuity is good.
  Arming starts recording, so you get a pre-fire baseline. Check that the range is clear
  before you press it: the program can't.
- **Automatic tare:** the stand tares once, just before every recording starts (for a
  test: when you arm). The Tare button is still there for checking the sensors.
  If a zero is over 10 % of a sensor's range, the station's log says **CHECK**: a tare would
  hide a wiring fault or a load. Only the live values are tared; the file keeps raw volts.
- **The saved file starts 2 s before ignition** (`pre_ignition_s`), or 5 s before the thrust
  rise when there is no ignition signal to detect. Everything from arming is on disk until
  then, and it is all kept if the test is aborted, misfires or the computer crashes.
  Recordings started with the record button are never trimmed.
- At the station, **FIRE** only works while SHIFT is held (SHIFT + click, or SHIFT + Space),
  so a stray click or key can't fire. The stand checks this too, so a FIRE that the radio
  delivers after you let go is refused.
- **During the countdown**, choose:
  - **Hold SHIFT** (default): keep it held until ignition. Letting go aborts at once. Losing
    the radio for `hold_timeout_s` (0.5 s) aborts too, so with a weak link expect false aborts.
  - **Hands free:** the countdown runs on after you let go. **Esc** aborts.
- **Esc** aborts from any page of the app, also with SHIFT held or a dialog open, so a big USB
  button that acts as the Esc key works. It only reaches the app **while its window is in
  front**: the state box says CLICK THIS WINDOW when it isn't. Try the button before each
  test (arm with the key out, then press it). It goes through the laptop and the radio, so it
  is not a hard-wired emergency stop.
- **FIRE** must include a random key that came back in the ARM reply. A stale or
  duplicated packet, or a second station, can't fire the motor.
- **The countdown runs on the stand**, so radio lag can't shift T-0. Choose 5 s (default)
  or 10 s in the station. The stand refuses a length that isn't in its own config
  (`countdown_s`, `countdown_options`).
- **Automatic disarm** if there is no radio traffic for `link_timeout_s` (default 3 s),
  if nobody fires within `arm_timeout_s`, if continuity is lost, or if the DAQ fails.
  If the station laptop crashes or the radio drops during the countdown, the motor
  does **not** fire.
- The igniter output is on for `pulse_s` (≤ 5 s) and only in the FIRING state. A guard
  checked on every loop turns it off in any other state.
- **ABORT** during the countdown goes back to SAFE. ABORT after ignition cuts the
  igniter but keeps recording.

> **Software is not a safety system on its own.** Wire a **physical arm key switch**
> (or a removable shorting/safety plug) in series with the igniter supply, and only
> insert it once everyone is back at the station. Use a separate battery for the
> igniter. Follow your local laws and your club's or range's rules.

## Using a separate ignition system

Many teams keep firing and data acquisition fully separate. Set
`igniter.mode = "external"` (on the stand; the station adapts automatically). Then:

- This program **never drives any output**: no fire line is opened on the T7.
- The station's firing panel becomes **START TEST** (start recording and wait for
  ignition) and **STOP RECORDING**. The FIRE button is gone. STOP only stops this
  recording; it does **not** control your firing system.
- Ignition is detected on the full-rate data, so the pre-ignition baseline is recorded:
  - **Ignition sense channel** (best): an analog input that sees the firing voltage,
    either across the igniter through a divider (e.g. 12 V through 10 kΩ / 3.3 kΩ gives
    about 3 V) or a trigger output from your firing box. This gives the exact moment
    the igniter was energised, so the ignition delay is measured too.
  - **Thrust rise** (fallback, `detect_thrust_n`): triggers when thrust rises that much
    above the recent baseline. No ignition delay in this case.
- After ignition it records until burnout (see **When a test ends** below), saves, and
  the station downloads and analyses as usual. With no ignition within `arm_timeout_s`, or on STOP, the
  recording is saved anyway, which is useful for hang-fires.
- **A radio dropout does not stop the recording** in this mode, since your other system
  may still fire.

A sense divider connects the DAQ ground to the firing circuit. To keep the two systems
fully isolated, feed the sense channel from an opto-coupler (opto LED + resistor across
the igniter, opto transistor with a pull-up into the analog input).

If your firing box has a remote "fire" input (contact closure), you can also stay in
internal mode and wire the relay contacts to that input. This program's countdown and
safety checks then trigger your box, while the box's own key and arming stay in charge.

## Hardware notes

### 0–10 V sensors and the sensor list
The example config is set up for amplified **0–10 V load cells (1, 2, 5, 10, 20 and
50 kN) and pressure transducers (250 and 400 bar)**. These connect straight to
the T7 on the ±10 V range: no amplifier and no high-gain ranges needed.

- **Wiring:** where there are enough inputs (T7 with CB37), use differential inputs, signal(+) to the + input and the sensor's
  signal(−) or output ground to the − input. That avoids errors from voltage drop in
  shared ground wires. Power the sensors from their own supply (usually 12–30 V, check
  the datasheets). The T7 can't power them, so the stand needs a 24 V battery or a
  boost converter.
- **Sensor list:** every sensor you own is in `[sensors]` with its calibration. Under **Test
  setup and runs**, choose **what is connected to the T7**: each of AIN0–AIN3 can be any
  sensor, the igniter check, or not used. Press **Use these inputs**, then **Tare**. The
  sensor name and calibration are saved in the run file and shown in the report. You can
  only change inputs while the stand is SAFE and not recording.
  - The first load cell becomes `thrust` and the first pressure sensor `pressure`: the
    analysis and the burnout detection use those. Further ones are `thrust2`, `pressure2`, …
  - Without the igniter check on any input, the stand can be armed with an open igniter:
    the station asks first and then shows **no check**.
  - The choice is kept next to the config (`config.toml` → `config.inputs.json`) and takes
    the place of the AIN0–AIN3 `[[channels]]`; delete that file to go back to them.
    Channels on other inputs (CB37) always come from the config. With differential wiring on
    AIN0–AIN3 there is a menu per channel instead, with the sensors that channel lists.
- **Calibration:** the config's values are nominal (capacity / 10 V). Replace them with the
  numbers from each sensor's calibration sheet, or measure them in the **Calibration** tab of
  the DAQ page: take a reading with no load, then with known weights (or pressures read from a
  reference gauge), and save. It fits a straight line, shows how far each reading is from it,
  and refuses readings that are still changing or at the end of the input's range.
  - A calibration belongs to the sensor, not to the input. Two sensors of the same type need
    two names in `[sensors]`, or they share one calibration.
  - It is saved next to the config, on the stand and on the station computer
    (`config.toml` → `config.calibration.json`), and **takes the place of `scale` and
    `offset_v` in the config** until you press *Back to the config's values*.
  - Recordings store the calibration they were made with; older ones don't change.
- **Pick the smallest load cell that covers your peak thrust** (with margin for
  spikes): its error is a percentage of its full scale, so a 50 kN cell is coarse for small motors.
- In external ignition mode the thrust trigger adapts to the noise, so a large, coarse
  load cell won't trigger on noise. It uses at least 8× the baseline noise, or
  `detect_thrust_n`, whichever is larger.

### LabJack T7 (and Raspberry Pi)
Use `config.t7.example.toml` as the starting point.
- Channels are `AIN0`..`AIN13`. `terminal = "diff"` pairs AIN0/AIN1, AIN2/AIN3, … and
  needs the even channel (AIN0, AIN2, …). `"rse"` is single-ended against GND.
- **Only AIN0–AIN3 are on the T7's own screw terminals.** The example config fits on those four,
  single-ended (sensor ground to a GND terminal of the T7):

  | T7 terminal | Connected to |
  |---|---|
  | AIN0 | load cell |
  | AIN1 | pressure 1 (used in the analysis) |
  | AIN2 | pressure 2 |
  | AIN3 | igniter continuity |
  | FIO0 | fire relay |
  | FIO2 | servo of the arming switch (`servo_line`), if fitted |
  | FIO3 | SHIFT relay (`shift_line`), if fitted |
  | FIO1 | free: the buzzer, or the second pole of the arming switch (`switch_line`) |

  AIN4–AIN13 (thermocouples, differential wiring) need LabJack's **CB37** terminal board on the
  DB37 connector.
- Ranges are ±10, ±1, ±0.1 and ±0.01 V. Your 0–10 V sensors use ±10 V. (The high-gain
  ranges would let a bare, unamplified load-cell bridge be wired straight in; LabJack's
  stream-mode tables list the maximum rate for each range.)
- **Fire line** (`fire_line = "FIO0"`): T7 digital I/O is 3.3 V. Most cheap relay modules
  are 5 V and active-low, and a 3.3 V "high" may not fully switch their opto-coupler off.
  So by default the T7 runs the line **open-drain** (`open_drain = true`): OFF = line
  floating (input), ON = line pulled LOW. **Check the line on your
  unit with a multimeter or test lamp** while the T7 powers up, reconnects and the
  stand program starts and stops, before an igniter is ever connected.
- The continuity sense node goes above 5 V while the relay is closed. Keep the igniter
  battery at 12 V or below, so the node stays inside the ±10 V input range.
- If the USB link hiccups, LJM marks the lost samples; they are stored as gaps (NaN) and
  interpolated in the analysis. If the T7 is unplugged, the station and the stand's screen say
  **DAQ not connected** and the stand disarms. It continues by itself once the T7 is plugged in
  again, also if it was missing at the start. Tare again after that.

### Fire circuit
```
 Igniter battery (+) ── ARM KEY SWITCH ── relay NO contact ──┬── igniter ── battery (−)
                                                            │
 T7 FIO0 ──► relay module IN (active-low, opto-isolated)    │
 T7 VS/GND ──► relay module VCC/GND                         │
                                                            │
 Continuity sense:   +5 V ── 2.2 kΩ ──●── 2.2 kΩ ───────────┘   (● → AIN3, T7 GND → battery −)
```
With the igniter connected, the sense node sits at about 2.5 V (window 1.5–3.5 V). With
the igniter open it reads 5 V, and with the sense line shorted it reads 0 V. The test
current is about 1 mA, far below any igniter's no-fire current. Tie the T7 ground to
the igniter battery's negative terminal so the reading has a reference. When the relay
closes, the sense node goes above 5 V, which the T7 can take on the ±10 V range
as long as the igniter battery is 12 V or below.

### Arming switch, servo and SHIFT relay (optional)
```
 battery (+) ─ ARM KEY ─ toggle switch ─ SHIFT relay ─ igniter relay ─┬─ igniter ─ battery (−)
                         (servo, FIO2)     (FIO3)         (FIO0)      └─ continuity sense
```
Set the lines you use in `[arming]`; leave the others empty.

- **Servo** (`servo_line`): **ARM** flips the toggle on; disarming, aborting, the end of the
  igniter pulse and starting or closing the program flip it off. The servo pushes, moves
  aside, then gets no signal, so you can always flip the switch by hand. Power it from its own
  5-6 V supply with the ground shared, not from the T7. FIO0, 2, 3, 4 or 5 only.
- **Position** (`switch_line`): use a two-pole switch, with the second pole between this input
  and GND, closed = on. The stand then checks that the switch really moved, refuses to fire
  if it is off, and disarms if someone flips it off by hand. The station shows **ARM SWITCH**.
- **SHIFT relay** (`shift_line`): closed while SHIFT is held when armed, and during a
  countdown. It uses the same `active_low` and `open_drain` settings as the igniter relay.
- Find the servo positions with the key out and no igniter:
  `python -m staticfire.arming --config config.toml`
- **The switch is not fail-safe.** If the stand loses power it stays where it is. A servo can
  also twitch at power-up. Before approaching, remove the key; when setting up, turn the key
  last, with the switch seen to be off.
- Both relays are driven by the same T7 and program. Two contacts guard against one that
  welds shut, not against a fault in the program or the T7. A welded relay is not detected.
- If the stand program or its computer crashes, the T7 keeps its outputs as they were.

### Warning buzzer (optional)

A buzzer at the stand, set up in `[buzzer]`. The stand drives it from its own state, so it
doesn't depend on the radio:

| State | Sound |
|---|---|
| ARMED | short beep every 2 s |
| Countdown | one short beep per second; a quick triple beep at 3, 2 and 1 |
| Igniter on | continuous tone, starting at T-0 |

To line up video with the data, use the start of the continuous tone: it is the `ignition`
event, with 0.6 s of silence just before it. Every beep or burst starts on the whole
second, so those can be used too. Sound takes about 0.3 s per 100 m, so
put the camera (or its microphone) near the buzzer, or allow for the distance.

`sounds = "armed"` or `"countdown"` keeps only one of them.

- Use an **active** buzzer or siren (it sounds as soon as it gets power), not a bare speaker.
- The T7's 3.3 V output can't power it. Switch it with a logic-level N-channel MOSFET
  that turns fully on at 3.3 V: FIO1 → 100 Ω → gate, 10 kΩ from gate to GND (keeps it quiet
  while the T7 starts), source to GND, buzzer between its supply + and the drain. Put a
  diode across a siren or relay coil. A relay module works too, but it clicks.
- It needs its **own** output: the same line as `fire_line` is refused.
- **To hear it on your laptop first**, with no hardware:
  `python -m staticfire.buzzer --speaker` (add `--countdown 10` for the long one). The
  **Stand Simulator** app also plays it through the speaker during a simulated test.
- Test it with `python -m staticfire.buzzer --config config.toml`, with the stand program
  closed. This never touches the fire line.
- If it fails, the test can still go on; the station's log says so when you arm.
- **Silence does not mean safe.** It is off in external ignition mode, and a dead battery
  or a broken wire is silent too.

### Other sensor types
- 0.5–4.5 V ratiometric pressure sensors: `offset_v = 0.5`, `scale = full_scale / 4.0`,
  powered from a clean 5 V supply.
- 4–20 mA transmitters: add a precision shunt resistor (e.g. 250 Ω gives 1–5 V) from the input to
  GND, never connect them without it (the loop's supply could reach the input), then
  `offset_v = 1.0`, `scale = full_scale / 4.0`.

### Thermocouples (T7)
Use one **AD8495 board** per type K thermocouple, powered from the T7's 5 V (VS). Its output
goes to the T7 on the ±10 V range, so all channels stay at full rate. They need
the **CB37** board. `config.t7.example.toml` has them commented out; with differential sensors the
CB37 has room for everything, all at 1 kHz:

| Inputs | Connected to |
|---|---|
| AIN0 / AIN1 | load cell + / − |
| AIN2 / AIN3 | pressure 1 + / − (used in the analysis) |
| AIN4 | igniter continuity |
| AIN5 … AIN10 | thermocouples 1 … 6 (board GND to AGND on the CB37) |
| AIN12 / AIN13 | pressure 2 + / − |

- Delete the channels you haven't fitted. An unconnected input shows random values.
- With 5 V power they read up to roughly 700 °C. With 3.3 V, only about 400 °C.
- Use **insulated (ungrounded) probes**, so the motor case isn't tied electrically to the DAQ.
- Keep the boards near the T7 and away from the motor's heat: they measure their own
  temperature as the reference.
- A thermocouple responds in tenths of a second to seconds depending on its thickness, even
  though it's sampled at 1 kHz.

### Weather station and GPS (optional)
Connected to the **stand computer**. Every time it fires, also in ignition only, the weather
and location at that moment are saved on both computers as `run_…_fire.csv` (opens in
Excel): time, temperature, humidity, air pressure, wind speed and direction, the average and
strongest wind of the last minute, latitude, longitude and altitude. The **Weather** page
shows it live, and the wind is on the **Ignition** and **Launch** pages too. In a recorded test it is also stored in the run file, and the analysis uses the
measured air pressure.

| Sensor | Connection | Config (`[weather]`) |
|---|---|---|
| BME280: pressure, temperature, humidity | Pi pins 1 (3.3 V), 6 (GND), 3 (SDA), 5 (SCL), wires under 50 cm | `bme280 = true` |
| DFRobot SEN0657 / SEN0658: ultrasonic wind, temperature, humidity, pressure | USB-RS485 adapter: yellow to A, blue to B. Brown to +10–30 V, black to GND | `wind = "dfrobot"`, `wind_port` |
| **3D-printed station** (below) | one USB cable | `wind = "nmea"`, `wind_port` |
| Any anemometer sending NMEA 0183 `MWV` | serial or USB-RS485 adapter | `wind = "nmea"`, `wind_port`, `wind_baud` |
| USB GPS receiver sending NMEA 0183 | USB | `gps_port` |

1. On a Pi: `bash setup/pi_setup.sh --weather` switches on the I2C pins. Restart it afterwards.
2. `ls -l /dev/serial/by-id/` lists the USB adapters. Use those long names: `/dev/ttyUSB0`
   and `ttyUSB1` can swap at every start, and the radio is one of them too. Two adapters
   without a serial number can have the same name; then use `/dev/serial/by-path/`.
3. Stop the stand program, then check with `python -m staticfire.weather --config config.toml`.

- **Point the wind sensor's N mark at true north**, away from the stand, vehicles and
  buildings, and as high as you can. If it can't point north, set `wind_offset_deg`: the
  direction its mark points to. The direction shown is where the wind comes **from**.
- The wind is read about twice a second, and the file says how old the reading was. Values
  older than 10 s are left out.
- Without GPS, `position = [latitude, longitude, altitude]` sets a fixed location. The GPS
  also gives the right time if the Pi has no internet; without it the file uses the
  computer's clock, and says so.
- With both, temperature and humidity come from the SEN0657 (outside) and the pressure from
  the BME280 (more accurate). Its manual doesn't state the unit of the pressure register, so
  compare the pressure with a barometer once.
- The sensors never block or delay a firing. A missing one is shown at the station. The wind
  is **not** checked against any limit: whether it is safe to launch is your decision.
- The location is in the `_fire.csv`, the run file and CSV exports of it, not in the reports.

#### 3D-printed station
`weather_station/main.py` turns a Raspberry Pi Pico into a wind and weather sensor that the
stand reads over one USB cable (5 m at most without a hub). It has not been tried on real
hardware yet.

| Part | For |
|---|---|
| Raspberry Pi Pico | reads the sensors, powered by the USB cable |
| AS5600 board and a **diametrically** magnetised disc magnet | wind vane: magnet on the end of its axle, 0.5–3 mm from the chip |
| Hall sensor or reed switch, 2 small magnets | cup wheel: two pulses per turn |
| BME280 | air; in a white, louvred housing, out of the sun |
| 2–4 small ball bearings | both axles must turn very freely |

Printable designs with these sensors: [3D-PAWS](https://3dpaws.comet.ucar.edu/building-3d-paws/building-the-core-instruments/wind-vane)
and [Weather Station One](https://www.printables.com/model/61764-weather-station-one-part-5-the-wind-vane-and-anemo).

1. Wire it as shown at the top of `weather_station/main.py`. Set `MAGNETS` and
   `CUP_RADIUS_MM` there to match the cup wheel.
2. Install MicroPython on the Pico, then copy the file to it as `main.py` (for example with
   Thonny). Its light blinks when it runs.
3. In the stand's config: `wind = "nmea"`, and `wind_port` from `/dev/serial/by-id/`.
4. Check with `python -m staticfire.weather --config config.toml` (stand program stopped).
5. **Direction:** hold the vane so that it points at the station's north mark, and note the
   direction shown. `wind_offset_deg` is 360 minus that. If turning it clockwise makes the
   number go down, connect DIR of the AS5600 to 3.3 V instead of GND, then do this again.
6. **Speed:** the calculated speed can easily be 20–30 % off until it is calibrated. On a calm
   day, hold it well above a car's roof at a steady 30–40 km/h, in both directions, with a
   passenger reading it. `wind_factor` = real speed / speed shown (average of both directions).

A stuck or disconnected cup wheel looks the same as no wind. Give it a spin before each session.

- The simulator makes up some weather (`simulate = false` turns it off).

### Map of the site
The **Launch** and **Weather** pages show the stand's position on a small map. Drag it to move,
use the wheel to zoom.

- **Before you go**, save the site's map in *Settings → Offline maps*: paste the coordinates (or
  drag the map), choose 5, 10 or 15 km around it, press **Save this area**. It then works
  without internet. As an example, 5 km around the centre of Bern is 8 MB. A download can be
  50 MB at most (the limit of OpenFreeMap, which provides the map).
- **Satellite** shows aerial photos while there is internet, and the map where there are none.
  Included: USA, France, Belgium, the
  Netherlands, Switzerland and Germany (not Saxony-Anhalt, Hamburg, Bremen and Saarland), from
  their public services. For other places you can enter
  the address of another photo service. The photos are not live and can be some years old.
- The map services receive the area you look at. While the stand is armed nothing is loaded.

### Radio link
The software talks to any radio that looks like a serial port or a network link.

| Radio | Type | Good for |
|---|---|---|
| **XBee 3** (2.4 GHz) | serial | **Used in the T7 example config**, see "XBee 3 setup" below. Reliable, ~1 km line of sight with external antennas, no duty-cycle limits in Europe. |
| **RFD868x** (EU/UK) / **RFD900x** (US, AU) | serial, up to 1 W, 2 antennas | Robust all-rounder: robust two-way link, ranges far beyond a test site, simple to set up. Live data fine; a full-rate file takes a few minutes. |
| **Holybro SiK V3** (433 or 915 MHz, 100 mW) and other SiK radios | serial | Cheap and easy, fine for a few hundred metres. Same software settings as the RFD. |
| **Point-to-point Wi-Fi bridge** (e.g. a pair of Ubiquiti NanoStation/LiteBeam) | Ethernet/UDP | Very fast: full-rate files arrive in seconds, and you can SSH into the stand Pi. Needs line of sight and a 24 V PoE supply at the stand. Use `type = "udp"`. |
| LoRa UART modules (e.g. Ebyte E22) | serial | Very long range but slow. Lower `telemetry.rate_hz` to ~5–10 and expect long full-rate downloads; rely on the live backup. |

- **Use a band that's legal where you are.** In Europe: 2.4 GHz (max 20 dBm EIRP), or
  868 MHz, whose higher-power sub-band only allows ~10 % transmit time, a poor fit
  for continuous live data; 915 MHz is not allowed. In the US/Australia, use
  900/915 MHz. 2.4/5 GHz Wi-Fi is fine everywhere within normal power limits.
- For SiK-type radios (RFD and Holybro), set `baud = 57600` and `max_bytes_per_s` to
  about 4000–5000 at the default 64 kbps air rate. Keep the antennas vertical, and get
  the stand antenna up off the ground and away from the motor and metal.
- Test the range at the site before the first fire: with the stand armed and no
  igniter connected, walk to the station position and check that the link holds. If it
  drops for more than `link_timeout_s`, the stand disarms (internal mode).
- Every packet is framed (COBS) and checked with CRC16. Commands are retried until
  acknowledged and are never run twice. File downloads re-request missing chunks and
  verify the whole file with CRC32. The test suite runs a full fire, download and
  analysis over a simulated link that drops 5 % of packets and corrupts 2 % (also passes
  at 15 % loss: `SF_TEST_LOSS=0.15`).
- Rough data budget: 3 channels at 2 kS/s give about 26 kB per second of recording, so a
  30 s run is about 0.8 MB and takes ~3 min to download over a SiK radio. The 50 Hz live
  backup arrives during the test anyway.

### XBee 3 setup
`config.t7.example.toml` is set up for a pair of **Digi XBee 3 (2.4 GHz)** modules in
transparent mode, which the software treats as a plain serial cable.

**Hardware:** 2 × XBee 3 with an external-antenna connector (U.FL or RP-SMA, not the
PCB-antenna version) plus 2.4 GHz dipole antennas, and 2 × USB adapter boards (e.g.
Digi XBIB-CU, SparkFun XBee Explorer USB). One goes on the Pi, one on the station.
In Europe keep total power within 20 dBm EIRP: the standard XBee 3 (+8 dBm) is well
inside that; with a higher-power PRO version, lower `PL` to allow for antenna gain.

**Configure both modules in Digi XCTU** (free, Windows/macOS/Linux):

| Setting | Value | Why |
|---|---|---|
| Firmware | **802.15.4** function set, same version on both | Simple point-to-point link. Modules usually ship with Zigbee firmware. |
| `CH` | same on both, e.g. `C` | radio channel |
| `ID` | same on both, pick a random value, e.g. `5F1E` | network ID |
| `MY` | `FFFE` | use the factory 64-bit addresses |
| `DH` / `DL` | each module: the **other** module's `SH` / `SL` | unicast, so every packet is acknowledged and retried. Broadcast (`DL = FFFF`) has no retries. |
| `AP` | `0` | transparent mode |
| `BD` | `7` (115200 baud) | must match `baud` in the config |
| `EE` / `KY` | `1` / the same 128-bit key on both | encrypts the link so no other radio can talk to your stand |
| `D7` | `1` (CTS), optional | hardware flow control; then set `rtscts = true` if your USB board wires CTS/RTS |

Click **Write** on each module. Check the link in XCTU's console: text typed on one
module should appear on the other. Then set the port names in the config: on the Pi
`/dev/ttyUSB0`, on a Mac `/dev/tty.usbserial-…`, on Windows the `COM` port shown in
Device Manager.

`max_bytes_per_s = 6000` keeps the XBee's buffer from overflowing; a 30 s run then
downloads in about 2–3 minutes. If the station log shows a download needing many
retries, lower it; if the link is clean and you set up flow control, try raising it.

## Installation

### T7 / T7-Pro plugged into this computer (Mac or Windows)
Install LabJack's **LJM driver** first:
[Mac with Apple processor](https://support.labjack.com/docs/ljm-software-installer-macos-arm64),
[Intel Mac](https://support.labjack.com/docs/ljm-software-installer-macos-x64),
[Windows](https://support.labjack.com/docs/ljm-software-installer-windows).

**Windows:** install Python 3.11+, double-click `setup\windows_setup.bat` once, then
`setup\windows_start.bat` to run.

**Mac:**
```bash
python3 -m venv .venv
.venv/bin/pip install -r requirements-station.txt -r requirements-stand-t7.txt
.venv/bin/python -m staticfire.t7check      # finds the T7, shows readings, tests streaming
.venv/bin/python -m staticfire.station --direct     # live graphs, recording and analysis
```
- `t7check` only reads. `--watch` keeps showing live values; `--connection WIFI --device <IP>`
  uses the T7-Pro's Wi-Fi.
- See "Backup" below for `--direct`.
- Both use `config.toml` if there is one, otherwise `config.t7.example.toml`.
- Inputs with nothing connected float and show random voltages. To check a channel, link
  AINn and AIN(n+1) to GND (reads 0 V).

### Backup: T7 straight to the station laptop, separate ignition
If the stand computer fails, plug the T7 into the station laptop. In the station, choose
**DAQ**, or run `python -m staticfire.station --direct`.

- It **only records**. Your separate ignition system fires the motor, and this program can't
  stop it. No digital output is opened, whatever the config says.
- **START TEST** records until you press **STOP**, 30 minutes at most, so a knock on the
  stand can't end the recording early. The analysis then finds the burn.
- **Distance:** a USB cable is limited to about 5 m, so never sit at the laptop with USB
  during a firing. Either start it and walk away, or use the T7's **Ethernet** port (up to
  100 m of cable) and operate it from the safe distance. For Ethernet, set
  `connection = "ETHERNET"` and `device = "<the T7's IP address>"` in the config, or add
  `--connection ETHERNET --device <IP>`.
- The program keeps the laptop awake, but **closing the lid still puts it to sleep**.
- If the T7 is unplugged, what was recorded is saved and the station says **DAQ not connected**.
  Open the page again to reconnect. (A separate stand computer reconnects by itself.)
- It uses the same config as the rest of the station; the packaged app's is
  `~/Documents/StaticFire/config.toml`. **Try this mode before test day.**

### Stand: Raspberry Pi 5 over USB, without internet
The Pi never needs internet: the Mac gets the files once and hands them over through the USB cable.
That cable is also the link between station and stand until you have radios.
1. On the Mac, once, with internet: `python3 setup/fetch_offline.py` (about 190 MB, in
   `setup/offline`, not in Git).
2. In Raspberry Pi Imager choose Raspberry Pi 5 and *Raspberry Pi OS Lite (64-bit)*. Set the
   hostname (`burny`), a username and password, and SSH with password. Leave Wi-Fi empty.
3. Take the card out and put it back in, then, **before its first start in the Pi**:
   `bash setup/prepare_card.sh`. It makes the USB-C socket a network connection. Eject the card.
4. Put it in the Pi and connect the Pi's USB-C socket to the Mac with a cable that carries data.
   The first start takes a few minutes. The Pi's address is always `10.12.194.1`.
   **On macOS 27 the Pi shows up but can't be reached** ([known problem](https://github.com/raspberrypi/rpi-usb-gadget/issues/27)):
   turn it off with its power button, put the card back in the Mac, run `bash setup/fix_usb.sh`, and
   put it in the Pi again. It restarts once by itself and then shows up as "Burny USB". If it still
   can't be reached, the card has the reason in `usb_setup.txt` and `usb_report.txt`.
5. `ssh-copy-id USERNAME@10.12.194.1`, so that you type the password only once.
6. `bash setup/pi_usb.sh USERNAME` sets the Pi's clock, copies the program, installs everything,
   and starts the stand **simulator** and the status screen at every boot. With `--t7` it uses the
   real T7 instead.
7. Start the station with the same config:
   `.venv/bin/python -m staticfire.station --config config.usb.toml --open station`

Run step 6 again after changing the program or `config.usb.toml`; recordings on the Pi are kept.
A Pi without internet forgets the time when it loses power. A **T7-Pro** has a clock with its own
battery, so with `--t7` the stand takes the time from it before each start. `bash setup/pi_usb.sh
USERNAME --clock` sets the clocks of the Pi and, if plugged in, the T7-Pro from the Mac; do that now
and then, as every clock drifts. `python -m staticfire.t7clock` only compares them. 
The station also sets the stand's clock (with its time zone), and that of the T7-Pro, over the radio
when it is more than 2 s off and the stand is SAFE and not recording. With a GPS at the stand, the GPS time is used. If
the clock can't be set (e.g. on a laptop), the station warns when it is more than a minute off. A VPN on the Mac can block the connection. If the Pi
restarts by itself, the Mac's USB port gives too little power for it.

**The USB cable is for testing at a desk only. Never fire a real igniter this way:** it keeps you
within cable length of the stand.

### Stand: Raspberry Pi + LabJack T7
1. Raspberry Pi OS Bookworm or later (Python 3.11+). LabJack has drivers for every Pi, but
   a Pi 1 / Zero gets a much older one (LJM 1.17); a Pi 3 or newer is preferable, with the
   64-bit OS. A Zero 2 W should work too (64-bit Lite OS, micro-USB OTG adapter), but is
   untested. `cat /proc/device-tree/model` prints the model. Power it from a good power
   bank or a 12 V battery with a 5 V converter rated for that Pi.
2. Copy this folder to the Pi and run `bash setup/pi_setup.sh`. It installs the Python
   packages and downloads and installs LJM for that Pi.
3. Edit `config.toml` (channels, radio port), replug the T7 and check it:
   `.venv/bin/python -m staticfire.t7check`. If it reports lost samples, lower `daq.rate_hz`.
4. Dry run with no igniter connected: `.venv/bin/python -m staticfire.stand --config config.toml`
5. Start it automatically at boot, so there's no screen or keyboard at the stand: edit
   the paths and user in `docs/staticfire-stand.service`, then
   ```bash
   sudo cp docs/staticfire-stand.service /etc/systemd/system/
   sudo systemctl enable --now staticfire-stand
   journalctl -u staticfire-stand -f              # watch its log
   ```
   It always starts in SAFE, so restarting it after a crash is safe.
6. Record to a USB stick or SSD if you can (`recording.data_dir`); SD cards don't like
   sudden power loss.

### Rocket telemetry (Altus Metrum, optional)
Plug a **TeleDongle** into the **station** computer and open **Launch**. The app finds it and shows
TeleMetrum, TeleMega and TeleMini altimeters. Set the altimeter's frequency and data rate in
**Settings → Rocket telemetry**. Close AltosUI first: only one program can use the receiver.
- **Pad** tab: one line with the rocket's state and anything wrong (IDLE, low battery, igniter
  open, no GPS). It is information only and never blocks or allows ARM.
- **Flight** tab, opens by itself at lift-off: state, height, speed, acceleration, distance and
  direction from the pad, map with the path, height graph, and the last position for recovery.
- **Try a simulated flight** there works without a receiver. The rocket waits on the pad and lifts
  off when the stand fires, so you can rehearse a whole launch with the stand simulator.

Each flight is saved in the station's data folder as `flight_<date>_<time>_<serial>.telem` (the
received lines, as AltosUI writes them) and `.csv` (the values).

The Launch page only listens. To set up the altimeter itself, use the Altimeter page. The
decoder was written from the [published packet format](https://altusmetrum.org/AltOS/doc/telemetry.html)
and contains no AltOS code. **It has not been tried with a real TeleDongle**: check it against
AltosUI before relying on it.

### Setting up the altimeter

The **Altimeter** page does what AltosUI does with an Altus Metrum altimeter, over its USB cable or
by radio through a TeleDongle:

- **Settings:** main height, apogee delay, igniter mode, mounting, radio, APRS, beeper, memory per
  flight. Only what your altimeter reports is shown. Also the accelerometer calibration.
- **Pyro channels** (TeleMega, EasyMega, EasyTimer…): the conditions of each channel.
- **Live values and igniters:** battery, GPS, air pressure, igniter continuity, and the ground
  test: choose an igniter, **ARM**, then **FIRE** within 10 s. It is refused while the stand is
  armed.
- **Flights:** download, graph and erase. Files go to the data folder as
  `onboard_<serial>_flight<n>.eeprom` (AltosUI's format) and `.csv`. **Open flight file** also
  shows `.telem` files.
- **Find a rocket:** searches the usual channels for an altimeter that is sending.

The altimeter must be in **idle mode**: switch it on lying flat. By radio, the frequency, data
rate and callsign must be the same as in the altimeter. **Review and save** lists the old and new
values, sends them, reads them back, and writes them only if all of them are right. **Simulated
altimeter** in the list lets you try it all without hardware.

Firmware can't be updated from the app: use AltosUI for that. **None of this has been tried on a
real altimeter yet.** After the first save, compare the settings in AltosUI, and ground test before
you fly.

### Status screen at the stand (optional)
Made for an 800×480 HDMI display, such as the Elecrow 5" (5 V, about 0.3 A). Raspberry Pi 4 and
5 have **micro** HDMI sockets: use the one next to the power plug. Touch isn't used, so its USB
cable is only needed if it powers the display. On Raspberry Pi OS **Lite**:
```bash
bash setup/pi_setup.sh --screen
```
It then starts at every boot and shows:
- the state (SAFE, ARMED, FIRING, …), or the countdown while one is running
- radio link (and for how long it has been lost), igniter continuity, sensors, recording
- weather: wind speed, direction and gust, temperature, humidity, air pressure, GPS position
- thrust, pressure and the hottest thermocouple, the time and free disk space

If there is no picture, add `video=HDMI-A-1:800x480@60` to the end of the line in
`/boot/firmware/cmdline.txt`. The `hdmi_…` lines that display makers give for `config.txt` are
for older systems and do nothing on a Pi 5.

**Power on a Pi 5:** all its USB sockets together give only 0.6 A, unless its supply can deliver
5 V / 5 A. The T7, the radio and the display can need more than that, so use a 5 V / 5 A supply
or power the display separately.

It is a separate, low-priority program that only listens to the stand, so it can't disturb
a test. **It is not a safety indicator:** the arm key makes the stand safe to approach, not
the screen. If the stand program stops it shows NO DATA, and the dots at the bottom right
stop moving if the screen freezes.

The simulator app shows the same screen, and has its own **Show the event log** box. To see it full size on any computer, run the stand and
`python -m staticfire.screen --config config.toml --window`.

### Stand: laptop
The T7 also works on a laptop (Windows, macOS or Linux): set it up as above and run
`python -m staticfire.stand --config config.toml`.

### Station (Windows, macOS or Linux)
`pip install -r requirements-station.txt`, and use **the same config file as the stand**
(the station reads the channel names and units from it). Only the radio port names
differ between the two machines.

## Downloads
A release has these files. (Linux: run the station from the source code, see above.)

| File | For |
|---|---|
| `Burny-Mac.zip` | the two apps, for Macs with Apple silicon |
| `Burny-Windows.zip` | the same for Windows 10 and 11, 64-bit |
| `Burny-Pi.zip` | stand program for the Raspberry Pi; `INSTALL.txt` inside explains it |
| `Burny-Weather-Station.zip` | program for the Raspberry Pi Pico weather station |

- **Burny McBurnface**: the ground station.
- **Burny McBurnface Stand Simulator**: a simulated stand (no hardware). Its window shows the
  same screen as the Pi, and the log. Run both at once for a complete test on one computer.

Both use **`Documents/StaticFire/config.toml`** in your home folder. It's created on first
launch, set to talk over UDP on this computer, so the two apps find each other straight away.
Run data goes to `runs_stand/` and `runs_station/` next to that config. To use the XBee radios,
edit that file (the station's **Settings → Open config file**), set `[radio]` as in
`config.t7.example.toml`, then press **Disconnect** and open the page again.

- The apps aren't signed. Mac: open the app once, then *System Settings → Privacy & Security →
  Open Anyway*. Windows: unzip everything first, then *More info → Run anyway*.
- The first launch of the station is slow (10–20 s).

### Updating the stand
Install the new app on the station computer, connect the stand by cable and open **DAQ → Remote
DAQ → Test setup and runs**. If the stand's program differs, **Update the stand** sends it the
app's. This needs no internet, password or terminal.

- Only while the stand is SAFE and not recording. It can't be armed during the update.
- The stand first tries the new program with its own config. It then restarts, and goes back to
  the old program if the new one doesn't start or doesn't hear the station within 3 minutes.
- Recordings, config, calibrations and chosen inputs stay.
- **Who may do it:** `[update] from = "usb"` (default) accepts only the Pi's USB cable,
  `"network"` any computer that reaches the stand, `"off"` nobody. It never works over radio.
- It needs a stand installed as a service by `setup/pi_setup.sh` from version 0.2.0 on. For an
  older one, or when the app says that more than new files is needed, install it again: see
  `INSTALL.txt` in `Burny-Pi.zip`, or `bash setup/pi_usb.sh USERNAME --t7` from a Mac.

### Making a release
Raise `__version__` in `staticfire/__init__.py` (and `LEVEL` in `staticfire/update.py` if the Pi
needs more than new Python files), commit, then:
```bash
git tag v0.2.0 && git push origin v0.2.0
```
GitHub builds all four files (`.github/workflows/release.yml`) and makes a **draft** release;
nobody else sees it until you press **Publish**. To build only the apps, on a Mac:
```bash
.venv/bin/pip install -r requirements-station.txt -r requirements-stand-t7.txt pyinstaller
packaging/build_mac.sh
```
On Windows: `python packaging/build_app.py`. The results are in `dist/`.

## Running

```bash
# Try everything on one computer with the simulator (no hardware needed)
# In config.toml, first set type = "udp" under [radio]
cp config.t7.example.toml config.toml
python -m staticfire.stand --config config.toml --sim      # terminal 1
python -m staticfire.station --config config.toml          # terminal 2
```

```bash
# Real test
python -m staticfire.stand --config config.toml            # on the stand laptop
python -m staticfire.station --config config.toml          # at the station
```

Test procedure in the GUI:
1. Check that the radio shows OK. Under **Test setup and runs**, check what is
   connected to each input. With the motor not loaded, press **Tare sensors**.
2. Choose the **test type** and fill in the test info. This can wait until after the test:
   fill it in on the **Analysis** page, press **Analyse**, then save it into the run file.
   - **Static fire**: motor name, propellant mass, throat Ø, exit Ø.
   - **Characterisation burn (BATES)**: test name, propellant, grain OD, core ID,
     grain length, number of grains, throat Ø, exit Ø, and the propellant mass. If you
     weighed the grains with their liner, tick **incl. liner** and enter the liner
     mass: it is subtracted.
3. Connect the igniter and confirm continuity shows **OK**.
4. Clear the range, insert the physical arm key, then press **ARM**.
5. Pick the **countdown** (5 or 10 s), then hold **SHIFT** and click **FIRE** (it only becomes clickable while SHIFT is held),
   or press **SHIFT + Space**. While you are typing in a text or number field, SHIFT + Space
   only types. Watch the countdown; **Esc / ABORT**
   stops it.
   A voice calls out "Armed", the countdown ("Five … One"), "Ignition", "Abort" and
   "Test complete". Turn it off under **Settings → Voice**.
6. A few seconds after burnout, the stand stops recording. The station then downloads
   the file and shows the analysis. The plots stop scrolling and show the whole test;
   **▶ Back to live view** (or arming, recording or taring again) resumes live data.
7. **Before you approach the stand,** pull the arm key and wait the hang-fire time your
   range requires.

Recording without firing (calibration, a check weight on the load cell): press the
big **● START RECORDING** button, which turns red and becomes **■ STOP RECORDING**
while recording. In external ignition mode, **▶ START TEST** becomes
**■ STOP RECORDING** in the same way (Esc also stops it).

### When a test ends

The stand watches the thrust after ignition. Thrust only counts as the burn once
there has been `min_burn_s` (0.5 s) of it, so the igniter's own kick in a slow
ignition (a spike, then nothing until the motor comes up to pressure) is ignored and
the stand keeps waiting for the motor. Once thrust has stayed below
`burnout_pct` (5 %) of its peak for `burnout_hold_s` (1 s), that is burnout: the stand
keeps recording for the time set in **Record after burnout** (5 s by default,
`post_burn_s`; set 60 s or more to see the casing temperature peak with thermocouples),
then saves. If the motor chokes and starts burning again in that time, the end is cancelled,
and the stand waits for the next burnout. To stop earlier, press **■ STOP RECORDING** any
time after the igniter pulse; it asks first if burnout wasn't detected yet. `post_fire_s` (30 s after ignition)
ends a misfire or a hang-fire recording; it doesn't cut the time after burnout short. It is
the only rule when
there is no thrust channel or `end_on_burnout = false`. All of these are under
`[recording]` in the config.

### Ignition only

Open **Ignition**, check that the range is clear, press **ARM**, then hold
**SHIFT** and click **FIRE**, or press **SHIFT + Space**. It is the same firing sequence as a recorded test, with the same
checks at the stand: igniter continuity, the arm key code, the countdown on the stand, and
automatic disarming if the radio link is lost. The differences:

- No test data is recorded or asked for. With weather sensors or a GPS on the stand, the
  weather and location when it fires are saved (see *Weather station and GPS*).
- The countdown can be set to **Instant**: FIRE then switches the igniter on at once, with no
  time left to abort. It goes back to the normal countdown whenever you change page, and the
  stand refuses it for a recorded test.
- The stand is back to SAFE as soon as the igniter is off (`igniter.pulse_s`). That only means
  the *firing system* is safe: the page shows **FIRED** and how long ago, so you can wait
  before approaching.
- The stand still needs its T7, which drives the igniter and checks continuity.
- **Update the stand computer too.** An older stand program doesn't know this mode and
  records as usual.
- A stand with `igniter.mode = "external"` refuses: it has no fire output.

### Units

**Settings → Units** switches what is shown between metric (the units of the config) and
imperial (lbf, psi, in, lb, °F, ft/s). It covers the live values and graphs, the test data you
type in, the results and new PDF / LaTeX / Markdown reports. Run files, CSV, JSON and `.eng`
files don't change, and neither does the small status screen at the stand.

### Voice

Press **Settings → Choose voice and timing…** to choose a voice,
**▶ Listen** to it, and check its timing: each word should fall together with the flashing
number. If the words come late, raise **Speak earlier by**; Bluetooth speakers often need
150–250 ms. The choice is saved on this computer.

| System | Voices |
|---|---|
| macOS | the built-in ones; better ones can be downloaded in the system's accessibility settings |
| Windows | the installed desktop voices (e.g. David, Zira, Hazel). Narrator's "Natural" voices aren't offered to other programs |
| Linux | espeak-ng: `sudo apt install espeak-ng` |

The phrases are prepared once per voice, so they play at once. Every word starts early by
the time it takes to get to its loud part (up to 0.14 s for "three"), so the beat you hear
falls on the second. The first number can't start before FIRE, so it still comes slightly
late. Nothing is said between "Ignition" and the end of the test, except a lost radio link.

Defaults in the config, under `[station]`, used until a voice is chosen in the window:
```toml
voice = true            # spoken countdown and announcements
voice_name = ""         # "" = the system's default voice
```

### Test types and results

Both types give total impulse, Isp, thrust and pressure figures, c* and the measured Cf.
With the exit Ø: expansion ratio, ideal Cf (`gamma` under `[analysis]`) and nozzle
efficiency.

c*, Cf and the burn rate use **absolute** chamber pressure. The pressure is zeroed on the air
pressure before ignition and the air pressure is added back: the one measured at the stand if there is
a weather sensor, otherwise 1 atm. So gauge and absolute transducers (which
read about 1 bar at rest) give the same results with the same settings. The peak and average
pressures shown are above atmospheric.

A **characterisation burn** (BATES grains: inhibited outside, burning on the core and
both ends) also gives:
- propellant density (from the mass and grain volume: a check on the casting),
- web thickness and Kn (initial, maximum, final),
- average burn rate = web ÷ burn time, at the average chamber pressure,
- the burn rate law **r = a·Pⁿ** from the pressure trace (pressure-integral method): with
  a constant c*, the propellant burnt so far follows the pressure integral. The BATES
  geometry turns that into web regression, so burn rate against pressure through the
  burn, fitted over the middle 10–90 % (not the start and tail-off). Shown on the
  **Burn rate** tab. This uses absolute pressure (see below).

One burn only spans a narrow pressure range, so treat its n as indicative. Combine
burns at different Kn (other throat diameters) for a reliable law.

The graphs of the Analysis page are interactive:

- Move the mouse over a graph to read the time and the recorded values there.
- The **wheel** zooms; over an axis it zooms only that axis. **Drag** moves the graph. With
  **Box zoom** on, dragging draws a box to zoom into. **Fit** goes back to the first view and
  **Whole recording** shows everything that was recorded.
- **Measure** gives the impulse and the average and peak values between two lines you drag.
- **Right-click** for the same plot options as on the live graphs (grid, log scale, FFT,
  derivative, axis limits, export of the picture or the data).

Analysing the same run again keeps the zoom.

**Dark background** above the graphs switches them between dark and white on screen (the
choice is remembered). Saved reports are always white, for printing.

**Save summary…** on the Analysis page writes the test data, the results and the plots as:
- **PDF**: one file.
- **LaTeX**: a folder with the `.tex` and its figures (compile with `pdflatex`).
- **Markdown**: a folder with the `.md` and PNG figures.

**Nozzle erosion:** measure the throat again after the burn and enter **Throat after burn**
on the Analysis page, then **Analyse** and **Save the test data into the run file**. The
throat is then taken to grow steadily from the first diameter to the second during the
burn. c*, Cf, Kn, a and n follow it through the burn; the expansion ratio uses the average
diameter. Thrust, impulse and Isp don't depend on it. This matters most for n: ignoring a
35 → 37 mm throat turned a true n of 0.35 into 0.5–0.7 in simulated burns. Real erosion
isn't perfectly steady, so n is still less certain than with a throat that doesn't erode.

### Combining burns into one burn rate law

**Combine characterisation burns…** on the Analysis page: add the runs of one propellant
at different Kn (throat diameters), untick any to leave out, and optionally fit only a
pressure range (for propellants whose exponent changes with pressure, e.g. one law
per range). It shows:
- the **average-point fit**: one point per burn (average Pc, web ÷ burn time), the
  classic method, with the uncertainty of n from 3 burns on;
- the **full-curve fit**: every burn's pressure-integral curve together (each burn
  weighted equally);
- a table of the burns (throat, Kn, pressures, burn rates, a and n per burn, density,
  c*) and the plot, with a warning if propellant names differ.

**Save summary…** writes it as PDF, LaTeX or Markdown. Command line:
```bash
python -m staticfire.burnrate runs_station/run_a.npz runs_station/run_b.npz runs_station/run_c.npz --summary knsb.pdf
```
If a run was recorded with missing or wrong grain data, open it on the Analysis page,
correct it and click **Save the test data above into the run file** (the measured data
are not touched).

Re-analyse any run later:
```bash
python -m staticfire.analysis runs_station/run_20261219_110851.npz --prop-g 120 --throat-mm 8
python -m staticfire.analysis runs_station/run_xxx.npz --bates 50 20 80 2 --summary out.pdf
python -m staticfire.station --config config.toml --analyse runs_station/run_xxx.npz
```

## Files

| Path | Purpose |
|---|---|
| `staticfire/stand.py` | stand node: DAQ loop, safety state machine, telemetry, file server |
| `staticfire/weather_page.py` | the Weather page, wind compass and GPS panel |
| `staticfire/sitemap.py` | the map of the site, and saving it for use without internet |
| `weather_station/main.py` | MicroPython program for the 3D-printed weather station |
| `staticfire/weather.py` | weather sensors and GPS at the stand, the file saved when it fires, and a program to check them |
| `staticfire/buzzer.py` | warning buzzer at the stand, and its test |
| `staticfire/prefs.py` | choices remembered on this computer (voice, graph colours) |
| `staticfire/voice.py`, `speech.py` | spoken countdown, voice window; phrases to sound files per system |
| `staticfire/speaker.py` | the buzzer sounds on a computer's speaker |
| `staticfire/direct.py` | T7 on the station computer: record only, no radio |
| `staticfire/altus.py`, `flight_view.py` | rocket telemetry from an Altus Metrum TeleDongle, and the Flight tab |
| `staticfire/altimeter.py`, `altimeter_page.py`, `altimeter_sim.py` | set up Altus Metrum altimeters, download their flights; the simulated altimeter |
| `staticfire/screen.py` | status screen at the stand (separate program, display only) |
| `staticfire/hardware.py` | LabJack T7 (LJM); simulator |
| `staticfire/runfile.py` | crash-safe recorder, `.npz` run format, CSV import/export |
| `staticfire/protocol.py` | COBS + CRC16 framing, message types |
| `staticfire/transport.py` | serial / UDP transports with rate limiting |
| `staticfire/station_client.py` | station link logic: commands, live backup, downloads |
| `staticfire/app.py` | the station window: side menu, home, settings, connections |
| `staticfire/station.py` | the firing / live graph page and the analysis page |
| `staticfire/arming.py` | arming switch with servo, SHIFT relay, and a program to try them |
| `staticfire/dashboard.py` | big values, link quality and graphs of the live page |
| `staticfire/plotview.py` | the interactive graphs of the Analysis page |
| `staticfire/theme.py`, `units.py` | light and dark looks; metric / imperial display |
| `staticfire/analysis.py` | performance analysis, plots, reports, `.eng` export |
| `tests/test_system.py` | protocol tests + simulated end-to-end fires over a lossy link |
| `tests/test_backends.py` | T7 against a fake driver (config, fire line, lost samples) |
| `config.t7.example.toml` | starting config |
| `docs/staticfire-stand.service` | systemd unit to start the stand node at boot on a Pi |
| `staticfire/stand_gui.py` | window with the stand screen and log around the stand node (used by the simulator app) |
| `staticfire/appsupport.py` | config location for the Mac apps (`~/Documents/StaticFire`) |
| `staticfire/inputs.py`, `inputs_box.py` | what is connected to AIN0–AIN3, chosen in the station |
| `staticfire/calibration.py`, `calibration_page.py` | measured sensor scales, and the Calibration tab |
| `staticfire/update.py`, `update_box.py`, `setup/update_guard.py` | updating the stand from the station, and going back |
| `packaging/` | builds the apps and the release files |

## Changing it, and licence
[CONTRIBUTING.md](CONTRIBUTING.md) explains how to run it from the source code without hardware,
where things are, and how to test.

Copyright © 2026 Grininventor and contributors. Free software under the
[GNU General Public License, version 3](LICENSE), without any warranty: you may use, change and
share it, and if you give a changed version to others, they must get its source code too.
As an additional permission under section 7 of that licence, you may combine this program with
LabJack's LJM library and share the result.

**You use it at your own risk.** Rocket motors and igniters can injure and kill. Follow the law
and the rules of your range; this program doesn't replace them.
