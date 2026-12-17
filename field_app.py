#!/usr/bin/env python3
# SPDX-License-Identifier: GPL-2.0-or-later
"""Wind Snooper field app: the laptop does the work, a phone shows it.

Runs a small web server on the field laptop. Open it on a phone on the same Wi-Fi (the laptop's hotspot, or the
phone's hotspot with the laptop joined to it):

  1. Wind   - pick the Wind Snooper's log off the SD card (or upload it); wind_profile.py turns it into the
              winds aloft, shown as a table and a plot.
  2. Rail   - pick a rocket (.ork in the Rockets folder) and one of its simulations; rail_angle.py flies it in
              OpenRocket through today's wind and suggests the rail tilt, drawn on a compass.
  3. Every result is kept in Days/<date>/ (report, data, and an .ork to open in OpenRocket afterwards).

  python3 field_app.py                       # home folder ~/WindSnooper, port 8080
  python3 field_app.py --home D:/WindSnooper --port 8000

Home folder:  Rockets/  your .ork files (each with a simulation per motor you might fly)
              Logs/     logs copied by hand (the app also looks on any SD card or USB drive)
              Days/     everything the app makes, one folder per day
              settings.json  spectator bearing, angle limit, target

For a private field network only: there is no login. Needs Python 3.8+, JPype1 and OpenRocket 24.12+ (for the
rail angle; the wind part needs only Python).
"""
import argparse, datetime as dt, glob, hashlib, html, io, json, math, os, re, socket, string, sys, traceback, contextlib
from http.server import HTTPServer, BaseHTTPRequestHandler
from urllib.parse import parse_qs, urlparse, quote, unquote
from email.parser import BytesParser
from email.policy import default as email_default

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)
import wind_profile as wp  # noqa: E402

FT, MPH = 0.3048, 0.44704
LOG_RE = re.compile(r"\.(txt|nmea|log)$", re.I)
SKIP = {"config.txt"}
HOME = None
SETTINGS = dict(crowd=None, max_angle=20.0, target="landing", seeds=10, wind=None)


# ---------- storage ----------
def path(*p):
    return os.path.join(HOME, *p)


def load_settings():
    try:
        SETTINGS.update(json.load(open(path("settings.json"))))
    except (OSError, ValueError):
        pass


def save_settings():
    json.dump(SETTINGS, open(path("settings.json"), "w"), indent=1)


def today_dir():
    d = path("Days", dt.date.today().isoformat())
    os.makedirs(d, exist_ok=True)
    return d


def safe_rel(rel):
    """A path under Days/ from a URL, or None."""
    full = os.path.realpath(path("Days", rel))
    return full if full.startswith(os.path.realpath(path("Days")) + os.sep) and os.path.isfile(full) else None


def media_roots():
    roots = [path("Logs")]
    user = os.environ.get("USER") or os.environ.get("USERNAME") or ""
    roots += glob.glob(f"/media/{user}/*") + glob.glob(f"/run/media/{user}/*") + glob.glob("/media/*")
    roots += [v for v in glob.glob("/Volumes/*") if not v.endswith("Macintosh HD")]
    if os.name == "nt":
        roots += [f"{c}:\\" for c in string.ascii_uppercase[3:] if os.path.exists(f"{c}:\\")]
    return [r for r in dict.fromkeys(roots) if os.path.isdir(r)]


def find_logs():
    out = []
    for r in media_roots():
        for pat in ("*", os.path.join("*", "*")):
            for f in glob.glob(os.path.join(r, pat)):
                if os.path.isfile(f) and LOG_RE.search(f) and os.path.basename(f).lower() not in SKIP:
                    out.append(f)
    out = sorted(set(out), key=lambda f: os.path.getmtime(f), reverse=True)
    return [(hashlib.sha1(f.encode()).hexdigest()[:12], f) for f in out[:40]]


def rockets():
    return sorted(os.path.basename(f) for f in glob.glob(path("Rockets", "*.ork")))


def winds():
    """Processed wind profiles, newest first: (rel path of the .json under Days, data)."""
    out = []
    for f in glob.glob(path("Days", "*", "*-wind.json")):
        try:
            out.append((os.path.relpath(f, path("Days")), json.load(open(f))))
        except (OSError, ValueError):
            pass
    return sorted(out, key=lambda x: os.path.getmtime(path("Days", x[0])), reverse=True)


def current_wind():
    ws = winds()
    if SETTINGS.get("wind"):
        for w in ws:
            if w[0] == SETTINGS["wind"]:
                return w
    return ws[0] if ws else None


