"""Kenari planner service: the planning engine behind an authenticated web API and the planner dashboard.

Run:  SIM_URL=http://127.0.0.1:8090 python service/app.py          (dashboard on http://127.0.0.1:8095)

Design
  * one planning worker thread owns the engine (it is not thread-safe); requests only enqueue work
  * replan requests are coalesced: ten events arriving together cause one replan, not ten
  * every replan is versioned, so the dashboard can show before/after of any two versions
  * a watcher follows the simulator's event stream (and polls as a backup) and replans on new days and messages
  * plans are validated and dry-run before they are committed; if the engine fails, a fallback plan is produced
  * in the simulator's auto-clock mode, the latest plan is committed automatically shortly before the day ends,
    so the factory never runs idle (approval holds still apply)"""
from __future__ import annotations

import base64
import hashlib
import hmac
import json
import os
import queue
import secrets
import sys
import threading
import time
import traceback
import urllib.request
from collections import deque
from functools import wraps

from flask import Flask, Response, jsonify, request, send_from_directory

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)
from planner.engine import ApprovalPolicy, Engine, EngineConfig, validate_plan  # noqa: E402
from planner.fallback import fallback_plan  # noqa: E402
from planner.master import Master  # noqa: E402
from planner.simclient import HttpSim  # noqa: E402

SIM_URL = os.getenv("SIM_URL", "http://127.0.0.1:8090")
HISTORY_DIR = os.getenv("HISTORY_DIR", os.path.join(ROOT, "simulator", "history"))
SECRET = os.getenv("PLANNER_SECRET") or secrets.token_hex(32)
REPLAN_TIMEOUT_S = float(os.getenv("REPLAN_TIMEOUT_S", "20"))
SUBMIT_MARGIN_S = float(os.getenv("SUBMIT_MARGIN_S", "4"))
POLL_S = float(os.getenv("POLL_S", "3"))
DEBOUNCE_S = float(os.getenv("DEBOUNCE_S", "0.4"))     # gather a burst of events into one replan
APPROVAL_MODE = os.getenv("APPROVAL_MODE", "auto")         # auto | strict
LLM_MODEL = os.getenv("LLM_MODEL") or None              # default: claude-haiku-5-5 or gpt-6-luna, by provider

app = Flask(__name__, static_folder=os.path.join(os.path.dirname(__file__), "static"), static_url_path="/static")
app.config["MAX_CONTENT_LENGTH"] = 64 * 1024


# ------------------------------------------------------------------ users and sessions
def load_users():
    """PLANNER_USERS="name:role:token,..." (roles: viewer, planner, admin). Without it, demo tokens are generated
    once and written to service/.tokens (never logged in full, never committed)."""
    spec = os.getenv("PLANNER_USERS")
    users = {}
    if spec:
        for item in spec.split(","):
            name, role, tok = item.strip().split(":", 2)
            users[hashlib.sha256(tok.encode()).hexdigest()] = (name, role)
        return users
    path = os.path.join(os.path.dirname(__file__), ".tokens")
    if os.path.exists(path):
        data = json.load(open(path))
    else:
        data = {r: secrets.token_urlsafe(18) for r in ("admin", "planner", "viewer")}
        with open(path, "w") as f:
            json.dump(data, f, indent=1)
        os.chmod(path, 0o600)
    for role, tok in data.items():
        users[hashlib.sha256(tok.encode()).hexdigest()] = (f"demo-{role}", role)
    return users


USERS = load_users()
ROLE_RANK = {"viewer": 0, "planner": 1, "admin": 2}


def sign(payload: str) -> str:
    mac = hmac.new(SECRET.encode(), payload.encode(), hashlib.sha256).hexdigest()[:32]
    return base64.urlsafe_b64encode(f"{payload}|{mac}".encode()).decode()


def verify(cookie: str):
    try:
        raw = base64.urlsafe_b64decode(cookie.encode()).decode()
        payload, mac = raw.rsplit("|", 1)
        if not hmac.compare_digest(mac, hmac.new(SECRET.encode(), payload.encode(), hashlib.sha256).hexdigest()[:32]):
            return None
        name, role, exp = payload.split(":")
        if time.time() > float(exp):
            return None
        return dict(name=name, role=role)
    except Exception:
        return None


