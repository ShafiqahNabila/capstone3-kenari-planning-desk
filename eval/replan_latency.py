"""Time from a mid-day message arriving at the simulator to the re-optimised plan being published to dashboards.

    python eval/replan_latency.py --token <token> [--n 8]"""
import argparse
import http.cookiejar
import json
import random
import threading
import time
import urllib.error
import urllib.request

ap = argparse.ArgumentParser()
ap.add_argument("--svc", default="http://localhost:8095")
ap.add_argument("--sim", default="http://localhost:8090")
ap.add_argument("--token", required=True)
ap.add_argument("--n", type=int, default=8)
a = ap.parse_args()

def _login_or_explain(opener, url, token):
    try:
        opener.open(urllib.request.Request(url + "/api/login", data=json.dumps({"token": token}).encode(),
                                           headers={"Content-Type": "application/json"}, method="POST"), timeout=10).read()
    except urllib.error.HTTPError as e:
        raise SystemExit(f"Login refused ({e.code}): check the token printed by service/app.py.")
    except (urllib.error.URLError, OSError):
        raise SystemExit(f"Cannot reach the planner service at {url}. Start it first: py service\\app.py "
                         f"(and the simulator: py simulator\\app\\server.py).")
jar = http.cookiejar.CookieJar()
op = urllib.request.build_opener(urllib.request.HTTPCookieProcessor(jar))
_login_or_explain(op, a.svc, a.token)
plans = []


def listen():
    with op.open(a.svc + "/api/stream", timeout=120) as r:
        ev = None
        for line in r:
            line = line.decode().strip()
            if line.startswith("event:"):
                ev = line[6:].strip()
            elif line.startswith("data:") and ev == "plan":
                plans.append((time.time(), json.loads(line[5:])))


threading.Thread(target=listen, daemon=True).start()
time.sleep(1.5)
day = json.load(urllib.request.urlopen(a.sim + "/briefing"))["day"]
lat = []
for k in range(a.n):
    s = random.choice(["S1", "S2", "S3", "S4", "S5", "S6"])
    before = len(plans)
    t0 = time.time()
    e = {"type": "breakdown", "station": s, "loss": {str(day + 1): 240}, "message": {"text": f"{s} half day down tomorrow, about 4 hours (latency test {k})", "from": "test", "channel": "MES alert"}}
    urllib.request.urlopen(urllib.request.Request(a.sim + "/inject", data=json.dumps(e).encode(), headers={"Content-Type": "application/json"}, method="POST")).read()
    while len(plans) == before and time.time() - t0 < 15:
        time.sleep(0.01)
    lat.append(round((plans[-1][0] - t0) * 1000) if len(plans) > before else None)
    time.sleep(2.5)
ok = sorted(x for x in lat if x is not None)
res = dict(samples=lat, p50_ms=ok[len(ok) // 2], max_ms=ok[-1], target_ms=2000, met=all(x is not None and x <= 2000 for x in lat))
print(json.dumps(res))
json.dump(res, open("eval/results/replan_latency.json", "w"), indent=1)