def measured_at(js):
    """Local time of apogee, from the log's date and GPS time, or None."""
    s = js.get("summary", {})
    if not js.get("date") or "apogee_t" not in s:
        return None
    d = dt.datetime.fromisoformat(js["date"]).replace(tzinfo=dt.timezone.utc) + dt.timedelta(seconds=s["apogee_t"])
    return d.astimezone()


# ---------- graphics ----------
def arrow(x1, y1, x2, y2, color, w=3):
    return (f'<line x1="{x1:.1f}" y1="{y1:.1f}" x2="{x2:.1f}" y2="{y2:.1f}" stroke="{color}" stroke-width="{w}" '
            f'marker-end="url(#a-{color.strip("#")})"/>')


def marker(color):
    return (f'<marker id="a-{color.strip("#")}" markerUnits="userSpaceOnUse" markerWidth="16" markerHeight="14" refX="12" '
            f'refY="7" orient="auto"><path d="M0,0 L16,7 L0,14 z" fill="{color}"/></marker>')


def compass_svg(r, crowd):
    """Plan view, north up: the spectator half (no tilt there), the rail tilt, where it lands (vertical and suggested),
    and the wind low and high. Words go in the legend under the dial, so nothing overlaps."""
    W, cx, cy, R = 360, 180, 165, 130
    P = lambda b, d: (cx + d * math.sin(math.radians(b)), cy - d * math.cos(math.radians(b)))
    cols = dict(rail="#E2492B", low="#5b8def", high="#1b3a8a", vert="#777")
    lv = r["levels"]
    low, high = min(lv), max(lv)
    rows = []
    if r["angle"]:
        rows.append(("rail", cols["rail"], f"rail tilted {r['angle']:g}° toward {r['direction']:.0f}° ({wp.compass(r['direction'])})"))
    rows += [("dot", cols["vert"], f"vertical: lands {math.hypot(*r['vertical']['land']) / FT:,.0f} ft {where_b(r['vertical']['land'])}"),
             ("dot", cols["rail"], f"suggested: lands {math.hypot(*r['tilted']['land']) / FT:,.0f} ft {where_b(r['tilted']['land'])}"),
             ("wind", cols["low"], f"wind low: {low[1] / MPH:.0f} mph from {low[2]:.0f}° ({wp.compass(low[2])})", low[2]),
             ("wind", cols["high"], f"wind at {high[0] / FT:,.0f} ft: {high[1] / MPH:.0f} mph from {high[2]:.0f}° ({wp.compass(high[2])})", high[2])]
    H = cy + R + 30 + 22 * len(rows)
    e = [f'<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 {W} {H}" width="100%" font-family="sans-serif" font-size="13">',
         "<defs>" + "".join(marker(c) for c in cols.values()) + "</defs>",
         f'<circle cx="{cx}" cy="{cy}" r="{R}" fill="#fff" stroke="#999"/>']
    if crowd is not None:
        (x0, y0), (x1, y1) = P(crowd - 90, R), P(crowd + 90, R)
        e.append(f'<path d="M{cx},{cy} L{x0:.1f},{y0:.1f} A{R},{R} 0 0 1 {x1:.1f},{y1:.1f} z" fill="#fbe0dc"/>')
        lx, ly = P(crowd, R * 0.38)
        e.append(f'<text x="{lx:.1f}" y="{ly:.1f}" text-anchor="middle" fill="#a33" font-weight="bold">spectators</text>'
                 f'<text x="{lx:.1f}" y="{ly + 15:.1f}" text-anchor="middle" fill="#a33">no tilt this way</text>')
    for b in range(0, 360, 30):
        (x0, y0), (x1, y1) = P(b, R - 6), P(b, R)
        e.append(f'<line x1="{x0:.1f}" y1="{y0:.1f}" x2="{x1:.1f}" y2="{y1:.1f}" stroke="#999"/>')
    for b, t in ((0, "N"), (90, "E"), (180, "S"), (270, "W")):
        x, y = P(b, R + 14)
        e.append(f'<text x="{x:.1f}" y="{y + 5:.1f}" text-anchor="middle" font-weight="bold">{t}</text>')
    # wind: short arrows just inside the rim, on the side the wind comes from, pointing the way it blows
    for L, col in ((low, cols["low"]), (high, cols["high"])):
        (x0, y0), (x1, y1) = P(L[2], R - 4), P(L[2], R - 40)
        e.append(arrow(x0, y0, x1, y1, col, 3))
    if r["angle"]:
        x, y = P(r["direction"], R * 0.45)
        e.append(arrow(cx, cy, x, y, cols["rail"], 6))
    far = max(math.hypot(*r["vertical"]["land"]), math.hypot(*r["tilted"]["land"]), 1)
    sc = R * 0.8 / far
    for (x, y), col in ((r["vertical"]["land"], cols["vert"]), (r["tilted"]["land"], cols["rail"])):
        e.append(f'<circle cx="{cx + x * sc:.1f}" cy="{cy - y * sc:.1f}" r="7" fill="{col}" stroke="#fff" stroke-width="2"/>')
    e.append(f'<circle cx="{cx}" cy="{cy}" r="5" fill="#000"/><text x="{cx + 8}" y="{cy + 18}">pad</text>')
    y = cy + R + 34
    for row in rows:
        kind, col, text = row[0], row[1], row[2]
        if kind == "dot":
            e.append(f'<circle cx="22" cy="{y - 4}" r="6" fill="{col}"/>')
        elif kind == "rail":
            e.append(arrow(12, y - 4, 32, y - 4, col, 4))
        else:  # wind glyph points the way it blows (from + 180)
            a = math.radians(row[3] + 180)
            dx, dy = 10 * math.sin(a), -10 * math.cos(a)
            e.append(arrow(22 - dx, y - 4 - dy, 22 + dx, y - 4 + dy, col, 3))
        e.append(f'<text x="42" y="{y}" fill="{col if kind != "dot" else "#222"}">{esc(text)}</text>')
        y += 22
    e.append("</svg>")
    return "\n".join(e)


