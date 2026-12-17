#!/usr/bin/env python3
# SPDX-License-Identifier: GPL-2.0-or-later
"""Wind Snooper: suggest a launch-rail tilt for a rocket, given the winds aloft the Wind Snooper measured.

Takes one of your OpenRocket designs (a simulation in its .ork picks the motor, delay and rail length), the wind
profile from wind_profile.py, and searches the rail angle and direction that bring the rocket down nearest the
pad (or, with --target apogee, put apogee over the pad), inside the angle limit and never tilted toward the
spectators. OpenRocket does every flight: headless, through JPype.

  python3 rail_angle.py MyRocket.ork --list                                   # simulations in the file
  python3 rail_angle.py MyRocket.ork --sim "F40W-7" --wind LOG00012-wind.csv --crowd 180
  python3 rail_angle.py MyRocket.ork --sim 3 --wind LOG00012-wind.csv --crowd 180 --save tilted.ork

--crowd is the compass bearing FROM the pad TO the spectators. Without it the search is unrestricted and the
report says so. The limit defaults to 20 deg, a conservative choice: the Tripoli code allows model rockets up to 30 deg
(USC 12-1); check the code you fly under, and the RSO may set less.

This is advice for the flier and the RSO, not a clearance: the RSO's call stands, and tilting into the wind
adds to weathercocking, so check the rail-exit speed the report gives.

Method: fly it vertical, then tilted 10 deg north and 10 deg east. Landing point is close to linear in the tilt
vector, so those three flights give a model; solve it for the best tilt inside the allowed region, fly that,
correct the model with the miss, and repeat (usually 2-3 flights). Then round to what can be set on a rail
(0.5 deg, 5 deg of bearing), fly that, and fly it again with N turbulence seeds for the scatter.
Needs: OpenRocket 24.12+ (multi-level wind) and `pip install JPype1`.
"""
import argparse, glob, json, math, os, re, sys

FT, MPH = 0.3048, 0.44704
COMPASS = "N NNE NE ENE E ESE SE SSE S SSW SW WSW W WNW NW NNW".split()
def _find_openrocket():
    """OPENROCKET_HOME if set, else the newest of the usual install places (the folder holding jar/ or the .jar)."""
    if os.environ.get("OPENROCKET_HOME"):
        return os.environ["OPENROCKET_HOME"]
    h = os.path.expanduser("~")
    pats = [h + "/Applications/OpenRocket*", h + "/OpenRocket*", h + "/openrocket*", "/opt/OpenRocket*", "/opt/openrocket*",
            "/usr/share/openrocket", "/Applications/OpenRocket*.app/Contents/app", "C:/Program Files/OpenRocket*",
            h + "/AppData/Local/OpenRocket*"]
    found = [d for p_ in pats for d in glob.glob(p_)
             if glob.glob(os.path.join(d, "jar", "*.jar")) or glob.glob(os.path.join(d, "*.jar"))]
    return sorted(found)[-1] if found else os.path.join(h, "Applications", "OpenRocket")


OR_HOME = _find_openrocket()
LIMIT_HARD = 30.0  # Tripoli USC 12-1: a model rocket within 30 deg of vertical; nothing here goes past it


def compass(deg):
    return COMPASS[int((deg % 360) / 22.5 + 0.5) % 16]


_SHARED = None


def openrocket():
    """One OpenRocket per process (a Java VM can only be started once)."""
    global _SHARED
    if _SHARED is None:
        _SHARED = OpenRocket()
    return _SHARED


class OpenRocket:
    def __init__(self, home=OR_HOME):
        import jpype
        self.J = jpype.JClass
        jars = glob.glob(os.path.join(home, "jar", "*.jar")) or glob.glob(os.path.join(home, "*.jar"))
        if not jars:
            sys.exit(f"No OpenRocket jar under {home}: set OPENROCKET_HOME")
        # OpenRocket's own bundled Java first (Linux, Windows, macOS layouts), else JAVA_HOME / the system Java.
        cands = [os.path.join(home, "jre", "lib", "server", "libjvm.so"), os.path.join(home, "jre", "bin", "server", "jvm.dll"),
                 os.path.join(home, "jre", "lib", "server", "libjvm.dylib"),
                 os.path.join(home, "..", "runtime", "Contents", "Home", "lib", "server", "libjvm.dylib")]
        args = [next(c for c in cands if os.path.exists(c))] if any(os.path.exists(c) for c in cands) else []
        jpype.startJVM(*args, "-Djava.awt.headless=true", classpath=jars, convertStrings=True)
        try:
            self.J("org.slf4j.LoggerFactory").getLogger("ROOT").setLevel(self.J("ch.qos.logback.classic.Level").ERROR)
        except Exception:
            pass
        self.c = "info.openrocket.core."
        self.J(self.c + "startup.OpenRocketCore").initialize()
        self.T = self.J(self.c + "simulation.FlightDataType")
        self.version = str(self.J(self.c + "util.BuildProperties").getVersion())

    def load(self, path):
        return self.J(self.c + "file.GeneralRocketLoader")(self.J("java.io.File")(os.path.abspath(path))).load()


