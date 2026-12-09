"""The daily planning engine. One call = one (re-)plan for the current simulator day.

    briefing + new messages
      -> parse (LLM with rule fallback, guard, validation)        [AI + code]
      -> beliefs (capacity calendar, real PO arrivals, ECNs ...)   [code]
      -> purchases (MRP + expedite test by rollout)                [code]
      -> production (choose rule/overtime by rollout)              [code]
      -> projections, explanation, approval flags, diff            [code numbers, optional AI wording]
"""
from __future__ import annotations

import copy
import time
from dataclasses import dataclass, field

from . import mrp, world
from .facts import Fact, normalise_fact, validate_fact
from .guard import screen
from .model import RULE_TEXT, RULES, Policy, apply_arrivals, capacity, remaining_days, rollout
from .parse_rules import parse_message

CANDIDATE_RULES = ("EDD", "OVERDUE", "SLACK", "ATC")
CANDIDATE_OT = ("none", "urgent")


@dataclass
class ApprovalPolicy:
    expedite_premium_rm: float = 1000.0
    overtime_total_min: int = 240
    purchase_value_rm: float = 60000.0
    late_penalty_flag_rm: float = 1000.0
    mode: str = "auto"         # auto: apply within policy and log | strict: hold anything above limits until approved


@dataclass
class EngineConfig:
    history_dir: str = ""
    horizon_days: int = 25
    approval: ApprovalPolicy = field(default_factory=ApprovalPolicy)
    ot_when_down: bool = False


