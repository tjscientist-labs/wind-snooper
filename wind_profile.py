#!/usr/bin/env python3
# SPDX-License-Identifier: GPL-2.0-or-later
"""Wind Snooper: winds aloft from a GPS log of the rocket's descent under its chute.

Reads the NMEA file the tracker's OpenLog writes (GGA + RMC sentences, 1 per second), finds the flight,
and turns the descent into a wind profile:

  <stem>-wind.csv         OpenRocket multi-level wind (Simulation > Launch conditions > Wind: Multi-level >
                          Edit levels > Import levels). Columns altitude (m), speed (m/s), direction (deg the
                          wind comes FROM, 0 = north), stddev (m/s) - OpenRocket's import defaults. Altitudes
                          are above the pad (AGL) unless --msl: set "Altitude reference" to match.
  <stem>-wind-report.txt  The same profile in ft and mph, with the flight summary and quality checks.
  <stem>-wind.json        Everything, for the rail-angle app.
  <stem>-wind.svg         Profile and ground track.

Method. Under a chute the rocket drifts with the air, so its horizontal velocity is the wind at its height.
Velocity comes from the receiver's own Doppler velocity (RMC speed and course over ground) when the log has it,
otherwise from differencing positions. The rocket answers a change in wind with a lag of about
tau = w / g (w = descent rate; ~0.5 s at 16 ft/s), so each sample is filed at the height it held tau seconds
earlier. Samples are averaged as vectors in height bands (default 50 m, ~160 ft).

Standard library only, so it runs on any laptop with Python 3.8+.

  python3 wind_profile.py LOG00012.TXT                # last flight in the log
  python3 wind_profile.py LOG00012.TXT --list         # list the flights found
  python3 wind_profile.py LOG00012.TXT --flight 1 --band 30 --surface 6@250   # surface wind 6 mph from 250
"""
import argparse, json, math, os, statistics, sys
from datetime import datetime, timedelta, timezone

G = 9.80665
FT, MPH, KN = 0.3048, 0.44704, 0.514444
R_EARTH = 6371008.8
COMPASS = "N NNE NE ENE E ESE SE SSE S SSW SW WSW W WNW NW NNW".split()


# ---------- NMEA ----------
def _checksum_ok(line):
    if not line.startswith("$") or "*" not in line:
        return False
    body, _, cs = line[1:].partition("*")
    try:
        want = int(cs[:2], 16)
    except ValueError:
        return False
    got = 0
    for ch in body:
        got ^= ord(ch)
    return got == want


def _deg(v, hemi):
    if not v:
        return None
    d = int(float(v) / 100)
    x = d + (float(v) - d * 100) / 60
    return -x if hemi in ("S", "W") else x


def _hms(v):
    if len(v) < 6:
        return None
    return int(v[0:2]) * 3600 + int(v[2:4]) * 60 + float(v[4:])