# ---------- wind ----------
def read_wind(path):
    """Levels [(alt m, speed m/s, dir-from deg, stddev m/s)], reference 'AGL'|'MSL', pad MSL m or None."""
    if path.endswith(".json"):
        d = json.load(open(path))
        lv = [(L["alt"] + (d["summary"]["pad"]["alt"] if d.get("altitude_reference") == "MSL" else 0),
               L["speed"], L["dir"], L.get("stddev", 0.0)) for L in d["levels"]]
        return lv, d.get("altitude_reference", "AGL"), d["summary"]["pad"]["alt"]
    ref, pad, lv, head = "AGL", None, [], None
    for line in open(path):
        s = line.strip()
        if not s:
            continue
        if s.startswith("#"):
            if "Altitude reference" in s and "MSL (Mean" in s:
                ref = "MSL"
            m = re.search(r"pad ([-\d.]+) m MSL", s)
            if m:
                pad = float(m.group(1))
            continue
        cells = [x.strip() for x in s.split(",")]
        if head is None:
            head = cells
            continue
        r = dict(zip(head, cells))
        lv.append((float(r["altitude"]), float(r["speed"]), float(r["direction"]), float(r.get("stddev") or 0)))
    if not lv:
        sys.exit(f"{path}: no wind levels")
    return lv, ref, pad


# ---------- flying ----------
class Flyer:
    def __init__(self, orc, doc, base, wind, rail_ft=None):
        self.o, self.doc, self.base = orc, doc, base
        self.levels, self.ref, self.pad = wind
        self.rail = rail_ft * FT if rail_ft else base.getOptions().getLaunchRodLength()
        self.n = 0

    def make(self, angle, direction, seed=1):
        J, c = self.o.J, self.o.c
        sim = self.base.copy()
        op = sim.getOptions()
        op.setLaunchRodLength(self.rail)
        op.setLaunchRodAngle(math.radians(angle))
        op.setLaunchRodDirection(math.radians(direction % 360))
        op.setLaunchIntoWind(False)
        if self.ref == "MSL" and self.pad is not None:
            op.setLaunchAltitude(self.pad)
        op.setWindModelType(J(c + "models.wind.WindModelType").MULTI_LEVEL)
        m = op.getMultiLevelWindModel()
        m.clearLevels()
        m.setAltitudeReference(getattr(J(c + "models.wind.WindModel$AltitudeReference"), self.ref))
        for h, s, d, sd in self.levels:
            m.addWindLevel(float(h), float(s), math.radians(d), float(sd))
        op.setRandomSeed(int(seed))
        op.setRandomSeedFixed(True)
        return sim

    def fly(self, te, tn, seed=1):
        """te, tn: tilt vector in degrees (east, north components). Returns the flight's numbers (SI)."""
        angle = math.hypot(te, tn)
        direction = (math.degrees(math.atan2(te, tn)) + 360) % 360 if angle > 1e-9 else 0.0
        sim = self.make(angle, direction, seed)
        sim.simulate()
        self.n += 1
        f = sim.getSimulatedData()
        b = f.getBranch(0)
        T = self.o.T
        x = [float(v) for v in b.get(T.TYPE_POSITION_X)]
        y = [float(v) for v in b.get(T.TYPE_POSITION_Y)]
        alt = [float(v) for v in b.get(T.TYPE_ALTITUDE)]
        ia = max(range(len(alt)), key=lambda k: alt[k])
        return dict(angle=angle, dir=direction, land=(x[-1], y[-1]), apo_xy=(x[ia], y[ia]), apogee=alt[ia],
                    rail_v=float(f.getLaunchRodVelocity()), hit_v=float(f.getGroundHitVelocity()),
                    reach=max(math.hypot(a, b_) for a, b_ in zip(x, y)), time=float(b.get(T.TYPE_TIME)[len(alt) - 1]))


