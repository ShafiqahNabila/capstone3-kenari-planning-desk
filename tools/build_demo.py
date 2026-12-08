"""Build a self-contained snapshot of the dashboard (one HTML file, no server needed) from a running service.

    python tools/build_demo.py --token <viewer token> [--out demo/kenari-planning-desk-demo.html]"""
import argparse
import base64
import http.cookiejar
import json
import os
import re
import urllib.request

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
ap = argparse.ArgumentParser()
ap.add_argument("--svc", default="http://localhost:8095")
ap.add_argument("--token", required=True)
ap.add_argument("--out", default=os.path.join(ROOT, "demo", "kenari-planning-desk-demo.html"))
a = ap.parse_args()
jar = http.cookiejar.CookieJar()
op = urllib.request.build_opener(urllib.request.HTTPCookieProcessor(jar))
op.open(urllib.request.Request(a.svc + "/api/login", data=json.dumps({"token": a.token}).encode(), headers={"Content-Type": "application/json"}, method="POST")).read()
get = lambda p: json.load(op.open(a.svc + p))
state = get("/api/state")
versions = {str(v["version"]): get(f"/api/version/{v['version']}") for v in state["versions"]}
audit = get("/api/audit")
for v in versions.values():                       # keep the file small
    v.get("briefing_meta", {}).pop("inbox", None)
state["latest"] = versions[str(state["latest"]["version"])]
data = json.dumps(dict(state=state, versions=versions, audit=audit), separators=(",", ":"), default=str).replace("</", "<\\/")
static = os.path.join(ROOT, "service", "static")
css = open(os.path.join(static, "styles.css")).read()


def embed(m):
    p = os.path.join(static, m.group(1))
    return 'url("data:font/woff2;base64,' + base64.b64encode(open(p, "rb").read()).decode() + '")'


css = re.sub(r'url\("(fonts/[^"]+)"\)', embed, css)
js = open(os.path.join(static, "app.js")).read().replace("</", "<\\/")
html = f"""<!DOCTYPE html>
<html lang="en"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width, initial-scale=1">
<title>Kenari Planning Desk (snapshot)</title><meta name="claude:search" content="A saved snapshot of a factory planning dashboard for a fictional electronics maker. It shows a six-station production line strip with status lights, a job order queue with progress through stations, material needs with projected stock, a capacity calendar, decisions waiting for approval and before-and-after plan comparisons. Read-only, green and gold on light grey."><style>{css}</style></head>
<body><div id="app"></div>
<script>window.DEMO_DATA = {data};</script>
<script>{js}</script></body></html>"""
os.makedirs(os.path.dirname(a.out), exist_ok=True)
open(a.out, "w").write(html)
print(a.out, round(len(html) / 1024), "KB")