def read_nmea(path):
    """Return fixes sorted by time: dict t (s, UTC epoch or seconds-of-day), lat, lon, alt (m MSL), q, sats,
    hdop, and from RMC (if any) ve, vn (m/s). Bad checksums and no-fix lines are dropped and counted."""
    stats = dict(lines=0, bad=0, gga=0, rmc=0, nofix=0)
    gga, rmc, date = {}, {}, None
    day = 0
    last_sod = None
    with open(path, "r", errors="replace") as f:
        for raw in f:
            line = raw.strip()
            if not line.startswith("$"):
                # OpenLog can glue a sentence onto a partial one after a brown-out: keep the last '$'.
                if "$" in line:
                    line = line[line.rfind("$"):]
                else:
                    continue
            elif line.count("$") > 1:
                line = line[line.rfind("$"):]
            stats["lines"] += 1
            if not _checksum_ok(line):
                stats["bad"] += 1
                continue
            p = line[1:line.index("*")].split(",")
            kind = p[0][2:]
            try:
                if kind == "GGA" and len(p) >= 10:
                    sod = _hms(p[1])
                    if sod is None:
                        continue
                    if last_sod is not None and sod < last_sod - 43200:
                        day += 1  # passed UTC midnight
                    last_sod = sod
                    q = int(p[6] or 0)
                    if q == 0 or not p[2] or not p[9]:
                        stats["nofix"] += 1
                        continue
                    stats["gga"] += 1
                    key = round(day * 86400 + sod, 2)
                    gga[key] = dict(lat=_deg(p[2], p[3]), lon=_deg(p[4], p[5]), q=q, sats=int(p[7] or 0),
                                    hdop=float(p[8] or 99), alt=float(p[9]))
                elif kind == "RMC" and len(p) >= 10:
                    sod = _hms(p[1])
                    if sod is None or p[2] != "A":
                        continue
                    stats["rmc"] += 1
                    if p[9] and len(p[9]) == 6 and date is None:
                        date = datetime(2000 + int(p[9][4:6]), int(p[9][2:4]), int(p[9][0:2]), tzinfo=timezone.utc)
                    d = 0 if last_sod is None or sod >= last_sod - 43200 else 1
                    key = round((day + d) * 86400 + sod, 2)
                    sog = float(p[7] or 0) * KN
                    cog = math.radians(float(p[8])) if p[8] else None
                    if cog is not None:
                        rmc[key] = (sog * math.sin(cog), sog * math.cos(cog))
                    elif sog < 0.05:
                        rmc[key] = (0.0, 0.0)
            except (ValueError, IndexError):
                stats["bad"] += 1
    fixes = []
    for k in sorted(gga):
        x = dict(t=k, **gga[k])
        if k in rmc:
            x["ve"], x["vn"] = rmc[k]
        fixes.append(x)
    stats["date"] = date.date().isoformat() if date else None
    stats["t0"] = date.timestamp() if date else None
    return fixes, stats


# ---------- geometry ----------
def enu(lat, lon, lat0, lon0):
    return (math.radians(lon - lon0) * R_EARTH * math.cos(math.radians(lat0)), math.radians(lat - lat0) * R_EARTH)


def bearing_from(ve, vn):
    """Direction the wind blows FROM (deg, 0 = N) for an air (= rocket) velocity toward (ve, vn)."""
    return (math.degrees(math.atan2(-ve, -vn)) + 360) % 360


def compass(deg):
    return COMPASS[int((deg % 360) / 22.5 + 0.5) % 16]


def median(xs):
    return statistics.median(xs) if xs else None


# ---------- flights ----------
def find_flights(fixes, rise=20.0, peak=50.0, gap=15.0):
    """Runs of fixes more than `rise` m above the local ground, peaking more than `peak` m above it.
    Ground = median altitude of the 60 s of fixes before the run. Returns list of (i_start, i_end, ground)."""
    out, i, n = [], 0, len(fixes)
    while i < n:
        ground = median([f["alt"] for f in fixes[max(0, i - 60):i + 1]])
        if fixes[i]["alt"] > ground + rise:
            j = i
            while j + 1 < n and (fixes[j + 1]["alt"] > ground + rise or fixes[j + 1]["t"] - fixes[j]["t"] <= gap
                                 and fixes[j + 1]["alt"] > ground + rise / 2):
                j += 1
            if max(f["alt"] for f in fixes[i:j + 1]) > ground + peak:
                out.append((i, j, ground))
            i = j + 1
        else:
            i += 1
    return out


def flight_window(fixes, run):
    """Pad fix before launch, apogee index, landing index and landing ground height for one run."""
    i0, i1, _ = run
    pre = [f for f in fixes[max(0, i0 - 120):i0] if fixes[i0]["t"] - f["t"] <= 180]
    still = [f for f in pre if math.hypot(f.get("ve", 0), f.get("vn", 0)) < 0.5] or pre[-10:] or [fixes[i0]]
    pad = dict(lat=median([f["lat"] for f in still]), lon=median([f["lon"] for f in still]),
               alt=median([f["alt"] for f in still]), n=len(still))
    ia = max(range(i0, i1 + 1), key=lambda k: fixes[k]["alt"])
    post = fixes[i1 + 1:i1 + 61]
    land_alt = median([f["alt"] for f in post[5:]]) if len(post) > 10 else pad["alt"]
    il = i1
    for k in range(ia, min(len(fixes), i1 + 30)):  # first fix within 2 m of the landing ground
        il = k
        if fixes[k]["alt"] <= land_alt + 2.0:
            break
    return pad, ia, il, land_alt