RATE = {}


def require(role="viewer"):
    def deco(fn):
        @wraps(fn)
        def wrapper(*a, **kw):
            user = verify(request.cookies.get("kp_session", ""))
            if not user:
                return jsonify(error="login required"), 401
            if ROLE_RANK[user["role"]] < ROLE_RANK[role]:
                return jsonify(error=f"needs role {role}"), 403
            if request.method == "POST":
                if request.headers.get("X-Requested-With") != "kenari":          # CSRF: custom header + SameSite cookie
                    return jsonify(error="bad request"), 400
                bucket = RATE.setdefault(user["name"], deque())
                now = time.time()
                while bucket and now - bucket[0] > 60:
                    bucket.popleft()
                if len(bucket) >= 40:
                    return jsonify(error="rate limit: 40 actions per minute"), 429
                bucket.append(now)
            request.user = user
            return fn(*a, **kw)
        return wrapper
    return deco


@app.after_request
def headers(resp):
    resp.headers["X-Content-Type-Options"] = "nosniff"
    if request.path == "/" or request.path.startswith("/static/"):
        resp.headers["Cache-Control"] = "no-cache"      # always pick up a new dashboard after git pull
    resp.headers["X-Frame-Options"] = "DENY"
    resp.headers["Referrer-Policy"] = "no-referrer"
    resp.headers["Content-Security-Policy"] = ("default-src 'self'; style-src 'self' 'unsafe-inline'; font-src 'self'; img-src 'self' data:; "
                                               "connect-src 'self'; frame-ancestors 'none'; base-uri 'none'; form-action 'self'")
    return resp