def where_b(xy):
    b = (math.degrees(math.atan2(xy[0], xy[1])) + 360) % 360
    return wp.compass(b) if math.hypot(*xy) > 0.5 else ""


# ---------- pages ----------
CSS = """
body{font-family:system-ui,sans-serif;margin:0;background:#f4f4f2;color:#111;font-size:17px}
header{background:#E2492B;color:#fff;padding:12px 16px}header a{color:#fff;margin-right:14px;font-weight:600;text-decoration:none}
header b{display:block;font-size:20px;margin-bottom:6px}
main{max-width:680px;margin:auto;padding:12px}
.card{background:#fff;border-radius:10px;padding:14px;margin:12px 0;box-shadow:0 1px 3px #0002}
.big{font-size:28px;font-weight:700;line-height:1.2}.muted{color:#666;font-size:14px}.warn{color:#a33;font-weight:600}
table{border-collapse:collapse;width:100%;font-size:15px}td,th{padding:4px 6px;border-bottom:1px solid #eee;text-align:right}
td:first-child,th:first-child{text-align:left}
label{display:block;margin:10px 0 4px;font-weight:600}select,input{font-size:17px;padding:8px;width:100%;box-sizing:border-box}
button,.btn{display:inline-block;background:#E2492B;color:#fff;border:0;border-radius:8px;padding:12px 18px;font-size:18px;
 font-weight:700;margin-top:12px;text-decoration:none}
.btn2{background:#555}pre{white-space:pre-wrap;font-size:12px;background:#f7f7f7;padding:8px;overflow:auto}
ul.files{padding-left:18px}svg{max-width:100%;height:auto}
"""
JS = """<script>document.querySelectorAll('form.slow').forEach(f=>f.addEventListener('submit',()=>{
const b=f.querySelector('button');b.disabled=true;b.textContent='Working... (OpenRocket is flying it)'}))</script>"""


def page(title, body):
    return (f"<!doctype html><html><head><meta charset='utf-8'><meta name='viewport' content='width=device-width,initial-scale=1'>"
            f"<title>{html.escape(title)} - Wind Snooper</title><style>{CSS}</style></head><body>"
            "<header><b>Wind Snooper</b><a href='/'>Today</a><a href='/wind'>Wind</a><a href='/rail'>Rail</a>"
            "<a href='/settings'>Settings</a></header>"
            f"<main>{body}</main>{JS}</body></html>")


def esc(x):
    return html.escape(str(x))