# ---------- velocity ----------
def velocities(fixes, pad, i_lo, i_hi, source="auto", half=2):
    """Per-fix horizontal velocity for fixes[i_lo..i_hi]. 'doppler' = RMC speed/course; 'position' = central
    difference of positions over +-half fixes. Returns (list of (ve, vn) or None, source used, rms diff)."""
    pos = [enu(f["lat"], f["lon"], pad["lat"], pad["lon"]) for f in fixes]
    pd = []
    for k in range(i_lo, i_hi + 1):
        a, b = max(0, k - half), min(len(fixes) - 1, k + half)
        dt = fixes[b]["t"] - fixes[a]["t"]
        pd.append(((pos[b][0] - pos[a][0]) / dt, (pos[b][1] - pos[a][1]) / dt) if dt > 0 else None)
    dop = [(f["ve"], f["vn"]) if "ve" in f else None for f in fixes[i_lo:i_hi + 1]]
    have = sum(v is not None for v in dop)
    used = source if source != "auto" else ("doppler" if have >= 0.8 * len(dop) else "position")
    both = [(a, b) for a, b in zip(dop, pd) if a and b]
    rms = math.sqrt(sum((a[0] - b[0]) ** 2 + (a[1] - b[1]) ** 2 for a, b in both) / len(both)) if both else None
    v = [(d or p) if used == "doppler" else p for d, p in zip(dop, pd)]
    return v, used, rms, pos


# ---------- profile ----------
def profile(fixes, run, band=50.0, skip=3.0, min_n=3, source="auto", lag=True):
    pad, ia, il, land_alt = flight_window(fixes, run)
    apo_t = fixes[ia]["t"]
    lo = next((k for k in range(ia, il + 1) if fixes[k]["t"] >= apo_t + skip), ia)
    v, used, rms, pos = velocities(fixes, pad, lo, il, source)
    samples = []
    for k, vel in zip(range(lo, il + 1), v):
        if vel is None:
            continue
        a, b = max(lo, k - 2), min(il, k + 2)
        dt = fixes[b]["t"] - fixes[a]["t"]
        w = -(fixes[b]["alt"] - fixes[a]["alt"]) / dt if dt > 0 else None  # descent rate, +down
        tau = (w / G) if (lag and w and w > 0) else 0.0
        h = fixes[k]["alt"] - pad["alt"] + (w or 0) * tau  # height tau seconds earlier
        samples.append(dict(t=fixes[k]["t"], h=h, ve=vel[0], vn=vel[1], w=w, x=pos[k][0], y=pos[k][1]))
    # Drop fixes after touchdown: near the landing ground and not moving. GPS height noise lets a few through
    # the 2 m landing test, and their zero velocity would pull the lowest band down.
    gnd = land_alt - pad["alt"]
    while samples and samples[-1]["h"] < gnd + 10 and math.hypot(samples[-1]["ve"], samples[-1]["vn"]) < 0.5:
        samples.pop()
    if used == "position":  # a central difference straddling touchdown mixes in the stopped rocket
        del samples[-2:]
    top = max(s["h"] for s in samples) if samples else 0
    levels, thin = [], []
    nb = int(math.ceil(max(top, band) / band))
    for b in range(nb):
        h0, h1 = b * band, (b + 1) * band
        s = [x for x in samples if h0 <= x["h"] < h1 or (b == 0 and x["h"] < 0)]
        if len(s) < min_n:
            if s:
                thin.append((h0, h1, len(s)))
            continue
        ue, un = statistics.fmean(x["ve"] for x in s), statistics.fmean(x["vn"] for x in s)
        spd = [math.hypot(x["ve"], x["vn"]) for x in s]
        ws = [x["w"] for x in s if x["w"] is not None]
        levels.append(dict(alt=max(0.0, statistics.fmean(x["h"] for x in s)), band=(h0, h1), n=len(s),
                           speed=math.hypot(ue, un), dir=bearing_from(ue, un), stddev=statistics.stdev(spd),
                           ve=ue, vn=un, descent=statistics.fmean(ws) if ws else None))
    lx, ly = pos[il]
    t0 = fixes[run[0]]["t"]
    t_launch = next((f["t"] for f in fixes[max(0, run[0] - 30):run[0] + 1][::-1]
                     if f["alt"] <= pad["alt"] + 3), t0)
    summary = dict(pad=pad, apogee_agl=fixes[ia]["alt"] - pad["alt"], apogee_t=apo_t, launch_t=t_launch,
                   descent_start_t=fixes[lo]["t"], landing_t=fixes[il]["t"], landing_agl=land_alt - pad["alt"],
                   drift=math.hypot(lx, ly), drift_bearing=(math.degrees(math.atan2(lx, ly)) + 360) % 360,
                   landing=dict(lat=fixes[il]["lat"], lon=fixes[il]["lon"]), velocity_source=used,
                   doppler_vs_position_rms=rms, samples=len(samples), band=band, thin_bands=thin,
                   track=[(round(p[0], 1), round(p[1], 1), round(f["alt"] - pad["alt"], 1))
                          for p, f in zip(pos[run[0]:il + 1], fixes[run[0]:il + 1])])
    if samples:
        ve = statistics.fmean(x["ve"] for x in samples); vn = statistics.fmean(x["vn"] for x in samples)
        summary["mean_wind"] = dict(speed=math.hypot(ve, vn), dir=bearing_from(ve, vn))
        ws = [x["w"] for x in samples if x["w"]]
        summary["mean_descent"] = statistics.fmean(ws) if ws else None
    return levels, summary, samples


