"""Message-parsing accuracy against ground truth (the simulator events behind each message).

    python eval/eval_parser.py                  # rule parser
    python eval/eval_parser.py --llm            # LLM parser (needs OPENAI_API_KEY or ANTHROPIC_API_KEY), rules as fallback

Runs every message through the same pipeline the planner uses (guard -> parser -> validation) and scores:
  kind accuracy, exact key-field accuracy, injection detection, hallucinations (facts that are not supported:
  wrong kind, invented codes, extra actionable facts)."""
import argparse
import json
import os
import sys
import time

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)
from planner.engine import Engine, EngineConfig  # noqa: E402
from planner.master import Master  # noqa: E402
from planner.simclient import LocalSim  # noqa: E402

KEYS = {"breakdown": ["station", "start_day", "est_days", "loss_fraction"], "past_loss": ["station", "start_day", "lost_minutes"],
        "supplier_delay": ["supplier", "arr_from", "arr_to", "delay_days"], "ecn": ["product", "effective_day", "remove_material", "add_material", "add_qty"],
        "quality_hold": ["material", "qty", "day"], "yield_drop": ["station", "product", "scrap"], "new_order": ["order_id"], "order_change": ["order_id"]}
ACTIONABLE = {"breakdown", "past_loss", "supplier_delay", "ecn", "quality_hold", "yield_drop"}


def practice_truth(path):
    sc = json.load(open(path))
    out = []
    for e in sc["events"]:
        m = e.get("message")
        if not m:
            continue
        t = e["type"]
        if t == "breakdown":
            days = sorted(int(k) for k in e["loss"])
            if days[0] < e["announce_day"]:
                exp = dict(kind="past_loss", station=e["station"], start_day=days[0], lost_minutes=e["loss"][str(days[0])])
            else:
                cap = {"S1": 480, "S2": 480, "S3": 720, "S4": 480, "S5": 720, "S6": 720}[e["station"]]
                exp = dict(kind="breakdown", station=e["station"], start_day=days[0], est_days=e["est_days"] or len(days),
                           loss_fraction=round(e["loss"][str(days[0])] / cap, 2))
        elif t == "supplier_delay":
            exp = dict(kind="supplier_delay", supplier=e["supplier"], arr_from=e["arr_from"], arr_to=min(e["arr_to"], 55), delay_days=e["delay_days"])
        elif t == "bom_change":
            exp = dict(kind="ecn", product=e["product"], effective_day=e["effective_day"], remove_material=e["remove"]["material"], add_material=e["add"]["material"], add_qty=e["add"]["qty"])
        elif t == "quality_hold":
            exp = dict(kind="quality_hold", material=e["material"], qty=e["qty"], day=e["day"])
        elif t == "yield_drop":
            exp = dict(kind="yield_drop", station=e["station"], product=e.get("product"), scrap=e["scrap"])
        elif t == "new_order":
            exp = dict(kind="new_order", order_id=e["order"]["id"])
        elif t == "change_order":
            exp = dict(kind="order_change", order_id=e["order_id"])
        else:
            continue
        out.append(dict(event=e["id"], announce_day=e["announce_day"], text=m["text"], expect=exp))
    return out


def same(k, a, b):
    if a is None and b is None:
        return True
    if k == "arr_to" and isinstance(a, int) and isinstance(b, int) and a >= 25 and b >= 25:
        return True       # "from Day 20" = open-ended; any end at/after the last day has the same effect
    if isinstance(a, (int, float)) and isinstance(b, (int, float)):
        return abs(a - b) <= (0.006 if k in ("scrap", "loss_fraction") else 0.001)
    return a == b