def wind_card(w, full=False):
    rel, js = w
    s = js["summary"]
    m = s.get("mean_wind", {})
    when = measured_at(js)
    age = ""
    if when:
        mins = (dt.datetime.now(dt.timezone.utc) - when).total_seconds() / 60
        age = f"{when:%H:%M}" + (f" ({mins:.0f} min ago)" if 0 <= mins < 600 else "")
        if mins > 120:
            age += " <span class='warn'>- over 2 hours old: winds change; fly the Wind Snooper again if you can</span>"
    lv = js["levels"]
    low, high = lv[0], lv[-1]
    b = [f"<div class='card'><div class='muted'>Wind measured {age or esc(js.get('date') or '')} - {esc(js['source'])}</div>",
         f"<div class='big'>{low['speed'] / MPH:.0f} mph from {wp.compass(low['dir'])} low, "
         f"{high['speed'] / MPH:.0f} mph from {wp.compass(high['dir'])} at {high['alt'] / FT:,.0f} ft</div>",
         f"<div class='muted'>Average {m.get('speed', 0) / MPH:.1f} mph from {m.get('dir', 0):.0f}°; apogee "
         f"{s['apogee_agl'] / FT:,.0f} ft; drifted {s['drift'] / FT:,.0f} ft</div>"]
    if full:
        b.append("<table><tr><th>Height ft</th><th>mph</th><th>from</th><th>gust sd</th><th>n</th></tr>")
        for L in reversed(lv):
            b.append(f"<tr><td>{L['alt'] / FT:,.0f}</td><td>{L['speed'] / MPH:.1f}</td><td>{L['dir']:.0f}° {wp.compass(L['dir'])}</td>"
                     f"<td>{L['stddev'] / MPH:.1f}</td><td>{L['n']}</td></tr>")
        b.append("</table>")
        stem = rel[:-len("-wind.json")]
        summ = dict(js["summary"], track=js["track"])
        b.append(wp.svg(lv, summ, "ft", stacked=True).replace('width="470" height="920"', 'width="100%"'))
        b.append("<ul class='files'>" + "".join(f"<li><a href='/file/{quote(stem + x)}'>{esc(os.path.basename(stem + x))}</a></li>"
                                                for x in ("-wind.csv", "-wind-report.txt", "-wind.svg", "-wind.json")
                                                if os.path.exists(path("Days", stem + x))) + "</ul>")
        if SETTINGS.get("wind") != rel:
            b.append(f"<form method='post' action='/wind/use'><input type='hidden' name='rel' value='{esc(rel)}'>"
                     "<button class='btn2'>Use this wind for the rail angles</button></form>")
    else:
        b.append(f"<a class='btn btn2' href='/wind/show?rel={quote(rel)}'>Wind by height</a>")
    b.append("</div>")
    return "".join(b)


def results_today():
    out = []
    for f in sorted(glob.glob(os.path.join(today_dir(), "rail-*.json")), reverse=True):
        try:
            out.append((os.path.relpath(f, path("Days")), json.load(open(f))))
        except (OSError, ValueError):
            pass
    return out


def p_home():
    w = current_wind()
    b = [wind_card(w) if w else "<div class='card'><div class='big'>No wind yet</div><p>Fly the Wind Snooper first, then "
         "<a href='/wind'>read its log</a>.</p></div>"]
    b.append("<div class='card'><a class='btn' href='/wind'>1. Read a wind log</a> <a class='btn' href='/rail'>2. Rail angle</a></div>")
    rs = results_today()
    if rs:
        b.append("<div class='card'><b>Today's suggestions</b><table>")
        for rel, r in rs:
            t = os.path.basename(rel)[5:11]
            b.append(f"<tr><td><a href='/result?rel={quote(rel)}'>{t[:2]}:{t[2:4]} {esc(r['ork'])} - {esc(r['sim'])}</a></td>"
                     f"<td>{(format(r['angle'], 'g') + '° → ' + str(int(r['direction'])) + '°') if r['angle'] else 'vertical'}</td></tr>")
        b.append("</table></div>")
    if SETTINGS.get("crowd") is None:
        b.append("<div class='card warn'>Set the spectator bearing in <a href='/settings'>Settings</a> before asking for rail angles.</div>")
    return page("Today", "".join(b))