def allowed(te, tn, max_angle, crowd):
    if math.hypot(te, tn) > max_angle + 1e-9:
        return False
    if crowd is None:
        return True
    cx, cy = math.sin(math.radians(crowd)), math.cos(math.radians(crowd))
    return te * cx + tn * cy <= 1e-9  # no component toward the spectators


def solve(L0, Jm, max_angle, crowd):
    """Minimise |L0 + J t| over the allowed tilts (polar grid, 0.25 deg x 1 deg)."""
    best = (math.hypot(*L0), 0.0, 0.0)
    a = 0.25
    while a <= max_angle + 1e-9:
        for k in range(360):
            th = math.radians(k)
            te, tn = a * math.sin(th), a * math.cos(th)
            if not allowed(te, tn, max_angle, crowd):
                continue
            px = L0[0] + Jm[0][0] * te + Jm[0][1] * tn
            py = L0[1] + Jm[1][0] * te + Jm[1][1] * tn
            d = math.hypot(px, py)
            if d < best[0]:
                best = (d, te, tn)
        a += 0.25
    return best[1], best[2]


def search(fl, target, max_angle, crowd, log):
    key = "land" if target == "landing" else "apo_xy"
    v = fl.fly(0, 0)
    vn_ = fl.fly(0, 10)
    ve_ = fl.fly(10, 0)
    P0 = v[key]
    Jm = [[(ve_[key][0] - P0[0]) / 10, (vn_[key][0] - P0[0]) / 10],
          [(ve_[key][1] - P0[1]) / 10, (vn_[key][1] - P0[1]) / 10]]
    log(f"  vertical: {target} {math.hypot(*P0) / FT:,.0f} ft from the pad")
    best, off = v, (0.0, 0.0)
    te = tn = 0.0
    for it in range(5):
        L0 = (P0[0] + off[0], P0[1] + off[1])
        nte, ntn = solve(L0, Jm, max_angle, crowd)
        if it and math.hypot(nte - te, ntn - tn) < 0.25:
            break
        te, tn = nte, ntn
        r = fl.fly(te, tn)
        pred = (P0[0] + Jm[0][0] * te + Jm[0][1] * tn, P0[1] + Jm[1][0] * te + Jm[1][1] * tn)
        off = (r[key][0] - pred[0], r[key][1] - pred[1])  # model miss: shift the model by it
        log(f"  try {r['angle']:.1f} deg toward {r['dir']:.0f}: {target} {math.hypot(*r[key]) / FT:,.0f} ft from the pad")
        if math.hypot(*r[key]) < math.hypot(*best[key]):
            best = r
    return v, best, Jm


def rounded(r, crowd, max_angle):
    a = min(max_angle, round(r["angle"] * 2) / 2)
    d = round(r["dir"] / 5) * 5 % 360
    if a and not allowed(a * math.sin(math.radians(d)), a * math.cos(math.radians(d)), max_angle, crowd):
        for dd in (5, -5, 10, -10):  # nudge off the crowd boundary
            if allowed(a * math.sin(math.radians(d + dd)), a * math.cos(math.radians(d + dd)), max_angle, crowd):
                d = (d + dd) % 360
                break
    return a, d


# ---------- report ----------
def where(xy):
    d = math.hypot(*xy)
    b = (math.degrees(math.atan2(xy[0], xy[1])) + 360) % 360
    return f"{d / FT:,.0f} ft {compass(b)} ({b:.0f} deg)" if d > 0.5 else "at the pad"


def list_sims(orc, ork):
    return [str(s.getName()) for s in orc.load(ork).getSimulations()]


def pick_sim(sims, sel):
    if str(sel).isdigit() and 1 <= int(sel) <= len(sims):
        return sims[int(sel) - 1]
    hit = [s for s in sims if str(s.getName()) == sel] or [s for s in sims if str(s.getName()).startswith(str(sel))]
    if len(hit) != 1:
        raise ValueError(f"simulation {sel!r} matches {len(hit)} simulations: give its number")
    return hit[0]