# ------------------------------------------------------------------ planner state
class Service:
    def __init__(self):
        self.sim = HttpSim(SIM_URL, timeout=10)
        self.lock = threading.RLock()          # protects versions/committed/cache (short holds only)
        self.engine_lock = threading.RLock()   # the engine is used by one thread at a time
        self.msg_snapshot = []
        self.engine = None
        self.M = None
        self.versions = []            # results for the current day, newest last
        self.committed = {}           # day -> dict(result, response, by, at)
        self.audit = deque(maxlen=500)
        self.events = deque(maxlen=200)
        self.metrics = dict(replans=0, replan_ms=deque(maxlen=200), queue_wait_ms=deque(maxlen=200), fallbacks=0, errors=0, coalesced=0, commits=0)
        self.jobs = queue.Queue()
        self.pending_reasons = []
        self.pending_since = None
        self.subscribers = []
        self.day = None
        self.final = None          # simulator's report once the run has finished
        self.reset_flag = False
        self.autopilot = os.getenv("AUTOPILOT", "0") == "1"
        self.sim_status = dict(ok=False, error="not connected yet")
        self.state_cache = (None, None)

    # ---- events to dashboards
    def publish(self, event, data):
        msg = f"event: {event}\ndata: {json.dumps(data, default=str)}\n\n"
        for q in list(self.subscribers):
            try:
                q.put_nowait(msg)
            except queue.Full:
                pass

    def log(self, who, action, detail=""):
        rec = dict(at=time.strftime("%H:%M:%S"), who=who, action=action, detail=str(detail)[:300], day=self.day)
        self.audit.appendleft(rec)
        self.publish("audit", rec)

    # ---- engine lifecycle
    def ensure_engine(self, b):
        if self.engine is None or self.reset_flag or (self.day is not None and b["day"] < self.day):
            self.M = Master(self.sim.master())
            llm = None
            from planner.llm import pick_provider
            if pick_provider():
                try:
                    from planner.llm import LLMParser
                    llm = LLMParser(self.M, model=LLM_MODEL, last_day=b.get("last_day", 25))
                except Exception as ex:
                    self.log("system", "llm disabled", ex)
            self.engine = Engine(self.M, EngineConfig(history_dir=HISTORY_DIR, approval=ApprovalPolicy(mode=APPROVAL_MODE)), llm_parser=llm)
            self.versions, self.committed = [], {}
            self.scenario = (self.sim.report() or {}).get("scenario")
            self.load_memory(b)
            self.reset_flag = False
            self.log("system", "engine started", f"LLM parser: {'on (' + llm.provider + ', ' + llm.model + ')' if llm else 'off (rule parser)'}")

    # ---- memory survives restarts (the simulator only shows each message on the day it arrives)
    MEM = os.path.join(os.path.dirname(__file__), "data", "memory.pkl")

    @staticmethod
    def run_fingerprint(b):
        """Identifies one moment of one simulator run: same day, same cost so far, same open orders."""
        return (b.get("day"), round(float(b.get("cost_so_far") or 0), 2), tuple(sorted(o["id"] for o in b.get("orders", []))))

    def save_memory(self, b):
        import pickle
        os.makedirs(os.path.dirname(self.MEM), exist_ok=True)
        tmp = self.MEM + ".tmp"
        with open(tmp, "wb") as f:
            pickle.dump(dict(scenario=self.scenario, day=self.day, fingerprint=self.run_fingerprint(b), store=self.engine.store,
                             approved=self.engine.approved, committed=self.committed), f)
        os.replace(tmp, self.MEM)

    def load_memory(self, b):
        """Restore memory only into the SAME simulator run (a planner restart in the middle of a day). Memory from
        another run of the same scenario (e.g. yesterday's rehearsal) must never leak into a fresh run."""
        import pickle
        if not os.path.exists(self.MEM) or self.reset_flag:
            return
        try:
            with open(self.MEM, "rb") as f:
                m = pickle.load(f)
            if m.get("scenario") == self.scenario and m.get("fingerprint") == self.run_fingerprint(b):
                self.engine.store, self.engine.approved = m["store"], m["approved"]
                self.committed = m.get("committed", {})
                self.log("system", "memory restored", f"{len(m['store'].messages)} messages, {len(m['store'].facts)} facts, same run, day {m['day']}")
            else:
                self.log("system", "memory from another run ignored",
                         f"saved at day {m.get('day')}; this run is at day {b.get('day')}. Messages from earlier days of this run, if any, are not known.")
        except Exception as ex:
            self.log("system", "memory not restored", ex)

    def request_replan(self, reason):
        with self.lock:
            self.pending_reasons.append(reason)
            if self.pending_since is None:
                self.pending_since = time.time()
                self.jobs.put("replan")
            else:
                self.metrics["coalesced"] += 1
        self.publish("job", dict(status="queued", reasons=self.pending_reasons[-5:]))

    def worker(self):
        while True:
            self.jobs.get()
            wait = DEBOUNCE_S - (time.time() - (self.pending_since or time.time()))
            if wait > 0:
                time.sleep(wait)
            with self.lock:
                reasons, since = self.pending_reasons, self.pending_since
                self.pending_reasons, self.pending_since = [], None
            self.metrics["queue_wait_ms"].append(round((time.time() - since) * 1000))
            try:
                self.replan(" + ".join(dict.fromkeys(reasons)) or "replan")
            except Exception as ex:
                self.metrics["errors"] += 1
                self.log("system", "replan error", f"{type(ex).__name__}: {ex}")
                traceback.print_exc()

    def replan(self, reason):
        self.publish("job", dict(status="running", reason=reason))
        b = self.sim.briefing()
        if "error" in b:
            raise RuntimeError(b["error"])
        if b.get("finished"):
            self.day = b["day"]
            if self.final is None:
                self.final = self.sim.report()
                self.log("system", "run finished", f"total cost RM {self.final.get('total_cost')}")
            self.publish("finished", self.final)
            return
        self.final = None
        with self.engine_lock:
            self.ensure_engine(b)
            if self.day != b["day"]:
                with self.lock:
                    self.versions = []
                self.day = b["day"]
            t0 = time.perf_counter()
            result, used_fallback = None, False
            box = {}

            def run():
                try:
                    box["res"] = self.engine.plan(b, reason=reason)
                except Exception as ex:
                    box["err"] = ex
            th = threading.Thread(target=run, daemon=True)
            th.start()
            th.join(REPLAN_TIMEOUT_S)
            if "res" in box:
                result = box["res"]
            else:
                err = box.get("err") or TimeoutError(f"engine took more than {REPLAN_TIMEOUT_S}s")
                used_fallback = True
                self.metrics["fallbacks"] += 1
                plan = fallback_plan(self.M, b)
                result = dict(day=b["day"], reason=reason + " (FALLBACK)", plan=plan, fallback=True, error=f"{type(err).__name__}: {err}",
                              views=self.versions[-1]["views"] if self.versions else None, approvals=[], candidates=[], purchases=[], expedites=[],
                              explanation=dict(headline=f"Fallback plan (engine problem: {type(err).__name__}). Review before committing.", lines=[]),
                              timing_ms=dict(total=round((time.perf_counter() - t0) * 1000)), diff=None, new_facts=[])
            ms = round((time.perf_counter() - t0) * 1000)
            self.metrics["replans"] += 1
            self.metrics["replan_ms"].append(ms)
            errs, _ = validate_plan(self.M, b, result["plan"])
            result["validation"] = dict(errors=errs)
            if not errs:
                dry = self.sim.submit(result["plan"], dry_run=True)
                cut = [r for r in dry.get("runs", []) if r.get("limited_by")]
                result["validation"].update(dry_run_warnings=dry.get("warnings", []), dry_run_cut=cut[:20], dry_run_ok="error" not in dry)
            result["created"] = time.strftime("%H:%M:%S")
            result["briefing_meta"] = dict(day=b["day"], last_day=b["last_day"], cost_so_far=b.get("cost_so_far"), clock=b.get("clock"),
                                           calendar=self.M.day_label(b["day"]), inbox=b.get("inbox", []))
            result["fallback"] = used_fallback
            snapshot = self.snapshot_messages()
            try:
                self.save_memory(b)
            except Exception as ex:
                self.log("system", "memory save failed", ex)
        with self.lock:
            result["version"] = len(self.versions) + 1
            self.versions.append(result)
            self.msg_snapshot = snapshot
            self.state_cache = (None, None)
        self.log("system", "replanned", f"v{result['version']} in {ms} ms: {reason}")
        self.publish("plan", dict(day=result["day"], version=result["version"], ms=ms, reason=reason, headline=result["explanation"]["headline"]))
        if self.autopilot and (result["validation"].get("errors") == []) and not any(a.get("held") for a in result.get("approvals", [])):
            clock = b.get("clock") or {}
            if clock.get("mode", "manual") == "manual":
                self.commit("autopilot")

    def snapshot_messages(self):
        out = []
        st = self.engine.store
        for k, m in sorted(st.messages.items(), key=lambda kv: (kv[1].get("day", 0), kv[0]), reverse=True)[:60]:
            facts = [f.model_dump(exclude_none=True) for f in st.facts + st.pending if f.message_id == m["id"]]
            log = next((l for l in st.parse_log if l["message_id"] == m["id"]), {})
            out.append(dict(id=m["id"], day=m.get("day"), sender=m.get("from") or m.get("from_"), channel=m.get("channel"), text=m.get("text"),
                            facts=facts, parser=log.get("parser"), guard=log.get("guard", []), ms=log.get("ms"),
                            pending=any(f.message_id == m["id"] for f in st.pending)))
        return out

    def commit(self, who):
        with self.lock:
            if not self.versions:
                return dict(error="no plan yet")
            res = self.versions[-1]
            if res["day"] in self.committed:
                return dict(error="already committed for this day")
            held = [a for a in res.get("approvals", []) if a.get("held")]
            b = self.sim.briefing()
            if b["day"] != res["day"]:
                return dict(error="simulator moved to another day; replanning", replan=True)
            errs, _ = validate_plan(self.M, b, res["plan"])
            if errs:
                return dict(error="plan failed validation", details=errs)
            out = self.sim.submit(res["plan"])
            if "error" in out:
                return dict(error=out["error"])
            self.committed[res["day"]] = dict(version=res["version"], by=who, at=time.strftime("%H:%M:%S"), response=out, held_items=len(held))
            with self.engine_lock:
                self.engine.history.append(res)
            self.metrics["commits"] += 1
        self.log(who, "committed plan", f"day {res['day']} v{res['version']} ({len(res['plan']['runs'])} runs, {len(res['plan']['purchases'])} purchases)")
        self.publish("committed", dict(day=res["day"], version=res["version"], by=who))
        if out.get("accepted"):        # auto-clock: stored, runs at end of day
            return dict(ok=True, stored=True, clock=out.get("clock"))
        self.request_replan("new day")
        return dict(ok=True, result=dict(cost_so_far=out.get("cost_so_far"), cut=[r for r in out.get("runs", []) if r.get("limited_by")][:20],
                                         arrivals=out.get("arrivals", []), holds=out.get("holds", [])))

    # ---- watchers
    def watch_stream(self):
        backoff = 1
        while True:
            try:
                with urllib.request.urlopen(SIM_URL.rstrip("/") + "/events/stream", timeout=60) as r:
                    backoff = 1
                    self.sim_status = dict(ok=True)
                    ev = None
                    for line in r:
                        line = line.decode().strip()
                        if line.startswith("event:"):
                            ev = line.split(":", 1)[1].strip()
                        elif line.startswith("data:") and ev:
                            data = json.loads(line.split(":", 1)[1] or "{}")
                            self.events.appendleft(dict(at=time.strftime("%H:%M:%S"), event=ev, data=data))
                            self.publish("sim", dict(event=ev, data=data))
                            if ev == "reset":
                                self.reset_flag = True
                            if ev in ("day_started", "event_injected", "reset"):
                                self.request_replan({"day_started": "new day", "event_injected": "new event", "reset": "scenario reset"}[ev])
                            if ev == "plan_missed":
                                self.log("system", "PLAN MISSED", data)
                            ev = None
            except Exception as ex:
                self.sim_status = dict(ok=False, error=f"{type(ex).__name__}: {ex}")
                time.sleep(backoff)
                backoff = min(backoff * 2, 15)

    def watch_poll(self):
        seen = None
        while True:
            time.sleep(POLL_S)
            try:
                b = self.sim.briefing()
                if "error" in b:
                    continue
                sig = (b["day"], tuple(m["id"] for m in b.get("inbox", [])), len(b["orders"]))
                if sig != seen:
                    if seen is not None or not self.versions:
                        self.request_replan("new day" if not seen or seen[0] != sig[0] else "new message")
                    seen = sig
                clock = b.get("clock") or {}
                if clock.get("mode") == "auto" and not clock.get("plan_submitted_today") and clock.get("seconds_left_in_day") is not None \
                        and clock["seconds_left_in_day"] <= SUBMIT_MARGIN_S and self.versions and self.versions[-1]["day"] == b["day"]:
                    r = self.commit("failsafe (day ending)")
                    self.log("system", "auto-commit before day end", r.get("error", "ok"))
            except Exception:
                pass