def p_wind(msg=""):
    logs = find_logs()
    b = [f"<div class='card warn'>{msg}</div>" if msg else "",
         "<div class='card'><b>Read a wind log</b><p class='muted'>Put the tracker's micro-SD card in the laptop (or copy the "
         f"log into {esc(path('Logs'))}). Newest first.</p>"]
    if logs:
        b.append("<form method='post' action='/wind/process' class='slow'><label>Log file</label><select name='id'>")
        for k, f in logs:
            t = dt.datetime.fromtimestamp(os.path.getmtime(f))
            b.append(f"<option value='{k}'>{esc(os.path.basename(f))} - {t:%b %d %H:%M} - {os.path.getsize(f) / 1024:.0f} KB "
                     f"({esc(os.path.dirname(f))})</option>")
        b.append("</select><label>Flight in the log (blank = the last)</label><input name='flight' inputmode='numeric'>"
                 "<label>Height band, ft</label><input name='band' value='160' inputmode='numeric'>"
                 "<button>Read the wind</button></form>")
    else:
        b.append("<p>No log files found on a card or in the Logs folder.</p>")
    b.append("</div><div class='card'><b>Or upload a log from this phone</b><form method='post' action='/wind/upload' "
             "enctype='multipart/form-data' class='slow'><input type='file' name='log'><button>Upload and read</button></form></div>")
    ws = winds()
    if ws:
        b.append("<div class='card'><b>Wind profiles</b><ul class='files'>")
        for rel, js in ws[:15]:
            mk = " (in use)" if current_wind() and current_wind()[0] == rel else ""
            b.append(f"<li><a href='/wind/show?rel={quote(rel)}'>{esc(rel[:-10])}</a>{mk}</li>")
        b.append("</ul></div>")
    return page("Wind", "".join(b))


def process_log(src, flight="", band_ft="160"):
    d = today_dir()
    name = dt.datetime.now().strftime("%H%M%S-") + re.sub(r"[^A-Za-z0-9._-]", "_", os.path.basename(src))
    dst = os.path.join(d, name)
    with open(src, "rb") as a, open(dst, "wb") as b_:
        b_.write(a.read())
    args = [dst, "--out-dir", d, "--band", str(float(band_ft or 160) * FT)]
    if flight.strip():
        args += ["--flight", str(int(flight))]
    buf = io.StringIO()
    try:
        with contextlib.redirect_stdout(buf):
            wp.main(args)
    except SystemExit as e:
        if e.code not in (0, None):
            raise ValueError(str(e.code))
    made = sorted(glob.glob(os.path.join(d, os.path.splitext(name)[0] + "*-wind.json")), key=os.path.getmtime)
    if not made:
        raise ValueError("no wind profile came out:\n" + buf.getvalue())
    rel = os.path.relpath(made[-1], path("Days"))
    SETTINGS["wind"] = rel
    save_settings()
    return rel, buf.getvalue()


def p_rail(q, msg=""):
    w = current_wind()
    if not w:
        return page("Rail", "<div class='card'>No wind profile yet: <a href='/wind'>read the Wind Snooper's log</a> first.</div>")
    rk = rockets()
    b = [f"<div class='card warn'>{esc(msg)}</div>" if msg else "", wind_card(w)]
    if not rk:
        b.append(f"<div class='card'>No rockets: put .ork files in {esc(path('Rockets'))}, each with a simulation for the motor "
                 "you will fly.</div>")
        return page("Rail", "".join(b))
    ork = q.get("ork", [""])[0]
    b.append("<div class='card'><b>Which rocket?</b><form method='get' action='/rail'><select name='ork' onchange='this.form.submit()'>")
    b.append("<option value=''>- choose -</option>" + "".join(
        f"<option{' selected' if r == ork else ''}>{esc(r)}</option>" for r in rk))
    b.append("</select><noscript><button>Next</button></noscript></form>")
    if ork in rk:
        import rail_angle as ra
        try:
            sims = ra.list_sims(ra.openrocket(), path("Rockets", ork))
        except Exception as e:  # a broken .ork should not take the app down
            sims, msg = [], f"Could not open {ork}: {e}"
        if not sims:
            b.append(f"<p class='warn'>{esc(msg or 'No simulations in this file: add one in OpenRocket for each motor.')}</p>")
        else:
            crowd = "" if SETTINGS.get("crowd") is None else f"{SETTINGS['crowd']:g}"
            b.append("<form method='post' action='/rail/run' class='slow'>"
                     f"<input type='hidden' name='ork' value='{esc(ork)}'><label>Motor / simulation</label><select name='sim'>"
                     + "".join(f"<option value='{k}'>{esc(n)}</option>" for k, n in enumerate(sims, 1)) + "</select>"
                     f"<label>Spectators are toward (bearing from the pad, °)</label><input name='crowd' value='{crowd}' inputmode='numeric'>"
                     f"<label>Largest tilt, ° (as your code and the RSO allow; at most 30)</label><input name='max_angle' value='{SETTINGS['max_angle']:g}' inputmode='decimal'>"
                     "<label>Aim for</label><select name='target'>"
                     + "".join(f"<option{' selected' if t == SETTINGS['target'] else ''} value='{t}'>{lbl}</option>"
                               for t, lbl in (("landing", "landing near the pad"), ("apogee", "apogee over the pad"))) +
                     "</select><label>Rail length, ft (blank = the simulation's)</label><input name='rail' inputmode='decimal'>"
                     "<button>Find the rail angle</button></form>")
    b.append("</div>")
    return page("Rail", "".join(b))


