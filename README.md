# Wind Snooper field kit

Measure the winds aloft with a rocket, then get a suggested launch-rail tilt for every other rocket that day.

The Wind Snooper flies first, carrying a GPS tracker that logs to a micro-SD card. Under its parachute it drifts with
the air, so its sideways speed at each height is the wind at that height. At the field, a laptop reads the log, turns
it into the wind by height, and flies each rocket's OpenRocket design through that wind to find the rail tilt that
brings it down nearest the pad, inside the safety code's angle limit and never toward the spectators. A phone on the
laptop's Wi-Fi shows the results. No internet is needed.

Write-up, with the build of the rocket and the full field instructions:
https://model-rocketry.fubsypoly.com/wind-snooper/vol-2/ (the rocket itself: …/vol-1/)

**Status (2026-12-17): every part is tested against OpenRocket simulations (see Tests). None of it has yet read a log
from a real flight.** Things only a real flight will show: whether the tracker logs speed and course (RMC) as well as
position, how the GPS behaves under the chute, and chute swing.

## Files

| File | What |
|---|---|
| `field_app.py` | The field app: a small web server on the laptop; open it on the phone. Uses the two below |
| `wind_profile.py` | GPS log (NMEA) → wind by height: an OpenRocket wind file (CSV), a report, a plot, JSON. Python only |
| `rail_angle.py` | A rocket's `.ork` + the wind → suggested rail tilt and direction. Runs OpenRocket through JPype |
| `test_kit.py` | Self-test: run it before going to the field |
| `requirements.txt` | `JPype1` (only for the rail angle) |
| `examples/SIMULATED-LOG00001.TXT` | A log made from an OpenRocket flight with GPS noise added: **simulated, not a real flight** |
| `examples/SIMULATED-LOG00001-wind.*` | What `wind_profile.py` makes from it |
| `examples/expected-wind.json` | The answer `test_kit.py` checks against |
| `examples/wind-snooper.ork` | The Wind Snooper rev A design, with a simulation for each motor (E30 to G64). Saved by OpenRocket 26.11 beta; 24.12 opens it with a warning about the newer file version |
| `LICENSE` | GNU GPL v2 |

## Install

1. **Python 3.8 or later.** Linux and macOS have it; on Windows install it from python.org.
2. **OpenRocket 24.12 or later** (24.12 added multi-level wind) from https://openrocket.info. The programs look for it
   in the usual places; if they cannot find it, set `OPENROCKET_HOME` to the folder that holds OpenRocket's `jar`
   folder (or its `.jar` file). OpenRocket's own Java is used when it is there, else the system's Java.
3. `pip install JPype1`
4. `python3 test_kit.py` — all PASS before the field.

Tested on Linux (Ubuntu, OpenRocket 26.11 beta, Python 3.14). Windows and macOS should work (the paths for them are
in the code) but have not been tried.

## At the field

```
python3 field_app.py                 # home folder ~/WindSnooper; prints the address to open on the phone
```

Put your rockets' `.ork` files in `~/WindSnooper/Rockets/`, each with a simulation for every motor you might fly (the
simulation sets the motor, delay and rail length). Join the phone to the laptop's hotspot (or the laptop to the
phone's), open the address it prints, and:

1. **Settings**: the bearing from the pads to the spectators, and the largest tilt (20° by default, a conservative
   choice; the Tripoli code allows model rockets up to 30°, USC 12-1; check the code you fly under).
2. Fly the Wind Snooper first. Put its micro-SD card in the laptop.
3. **Wind**: pick the log, *Read the wind*.
4. **Rail**: pick a rocket and its motor, *Find the rail angle*. Set the rail with a compass and an inclinometer.
5. Fly the Wind Snooper again when the wind changes (the app flags a profile over 2 hours old).

Everything is kept in `~/WindSnooper/Days/<date>/`, including an `.ork` with the vertical and tilted flights added.

## Without the phone

```
python3 wind_profile.py LOG00012.TXT                  # writes LOG00012-wind.csv, -wind-report.txt, -wind.svg, -wind.json
python3 rail_angle.py MyRocket.ork --list             # the simulations in the file
python3 rail_angle.py MyRocket.ork --sim 3 --wind LOG00012-wind.csv --crowd 180 --save tilted.ork
```

To use the wind in OpenRocket by hand: a simulation's *Launch conditions*, Wind: *Multi-level*, *Edit levels*,
*Import levels*, pick the `-wind.csv`, then set **Altitude reference to AGL** (OpenRocket defaults to MSL, and a CSV
file cannot set it; or run `wind_profile.py --msl`). Columns: `altitude` (m), `speed` (m/s), `direction` (degrees the
wind comes from, 0 = north), `stddev` (m/s).

## How it works

**Wind.** Under a chute the rocket's horizontal velocity is the wind's. It comes from the receiver's Doppler velocity
(NMEA RMC speed and course) when the log has it, otherwise from differencing positions. The rocket answers a change of
wind after about τ = w/g (w = descent rate; ~0.5 s), so each sample is filed at the height it held τ earlier.
Samples from 3 s after apogee to touchdown are averaged as vectors in 50 m bands.

**Rail.** OpenRocket flies the rocket vertical, then tilted 10° north and 10° east. The landing point moves nearly in
proportion to the tilt, so these give a straight-line model; it is solved for the best tilt inside the allowed region
(angle limit; no component toward the spectators), flown, corrected by the miss and repeated, usually two or three
flights. The answer is rounded to 0.5° and 5° of bearing and flown again in ten gusty versions of the wind.

The suggestion is advice for the flier and the Range Safety Officer, who has the final say. Tilting into the wind adds
to weathercocking: the report gives the speed off the rail, and flags under 45 ft/s (a common rule of thumb).

## Tests

`test_kit.py` checks the wind against a known answer, the rail search (lands within 50 ft of the pad in light wind;
never toward spectators at 8 bearings; stops at the limit; refuses over 30°) and the field app end to end. During
development the wind code was also checked against the wind OpenRocket itself applied: a G64 flight through a known
veering wind, turned into a noisy 1 Hz NMEA log; every 50 m band came back within 0.1 m/s and 2°.

## Licence

Copyright © 2026 tjscientist. Licensed under the **GNU General Public License, version 2 or (at your option) any later
version** (`GPL-2.0-or-later`); see `LICENSE`. No warranty: check every suggestion before flying.