S = Service()


# ------------------------------------------------------------------ routes
@app.get("/")
def index():
    return send_from_directory(app.static_folder, "index.html")


@app.post("/api/login")
def login():
    body = request.get_json(silent=True) or {}
    tok = str(body.get("token", ""))[:200]
    u = USERS.get(hashlib.sha256(tok.encode()).hexdigest())
    if not u:
        time.sleep(0.5)
        return jsonify(error="invalid token"), 401
    resp = jsonify(ok=True, name=u[0], role=u[1])
    resp.set_cookie("kp_session", sign(f"{u[0]}:{u[1]}:{time.time() + 12 * 3600}"), httponly=True, samesite="Strict",
                    secure=os.getenv("COOKIE_SECURE", "0") == "1", max_age=12 * 3600)
    S.log(u[0], "login", u[1])
    return resp


@app.post("/api/logout")
def logout():
    resp = jsonify(ok=True)
    resp.delete_cookie("kp_session")
    return resp


@app.get("/api/me")
@require("viewer")
def me():
    return jsonify(request.user)


def _lite(res):
    if not res:
        return None
    return {k: v for k, v in res.items() if k not in ("views",)}


@app.get("/api/state")
@require("viewer")
def state():
    with S.lock:
        latest = S.versions[-1] if S.versions else None
        key = (S.day, len(S.versions), len(S.committed), id(S.msg_snapshot), S.final is not None)
        if S.state_cache[0] == key:
            body = S.state_cache[1]
        else:
            msgs = S.msg_snapshot
            body = json.dumps(dict(day=S.day, latest=latest, versions=[dict(version=v["version"], created=v["created"], reason=v["reason"],
                                                                                  ms=v["timing_ms"]["total"], fallback=v.get("fallback", False)) for v in S.versions],
                                   committed=S.committed.get(S.day), committed_days=sorted(S.committed), messages=msgs,
                                   autopilot=S.autopilot, approval_mode=APPROVAL_MODE, finished=S.final,
                                   llm=dict(on=bool(S.engine and S.engine.llm), model=S.engine.llm.model if S.engine and S.engine.llm else None, usage=S.engine.llm.usage if S.engine and S.engine.llm else None)),
                              default=str)
            S.state_cache = (key, body)
    etag = hashlib.md5(body.encode()).hexdigest()
    if request.headers.get("If-None-Match") == etag:
        return Response(status=304)
    return Response(body, mimetype="application/json", headers={"ETag": etag})