def parse_surface(s):
    spd, _, d = s.partition("@")
    return float(spd) * MPH, float(d) % 360


# ---------- outputs ----------
def clock(t, t0):
    if t0 is not None:
        return datetime.fromtimestamp(t0 + t, timezone.utc).strftime("%H:%M:%S UTC")
    return str(timedelta(seconds=int(t))) + " UTC"


def write_csv(path, levels, summary, msl, src):
    off = summary["pad"]["alt"] if msl else 0.0
    with open(path, "w") as f:
        f.write(f"# Wind Snooper wind profile from {os.path.basename(src)}\n")
        f.write(f"# Altitude reference: {'MSL (Mean Sea Level)' if msl else 'AGL (Above Ground Level) - set this in OpenRocket'}"
                f"; pad {summary['pad']['alt']:.0f} m MSL (GPS)\n")
        f.write("# Units: altitude m, speed m/s, direction deg the wind comes FROM (0 = N), stddev m/s\n")
        f.write("altitude,speed,direction,stddev\n")
        for L in levels:
            f.write(f"{L['alt'] + off:.1f},{L['speed']:.2f},{L['dir']:.0f},{L['stddev']:.2f}\n")


def report(levels, summary, stats, src, msl, units):
    s, out = summary, []
    t0 = stats.get("t0")
    hu, hf = ("ft", 1 / FT) if units == "ft" else ("m", 1.0)
    p = out.append
    p(f"Wind Snooper wind profile - {os.path.basename(src)}" + (f" - {stats['date']}" if stats.get("date") else ""))
    p("")
    p(f"Launch {clock(s['launch_t'], t0)}   apogee {s['apogee_agl'] * hf:,.0f} {hu} AGL at {clock(s['apogee_t'], t0)}"
      f"   landed {clock(s['landing_t'], t0)}")
    if s.get("mean_descent"):
        p(f"Descent rate {s['mean_descent'] / FT:.1f} ft/s ({s['mean_descent']:.1f} m/s)   "
          f"drift {s['drift'] / FT:,.0f} ft toward {s['drift_bearing']:.0f} deg ({compass(s['drift_bearing'])})")
    if s.get("mean_wind"):
        m = s["mean_wind"]
        p(f"Mean wind over the descent: {m['speed'] / MPH:.1f} mph from {m['dir']:.0f} deg ({compass(m['dir'])})")
    p("")
    p(f"{'Height ' + hu:>12} {'band':>13} {'wind mph':>9} {'from':>10} {'gust sd':>8} {'fall ft/s':>9} {'n':>3}")
    for L in reversed(levels):
        b = f"{L['band'][0] * hf:.0f}-{L['band'][1] * hf:.0f}"
        d = f"{L['dir']:.0f} {compass(L['dir'])}"
        fall = f"{L['descent'] / FT:.0f}" if L["descent"] else "-"
        p(f"{L['alt'] * hf:>12,.0f} {b:>13} {L['speed'] / MPH:>9.1f} {d:>10} {L['stddev'] / MPH:>8.1f} {fall:>9} {L['n']:>3}")
    p("")
    p("Checks")
    p(f"- {stats['gga']} fixes, {stats['rmc']} RMC, {stats['bad']} bad lines, {stats['nofix']} no-fix lines; "
      f"{s['samples']} descent samples")
    p(f"- velocity from {s['velocity_source']}" + (f"; Doppler vs position differences: {s['doppler_vs_position_rms']:.2f} m/s rms"
                                                     if s["doppler_vs_position_rms"] is not None else ""))
    if abs(s["landing_agl"]) > 5:
        p(f"- landing ground is {s['landing_agl'] * hf:+.0f} {hu} from the pad (sloping field, or GPS height drift)")
    for h0, h1, n in s["thin_bands"]:
        p(f"- band {h0 * hf:.0f}-{h1 * hf:.0f} {hu} had only {n} sample(s): left out")
    p(f"- above {levels[-1]['alt'] * hf:,.0f} {hu} OpenRocket uses the top level's wind: flights higher than this one "
      "are extrapolated" if levels else "- no levels")
    p(f"- OpenRocket: Import levels, then set Altitude reference to {'MSL' if msl else 'AGL (Above Ground Level)'}")
    return "\n".join(out) + "\n"


