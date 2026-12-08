"""The planner's memory and beliefs. The simulator clears the inbox every day and never shows supplier slips, so
everything we learn is stored here and turned into Beliefs for the model."""
from __future__ import annotations

import math
from collections import defaultdict

from .facts import Fact
from .model import Beliefs, State

HEDGE_BUFFER_DAYS = 0.5     # vague repair estimates ("about 2 days") are planned half a day longer
PLAN_SLIP_DAYS = 1          # rollouts assume purchased material is usable one day after the quoted lead time


class WorldStore:
    def __init__(self):
        self.messages = {}            # message id -> message dict (with day)
        self.facts = []               # list[Fact] (accepted, i.e. usable by the planner)
        self.pending = []             # list[Fact] waiting for human approval (quarantined or low confidence)
        self.rejected = []
        self.parse_log = []           # dict(message_id, parser, ms, ok, notes)

    def known(self, mid):
        return mid in self.messages

    def facts_of(self, kind):
        return [f for f in self.facts if f.kind == kind]


def breakdown_losses(M, facts, last_day):
    """Turn breakdown / past_loss facts into minutes lost per (station, day). Later messages about a station replace
    earlier beliefs from their start day on (repair updates)."""
    loss = {}
    per_station = defaultdict(list)
    for f in facts:
        if f.kind in ("breakdown", "past_loss"):
            per_station[f.station].append(f)
    for s, fs in per_station.items():
        fs.sort(key=lambda f: (f.start_day or 0))
        for f in fs:
            if f.kind == "past_loss":
                if f.lost_minutes:
                    loss[(s, f.start_day)] = max(loss.get((s, f.start_day), 0), f.lost_minutes)
                # "already fixed": no future loss from here on
                for k in [k for k in loss if k[0] == s and k[1] > f.start_day]:
                    if k[1] >= f.start_day + 1:
                        loss.pop(k, None)
                continue
            for k in [k for k in loss if k[0] == s and k[1] >= f.start_day]:
                loss.pop(k)
            n = (f.est_days or 1.0) + (HEDGE_BUFFER_DAYS if f.confidence != "high" else 0)
            frac = f.loss_fraction if f.loss_fraction is not None else 1.0
            full, part = int(math.floor(n)), n - math.floor(n)
            for i in range(full):
                loss[(s, f.start_day + i)] = int(round(M.cap[s] * frac))
            if part > 1e-6:
                loss[(s, f.start_day + full)] = int(round(M.cap[s] * frac * part))
    return loss


def expected_arrivals(pos, facts):
    """Real arrival day of each open PO: promised date shifted by every supplier delay announced after it was ordered
    whose window covers its (already shifted) arrival. Mirrors how the simulator applies delays."""
    delays = sorted([f for f in facts if f.kind == "supplier_delay" and f.delay_days], key=lambda f: f.start_day or 0)
    out = {}
    for p in pos:
        arr = p["promised_arrival"]
        applied = []
        for f in delays:
            ann = f.start_day   # we store the message day in start_day for delays
            if p["supplier"] == f.supplier and p["ordered_day"] < ann and f.arr_from <= arr <= f.arr_to:
                arr += f.delay_days
                applied.append(f.message_id)
        out[p["id"]] = dict(arrival=arr, delays=applied)
    return out


def build(M, store: WorldStore, b: dict, slip_of=None):
    """Briefing + accepted facts -> (Beliefs, State, extras for the screens)."""
    today = b["day"]
    last_day = b["last_day"]
    facts = store.facts
    B = Beliefs()
    B.loss = breakdown_losses(M, facts, last_day)
    # calibrate today with the simulator's own status (it reflects announced losses exactly)
    for s, status in b["station_status"].items():
        cur = B.loss.get((s, today), 0)
        if status == "DOWN":
            B.loss[(s, today)] = M.cap[s]
        elif status == "UP":
            B.loss.pop((s, today), None)
        elif status == "DEGRADED" and not (0 < cur < M.cap[s]):
            B.loss[(s, today)] = M.cap[s] // 2
    for f in facts:
        if f.kind == "yield_drop":
            B.scrap.append(dict(station=f.station, product=f.product, scrap=f.scrap, days=set(f.days or [])))
        elif f.kind == "ecn":
            B.ecns.append(dict(product=f.product, effective_day=f.effective_day, remove=f.remove_material, add=f.add_material,
                               qty=f.add_qty, station=f.add_station, ecn_id=f.ecn_id))
        elif f.kind == "quality_hold" and f.day is not None and f.day >= today:
            B.holds.setdefault(f.day, {})
            B.holds[f.day][f.material] = B.holds[f.day].get(f.material, 0) + (f.qty or 0)
    arr = expected_arrivals(b["purchase_orders"], facts)
    for p in b["purchase_orders"]:
        d = arr[p["id"]]["arrival"] + (slip_of(p["supplier"]) if slip_of and p["promised_arrival"] > today else 0)
        arr[p["id"]]["planning"] = d
        B.arrivals.setdefault(d, {})
        B.arrivals[d][p["material"]] = B.arrivals[d].get(p["material"], 0) + p["qty"]
    for m in M.materials:
        opt = M.preferred_option(m)
        B.unlimited_from[m] = today + opt["lead_days"] + PLAN_SLIP_DAYS if opt and opt["lead_days"] <= 3 else None
    orders = {}
    for o in b["orders"]:
        orders[o["id"]] = dict(id=o["id"], product=o["product"], qty=o["qty"], due=o["due"], penalty=o["penalty_per_day"],
                               rush=o.get("rush", False), received=min(o.get("received_day", 0), today),
                               done={s: int(o["wip"].get(s, 0)) for s in M.products[o["product"]]["route"]})
    st = State(day=today, orders=orders, stock=dict(b["stock"]), last=dict(b["last_product_on_station"]))
    return B, st, dict(po_arrivals=arr)