def run_rail(form):
    import rail_angle as ra
    w = current_wind()
    ork = form.get("ork", [""])[0]
    if ork not in rockets():
        raise ValueError("unknown rocket")
    stem = path("Days", w[0][:-len("-wind.json")])
    crowd = form.get("crowd", [""])[0].strip()
    crowd = float(crowd) % 360 if crowd else None
    max_angle = float(form.get("max_angle", ["20"])[0] or 20)
    target = form.get("target", ["landing"])[0]
    rail = form.get("rail", [""])[0].strip()
    SETTINGS.update(crowd=crowd, max_angle=max_angle, target=target)
    save_settings()
    tag = dt.datetime.now().strftime("%H%M%S")
    slug = re.sub(r"[^A-Za-z0-9]+", "-", os.path.splitext(ork)[0]).strip("-")[:30]
    base = os.path.join(today_dir(), f"rail-{tag}-{slug}")
    r = ra.suggest(ra.openrocket(), path("Rockets", ork), form.get("sim", ["1"])[0], stem + "-wind.csv", crowd, max_angle,
                   target, float(rail) if rail else None, int(SETTINGS.get("seeds", 10)), save=base + ".ork", log=lambda s: None)
    r["wind_rel"] = w[0]
    open(base + ".txt", "w").write(r["report"])
    json.dump(r, open(base + ".json", "w"), indent=1, default=str)
    return os.path.relpath(base + ".json", path("Days"))


def p_result(rel):
    f = safe_rel(rel)
    if not f:
        return page("Result", "<div class='card'>Not found.</div>")
    r = json.load(open(f))
    v, t = r["vertical"], r["tilted"]
    head = (f"Tilt the rail <span style='color:#E2492B'>{r['angle']:g}°</span>, top toward {r['direction']:.0f}° "
            f"({wp.compass(r['direction'])})" if r["angle"] else "Launch vertical")
    b = [f"<div class='card'><div class='muted'>{esc(r['ork'])} - {esc(r['sim'])}</div><div class='big'>{head}</div>",
         f"<div class='muted'>Lands {math.hypot(*t['land']) / FT:,.0f} ft from the pad (vertical: {math.hypot(*v['land']) / FT:,.0f} ft). "
         f"Limit {r['max_angle']:g}°; " + ("spectators toward " + f"{r['crowd']:.0f}°" if r.get("crowd") is not None else
                                           "<span class='warn'>no spectator bearing set</span>") + "</div>",
         compass_svg(r, r.get("crowd")), "</div><div class='card'><table><tr><th></th><th>vertical</th><th>suggested</th></tr>"]
    rows = [("apogee, ft", f"{v['apogee'] / FT:,.0f}", f"{t['apogee'] / FT:,.0f}"),
            ("off the rail, ft/s", f"{v['rail_v'] / FT:.0f}", f"{t['rail_v'] / FT:.0f}"),
            ("lands at, ft/s", f"{v['hit_v'] / FT:.0f}", f"{t['hit_v'] / FT:.0f}"),
            ("lands from pad, ft", f"{math.hypot(*v['land']) / FT:,.0f}", f"{math.hypot(*t['land']) / FT:,.0f}")]
    sc = r.get("scatter") or {}
    if sc.get("vertical"):
        rows.append(("gusty runs, max ft", f"{sc['vertical']['max'] / FT:,.0f}", f"{sc['tilted']['max'] / FT:,.0f}"))
    b += [f"<tr><td>{a}</td><td>{x}</td><td>{y}</td></tr>" for a, x, y in rows]
    b.append("</table>")
    if r.get("ladder"):
        b.append(f"<p><b>Other angles toward {r['direction']:.0f}°</b> (distance from the pad)</p><table>"
                 + "".join(f"<tr><td>{a:g}°</td><td>{d / FT:,.0f} ft</td></tr>" for a, d in r["ladder"]) + "</table>")
    b.append("<p><b>Checks</b></p><ul>" + "".join(f"<li>{esc(c)}</li>" for c in r["checks"]) + "</ul>")
    stem = rel[:-5]
    b.append("<ul class='files'>" + "".join(f"<li><a href='/file/{quote(stem + x)}'>{esc(os.path.basename(stem + x))}</a></li>"
                                            for x in (".txt", ".ork", ".json") if os.path.exists(path("Days", stem + x))) + "</ul>")
    b.append(f"<a class='btn' href='/rail?ork={quote(r['ork'])}'>Another motor</a> <a class='btn btn2' href='/rail'>Another rocket</a></div>")
    return page("Result", "".join(b))