@app.get("/api/version/<int:v>")
@require("viewer")
def version(v):
    with S.lock:
        if not 1 <= v <= len(S.versions):
            return jsonify(error="no such version"), 404
        return Response(json.dumps(S.versions[v - 1], default=str), mimetype="application/json")


@app.post("/api/replan")
@require("planner")
def api_replan():
    S.log(request.user["name"], "requested replan")
    S.request_replan(f"manual replan by {request.user['name']}")
    return jsonify(ok=True)


@app.post("/api/commit")
@require("planner")
def api_commit():
    r = S.commit(request.user["name"])
    return jsonify(r), (200 if r.get("ok") else 409)


@app.post("/api/approve")
@require("planner")
def api_approve():
    body = request.get_json(silent=True) or {}
    aid, decision = str(body.get("id", ""))[:120], body.get("decision")
    if decision not in ("approve", "reject"):
        return jsonify(error="decision must be approve or reject"), 400
    with S.engine_lock:
        if not S.engine:
            return jsonify(error="no engine"), 409
        if aid.startswith("FACT-"):
            mid = aid.split("-")[1]
            S.engine.approve_fact(mid, decision == "approve")
        else:
            if decision == "approve":
                S.engine.approved.add(aid)
            else:
                S.engine.approved.discard(aid)
    S.log(request.user["name"], f"{decision}d", aid)
    S.request_replan(f"{decision} {aid}")
    return jsonify(ok=True)


