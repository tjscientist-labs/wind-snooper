#!/usr/bin/env python3
# SPDX-License-Identifier: GPL-2.0-or-later
"""Self-test for the Wind Snooper field kit. Run it from the kit folder before taking the laptop to the field:

  python3 test_kit.py

1. Wind: reads examples/SIMULATED-LOG00001.TXT and checks every band against examples/expected-wind.json.
2. Rail angle (skipped, with the reason, if JPype or OpenRocket is missing): flies examples/wind-snooper.ork through
   a light and a strong wind; checks it lands near the pad when free, never tilts toward spectators at 8 bearings,
   stops at the angle limit, and refuses more than 30 degrees.
3. Field app: starts it on 127.0.0.1, reads the example log through the web page, runs a rail angle, fetches the
   result and its files, and checks it refuses paths outside its own folder.
Prints PASS or FAIL for each.
"""
import contextlib, io, json, math, os, re, shutil, sys, tempfile, threading, urllib.parse, urllib.request
from http.server import HTTPServer

KIT = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, KIT)
EX = os.path.join(KIT, "examples")
LOG = os.path.join(EX, "SIMULATED-LOG00001.TXT")
ORK = os.path.join(EX, "wind-snooper.ork")
SIM = "F40W-7, 30 in chute, 5 mph"
fails = []


def check(name, ok, info=""):
    print(f"  {'ok  ' if ok else 'FAIL'} {name} {info}")
    if not ok:
        fails.append(name)


def scaled(src, f, out):
    with open(out, "w") as o:
        for line in open(src):
            if line[0] in "#a":
                o.write(line)
            else:
                h, s, d, sd = line.strip().split(",")
                o.write(f"{h},{float(s) * f:.2f},{d},{float(sd) * f:.2f}\n")
    return out


def wind_test(tmp):
    print("1. wind profile")
    import wind_profile as wp
    with contextlib.redirect_stdout(io.StringIO()):
        wp.main([LOG, "--out-dir", tmp])
    got = json.load(open(os.path.join(tmp, "SIMULATED-LOG00001-wind.json")))["levels"]
    want = json.load(open(os.path.join(EX, "expected-wind.json")))["levels"]
    check("same number of bands", len(got) == len(want), f"({len(got)})")
    worst = max((abs(a["speed"] - b["speed"]), abs((a["dir"] - b["dir"] + 180) % 360 - 180)) for a, b in zip(got, want))
    check("every band matches", worst[0] < 0.05 and worst[1] < 1, f"(worst {worst[0]:.3f} m/s, {worst[1]:.2f} deg)")
    return os.path.join(tmp, "SIMULATED-LOG00001-wind.csv")


def rail_test(tmp, wind_csv):
    print("2. rail angle (OpenRocket)")
    try:
        import jpype  # noqa: F401
    except ImportError:
        print("  skipped: JPype is not installed (pip install JPype1)")
        return False
    import rail_angle as ra
    try:
        orc = ra.openrocket()
    except BaseException as e:
        print(f"  skipped: OpenRocket not found ({e}); set OPENROCKET_HOME")
        return False
    print(f"  OpenRocket {orc.version}")
    light = scaled(wind_csv, 0.35, os.path.join(tmp, "light.csv"))
    q = lambda **k: ra.suggest(orc, ORK, SIM, k.pop("wind", light), seeds=0, log=lambda s: None, **k)
    r = q()
    d0 = math.hypot(*r["tilted"]["land"])
    check("light wind, no limit: lands near the pad", d0 < 50 * 0.3048, f"({r['angle']:g} deg toward {r['direction']:.0f}, {d0 / 0.3048:.0f} ft)")
    bad = []
    for crowd in range(0, 360, 45):
        r = q(crowd=crowd)
        if r["angle"] * math.cos(math.radians(r["direction"] - crowd)) > 1e-6:
            bad.append(crowd)
    check("never toward the spectators (8 bearings)", not bad, str(bad or ""))
    r20, r10 = q(wind=wind_csv), q(wind=wind_csv, max_angle=10)
    check("strong wind stops at the limit", r20["angle"] == 20 and r10["angle"] == 10, f"({r20['angle']:g}, {r10['angle']:g})")
    try:
        q(max_angle=35)
        check("more than 30 deg refused", False)
    except ValueError:
        check("more than 30 deg refused", True)
    return True


def app_test(tmp, with_rail):
    print("3. field app")
    import field_app as fa
    home = os.path.join(tmp, "home")
    for d in ("Rockets", "Logs", "Days"):
        os.makedirs(os.path.join(home, d))
    shutil.copy(LOG, os.path.join(home, "Logs"))
    shutil.copy(ORK, os.path.join(home, "Rockets"))
    fa.HOME = home
    fa.load_settings()
    srv = HTTPServer(("127.0.0.1", 0), fa.H)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    base = f"http://127.0.0.1:{srv.server_address[1]}"

    class NoRedirect(urllib.request.HTTPRedirectHandler):
        def redirect_request(self, *a, **k):
            return None
    op = urllib.request.build_opener(NoRedirect)

    def get(p):
        with urllib.request.urlopen(base + p) as r:
            return r.read().decode()

    def post(p, data):
        try:
            with op.open(urllib.request.Request(base + p, urllib.parse.urlencode(data).encode())) as r:
                return r.status, r.headers.get("Location")
        except urllib.error.HTTPError as e:
            return e.code, e.headers.get("Location")

    m = re.search(r"<option value='([0-9a-f]{12})'>SIMULATED-LOG00001.TXT", get("/wind"))
    check("log listed", bool(m))
    st, loc = post("/wind/process", {"id": m.group(1), "band": "160"})
    check("log read through the page", st == 303 and "<svg" in get(loc))
    post("/settings", {"crowd": "180", "max_angle": "20", "seeds": "2"})
    if with_rail:
        st, loc = post("/rail/run", {"ork": "wind-snooper.ork", "sim": "1", "crowd": "180", "max_angle": "20", "target": "landing"})
        res = get(loc) if st == 303 else ""
        check("rail angle through the page", "spectators" in res and "<svg" in res)
        files = re.findall(r"href='(/file/[^']+)'", res)
        check("result files download", len(files) == 3 and all(urllib.request.urlopen(base + f).status == 200 for f in files))
    for bad in ("/file/../settings.json", "/file/..%2f..%2fetc%2fpasswd"):
        try:
            urllib.request.urlopen(base + bad)
            check(f"refuses {bad}", False)
        except urllib.error.HTTPError as e:
            check(f"refuses {bad}", e.code == 404)
    srv.shutdown()


def main():
    tmp = tempfile.mkdtemp(prefix="windsnooper-test-")
    wind_csv = wind_test(tmp)
    ok_rail = rail_test(tmp, wind_csv)
    app_test(tmp, ok_rail)
    print("PASS" if not fails else f"FAIL: {', '.join(fails)}")
    sys.stdout.flush()
    os._exit(1 if fails else 0)  # do not wait on the Java VM's threads


if __name__ == "__main__":
    main()
