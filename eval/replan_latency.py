"""Time from a mid-day message arriving at the simulator to the re-optimised plan being published to dashboards.

    python eval/replan_latency.py --token <token> [--n 8]
Each sample injects a message with a unique marker and times the first published plan whose briefing contains it,
so follow-up replans (from the 3 s inbox poll) are never counted."""
import argparse
import http.cookiejar
import json
import random
import statistics
import threading
import time
import urllib.error
import urllib.request

ap = argparse.ArgumentParser()
ap.add_argument("--svc", default="http://127.0.0.1:8095")
ap.add_argument("--sim", default="http://127.0.0.1:8090")
ap.add_argument("--token", required=True)
ap.add_argument("--n", type=int, default=8)
ap.add_argument("--target-ms", type=int, default=0, help="default: 5000 with the AI parser on, 2000 without")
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
state = json.load(op.open(a.svc + "/api/state"))
llm = (state.get("llm") or {})
target = a.target_ms or (5000 if llm.get("on") else 2000)      # targets stated in docs/EVALUATION.md
day = json.load(urllib.request.urlopen(a.sim + "/briefing"))["day"]


def plan_has(version, marker):
    try:
        v = json.load(op.open(f"{a.svc}/api/version/{version}"))
    except Exception:
        return False
    return any(marker in (m.get("text") or "") for m in (v.get("briefing_meta") or {}).get("inbox", []))


lat = []
for k in range(a.n):
    s = random.choice(["S1", "S2", "S3", "S4", "S5", "S6"])
    marker = f"latency test {k}-{random.randrange(10**6)}"
    seen = len(plans)
    t0 = time.time()
    e = {"type": "breakdown", "station": s, "loss": {str(day + 1): 240},
         "message": {"text": f"{s} half day down tomorrow, about 4 hours ({marker})", "from": "test", "channel": "MES alert"}}
    urllib.request.urlopen(urllib.request.Request(a.sim + "/inject", data=json.dumps(e).encode(), headers={"Content-Type": "application/json"}, method="POST")).read()
    hit = None
    while hit is None and time.time() - t0 < 20:
        while seen < len(plans) and hit is None:       # count only the first plan whose briefing holds THIS message
            at, ev = plans[seen]
            seen += 1
            if plan_has(ev.get("version"), marker):
                hit = round((at - t0) * 1000)
        time.sleep(0.01)
    lat.append(hit)
    time.sleep(4)                                       # let follow-up replans (3 s inbox poll) finish before the next sample
ok = sorted(x for x in lat if x is not None)
res = dict(ai_parser=llm.get("model") if llm.get("on") else "off (rule parser)", samples=lat,
           p50_ms=round(statistics.median(ok)) if ok else None, max_ms=ok[-1] if ok else None, target_ms=target,
           met=bool(ok) and len(ok) == len(lat) and ok[-1] <= target)
print(json.dumps(res))
json.dump(res, open("eval/results/replan_latency.json", "w"), indent=1)
