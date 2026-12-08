"""Scenario evaluation: baseline vs planner (and ablations) on practice and generated scenarios.

    python eval/run_eval.py                 -> eval/results/scenarios.json + printed table"""
import json
import os
import sys
import time

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)
from planner import mrp  # noqa: E402
from planner.engine import Engine, EngineConfig, validate_plan  # noqa: E402
from planner.fallback import fallback_plan  # noqa: E402
from planner.master import Master  # noqa: E402
from planner.simclient import LocalSim  # noqa: E402

HIST = os.path.join(ROOT, "simulator", "history")
SCEN = ["practice1", "practice2", "gen11", "gen23", "gen37", "gen41", "gen59"]


def play(name, mode):
    sim = LocalSim(os.path.join(ROOT, "simulator", "app"), os.path.join(ROOT, "simulator", "scenarios", name + ".json"))
    M = Master(sim.master())
    eng = Engine(M, EngineConfig(history_dir=HIST)) if mode != "baseline" else None
    if mode == "no_messages":
        eng.ingest = lambda b: []
    saved = dict(mrp.PLAN_SLIP_PCTL)
    if mode == "no_reliability":
        mrp.PLAN_SLIP_PCTL.clear()
    times, invalid = [], 0
    try:
        while True:
            b = sim.briefing()
            if b["finished"]:
                break
            t0 = time.perf_counter()
            plan = fallback_plan(M, b) if mode == "baseline" else eng.plan(b)["plan"]
            times.append((time.perf_counter() - t0) * 1000)
            errs, _ = validate_plan(M, b, plan)
            invalid += bool(errs)
            sim.submit(plan)
    finally:
        mrp.PLAN_SLIP_PCTL.clear()
        mrp.PLAN_SLIP_PCTL.update(saved)
    rep = sim.report()
    late = []
    for o in sim.sim.orders.values():
        if o["cancelled"]:
            continue
        cd = o["complete_day"]
        d = (cd - o["due"]) if cd else max(0, sim.sim.days - o["due"] + 1)
        if d > 0:
            late.append(dict(order=o["id"], product=o["product"], qty=o["qty"], due=o["due"], done=cd, days=d, penalty=o["penalty"] * d, rush=o.get("rush", False)))
    late.sort(key=lambda x: -x["penalty"])
    return dict(scenario=name, mode=mode, total=rep["total_cost"], cost=rep["cost"], kpi=rep["kpi"], invalid_plans=invalid,
                replan_ms_avg=round(sum(times) / len(times)), replan_ms_max=round(max(times)), top_late=late[:8],
                facts=len(eng.store.facts) if eng else None, pending=len(eng.store.pending) if eng else None)


if __name__ == "__main__":
    modes = sys.argv[1:] or ["baseline", "planner", "no_messages"]
    out = []
    for s in SCEN:
        for m in modes:
            r = play(s, m)
            out.append(r)
            k = r["kpi"]
            print(f"{s:10s} {m:15s} RM {r['total']:>10,.0f}  late {r['cost']['late_penalty']:>9,.0f}  exp {r['cost']['expedite']:>7,.0f}  ot {r['cost']['overtime']:>6,.0f}  "
                  f"hold {r['cost']['holding']:>6,.0f}  obs {r['cost']['obsolete']:>6,.0f}  waste {r['cost']['waste']:>5,.0f}  on-time {k['on_time_pct']:5.1f}%  short {k['shortage_events']:3d}  "
                  f"ms {r['replan_ms_avg']}/{r['replan_ms_max']}  invalid {r['invalid_plans']}", flush=True)
    os.makedirs(os.path.join(ROOT, "eval", "results"), exist_ok=True)
    json.dump(out, open(os.path.join(ROOT, "eval", "results", "scenarios.json"), "w"), indent=1)
