"""Material planning: time-phased requirements, projected stock, what to buy and whether to expedite.

Requirements come from two places:
  * real open orders: a material-unconstrained rollout of the production policy tells us on which day each
    station will consume each material (so ECN effective days and per-station consumption are exact);
  * expected new orders: average daily demand per product from history/orders_history.csv (x a safety factor).
Supplier reliability from history/supplier_history.csv sets safety stock."""
from __future__ import annotations

import csv
import math
import os
from collections import defaultdict

from .model import Policy, apply_arrivals, rollout

FORECAST_FACTOR = 1.2        # scenarios run a little busier than history
SAFETY_DAYS_LOCAL = 2.0
SAFETY_DAYS_OVERSEAS = 4.0
COVER_DAYS_LOCAL = 5
COVER_DAYS_OVERSEAS = 8
EXPEDITE_MARGIN = 1.15       # expedite only when the projected saving beats the premium by 15%


PLAN_SLIP_PCTL = {"PACIFIC-ASIA": "p75_slip"}   # plan overseas POs on the 75th-percentile date from history; local on promise


def plan_slip(reliability, supplier):
    key = PLAN_SLIP_PCTL.get(supplier)
    return int((reliability.get(supplier) or {}).get(key, 0)) if key else 0


def load_history(folder):
    fc, rel = {}, {}
    try:
        rows = list(csv.DictReader(open(os.path.join(folder, "orders_history.csv"))))
        days = {int(r["order_day"]) for r in rows}
        span = max(1, max(days) - min(days) + 1)
        for r in rows:
            fc[r["product"]] = fc.get(r["product"], 0) + int(r["qty"]) / span
    except (OSError, ValueError, KeyError):
        pass
    try:
        rows = list(csv.DictReader(open(os.path.join(folder, "supplier_history.csv"))))
        agg = defaultdict(list)
        for r in rows:
            agg[r["supplier"]].append(int(r["actual_lead_days"]) - int(r["promised_lead_days"]))
        for s, v in agg.items():
            v.sort()
            rel[s] = dict(n=len(v), late_pct=round(100 * sum(x > 0 for x in v) / len(v)), avg_slip=round(sum(v) / len(v), 2),
                          p50_slip=v[int(0.5 * (len(v) - 1))], p75_slip=v[int(0.75 * (len(v) - 1))],
                          p90_slip=v[int(0.9 * (len(v) - 1))], max_slip=max(v))
    except (OSError, ValueError, KeyError):
        pass
    return fc, rel


def forecast_usage(M, B, forecast, day):
    """Expected material use per day from orders we have not received yet."""
    use = defaultdict(float)
    for p, units in forecast.items():
        if p not in M.products:
            continue
        for m, q, _ in B.bom(M, p, day):
            use[m] += units * FORECAST_FACTOR * q
    return use


def plan_purchases(M, B, st, pol: Policy, last_day, forecast, reliability):
    today = st.day
    s0 = st.copy()
    apply_arrivals(B, s0)
    # 1) when do real orders need each material?
    r = rollout(M, B, st, pol, last_day, unlimited_all_from=today, record=True)
    real_req = defaultdict(lambda: defaultdict(float))
    for m, byday in r.consumption.items():
        for d, q in byday.items():
            real_req[m][d] += q
    # 2) forecast of not-yet-received orders (from two days out)
    fc_req = defaultdict(lambda: defaultdict(float))
    for d in range(today + 2, last_day + 1):
        for m, q in forecast_usage(M, B, forecast, d).items():
            fc_req[m][d] += q
    avg_fc = {m: (sum(v.values()) / max(1, len(v))) for m, v in fc_req.items()}

    lines, projections, exp_candidates = [], {}, []
    for m in sorted(M.materials):
        opt = M.preferred_option(m)
        if not opt:
            continue
        L = opt["lead_days"]
        local = L <= 3
        arrive = today + L + plan_slip(reliability, opt["supplier"])
        proj_real, proj_all = [], []
        a_real = a_all = s0.stock.get(m, 0)
        for d in range(today, last_day + 1):
            if d > today:
                inc = B.arrivals.get(d, {}).get(m, 0) - B.holds.get(d, {}).get(m, 0)
                a_real += inc
                a_all += inc
            a_real -= real_req[m].get(d, 0)
            a_all -= real_req[m].get(d, 0) + fc_req[m].get(d, 0)
            proj_real.append((d, a_real))
            proj_all.append((d, a_all))
        projections[m] = dict(real=proj_real, with_forecast=proj_all, real_req=dict(real_req[m]), fc_req=dict(fc_req[m]),
                              lead=L, supplier=opt["supplier"])
        # shortage for *real* orders before a normal order could arrive -> expedite candidate
        before = [(d, a) for d, a in proj_real if d < arrive and d >= today + M.exp_lead]
        if before and min(a for _, a in before) < 0:
            short = -min(a for _, a in before)
            first = next(d for d, a in before if a < 0)
            exp_candidates.append((m, short, first))
        if arrive > last_day:
            continue
        slip = (reliability.get(opt["supplier"], {}) or {}).get("avg_slip", 0)
        ss = avg_fc.get(m, 0) * ((SAFETY_DAYS_LOCAL if local else SAFETY_DAYS_OVERSEAS) + slip)
        cover_end = min(last_day, arrive + (COVER_DAYS_LOCAL if local else COVER_DAYS_OVERSEAS))
        window = [a for d, a in proj_all if arrive <= d <= cover_end]
        if window:
            need = ss - min(window)
            if need > 0.5:
                qty = M.round_qty(opt, math.ceil(need))
                first_short = next((d for d, a in proj_all if d >= arrive and a < ss), arrive)
                lines.append(dict(material=m, supplier=opt["supplier"], qty=qty, expedite=False, arrival_day=arrive, promised_day=today + L,
                                  reason=f"projected stock falls to {int(min(window))} by {M.day_label(first_short)} (safety stock {int(ss)}); covers demand to {M.day_label(cover_end)}",
                                  value=round(qty * M.materials[m]["cost"], 2)))

    return lines, exp_candidates, projections


