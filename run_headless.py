"""Run the planner over a whole scenario without the UI.
    python run_headless.py --scenario simulator/scenarios/practice1.json            (in-process, fast)
    python run_headless.py --url http://127.0.0.1:8090                             (against the real API)"""
import argparse
import json
import os
import time

from planner.engine import Engine, EngineConfig, validate_plan
from planner.master import Master
from planner.simclient import HttpSim, LocalSim

HERE = os.path.dirname(os.path.abspath(__file__))


def run(sim, history_dir, verbose=False, llm=None, on_day=None):
    M = Master(sim.master())
    if llm == "auto":                      # the AI parser for whichever key is set (OPENAI_API_KEY or ANTHROPIC_API_KEY)
        from planner.llm import LLMParser
        llm = LLMParser(M)
        print(f"AI parser: {llm.provider} / {llm.model}")
    eng = Engine(M, EngineConfig(history_dir=history_dir), llm_parser=llm)
    times, log = [], []
    while True:
        b = sim.briefing()
        if b.get("finished"):
            break
        res = eng.plan(b)
        errs, _ = validate_plan(M, b, res["plan"])
        if errs:
            raise SystemExit(f"invalid plan on day {b['day']}: {errs}")
        times.append(res["timing_ms"]["total"])
        out = sim.submit(res["plan"])
        cut = [r for r in out.get("runs", []) if r.get("limited_by")]
        log.append(dict(day=b["day"], cost=out.get("cost_so_far"), runs=len(res["plan"]["runs"]), cut=len(cut), ot=res["plan"]["overtime"],
                        buys=len(res["plan"]["purchases"]), exp=[p["material"] for p in res["plan"]["purchases"] if p["expedite"]],
                        policy=res["policy"]["rule"] + "/" + res["policy"]["ot_mode"], late=res["views"]["kpi"]["late"]))
        if verbose:
            print(log[-1], [(r["order"], r["station"], r["requested"], r["done"], r["limited_by"]) for r in cut][:5])
        if on_day:
            on_day(b, res, out)
    rep = sim.report()
    return rep, dict(replan_ms_avg=round(sum(times) / len(times)), replan_ms_max=max(times), days=log), eng


if __name__ == "__main__":
    ap = argparse.ArgumentParser()
    ap.add_argument("--scenario")
    ap.add_argument("--url")
    ap.add_argument("-v", action="store_true")
    ap.add_argument("--llm", action="store_true", help="read messages with the AI parser (needs an API key)")
    a = ap.parse_args()
    sim = HttpSim(a.url) if a.url else LocalSim(os.path.join(HERE, "simulator", "app"), a.scenario)
    t = time.time()
    rep, stats, eng = run(sim, os.path.join(HERE, "simulator", "history"), a.v, llm="auto" if a.llm else None)
    print(json.dumps(rep, indent=1))
    print("replan ms avg/max:", stats["replan_ms_avg"], stats["replan_ms_max"], "wall s:", round(time.time() - t, 1))
    if a.llm:
        logs = eng.store.parse_log
        by_llm = sum(l["parser"] == "llm" for l in logs)
        print(f"messages answered by the AI: {by_llm} of {len(logs)}")
        fail = next((l["notes"] for l in logs if l["parser"] != "llm"), None)
        if fail:
            print("AI FALLBACK (rule parser used):", fail)
        print("facts read:")
        for f in eng.store.facts:
            if f.kind not in ("info", "new_order", "order_change"):
                print(f"  {f.kind:15s} conf={f.confidence:6s} {f.summary[:110]}")