def svg(levels, summary, units, stacked=False):
    """Profile (left) and ground track (right); stacked=True puts the track under the profile, for a phone."""
    W, H = (470, 920) if stacked else (900, 460)
    hu, hf = ("ft", 1 / FT) if units == "ft" else ("m", 1.0)
    top = max([L["alt"] for L in levels] + [summary["apogee_agl"], 1]) * hf
    top = math.ceil(top / (500 if units == "ft" else 100)) * (500 if units == "ft" else 100)
    vmax = max([L["speed"] / MPH for L in levels] + [5])
    vmax = math.ceil(vmax / 5) * 5
    x0, y0, pw, ph = 70, 40, 330, 360
    e = [f'<svg xmlns="http://www.w3.org/2000/svg" width="{W}" height="{H}" viewBox="0 0 {W} {H}" font-family="sans-serif" font-size="12">',
         '<rect width="100%" height="100%" fill="white"/>',
         f'<text x="{x0}" y="22" font-size="14" font-weight="bold">Wind speed and direction by height</text>']
    X = lambda v: x0 + v / vmax * pw
    Y = lambda h: y0 + ph - h / top * ph
    for k in range(0, int(vmax) + 1, 5):
        e.append(f'<line x1="{X(k):.1f}" y1="{y0}" x2="{X(k):.1f}" y2="{y0 + ph}" stroke="#ddd"/>'
                 f'<text x="{X(k):.1f}" y="{y0 + ph + 16}" text-anchor="middle">{k}</text>')
    step = top / 5
    for k in range(6):
        h = k * step
        e.append(f'<line x1="{x0}" y1="{Y(h):.1f}" x2="{x0 + pw}" y2="{Y(h):.1f}" stroke="#ddd"/>'
                 f'<text x="{x0 - 6}" y="{Y(h) + 4:.1f}" text-anchor="end">{h:,.0f}</text>')
    e.append(f'<text x="{x0 + pw / 2}" y="{y0 + ph + 34}" text-anchor="middle">wind, mph</text>'
             f'<text x="18" y="{y0 + ph / 2}" transform="rotate(-90 18 {y0 + ph / 2})" text-anchor="middle">height AGL, {hu}</text>')
    pts = " ".join(f"{X(L['speed'] / MPH):.1f},{Y(L['alt'] * hf):.1f}" for L in levels)
    e.append(f'<polyline points="{pts}" fill="none" stroke="#E2492B" stroke-width="2"/>')
    for L in levels:
        cx, cy = X(L["speed"] / MPH), Y(L["alt"] * hf)
        a = math.radians(L["dir"] + 180)  # arrow points where the wind goes; up = north
        dx, dy = 14 * math.sin(a), -14 * math.cos(a)
        e.append(f'<circle cx="{cx:.1f}" cy="{cy:.1f}" r="3" fill="#E2492B"/>'
                 f'<line x1="{x0 + pw + 30 - dx:.1f}" y1="{cy - dy:.1f}" x2="{x0 + pw + 30 + dx:.1f}" y2="{cy + dy:.1f}" '
                 f'stroke="#333" stroke-width="1.6" marker-end="url(#ah)"/>'
                 f'<text x="{x0 + pw + 50}" y="{cy + 4:.1f}">{L["dir"]:.0f}°</text>')
    e.append('<defs><marker id="ah" markerWidth="8" markerHeight="8" refX="6" refY="3" orient="auto">'
             '<path d="M0,0 L6,3 L0,6 z" fill="#333"/></marker></defs>')
    e.append(f'<text x="{x0 + pw + 12}" y="{y0 - 6}" font-size="11">toward (N up)</text>')
    # ground track
    tr = summary["track"]
    gx0, gy0, gw = (70, 500, 360) if stacked else (520, 40, 360)
    ext = max([abs(t[0]) for t in tr] + [abs(t[1]) for t in tr] + [50]) * 1.1
    G_ = lambda x, y: (gx0 + gw / 2 + x / ext * gw / 2, gy0 + gw / 2 - y / ext * gw / 2)
    e.append(f'<text x="{gx0}" y="{gy0 - 18}" font-size="14" font-weight="bold">Ground track (N up)</text>'
             f'<rect x="{gx0}" y="{gy0}" width="{gw}" height="{gw}" fill="none" stroke="#ccc"/>')
    apo = max(1.0, max(t[2] for t in tr))
    for a, b in zip(tr, tr[1:]):
        (xa, ya), (xb, yb) = G_(a[0], a[1]), G_(b[0], b[1])
        c = int(40 + 180 * min(1, max(0, b[2] / apo)))
        e.append(f'<line x1="{xa:.1f}" y1="{ya:.1f}" x2="{xb:.1f}" y2="{yb:.1f}" stroke="rgb({c},{60},{255 - c})" stroke-width="2"/>')
    px, py = G_(0, 0); lx, ly = G_(tr[-1][0], tr[-1][1])
    e.append(f'<circle cx="{px:.1f}" cy="{py:.1f}" r="5" fill="black"/><text x="{px + 8:.1f}" y="{py - 6:.1f}">pad</text>'
             f'<circle cx="{lx:.1f}" cy="{ly:.1f}" r="5" fill="none" stroke="black" stroke-width="2"/>'
             f'<text x="{lx + (-8 if lx > gx0 + gw / 2 else 8):.1f}" y="{ly + 18:.1f}" '
             f'text-anchor="{"end" if lx > gx0 + gw / 2 else "start"}">landed, {summary["drift"] * hf:,.0f} {hu}</text>')
    span_u = ext * hf  # half-width of the plot in display units
    scale = next(v for v in (b * 10 ** e for e in range(0, 7) for b in (1, 2, 5)) if v >= span_u / 4)
    sl = scale / hf / ext * gw / 2
    e.append(f'<line x1="{gx0 + 10}" y1="{gy0 + gw + 20}" x2="{gx0 + 10 + sl:.1f}" y2="{gy0 + gw + 20}" stroke="black" stroke-width="2"/>'
             f'<text x="{gx0 + 16 + sl:.1f}" y="{gy0 + gw + 24}">{scale:,.0f} {hu}</text>'
             f'<text x="{gx0 + gw}" y="{gy0 + gw + 40}" text-anchor="end" fill="#666">track colour: red high, blue low</text>')
    e.append("</svg>")
    return "\n".join(e)