class Engine:
    def __init__(self, master, config: EngineConfig | None = None, llm_parser=None):
        self.M = master
        self.cfg = config or EngineConfig()
        self.store = world.WorldStore()
        self.llm = llm_parser
        self.forecast, self.reliability = mrp.load_history(self.cfg.history_dir) if self.cfg.history_dir else ({}, {})
        self.last_result = None
        self.history = []          # results of committed plans (for "what changed")
        self.approved = set()      # approval ids granted by a human

    # ------------------------------------------------------------------ messages
    def ingest(self, b):
        today = b["day"]
        new = []
        for msg in b.get("inbox", []):
            mid = msg["id"]
            key = f"{msg.get('day', today)}:{mid}"
            if self.store.known(key):
                continue
            msg = dict(msg, day=msg.get("day", today))
            self.store.messages[key] = msg
            t0 = time.perf_counter()
            flags = screen(msg.get("text", ""))
            facts, parser, notes = None, "rules", ""
            if self.llm is not None:
                try:
                    facts, notes = self.llm.parse(msg, today)
                    parser = "llm"
                except Exception as ex:          # timeout, invalid JSON after retries, provider down
                    notes = f"LLM failed ({type(ex).__name__}: {str(ex)[:120]}); used rule parser"
                    facts = None
            rule_facts = parse_message(msg, self.M, today)
            if facts is None:
                facts = rule_facts
            elif parser == "llm":
                facts = self._cross_check(facts, rule_facts)
            for f in facts:
                f.message_id = mid
                if f.kind == "supplier_delay":
                    f.start_day = msg["day"]
                normalise_fact(f, self.M)
                errs = validate_fact(f, self.M, today, b["last_day"])
                if flags:
                    f.needs_review = True
                    f.review_reason = "possible prompt injection: " + "; ".join(flags)
                if errs and f.kind not in ("info", "new_order", "order_change"):
                    f.needs_review = True
                    f.review_reason = (f.review_reason + "; " if f.review_reason else "") + "invalid: " + "; ".join(errs)
                if f.needs_review and (flags or errs):
                    self.store.pending.append(f)
                elif f.needs_review and f.kind in ("breakdown", "supplier_delay", "ecn", "quality_hold", "yield_drop"):
                    # usable but uncertain: apply (pessimistic default) and ask a human to confirm
                    self.store.facts.append(f)
                    self.store.pending.append(f)
                else:
                    self.store.facts.append(f)
                new.append(f)
            self.store.parse_log.append(dict(message_id=mid, day=msg["day"], parser=parser, ms=round((time.perf_counter() - t0) * 1000, 1),
                                             guard=flags, notes=notes, facts=[f.kind for f in facts]))
        return new

    def _cross_check(self, llm_facts, rule_facts):
        """If the rule parser found the same kind of fact with different key numbers, flag the LLM fact for review."""
        keys = {"breakdown": ("station", "start_day", "est_days", "loss_fraction"), "supplier_delay": ("supplier", "arr_from", "arr_to", "delay_days"),
                "ecn": ("product", "effective_day", "remove_material", "add_material", "add_qty"), "quality_hold": ("material", "qty", "day"),
                "yield_drop": ("station", "product", "scrap")}
        for f in llm_facts:
            same = [r for r in rule_facts if r.kind == f.kind]
            if f.kind in keys and same:
                r = same[0]
                diffs = [k for k in keys[f.kind] if getattr(r, k) is not None and getattr(f, k) is not None and getattr(r, k) != getattr(f, k)]
                if diffs:
                    f.confidence = "medium" if f.confidence == "high" else f.confidence
                    f.review_reason = (f.review_reason + "; " if f.review_reason else "") + f"rule parser disagrees on {', '.join(diffs)}"
        return llm_facts

    def approve_fact(self, message_id, accept=True):
        keep = []
        for f in self.store.pending:
            if f.message_id == message_id:
                if accept and f not in self.store.facts:
                    self.store.facts.append(f)
                elif not accept:
                    if f in self.store.facts:
                        self.store.facts.remove(f)
                    self.store.rejected.append(f)
            else:
                keep.append(f)
        self.store.pending = keep

    # ------------------------------------------------------------------ planning
    def boosts(self, B, st):
        out = set()
        for e in B.ecns:
            if e.get("remove") and e["remove"] != e["add"] and e["effective_day"] > st.day and st.stock.get(e["remove"], 0) > 0:
                bom = {m: s for m, _, s in self.M.products[e["product"]]["bom"]}
                out.add((e["product"], bom.get(e["remove"], e["station"]), e["effective_day"]))
        return frozenset(out)

    def plan(self, b, reason="daily plan"):
        t0 = time.perf_counter()
        M = self.M
        today, last_day = b["day"], b["last_day"]
        new_facts = self.ingest(b)
        t_parse = time.perf_counter()
        B, st, extra = world.build(M, self.store, b, slip_of=lambda sup: mrp.plan_slip(self.reliability, sup))
        horizon = min(last_day, today + self.cfg.horizon_days)
        boost = self.boosts(B, st)

        # 1) normal purchases (requirement timing uses a default policy)
        base_pol = Policy("EDD", "urgent", boost, self.cfg.ot_when_down)
        normal, exp_cands, projections = mrp.plan_purchases(M, B, st, base_pol, last_day, self.forecast, self.reliability)
        self._add_arrivals(B, normal)
        # 2) best production rule given those purchases, 3) expedites tested under that rule
        pol0 = self._choose_rule(B, st, boost, horizon)[0][4]
        for p in normal:
            B.arrivals[p["arrival_day"]][p["material"]] -= p["qty"]
        expedites = mrp.evaluate_expedites(M, B, st, pol0, last_day, exp_cands, normal)
        approvals = []
        purchases = list(normal)
        for e in expedites:
            if e.get("rejected"):
                continue
            aid = f"D{today}-EXP-{e['material']}"
            if e["premium"] > self.cfg.approval.expedite_premium_rm:
                approvals.append(dict(id=aid, kind="expedite", title=f"Expedite {e['qty']} {e['material']} (RM {e['premium']:,.0f} premium)",
                                      detail=e["reason"], amount=e["premium"], held=self.cfg.approval.mode == "strict" and aid not in self.approved))
                if self.cfg.approval.mode == "strict" and aid not in self.approved:
                    continue
            purchases.append(e)
        self._add_arrivals(B, purchases)
        for p in purchases:
            if p["value"] > self.cfg.approval.purchase_value_rm:
                approvals.append(dict(id=f"D{today}-BUY-{p['material']}", kind="purchase", title=f"Large purchase: {p['qty']} {p['material']} (RM {p['value']:,.0f})",
                                      detail=p["reason"], amount=p["value"], held=False))
        t_mrp = time.perf_counter()

        # production: compare rules x overtime modes x ECN pre-build by rolling each forward
        cands = self._choose_rule(B, st, boost, horizon)
        best = cands[0]
        pol = best[4]
        # today's overtime, station by station: keep an extra hour only if the projected saving beats its cost
        s_today = st.copy()
        apply_arrivals(B, s_today)
        from .model import allocate
        ot = {s: v for s, v in best[5].first_day["ot"].items() if v > 0}
        runs, _, _ = allocate(M, B, s_today, pol, ot)
        best_cost = rollout(M, B, st, pol, horizon, today_override=(runs, ot)).cost
        ot_trials = []
        for _ in range(2):
            improved = False
            for s in M.stations:
                if not self.cfg.ot_when_down and capacity(M, B, s, today) == 0:
                    continue
                for step in (60, 120):
                    trial = dict(ot)
                    trial[s] = min(M.ot_max, trial.get(s, 0) + step)
                    if trial[s] == ot.get(s, 0):
                        continue
                    t_runs, _, _ = allocate(M, B, s_today, pol, trial)
                    c = rollout(M, B, st, pol, horizon, today_override=(t_runs, trial)).cost
                    ot_trials.append(dict(station=s, minutes=trial[s], cost=round(c)))
                    if c < best_cost - 1:
                        best_cost, ot, runs, improved = c, trial, t_runs, True
            if not improved:
                break
        for s in list(ot):
            if ot[s] > 0:
                trial = {k: v for k, v in ot.items() if k != s}
                t_runs, _, _ = allocate(M, B, s_today, pol, trial)
                c = rollout(M, B, st, pol, horizon, today_override=(t_runs, trial)).cost
                if c <= best_cost + 1:
                    best_cost, ot, runs = c, trial, t_runs
        ot = {s: v for s, v in ot.items() if v > 0}
        t_opt = time.perf_counter()

        # projection to the end for the screens
        proj = rollout(M, B, st, pol, last_day, record=True)
        if sum(ot.values()) > self.cfg.approval.overtime_total_min:
            approvals.append(dict(id=f"D{today}-OT", kind="overtime", title=f"Overtime {sum(ot.values())} min across {len(ot)} station(s) (RM {sum(ot.values()) * M.ot_cost:,.0f})",
                                  detail="; ".join(f"{s} +{v} min" for s, v in ot.items()), amount=sum(ot.values()) * M.ot_cost, held=False))
        risk = self._diagnose(B, st, pol, proj, last_day)
        others = []
        for oid, r in sorted(risk.items(), key=lambda kv: -st.orders[kv[0]]["penalty"] * kv[1]["late_days"]):
            o = st.orders[oid]
            if not r["late_days"]:
                continue
            if o["penalty"] >= self.cfg.approval.late_penalty_flag_rm or o["rush"]:
                approvals.append(dict(id=f"D{today}-LATE-{oid}", kind="customer", title=f"Rush order {oid} ({o['qty']} x {o['product']}) will be {r['late_days']} day(s) late",
                                      detail=f"{r['why']}. Penalty RM {o['penalty']:,}/day. Agree a new date with the customer or approve extra overtime/expediting.",
                                      amount=o["penalty"] * r["late_days"], held=False))
            else:
                others.append((oid, o, r))
        if others:
            tot = sum(o["penalty"] * r["late_days"] for _, o, r in others)
            approvals.append(dict(id=f"D{today}-LATE-ALL", kind="customer", title=f"{len(others)} order(s) will miss their due date (RM {tot:,} expected penalty)",
                                  detail="Tell these customers: " + "; ".join(f"{oid} about {r['late_days']} day(s)" for oid, o, r in others[:6]) + ("; ..." if len(others) > 6 else ""),
                                  amount=tot, held=False))
        for f in self.store.pending:
            approvals.append(dict(id=f"FACT-{f.message_id}-{f.kind}", kind="fact", title=f"Check message {f.message_id}: {f.summary[:90]}",
                                  detail=f.review_reason, amount=0, held=bool("injection" in f.review_reason or "invalid" in f.review_reason), message_id=f.message_id))

        plan = dict(day=today, runs=runs, overtime=ot,
                    purchases=[dict(material=p["material"], supplier=p["supplier"], qty=int(p["qty"]), expedite=bool(p["expedite"])) for p in purchases])
        res = dict(day=today, reason=reason, plan=plan, policy=dict(rule=pol.rule, rule_text=RULE_TEXT[pol.rule], ot_mode=pol.ot_mode, ecn_prebuild=bool(pol.boost)),
                   candidates=[dict(rule=c[1], ot=c[2], prebuild=c[3], cost=round(c[0], 0), penalty=round(c[5].penalty), overtime=round(c[5].ot_cost)) for c in cands[:12]],
                   purchases=purchases, expedites=expedites, approvals=approvals,
                   new_facts=[f.model_dump(exclude_none=True) for f in new_facts],
                   timing_ms=dict(parse=round((t_parse - t0) * 1000), mrp=round((t_mrp - t_parse) * 1000), optimise=round((t_opt - t_mrp) * 1000),
                                  total=round((time.perf_counter() - t0) * 1000)))
        res["views"] = self._views(b, B, st, pol, proj, risk, projections, purchases, extra, runs, ot)
        today_facts = [f for f in self.store.facts + self.store.pending if self._msg_day(f) == today]
        seen, uniq = set(), []
        for f in today_facts:
            if id(f) not in seen:
                seen.add(id(f))
                uniq.append(f)
        res["today_facts"] = [dict(f.model_dump(exclude_none=True), new=f in new_facts) for f in uniq]
        res["explanation"] = self._explain(b, B, st, res, risk, uniq)
        res["timing_ms"]["total"] = round((time.perf_counter() - t0) * 1000)
        res["diff"] = self._diff(self.last_result, res)
        self.last_result = res
        return res

    def _msg_day(self, f):
        for k, m in self.store.messages.items():
            if m.get("id") == f.message_id:
                return m.get("day")
        return None

    @staticmethod
    def _add_arrivals(B, lines):
        for p in lines:
            B.arrivals.setdefault(p["arrival_day"], {})
            B.arrivals[p["arrival_day"]][p["material"]] = B.arrivals[p["arrival_day"]].get(p["material"], 0) + p["qty"]

    def _choose_rule(self, B, st, boost, horizon):
        cands = []
        for rule in CANDIDATE_RULES:
            for otm in CANDIDATE_OT:
                for bo in ([boost, frozenset()] if boost else [frozenset()]):
                    pol = Policy(rule, otm, bo, self.cfg.ot_when_down)
                    r = rollout(self.M, B, st, pol, horizon)
                    cands.append((r.cost, rule, otm, bool(bo), pol, r))
        cands.sort(key=lambda x: (x[0], CANDIDATE_RULES.index(x[1]), CANDIDATE_OT.index(x[2])))
        return cands

    # ------------------------------------------------------------------ diagnosis and views
    def _diagnose(self, B, st, pol, proj, last_day):
        M = self.M
        out = {}
        late = {oid for oid, d in proj.completion.items() if (d is None or d > st.orders[oid]["due"]) and st.orders[oid]["due"] <= last_day}
        if not late:
            return out
        B_nomat = copy.copy(B)
        B_nomat.unlimited_from = {m: st.day for m in M.materials}
        r_nomat = rollout(M, B_nomat, st, pol, last_day)
        B_noloss = copy.copy(B)
        B_noloss.loss = {}
        r_noloss = rollout(M, B_noloss, st, pol, last_day)
        for oid in late:
            o = st.orders[oid]
            d = proj.completion.get(oid)
            late_days = (min(d, last_day + 1) if d else last_day + 1) - o["due"]
            why, cause = "", "capacity"
            if (r_nomat.completion.get(oid) or 99) <= o["due"]:
                cause = "material"
                mats = [m for m, _, _ in B.bom(M, o["product"], st.day)]
                short = [m for m in mats if st.stock.get(m, 0) < o["qty"]]
                why = f"waiting for material ({', '.join(short[:3]) or 'see material view'})"
            elif (r_noloss.completion.get(oid) or 99) <= o["due"]:
                cause = "breakdown"
                hit = sorted({s for (s, dd) in B.loss if dd >= st.day and s in M.products[o["product"]]["route"]})
                why = f"capacity lost on {', '.join(hit)} after the breakdown"
            else:
                route = M.products[o["product"]]["route"]
                rem = {s: (o["qty"] - o["done"][s]) * M.products[o["product"]]["ct"][s] / M.cap[s] for s in route}
                bott = max(rem, key=rem.get)
                if o["received"] >= o["due"] - 2:
                    why = f"short lead time (received {M.day_label(o['received'])}, due {M.day_label(o['due'])}) and {bott} is fully booked"
                else:
                    why = f"queue at {bott} ({M.station_name[bott]}) is longer than the time left"
            out[oid] = dict(projected=d, late_days=max(0, late_days), why=why, cause=cause)
        return out

    def _views(self, b, B, st, pol, proj, risk, projections, purchases, extra, runs, ot):
        M = self.M
        today, last_day = b["day"], b["last_day"]
        horizon = list(range(today, min(last_day, today + 9) + 1))
        # job queue
        orders = []
        for o in sorted(st.orders.values(), key=lambda o: (o["due"], -o["penalty"])):
            route = M.products[o["product"]]["route"]
            d = proj.completion.get(o["id"])
            tomorrow = {r["station"]: r["qty"] for r in runs if r["order"] == o["id"]}
            r = risk.get(o["id"])
            status = "late" if r and r["late_days"] else ("at_risk" if d and d >= o["due"] - 0 and d == o["due"] else "on_track")
            if o["due"] < today:
                status = "late"
            orders.append(dict(id=o["id"], product=o["product"], qty=o["qty"], due=o["due"], due_label=M.day_label(o["due"]), penalty=o["penalty"],
                               rush=o["rush"], received=o["received"], route=route, done={s: o["done"][s] for s in route},
                               pct=round(100 * o["done"][route[-1]] / max(1, o["qty"])), projected=d, status=status,
                               late_days=r["late_days"] if r else 0, why=r["why"] if r else "", cause=r["cause"] if r else "", today=tomorrow))
        # stations
        stations = []
        load = {s: {d: 0.0 for d in horizon} for s in M.stations}
        for day in proj.timeline:
            if day["day"] in horizon:
                for r in day["runs"]:
                    prod = next((x["product"] for x in b["orders"] if x["id"] == r["order"]), None)
                    if prod:
                        load[r["station"]][day["day"]] += r["qty"] * M.products[prod]["ct"][r["station"]]
        ot_plan = {d["day"]: d["ot"] for d in proj.timeline}
        for s in M.stations:
            caps = [dict(day=d, label=M.calendar.get(d, ""), capacity=capacity(M, B, s, d), base=M.cap[s], loss=B.loss.get((s, d), 0),
                         ot=ot_plan.get(d, {}).get(s, 0), planned=round(load[s][d])) for d in horizon]
            down_days = [c["day"] for c in caps if c["loss"] > 0]
            back = None
            if down_days:
                d = down_days[0]
                while B.loss.get((s, d), 0) > 0:
                    d += 1
                back = d
            today_runs = [r for r in runs if r["station"] == s]
            used_today = caps[0]["planned"] if caps else 0
            stations.append(dict(id=s, name=M.station_name[s], status=b["station_status"].get(s, "UP"), capacity=M.cap[s], setup=M.setup[s],
                                 loss_today=B.loss.get((s, today), 0), back_on=back, back_label=M.day_label(back) if back else None,
                                 overtime=ot.get(s, 0), planned_today=used_today, cap_today=capacity(M, B, s, today, ot.get(s, 0)),
                                 runs=today_runs, last_product=b["last_product_on_station"].get(s), days=caps))
        # materials
        mats = []
        po_by_mat = {}
        for p in b["purchase_orders"]:
            a = extra["po_arrivals"][p["id"]]
            po_by_mat.setdefault(p["material"], []).append(dict(id=p["id"], supplier=p["supplier"], qty=p["qty"], promised=p["promised_arrival"],
                                                                 expected=a["arrival"], delayed=a["arrival"] - p["promised_arrival"], delays=a["delays"]))
        buy_by_mat = {}
        for p in purchases:
            buy_by_mat.setdefault(p["material"], []).append(p)
        used_by = {}
        for oid, o in st.orders.items():
            for m, q, s in B.bom(M, o["product"], today):
                rem = max(0, o["qty"] - o["done"][s])
                if rem:
                    used_by.setdefault(m, []).append(dict(order=oid, product=o["product"], station=s, qty=round(rem * q, 2)))
        for m in sorted(M.materials):
            pj = projections.get(m)
            if not pj:
                continue
            series = [dict(day=d, real=round(a, 1), fc=round(af, 1)) for (d, a), (_, af) in zip(pj["real"], pj["with_forecast"]) if d in horizon]
            first_short = next((x["day"] for x in series if x["real"] < 0), None)
            ecn_note = [e for e in B.ecns if e["add"] == m or e.get("remove") == m]
            need_real = round(sum(v for d, v in pj["real_req"].items() if d in horizon))
            need_fc = round(sum(v for d, v in pj["fc_req"].items() if d in horizon))
            mats.append(dict(id=m, name=M.materials[m]["name"], cost=M.materials[m]["cost"], stock=round(st.stock.get(m, 0), 2),
                             hold_today=B.holds.get(today, {}).get(m, 0), on_order=po_by_mat.get(m, []), buying=buy_by_mat.get(m, []),
                             need_real=need_real, need_forecast=need_fc, used_by=sorted(used_by.get(m, []), key=lambda x: -x["qty"])[:8],
                             series=series, first_short=first_short, supplier=pj["supplier"], lead=pj["lead"],
                             ecn=[dict(id=e.get("ecn_id"), product=e["product"], day=e["effective_day"], role="new part" if e["add"] == m and e.get("remove") != m else ("removed" if e.get("remove") == m and e["add"] != m else "qty change")) for e in ecn_note]))
        kpi = dict(open_orders=len(st.orders), late=sum(1 for o in orders if o["status"] == "late"),
                   at_risk=sum(1 for o in orders if o["status"] == "at_risk"), projected_penalty=round(proj.penalty),
                   overtime_min=sum(ot.values()), purchases=len(purchases), expedites=sum(1 for p in purchases if p.get("expedite")),
                   shortages=sum(1 for m in mats if m["first_short"]), cost_so_far=b.get("cost_so_far", 0))
        return dict(orders=orders, stations=stations, materials=mats, kpi=kpi, horizon=horizon,
                    calendar={d: M.calendar.get(d, "") for d in horizon})

    # ------------------------------------------------------------------ explanation
    def _explain(self, b, B, st, res, risk, new_facts):
        M = self.M
        lines = []
        for f in new_facts:
            if f.kind == "info":
                continue
            effect = ""
            if f.kind in ("new_order", "order_change") and f.order_id:
                o = st.orders.get(f.order_id)
                if o:
                    r = risk.get(f.order_id)
                    fin = res["views"] and next((x["projected"] for x in res["views"]["orders"] if x["id"] == f.order_id), None)
                    head = ("New rush order" if o["rush"] or o["penalty"] >= 1000 else "New order") if f.kind == "new_order" else "Changed order"
                    out = (f"{r['late_days']} day(s) late: {r['why']}" if r and r["late_days"] else f"expected on time (Day {fin})" if fin else "expected on time")
                    lines.append(dict(kind="change", text=f"{head} {f.order_id}: {o['qty']} x {o['product']}, due {M.day_label(o['due'])}, RM {o['penalty']:,}/day if late. {out[0].upper() + out[1:]}."))
                else:
                    lines.append(dict(kind="change", text=f"Order {f.order_id} {'cancelled' if f.cancel else 'closed or changed'}; it is no longer in the open order book."))
                continue
            if f.kind == "breakdown":
                hit = [o for o in st.orders.values() if f.station in M.products[o["product"]]["route"]]
                late = [oid for oid in risk if f.station in M.products[st.orders[oid]["product"]]["route"]]
                lost = sorted((d, m) for (s, d), m in B.loss.items() if s == f.station and d >= st.day)
                plan_days = sum(m for _, m in lost) / M.cap[f.station]
                effect = (f" Planning for about {plan_days:.1f} day(s) of lost capacity" + (" (estimate was hedged, so half a day added)" if f.confidence != "high" else "") + "."
                          + f" {len(hit)} open orders use {f.station}" + (f"; {', '.join(late[:4])} now projected late" if late else "; no order projected late because of it"))
            elif f.kind == "supplier_delay":
                hit = [(m["id"], po) for m in res["views"]["materials"] for po in m["on_order"] if f.message_id in po["delays"]]
                effect = (f" Affects {len(hit)} open PO(s): " + ", ".join(f"{po['id']} {mid} now {M.day_label(po['expected'])}" for mid, po in hit[:4])
                          if hit else " None of our open POs fall in that window.")
            elif f.kind == "quality_hold":
                effect = f" Stock of {f.material} reduced in the plan."
            elif f.kind == "ecn":
                effect = f" Pre-building {f.product} on old parts before the change" if res["policy"]["ecn_prebuild"] else ""
            pend = " (needs your check)" if f.needs_review else ""
            lines.append(dict(kind="change", text=f"{f.summary.rstrip('.')}.{effect}{pend}"))
        p = res["policy"]
        lines.append(dict(kind="policy", text=f"Sequencing: {p['rule_text']}, overtime mode '{p['ot_mode']}'"
                          + (", pre-building ahead of an ECN" if p["ecn_prebuild"] else "") + f". Chosen because it had the lowest projected cost of {len(res['candidates'])} options compared over the next {self.cfg.horizon_days} days."))
        ot = res["plan"]["overtime"]
        if ot:
            lines.append(dict(kind="overtime", text="Overtime " + ", ".join(f"{s} +{v} min" for s, v in ot.items())
                              + f" (RM {sum(ot.values()) * M.ot_cost:,.0f}) to move urgent orders through stations that are full."))
        for e in res["expedites"]:
            if not e.get("rejected"):
                lines.append(dict(kind="expedite", text=f"Expedite {e['qty']} {e['material']}: {e['reason']}."))
        nb = [p for p in res["purchases"] if not p.get("expedite")]
        if nb:
            lines.append(dict(kind="buy", text=f"Buying {len(nb)} material(s): " + ", ".join(f"{p['qty']} {p['material']} ({p['supplier']}, lands {M.day_label(p['arrival_day'])})" for p in nb[:6])
                              + (" ..." if len(nb) > 6 else "") + "."))
        for oid, r in sorted(risk.items(), key=lambda kv: -st.orders[kv[0]]["penalty"] * kv[1]["late_days"])[:5]:
            o = st.orders[oid]
            if r["late_days"]:
                lines.append(dict(kind="risk", text=f"{oid} ({o['qty']} x {o['product']}, due {M.day_label(o['due'])}) will be about {r['late_days']} day(s) late: {r['why']}. Cost if nothing changes: RM {o['penalty'] * r['late_days']:,}."))
        if not risk:
            lines.append(dict(kind="ok", text="All open orders are projected on time."))
        k = res["views"]["kpi"]
        head = (f"{M.day_label(b['day'])}: {len(res['plan']['runs'])} runs, {len(res['plan']['purchases'])} purchases"
                + (f", {k['late']} order(s) projected late (RM {k['projected_penalty']:,} penalty to day {b['last_day']})" if k["late"] else ", every order projected on time"))
        return dict(headline=head, lines=lines)

    def _diff(self, prev, cur):
        if not prev:
            return None
        if prev["day"] != cur["day"]:
            base = "previous day's plan"
        else:
            base = "previous version of today's plan"
        pr = {(r["order"], r["station"]): r["qty"] for r in prev["plan"]["runs"]} if prev["day"] == cur["day"] else {}
        cr = {(r["order"], r["station"]): r["qty"] for r in cur["plan"]["runs"]}
        run_changes = []
        if prev["day"] == cur["day"]:
            for k in sorted(set(pr) | set(cr)):
                a, c = pr.get(k, 0), cr.get(k, 0)
                if a != c:
                    run_changes.append(dict(order=k[0], station=k[1], before=a, after=c))
        po = {o["id"]: o for o in prev["views"]["orders"]}
        order_changes = []
        for o in cur["views"]["orders"]:
            p = po.get(o["id"])
            if not p:
                order_changes.append(dict(order=o["id"], change="new", before=None, after=o["projected"], status=o["status"]))
            elif p["projected"] != o["projected"] or p["status"] != o["status"]:
                order_changes.append(dict(order=o["id"], change="projection", before=p["projected"], after=o["projected"], status_before=p["status"], status=o["status"]))
        return dict(base=base, runs=run_changes, orders=order_changes,
                    kpi_before=prev["views"]["kpi"], kpi_after=cur["views"]["kpi"],
                    ot_before=prev["plan"]["overtime"] if prev["day"] == cur["day"] else None, ot_after=cur["plan"]["overtime"])


