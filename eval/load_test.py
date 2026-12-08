"""Load test for the planner service: many planners watching the dashboard while a burst of events arrives.

    python eval/load_test.py --token <viewer or planner token> [--planners 40] [--events 20]
Needs the simulator (ALLOW_RESET=1) and the service running. Reports dashboard latency, how many replans the
burst caused (coalescing), replan time and errors."""
import argparse
import http.cookiejar
import json
import random
import threading
import time
import urllib.error
import urllib.request

ap = argparse.ArgumentParser()
ap.add_argument("--svc", default="http://127.0.0.1:8095")
ap.add_argument("--sim", default="http://127.0.0.1:8090")
ap.add_argument("--token", required=True)
ap.add_argument("--planners", type=int, default=40)
ap.add_argument("--events", type=int, default=20)
ap.add_argument("--seconds", type=float, default=25)
a = ap.parse_args()


def session():
    jar = http.cookiejar.CookieJar()
    op = urllib.request.build_opener(urllib.request.HTTPCookieProcessor(jar))
    req = urllib.request.Request(a.svc + "/api/login", data=json.dumps({"token": a.token}).encode(), headers={"Content-Type": "application/json"}, method="POST")
    try:
        op.open(req, timeout=10).read()
    except urllib.error.HTTPError as e:
        raise SystemExit(f"Login refused ({e.code}): check the token printed by service/app.py.")
    except (urllib.error.URLError, OSError):
        raise SystemExit(f"Cannot reach the planner service at {a.svc}. Start it first: py service\\app.py")
    return op


lat, errs, stop = [], [], threading.Event()


def planner(i):
    op = session()
    etag = None
    while not stop.is_set():
        t0 = time.perf_counter()
        try:
            req = urllib.request.Request(a.svc + "/api/state", headers={"If-None-Match": etag} if etag else {})
            with op.open(req, timeout=10) as r:
                r.read()
                etag = r.headers.get("ETag")
        except urllib.error.HTTPError as e:
            if e.code != 304:
                errs.append(e.code)
        except Exception as e:
            errs.append(type(e).__name__)
        lat.append((time.perf_counter() - t0) * 1000)
        time.sleep(random.uniform(0.3, 0.8))


def health():
    try:
        with urllib.request.urlopen(a.svc + "/api/health", timeout=10) as r:
            return json.load(r)
    except (urllib.error.URLError, OSError):
        raise SystemExit(f"Cannot reach the planner service at {a.svc}. Start it first: py service\\app.py")


h0 = health()
threads = [threading.Thread(target=planner, args=(i,), daemon=True) for i in range(a.planners)]
for t in threads:
    t.start()
time.sleep(2)
day = json.load(urllib.request.urlopen(a.sim + "/briefing"))["day"]
stations = ["S1", "S2", "S3", "S4", "S5", "S6"]
t_burst = time.time()
for k in range(a.events):
    if k % 2:
        e = {"type": "new_order", "order": {"id": f"LT{int(t_burst) % 10000}{k}", "product": random.choice(["SA700", "SB100", "CB800"]), "qty": 50, "due": day + 5},
             "message": {"text": f"Load test order {k}", "from": "test", "channel": "Email"}}
    else:
        s = random.choice(stations)
        e = {"type": "breakdown", "station": s, "loss": {str(day + 2): 30}, "message": {"text": f"{s} short stop 30 min on Day {day + 2} (load test)", "from": "test", "channel": "MES alert"}}
    req = urllib.request.Request(a.sim + "/inject", data=json.dumps(e).encode(), headers={"Content-Type": "application/json"}, method="POST")
    urllib.request.urlopen(req, timeout=10).read()
    time.sleep(0.25)
time.sleep(a.seconds)
stop.set()
h1 = health()
lat.sort()
res = dict(planners=a.planners, events=a.events, state_requests=len(lat), state_ms_p50=round(lat[len(lat) // 2], 1), state_ms_p95=round(lat[int(len(lat) * .95)], 1),
           state_ms_max=round(lat[-1], 1), errors=len(errs), replans_caused=h1["replans"] - h0["replans"], coalesced=h1["coalesced"] - h0["coalesced"],
           replan_ms_p50=h1["replan_ms_p50"], replan_ms_p95=h1["replan_ms_p95"], fallbacks=h1["fallbacks"] - h0["fallbacks"])
print(json.dumps(res, indent=1))
json.dump(res, open("eval/results/load_test.json", "w"), indent=1)