def suggest(orc, ork, sim, wind_path, crowd=None, max_angle=20.0, target="landing", rail=None, seeds=10, save=None,
            log=print):
    """Search the rail tilt for one simulation. Returns a dict (SI units); `log` gets the report line by line."""
    if max_angle > LIMIT_HARD:
        raise ValueError(f"max angle {max_angle:g}: at most {LIMIT_HARD:.0f} deg from vertical (Tripoli USC 12-1, model rockets)")
    doc = orc.load(ork)
    base = pick_sim(list(doc.getSimulations()), sim)
    wind = read_wind(wind_path)
    fl = Flyer(orc, doc, base, wind, rail)
    lines = []

    def out(s=""):
        lines.append(s)
        log(s)

    cfg = base.getRocket().getFlightConfiguration(base.getFlightConfigurationId())
    out(f"Rail angle for {os.path.basename(ork)} - {base.getName()} ({cfg.getName()})")
    top = max(L[0] for L in wind[0])
    out(f"Wind: {os.path.basename(wind_path)}, {len(wind[0])} levels to {top / FT:,.0f} ft ({wind[1]}); "
        f"OpenRocket {orc.version}; rail {fl.rail / FT:.1f} ft")
    out(f"Limit {max_angle:g} deg from vertical; " + (f"never tilted toward the spectators at {crowd:.0f} deg ({compass(crowd)})"
                                                     if crowd is not None else "NO spectator bearing given (--crowd): direction unrestricted"))
    out("")
    out("Search")
    v, best, Jm = search(fl, target, max_angle, crowd, out)
    ang, dr = rounded(best, crowd, max_angle)
    te, tn = ang * math.sin(math.radians(dr)), ang * math.cos(math.radians(dr))
    rec = fl.fly(te, tn)
    key = "land" if target == "landing" else "apo_xy"
    if math.hypot(*rec[key]) >= math.hypot(*v[key]) - 1:
        ang, dr, rec = 0.0, 0.0, v  # tilting does not help (calm, or the allowed side is the wrong side)

    def scatter(te_, tn_):
        pts = [fl.fly(te_, tn_, seed=s_)[key] for s_ in range(2, 2 + seeds)]
        ds = sorted(math.hypot(*p) for p in pts)
        return dict(median=ds[len(ds) // 2], max=ds[-1], points=pts)
    sv = scatter(0, 0) if seeds else None
    sr = scatter(te, tn) if seeds and ang else sv

    out("")
    if ang:
        out(f"SUGGESTED: tilt the rail {ang:g} deg from vertical, top of the rail toward {dr:.0f} deg ({compass(dr)}).")
    else:
        out("SUGGESTED: launch vertical - no allowed tilt does better.")
    out("")
    out(f"{'':20}{'vertical':>26}{'suggested':>26}")
    rows = [("lands", where(v["land"]), where(rec["land"])),
            ("apogee", f"{v['apogee'] / FT:,.0f} ft", f"{rec['apogee'] / FT:,.0f} ft"),
            ("apogee is", where(v["apo_xy"]), where(rec["apo_xy"])),
            ("off the rail at", f"{v['rail_v'] / FT:.0f} ft/s", f"{rec['rail_v'] / FT:.0f} ft/s"),
            ("lands at", f"{v['hit_v'] / FT:.0f} ft/s", f"{rec['hit_v'] / FT:.0f} ft/s"),
            ("farthest from pad", f"{v['reach'] / FT:,.0f} ft", f"{rec['reach'] / FT:,.0f} ft")]
    if sv:
        rows.append((f"{seeds} gusty runs", f"median {sv['median'] / FT:,.0f}, max {sv['max'] / FT:,.0f} ft",
                     f"median {sr['median'] / FT:,.0f}, max {sr['max'] / FT:,.0f} ft"))
    for r in rows:
        out(f"{r[0]:20}{r[1]:>26}{r[2]:>26}")

    ladder = []
    if ang:
        out("")
        out(f"Same direction ({dr:.0f} deg), other angles - {target} distance from the pad:")
        for s_ in [x for x in (0, 2.5, 5, 7.5, 10, 12.5, 15, 17.5, 20, 25, 30) if x <= max_angle]:
            r = fl.fly(s_ * math.sin(math.radians(dr)), s_ * math.cos(math.radians(dr)))
            ladder.append((s_, math.hypot(*r[key])))
        cells = [f"{s_:g} deg: {d_ / FT:,.0f} ft" for s_, d_ in ladder]
        for k in range(0, len(cells), 4):
            out("  " + "   ".join(cells[k:k + 4]))

    out("")
    out("Checks")
    checks = []
    mn = min(v["rail_v"], rec["rail_v"]) / FT
    low_w = min(wind[0], key=lambda L: L[0])
    if mn < 45:
        checks.append(f"off the rail at {mn:.0f} ft/s: slow for a {low_w[1] / MPH:.0f} mph low-level wind (the usual rule of thumb"
                      " is at least 45 ft/s); a longer rail or a faster motor would weathercock less")
    if max(v["apogee"], rec["apogee"]) > top + 30:
        checks.append(f"apogee is above the highest wind level ({top / FT:,.0f} ft): OpenRocket holds the top level's wind above it")
    if crowd is None:
        checks.append("no spectator bearing given: check the suggested direction does not point toward the spectators or the flight line")
    if ang >= max_angle - 0.01:
        checks.append(f"the tilt hit the {max_angle:g} deg limit: the rocket will still drift; consider a smaller chute or a"
                      " streamer, a lower motor, or waiting for less wind")
    checks.append(f"{fl.n} OpenRocket flights. Advice for the flier and the RSO, who has the final say.")
    if save:
        for (ta, td, nm) in ((0, 0, "vertical"), (ang, dr, f"{ang:g} deg toward {dr:.0f}")):
            s_ = fl.make(ta, td)
            s_.setName(f"{base.getName()} - measured wind - {nm}")
            s_.simulate()
            doc.addSimulation(s_)
        orc.J(orc.c + "file.GeneralRocketSaver")().save(orc.J("java.io.File")(os.path.abspath(save)), doc)
        checks.append(f"saved {os.path.basename(save)}: two simulations added ({base.getName()} - measured wind - ...)")
    for c_ in checks:
        out("- " + c_)
    return dict(ork=os.path.basename(ork), sim=str(base.getName()), config=str(cfg.getName()), wind=os.path.basename(wind_path),
                target=target, max_angle=max_angle, crowd=crowd, angle=ang, direction=dr, vertical=v, tilted=rec,
                scatter=dict(vertical=sv, tilted=sr), ladder=ladder, checks=checks, levels=wind[0], flights=fl.n,
                openrocket=orc.version, report="\n".join(lines) + "\n")


def main(argv=None):
    ap = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    ap.add_argument("ork")
    ap.add_argument("--list", action="store_true", help="list the simulations in the .ork and stop")
    ap.add_argument("--sim", help="simulation to use: its name (or the start of it) or its number from --list")
    ap.add_argument("--wind", help="wind profile: the -wind.csv (or -wind.json) from wind_profile.py")
    ap.add_argument("--crowd", type=float, help="bearing from the pad to the spectators, deg (strongly advised)")
    ap.add_argument("--max-angle", type=float, default=20.0, help="largest tilt from vertical, deg (default 20, conservative; at most 30)")
    ap.add_argument("--target", choices=["landing", "apogee"], default="landing")
    ap.add_argument("--rail", type=float, help="rail length, ft (default: the simulation's)")
    ap.add_argument("--seeds", type=int, default=10, help="turbulence seeds for the scatter (default 10)")
    ap.add_argument("--save", help="write a copy of the .ork with the vertical and the tilted flight added")
    ap.add_argument("--out", help="write the report (and a .json next to it) here")
    a = ap.parse_args(argv)
    if a.max_angle > LIMIT_HARD:
        sys.exit(f"--max-angle {a.max_angle}: at most {LIMIT_HARD:.0f} deg from vertical (Tripoli USC 12-1, model rockets)")
    orc = openrocket()
    if a.list or not a.sim:
        names = list_sims(orc, a.ork)
        for k, n in enumerate(names, 1):
            print(f"{k:>3}  {n}")
        if not names:
            print("No simulations in this file: add one in OpenRocket (it sets the motor and delay).")
        return 0
    if not a.wind:
        sys.exit("--wind is required (the -wind.csv from wind_profile.py)")
    try:
        r = suggest(orc, a.ork, a.sim, a.wind, a.crowd, a.max_angle, a.target, a.rail, a.seeds, a.save)
    except ValueError as e:
        sys.exit(str(e))
    if a.out:
        open(a.out, "w").write(r["report"])
        open(os.path.splitext(a.out)[0] + ".json", "w").write(json.dumps({k: v for k, v in r.items() if k != "report"}, indent=1))
    return 0


if __name__ == "__main__":
    sys.exit(main())