# ------------------------------------------------------------------ plan validation (before anything is sent)
def validate_plan(M, b, plan, limits=None):
    limits = limits or dict(max_purchase_qty=50000, max_runs=400)
    errs, warns = [], []
    if plan.get("day") != b["day"]:
        errs.append(f"plan day {plan.get('day')} != current day {b['day']}")
    open_orders = {o["id"]: o for o in b["orders"]}
    runs = plan.get("runs", [])
    if len(runs) > limits["max_runs"]:
        errs.append("too many runs")
    for r in runs:
        o = open_orders.get(r.get("order"))
        if not o:
            errs.append(f"run for unknown/closed order {r.get('order')}")
            continue
        if r.get("station") not in M.products[o["product"]]["route"]:
            errs.append(f"{r.get('order')}: {o['product']} does not use {r.get('station')}")
        if not isinstance(r.get("qty"), int) or r["qty"] <= 0 or r["qty"] > o["qty"] * 1.15 + 1:
            errs.append(f"{r.get('order')}@{r.get('station')}: bad qty {r.get('qty')}")
    for s, v in plan.get("overtime", {}).items():
        if s not in M.cap or not isinstance(v, int) or not (0 <= v <= M.ot_max):
            errs.append(f"bad overtime {s}={v}")
    for p in plan.get("purchases", []):
        if p.get("material") not in M.materials or not M.option(p["material"], p.get("supplier")):
            errs.append(f"bad purchase {p}")
        elif not isinstance(p.get("qty"), int) or not (0 < p["qty"] <= limits["max_purchase_qty"]):
            errs.append(f"bad purchase qty {p}")
    return errs, warns