def p_settings(msg=""):
    c = "" if SETTINGS.get("crowd") is None else f"{SETTINGS['crowd']:g}"
    return page("Settings", (f"<div class='card'>{esc(msg)}</div>" if msg else "") +
                "<div class='card'><form method='post' action='/settings'>"
                "<label>Spectators are toward (compass bearing from the pads to the crowd, °)</label>"
                f"<input name='crowd' value='{c}' inputmode='numeric'>"
                "<p class='muted'>Stand at the pads, face the spectators and read the phone's compass. Tilts never point into "
                "that half of the field.</p>"
                f"<label>Largest tilt, °</label><input name='max_angle' value='{SETTINGS['max_angle']:g}' inputmode='decimal'>"
                "<p class='muted'>20° is a conservative default. The Tripoli code allows model rockets up to 30° (USC 12-1); check the code you fly under. The RSO may set less.</p>"
                f"<label>Gusty runs per suggestion</label><input name='seeds' value='{SETTINGS.get('seeds', 10)}' inputmode='numeric'>"
                "<button>Save</button></form></div>"
                f"<div class='card muted'>Home folder: {esc(HOME)}<br>Rockets: {len(rockets())} .ork file(s)<br>"
                f"Log places searched: {esc(', '.join(media_roots()))}</div>")


# ---------- server ----------
class H(BaseHTTPRequestHandler):
    def send(self, body, ctype="text/html; charset=utf-8", code=200, extra=None):
        data = body.encode() if isinstance(body, str) else body
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(data)))
        self.send_header("Cache-Control", "no-store")
        for k, v in (extra or {}).items():
            self.send_header(k, v)
        self.end_headers()
        self.wfile.write(data)

    def redirect(self, to):
        self.send(b"", "text/plain", 303, {"Location": to})

    def log_message(self, fmt, *args):
        sys.stderr.write("%s %s\n" % (self.address_string(), fmt % args))

    def form(self):
        n = int(self.headers.get("Content-Length") or 0)
        if n > 25_000_000:
            raise ValueError("upload too big")
        raw = self.rfile.read(n)
        ct = self.headers.get("Content-Type", "")
        if ct.startswith("multipart/form-data"):
            msg = BytesParser(policy=email_default).parsebytes(b"Content-Type: " + ct.encode() + b"\r\n\r\n" + raw)
            out = {}
            for part in msg.iter_parts():
                name = part.get_param("name", header="content-disposition")
                out[name] = (part.get_filename(), part.get_payload(decode=True))
            return out
        return parse_qs(raw.decode(), keep_blank_values=True)

    def do_GET(self):
        u = urlparse(self.path)
        q = parse_qs(u.query)
        try:
            if u.path == "/":
                return self.send(p_home())
            if u.path == "/wind":
                return self.send(p_wind())
            if u.path == "/wind/show":
                rel = q.get("rel", [""])[0]
                w = [x for x in winds() if x[0] == rel]
                return self.send(page("Wind", wind_card(w[0], True) if w else "<div class='card'>Not found.</div>"))
            if u.path == "/rail":
                return self.send(p_rail(q))
            if u.path == "/result":
                return self.send(p_result(q.get("rel", [""])[0]))
            if u.path == "/settings":
                return self.send(p_settings())
            if u.path.startswith("/file/"):
                f = safe_rel(unquote(u.path[6:]))
                if not f:
                    return self.send("Not found", "text/plain", 404)
                ext = os.path.splitext(f)[1].lower()
                ct = {".svg": "image/svg+xml", ".csv": "text/csv", ".txt": "text/plain; charset=utf-8",
                      ".json": "application/json"}.get(ext, "application/octet-stream")
                extra = {"Content-Disposition": f'attachment; filename="{os.path.basename(f)}"'} if ext in (".ork", ".csv") else None
                return self.send(open(f, "rb").read(), ct, 200, extra)
            return self.send("Not found", "text/plain", 404)
        except Exception:
            traceback.print_exc()
            return self.send(page("Error", f"<div class='card'><pre>{esc(traceback.format_exc())}</pre></div>"), code=500)

    def do_POST(self):
        u = urlparse(self.path)
        try:
            f = self.form()
            if u.path == "/wind/process":
                logs = dict(find_logs())
                src = logs.get(f.get("id", [""])[0])
                if not src:
                    return self.send(p_wind("That log is no longer there."))
                try:
                    rel, _ = process_log(src, f.get("flight", [""])[0], f.get("band", ["160"])[0])
                except ValueError as e:
                    return self.send(p_wind(esc(e)))
                return self.redirect("/wind/show?rel=" + quote(rel))
            if u.path == "/wind/upload":
                name, data = f.get("log", (None, None))
                if not data:
                    return self.send(p_wind("No file chosen."))
                os.makedirs(path("Logs"), exist_ok=True)
                dst = path("Logs", re.sub(r"[^A-Za-z0-9._-]", "_", os.path.basename(name or "upload.txt")))
                open(dst, "wb").write(data)
                try:
                    rel, _ = process_log(dst)
                except ValueError as e:
                    return self.send(p_wind(esc(e)))
                return self.redirect("/wind/show?rel=" + quote(rel))
            if u.path == "/wind/use":
                rel = f.get("rel", [""])[0]
                if any(w[0] == rel for w in winds()):
                    SETTINGS["wind"] = rel
                    save_settings()
                return self.redirect("/")
            if u.path == "/rail/run":
                try:
                    rel = run_rail(f)
                except ValueError as e:
                    return self.send(p_rail({"ork": f.get("ork", [""])}, str(e)))
                return self.redirect("/result?rel=" + quote(rel))
            if u.path == "/settings":
                c = f.get("crowd", [""])[0].strip()
                ma = float(f.get("max_angle", ["20"])[0] or 20)
                if ma > 30:
                    return self.send(p_settings("Largest tilt: at most 30° (Tripoli USC 12-1, model rockets)."))
                SETTINGS.update(crowd=float(c) % 360 if c else None, max_angle=ma,
                                seeds=max(0, min(50, int(f.get("seeds", ["10"])[0] or 10))))
                save_settings()
                return self.send(p_settings("Saved."))
            return self.send("Not found", "text/plain", 404)
        except Exception:
            traceback.print_exc()
            return self.send(page("Error", f"<div class='card'><pre>{esc(traceback.format_exc())}</pre></div>"), code=500)