@app.post("/api/autopilot")
@require("planner")
def api_autopilot():
    S.autopilot = bool((request.get_json(silent=True) or {}).get("on"))
    S.log(request.user["name"], "autopilot", "on" if S.autopilot else "off")
    if S.autopilot:
        S.request_replan("autopilot on")
    return jsonify(ok=True, autopilot=S.autopilot)


@app.get("/api/report")
@require("viewer")
def api_report():
    return jsonify(S.sim.report())


@app.get("/api/audit")
@require("viewer")
def api_audit():
    return jsonify(list(S.audit))


@app.get("/api/health")
def health():
    ms = sorted(S.metrics["replan_ms"]) or [0]
    return jsonify(ok=True, sim=S.sim_status, day=S.day, queue=S.jobs.qsize(), replans=S.metrics["replans"],
                   replan_ms_p50=ms[len(ms) // 2], replan_ms_p95=ms[int(len(ms) * 0.95) - 1 if len(ms) > 1 else 0],
                   fallbacks=S.metrics["fallbacks"], errors=S.metrics["errors"], coalesced=S.metrics["coalesced"], subscribers=len(S.subscribers))


@app.get("/api/stream")
@require("viewer")
def api_stream():
    q = queue.Queue(maxsize=100)
    S.subscribers.append(q)

    def gen():
        try:
            yield "event: hello\ndata: {}\n\n"
            while True:
                try:
                    yield q.get(timeout=15)
                except queue.Empty:
                    yield ": keepalive\n\n"
        finally:
            if q in S.subscribers:
                S.subscribers.remove(q)
    return Response(gen(), mimetype="text/event-stream", headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"})


def start_background():
    for target in (S.worker, S.watch_stream, S.watch_poll):
        threading.Thread(target=target, daemon=True).start()


if __name__ == "__main__":
    start_background()
    if not os.getenv("PLANNER_USERS"):
        toks = json.load(open(os.path.join(os.path.dirname(__file__), ".tokens")))
        print("Demo login tokens (also in service/.tokens):")
        for r, t in toks.items():
            print(f"  {r:8s} {t}")
    app.run(host=os.getenv("HOST", "127.0.0.1"), port=int(os.getenv("PORT", "8095")), threaded=True)