def evaluate_expedites(M, B, st, pol: Policy, last_day, exp_candidates, lines):
    """Test expediting each short material (alone, then as bundles that block the same product) by rolling the
    chosen production policy forward with and without the early arrival."""
    today = st.day
    expedites = []
    if exp_candidates:
        def with_arrivals(extra):
            saved = {d: dict(v) for d, v in B.arrivals.items()}
            for d, mm, q in extra:
                B.arrivals.setdefault(d, {})
                B.arrivals[d][mm] = B.arrivals[d].get(mm, 0) + q
            return saved

        normal = [(l["arrival_day"], l["material"], l["qty"]) for l in lines]
        saved = with_arrivals(normal)
        try:
            horizon = last_day
            d_exp = today + M.exp_lead
            B.arrivals.setdefault(d_exp, {})
            base = rollout(M, B, st, pol, horizon)
            info = {m: (short, first) for m, short, first in exp_candidates}

            def ladder(m, short):
                opt = M.preferred_option(m)
                full = M.round_qty(opt, math.ceil(short))
                step = max(opt["order_multiple"], opt["moq"] if opt["moq"] > opt["order_multiple"] else opt["order_multiple"])
                qs = {M.round_qty(opt, q) for q in range(opt["moq"], full + step, max(step, (full // 6) or step))} | {full}
                return sorted(qs)

            def evaluate(bundle):
                """bundle: list of materials expedited together (parts that block the same product).
                Tries increasing quantities; returns the best (net, {m: qty}, premium, saving)."""
                levels = max(len(ladder(m, info[m][0])) for m in bundle)
                best = None
                for i in range(levels):
                    qtys = {}
                    for m in bundle:
                        lad = ladder(m, info[m][0])
                        qtys[m] = lad[min(i, len(lad) - 1)]
                    premium = sum(q * M.materials[m]["cost"] * M.preferred_option(m)["price_factor"] * (M.exp_factor - 1) for m, q in qtys.items())
                    for m, q in qtys.items():
                        B.arrivals[d_exp][m] = B.arrivals[d_exp].get(m, 0) + q
                    alt = rollout(M, B, st, pol, horizon)
                    for m, q in qtys.items():
                        B.arrivals[d_exp][m] -= q
                    saving = base.cost - alt.cost
                    net = saving - premium * EXPEDITE_MARGIN
                    if best is None or net > best[0]:
                        best = (net, qtys, premium, saving)
                return best

            def accept(bundle, res, why_joint=""):
                nonlocal base
                net, qtys, premium, saving = res
                for m, q in qtys.items():
                    opt = M.preferred_option(m)
                    short, first = info[m]
                    prem_m = q * M.materials[m]["cost"] * opt["price_factor"] * (M.exp_factor - 1)
                    expedites.append(dict(material=m, supplier=opt["supplier"], qty=q, expedite=True, arrival_day=d_exp, promised_day=d_exp,
                                          premium=round(prem_m, 2), saving=round(saving * prem_m / max(premium, 1e-9), 2), first_short=first,
                                          value=round(q * M.materials[m]["cost"], 2), bundle=list(bundle),
                                          reason=(f"open orders run short of {m} from {M.day_label(first)}; a normal order lands {M.day_label(today + opt['lead_days'])}. "
                                                  f"Expediting {why_joint}costs RM {premium:,.0f} and is projected to save RM {saving:,.0f} in late penalties")))
                    B.arrivals[d_exp][m] = B.arrivals[d_exp].get(m, 0) + q
                base = rollout(M, B, st, pol, horizon)

            rejected = []
            for m, short, first in sorted(exp_candidates, key=lambda x: x[2]):
                res = evaluate([m])
                if res[0] > 0:
                    accept([m], res)
                else:
                    rejected.append((m, res))
            # parts that only help together (e.g. DISPLAY and IC-WIFI both block SM900): test them as a bundle
            rej = {m for m, _ in rejected}
            done = set()
            for p, v in M.products.items():
                bundle = sorted({mm for mm, _, _ in B.bom(M, p, today) if mm in rej} - done)
                if len(bundle) >= 2:
                    res = evaluate(bundle)
                    if res[0] > 0:
                        accept(bundle, res, why_joint=f"{' + '.join(bundle)} together (both block {p}) ")
                        done |= set(bundle)
            for m, res in rejected:
                if m in done:
                    continue
                net, qtys, premium, saving = res
                opt = M.preferred_option(m)
                expedites.append(dict(material=m, supplier=opt["supplier"], qty=qtys[m], expedite=True, arrival_day=d_exp, premium=round(premium, 2),
                                      saving=round(saving, 2), first_short=info[m][1], value=round(qtys[m] * M.materials[m]["cost"], 2), rejected=True,
                                      reason=f"not expedited: premium RM {premium:,.0f} vs projected saving RM {max(0, saving):,.0f}"))
        finally:
            B.arrivals = saved
    return expedites