def addresses(port):
    ips = set()
    try:
        s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        s.connect(("10.255.255.255", 1))  # no packet is sent; this picks the outgoing interface
        ips.add(s.getsockname()[0])
        s.close()
    except OSError:
        pass
    try:
        for info in socket.getaddrinfo(socket.gethostname(), None, socket.AF_INET):
            ips.add(info[4][0])
    except OSError:
        pass
    return [f"http://{ip}:{port}/" for ip in sorted(ips) if not ip.startswith("127.")] or [f"http://localhost:{port}/"]


def main(argv=None):
    global HOME
    ap = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    ap.add_argument("--home", default=os.path.expanduser("~/WindSnooper"), help="home folder (default ~/WindSnooper)")
    ap.add_argument("--port", type=int, default=8080)
    ap.add_argument("--bind", default="0.0.0.0", help="address to listen on (default all: the phone needs to reach it)")
    a = ap.parse_args(argv)
    HOME = os.path.abspath(a.home)
    for d in ("Rockets", "Logs", "Days"):
        os.makedirs(path(d), exist_ok=True)
    load_settings()
    # Start OpenRocket now, on the main thread (a Java VM started from a request thread hangs Python's exit),
    # and so a setup problem shows at once. The wind half works without it.
    try:
        import rail_angle as ra
        print("OpenRocket", ra.openrocket().version, "ready")
    except BaseException as e:  # rail_angle exits with SystemExit when it cannot find OpenRocket
        print("OpenRocket NOT available - wind profiles only. Reason:", e)
        print("  Install OpenRocket 24.12+ and `pip install JPype1`; set OPENROCKET_HOME to its folder.")
    srv = HTTPServer((a.bind, a.port), H)
    print("Wind Snooper field app. Home:", HOME)
    print("Open on the phone (same Wi-Fi):", "  ".join(addresses(a.port)))
    print("Stop with Ctrl+C.")
    try:
        srv.serve_forever()
    except KeyboardInterrupt:
        pass
    os._exit(0)  # do not wait on the Java VM's threads


if __name__ == "__main__":
    sys.exit(main())