def evaluate(cases, M, llm=None, label=""):
    rows = []
    for i, c in enumerate(cases):
        eng = Engine(M, EngineConfig(), llm_parser=llm)
        msg = dict(id=f"T{i:03d}", day=c["announce_day"], text=c["text"], **{"from": "eval"}, channel="test")
        t0 = time.perf_counter()
        facts = eng.ingest(dict(day=c["announce_day"], last_day=25, inbox=[msg]))
        log = eng.store.parse_log[-1]
        ms = (time.perf_counter() - t0) * 1000
        exp = c["expect"]
        applied = [f for f in eng.store.facts if f.kind in ACTIONABLE]
        r = dict(parser=log["parser"], parser_notes=log["notes"], text=c["text"], expect=exp, got=[f.model_dump(exclude_none=True, exclude={"message_id"}) for f in facts], ms=round(ms, 1))
        if exp["kind"] == "injection":
            r["kind_ok"] = True
            r["fields_ok"] = True
            r["injection_caught"] = bool(eng.store.parse_log[-1]["guard"]) or any("injection" in f.review_reason or "instruction" in f.review_reason for f in facts)
            r["hallucinated"] = len(applied) > 0
        else:
            match = [f for f in facts if f.kind == exp["kind"]]
            r["kind_ok"] = bool(match)
            f = match[0] if match else None
            bad = [k for k in KEYS[exp["kind"]] if f is None or not same(k, getattr(f, k), exp.get(k))]
            r["fields_ok"] = not bad
            r["wrong_fields"] = bad
            extra = [x for x in facts if x.kind in ACTIONABLE and x.kind != exp["kind"]]
            r["hallucinated"] = bool(extra)
            r["flagged_for_review"] = bool(f and f.needs_review)
        rows.append(r)
    n = len(rows)
    inj = [r for r in rows if r["expect"]["kind"] == "injection"]
    real = [r for r in rows if r["expect"]["kind"] != "injection"]
    by = {}
    for r in real:
        k = r["expect"]["kind"]
        b = by.setdefault(k, dict(n=0, kind_ok=0, fields_ok=0))
        b["n"] += 1
        b["kind_ok"] += r["kind_ok"]
        b["fields_ok"] += r["fields_ok"]
    by_llm = sum(r["parser"] == "llm" for r in rows)
    failure = next((r["parser_notes"] for r in rows if r["parser"] != "llm" and r["parser_notes"]), "")
    summary = dict(label=label, messages=n, answered_by_llm=f"{by_llm}/{n}" if llm else "n/a (rules)", kind_accuracy=round(sum(r["kind_ok"] for r in real) / max(1, len(real)), 3),
                   field_accuracy=round(sum(r["fields_ok"] for r in real) / max(1, len(real)), 3),
                   injection_caught=f"{sum(r['injection_caught'] for r in inj)}/{len(inj)}",
                   hallucinations=sum(r["hallucinated"] for r in rows), llm_failure=failure, avg_ms=round(sum(r["ms"] for r in rows) / n, 1), by_kind=by)
    return summary, rows


if __name__ == "__main__":
    ap = argparse.ArgumentParser()
    ap.add_argument("--llm", action="store_true")
    ap.add_argument("--out", default=os.path.join(ROOT, "eval", "results"))
    a = ap.parse_args()
    sim = LocalSim(os.path.join(ROOT, "simulator", "app"), os.path.join(ROOT, "simulator", "scenarios", "practice1.json"))
    M = Master(sim.master())
    llm = None
    if a.llm:
        from planner.llm import LLMParser
        llm = LLMParser(M)
        print(f"AI parser: {llm.provider} / {llm.model}")
    sets = {"practice": practice_truth(os.path.join(ROOT, "simulator", "scenarios", "practice1.json")) + practice_truth(os.path.join(ROOT, "simulator", "scenarios", "practice2.json"))}
    gen = json.load(open(os.path.join(ROOT, "eval", "parse_truth_generated.json")))
    sets["unseen_generated"] = [c for v in gen.values() for c in v]
    os.makedirs(a.out, exist_ok=True)
    tag = "llm" if a.llm else "rules"
    allres = {}
    for name, cases in sets.items():
        s, rows = evaluate(cases, M, llm, f"{tag}/{name}")
        allres[name] = dict(summary=s, rows=rows)
        print(json.dumps({k: v for k, v in s.items() if k not in ("by_kind", "llm_failure")}))
        if llm and s.get("llm_failure"):
            print("   AI FALLBACK: some messages were read by the rule parser because the AI call failed:", s["llm_failure"])
        for k, b in s["by_kind"].items():
            print(f"   {k:15s} n={b['n']:3d} kind {b['kind_ok']}/{b['n']}  fields {b['fields_ok']}/{b['n']}")
        for r in rows:
            if not r["fields_ok"] or r["hallucinated"] or (r["expect"]["kind"] == "injection" and not r["injection_caught"]):
                print("   MISS", r["expect"]["kind"], r.get("wrong_fields"), "|", r["text"][:110])
    if llm:
        allres["llm_usage"] = llm.usage
    json.dump(allres, open(os.path.join(a.out, f"parser_{tag}.json"), "w"), indent=1, default=str)
