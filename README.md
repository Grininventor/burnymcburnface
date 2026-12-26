# Burny McBurnface

My custom ground station for rocketry. It started as a DAQ with remote features for static fires, and
grew into a full ground station: data acquisition with a LabJack T7, remote ignition, static fire
analysis (thrust, impulse, Isp, c\* and more), Altus Metrum flight computers, a weather station, and maybe much
more to come.

> **Work in progress.** Things change often, and parts haven't been tried on real hardware yet (see
> [the list](#more)). There is no release to download yet: to try it, run it from the source code as
> described in [CONTRIBUTING.md](CONTRIBUTING.md). No hardware needed.

| ![live](docs/station_live.png) | ![analysis](docs/station_analysis.png) |
|---|---|

```
 STAND, near the motor                                   STATION, at a safe distance
 sensors, igniter ── LabJack T7 ── Raspberry Pi  ◄─────►  laptop with the app
                                                 radio
```

- Live graphs, spoken countdown, and results as soon as the test ends. The full recording stays on
  the stand, and a live copy is saved on the laptop.
- Also an ignition system without recording, rocket telemetry and altimeter setup (Altus Metrum),
  weather and GPS.
- Works with a separate ignition system too, and then only records.

> **Rocket motors and igniters can injure and kill, and software alone is not a safety system.**
> Put a physical arm key in series with the igniter supply, and insert it last, once the range is
> clear. Follow the law and your range's rules. You use this at your own risk.

## Install

| Download (once there is a release) | For |
|---|---|
| `Burny-Mac.zip` | the app, for Macs with Apple silicon |
| `Burny-Windows.zip` | the app, for Windows 10 and 11 |
| `Burny-Pi.zip` | the stand's Raspberry Pi; `INSTALL.txt` is inside |
| `Burny-Weather-Station.zip` | the Raspberry Pi Pico weather station; `INSTALL.txt` is inside |

On Linux, run it from the source code: see [CONTRIBUTING.md](CONTRIBUTING.md).

The apps aren't signed, so the first start needs a yes from you. Mac: open it once, then *System
Settings → Privacy & Security → Open Anyway*. Windows: unzip everything, then *More info → Run
anyway*.

**No hardware yet?** Press *Try Local DAQ without hardware* on the Home page. To practise firing,
start the *Stand Simulator* app as well.

## A test, step by step
1. Open **DAQ → Remote DAQ**. In **Test setup and runs**, check what is connected to each input.
2. With no load on the sensors, press **Tare** and look at the values.
3. Connect the igniter: **Igniter** must say OK. Clear the range and insert the arm key.
4. Press **ARM**. Hold **SHIFT** and click **FIRE**, or press **SHIFT + Space**, and keep SHIFT held.
   Letting go or pressing **Esc** aborts.
5. The recording stops by itself after burnout, and the results open.
6. Before you approach, pull the arm key and wait your range's hang-fire time.

You can fill in the motor data before the test or afterwards.

## More
- [Setup](docs/setup.md): the Pi, radios, updates, and a T7 straight on your laptop
- [Wiring](docs/wiring.md): sensors, igniter, and optional servo, buzzer, screen and weather station
- [How it works](docs/how-it-works.md): safety rules, how recordings end, how results are calculated
- [CONTRIBUTING.md](CONTRIBUTING.md): changing the code

Not yet tried on real hardware: firing an igniter, the radios, the altimeter and telemetry functions,
the weather sensors and the Pico weather station.

## Licence
Copyright © 2026 Grininventor and contributors. [GNU GPL version 3](LICENSE), without any warranty: use,
change and share it, and if you share a changed version, share its source code too. As an additional
permission under section 7 of the licence, you may combine it with LabJack's LJM library and share
the result.