def main(argv=None):
    ap = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    ap.add_argument("log", help="NMEA log from the tracker's OpenLog")
    ap.add_argument("--list", action="store_true", help="list the flights found and stop")
    ap.add_argument("--flight", type=int, help="which flight (1 = first in the log; default: the last)")
    ap.add_argument("--band", type=float, default=50.0, help="height band, m (default 50)")
    ap.add_argument("--skip", type=float, default=3.0, help="seconds after apogee before the chute is trusted (default 3)")
    ap.add_argument("--min-samples", type=int, default=3, help="fewest samples for a band (default 3)")
    ap.add_argument("--velocity", choices=["auto", "doppler", "position"], default="auto")
    ap.add_argument("--no-lag", action="store_true", help="do not correct for the chute's response lag")
    ap.add_argument("--surface", help="measured surface wind, MPH@DEG-FROM (e.g. 6@250): added as a 0 m level")
    ap.add_argument("--msl", action="store_true", help="write altitudes above sea level instead of above the pad")
    ap.add_argument("--units", choices=["ft", "m"], default="ft", help="report heights in (default ft)")
    ap.add_argument("--out-dir", help="where to write (default: next to the log)")
    a = ap.parse_args(argv)

    fixes, stats = read_nmea(a.log)
    if len(fixes) < 20:
        sys.exit(f"{a.log}: only {len(fixes)} GPS fixes - is this the OpenLog NMEA file?")
    runs = find_flights(fixes)
    if not runs:
        sys.exit(f"{a.log}: {len(fixes)} fixes but no flight (nothing rose 50 m above the ground)")
    if a.list or len(runs) > 1:
        for k, r in enumerate(runs, 1):
            apo = max(f["alt"] for f in fixes[r[0]:r[1] + 1]) - r[2]
            print(f"flight {k}: {clock(fixes[r[0]]['t'], stats.get('t0'))}  apogee ~{apo / FT:,.0f} ft")
        if a.list:
            return 0
    k = a.flight or len(runs)
    if not 1 <= k <= len(runs):
        sys.exit(f"--flight {k}: the log has {len(runs)} flight(s)")
    levels, summary, samples = profile(fixes, runs[k - 1], a.band, a.skip, a.min_samples, a.velocity, not a.no_lag)
    if not levels:
        sys.exit("No usable descent samples: did the GPS hold lock under the chute?")
    if a.surface:
        spd, d = parse_surface(a.surface)
        th = math.radians(d)
        levels.insert(0, dict(alt=0.0, band=(0, 0), n=0, speed=spd, dir=d, stddev=0.0,
                              ve=-spd * math.sin(th), vn=-spd * math.cos(th), descent=None))
        if levels[1]["alt"] < 1.0:
            levels[1]["alt"] = 1.0  # keep levels distinct

    out = a.out_dir or os.path.dirname(os.path.abspath(a.log))
    os.makedirs(out, exist_ok=True)
    stem = os.path.join(out, os.path.splitext(os.path.basename(a.log))[0] + (f"-f{k}" if len(runs) > 1 else ""))
    write_csv(stem + "-wind.csv", levels, summary, a.msl, a.log)
    rep = report(levels, summary, stats, a.log, a.msl, a.units)
    open(stem + "-wind-report.txt", "w").write(rep)
    open(stem + "-wind.svg", "w").write(svg(levels, summary, a.units))
    js = dict(source=os.path.basename(a.log), date=stats.get("date"), flight=k, altitude_reference="MSL" if a.msl else "AGL",
              levels=[{kk: v for kk, v in L.items()} for L in levels],
              summary={kk: v for kk, v in summary.items() if kk != "track"}, track=summary["track"])
    open(stem + "-wind.json", "w").write(json.dumps(js, indent=1))
    print(rep)
    print("Wrote", ", ".join(os.path.basename(stem) + x for x in ("-wind.csv", "-wind-report.txt", "-wind.svg", "-wind.json")),
          "in", out)
    return 0


if __name__ == "__main__":
    sys.exit(main())
