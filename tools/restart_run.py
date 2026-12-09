"""Restart the simulator's run at Day 1 (practice mode, ALLOW_RESET=1), for example once the planner is up and
watching, so that in timed mode no day ends before the planner has a plan.

    python tools/restart_run.py [--scenario practice1.json]"""
import argparse
import json
import urllib.error
import urllib.request

ap = argparse.ArgumentParser()
ap.add_argument("--sim", default="http://127.0.0.1:8090")
ap.add_argument("--svc", default="http://127.0.0.1:8095")
ap.add_argument("--scenario", default="practice1.json")
a = ap.parse_args()

try:
    urllib.request.urlopen(a.svc + "/api/health", timeout=5).read()
except (urllib.error.URLError, OSError):
    raise SystemExit("Start the planner first (py service\\app.py), then run this again.")
try:
    req = urllib.request.Request(a.sim + "/reset", data=json.dumps({"scenario": a.scenario}).encode(),
                                 headers={"Content-Type": "application/json"}, method="POST")
    out = json.load(urllib.request.urlopen(req, timeout=10))
except urllib.error.HTTPError as e:
    raise SystemExit(f"The simulator refused the reset ({e.code}). Start it with ALLOW_RESET=1 (practice mode).")
except (urllib.error.URLError, OSError):
    raise SystemExit("Cannot reach the simulator. Start it first: py simulator\\app\\server.py")
clock = json.load(urllib.request.urlopen(a.sim + "/clock", timeout=5))
print(f"Restarted {out.get('scenario', a.scenario)} at Day 1.",
      f"Timed mode: {clock['day_seconds']:.0f} s per day." if clock.get("mode") == "auto" else "Manual mode: commit each day yourself.")
print("The planner replans within a few seconds; watch http://localhost:8095")
