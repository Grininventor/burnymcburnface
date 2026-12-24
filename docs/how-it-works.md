# How it works

## Safety rules
**SAFE → ARMED → COUNTDOWN → FIRING → POSTFIRE → SAFE.** The stand decides; the station only asks.

- **Arming** needs the link, a working T7 and a good igniter check. Without an input for the check, the
  app asks first and shows *no check*.
- **FIRE** needs SHIFT held, and a one-time code from this arming. An old or repeated message can't fire.
- The **countdown runs on the stand**. Letting go of SHIFT aborts, unless you chose *Hands free*.
- The stand **disarms by itself** when the link is lost for 3 s, nobody fires within 3 minutes, the
  igniter check fails or the T7 stops. During *Hold SHIFT*, half a second without radio is enough.
- **Esc** aborts only while the app's window is in front, and goes through the radio. It is not an
  emergency stop.
- **Ignition** page: the same rules without recording. Its *Instant* option leaves no time to abort.

## Recording
- Every sample goes straight to the Pi's card, so a crash loses at most the last moments. The file is
  downloaded after the test. The live copy (`…_live.csv`) has 50 values per second.
- The sensors are tared when recording starts; the file keeps the raw volts.
- The file starts 2 s before ignition. It ends 5 s after burnout (*Record after burnout*), when thrust has been
  below 5 % of its peak for 1 s. If the motor lights again, it goes on. Without a burn it ends 30 s
  after ignition.

These times can be changed under `[recording]` and `[safety]` in the config.

## Results

| Value | Calculation |
|---|---|
| Burn | from the first to the last moment above 5 % of peak thrust |
| Total impulse | It = ∫F dt |
| Isp | It / (propellant mass · g₀) |
| c\* | ∫Pc dt · At / propellant mass |
| Cf | It / (∫Pc dt · At) |
| Burn rate (BATES) | r = a·Pⁿ, from the pressure curve and the grain's shape, over the middle 10–90 % |

- Pc is absolute: pressure above its value before ignition, plus the measured air pressure, or 1 atm
  without a weather sensor. Gauge and absolute sensors both work.
- **Nozzle erosion:** enter the throat after the burn too. It is assumed to grow steadily.
- One burn says little about n. Use **Combine characterisation burns** with different throats.
- Reports as PDF, LaTeX or Markdown; data as CSV, and `.eng` for OpenRocket.

## Altus Metrum
Plug a TeleDongle into the laptop and close AltosUI. **Launch** shows the flight; **Altimeter** changes
settings, tests igniters and downloads flights, with the altimeter in idle mode. It contains no AltOS
code and hasn't been tried on real hardware: compare it with AltosUI before you fly. Update the
altimeter's firmware with AltosUI.
