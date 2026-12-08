"""A fast, deterministic copy of the simulator's rules, driven by the planner's *beliefs* (what we think will
happen: capacity losses from messages, real PO arrival dates, ECNs, holds, yield). Used to:
  * build tomorrow's runs (the dispatch policy),
  * roll the plan forward several days to compare options (priority rule, overtime, expedite),
  * predict completion days and lateness for the planner screens.
Nothing here calls an LLM: it must be exact, fast and repeatable."""
from __future__ import annotations

import math
from dataclasses import dataclass, field

from .master import Master

BASE_SCRAP = {"S5": 0.01}
DEFAULT_SCRAP = 0.005
START_CAP = 1.15          # simulator limit at the first station


@dataclass
class Beliefs:
    loss: dict = field(default_factory=dict)          # (station, day) -> minutes lost
    scrap: list = field(default_factory=list)         # dict(station, product|None, scrap, days:set)
    ecns: list = field(default_factory=list)          # dict(product, effective_day, remove, add, qty, station)
    holds: dict = field(default_factory=dict)         # day -> {material: qty}
    arrivals: dict = field(default_factory=dict)      # day -> {material: qty}
    unlimited_from: dict = field(default_factory=dict)  # material -> day from which rollouts assume it can be bought in

    def scrap_rate(self, s, product, d):
        base = BASE_SCRAP.get(s, DEFAULT_SCRAP)
        for e in self.scrap:
            if e["station"] == s and d in e["days"] and e.get("product") in (None, product):
                base = max(base, e["scrap"])
        return base

    def bom(self, M: Master, product, day):
        lines = [list(x) for x in M.products[product]["bom"]]
        for e in sorted(self.ecns, key=lambda x: x["effective_day"]):
            if e["product"] == product and day >= e["effective_day"]:
                if e.get("remove"):
                    lines = [l for l in lines if l[0] != e["remove"]]
                lines.append([e["add"], e["qty"], e["station"]])
        return [tuple(l) for l in lines]

    def bom_at(self, M, product, station, day):
        return [(m, q) for m, q, s in self.bom(M, product, day) if s == station]


@dataclass
class State:
    day: int
    orders: dict                      # id -> dict(id, product, qty, due, penalty, rush, received, done{s})
    stock: dict
    last: dict                        # station -> last product
    arrivals_applied: bool = False    # today's arrivals/holds already in stock?

    def copy(self):
        return State(self.day, {k: dict(v, done=dict(v["done"])) for k, v in self.orders.items()}, dict(self.stock),
                     dict(self.last), self.arrivals_applied)


# ------------------------------------------------------------------ order helpers

def yield_chain(M, B, o, from_idx, d):
    y = 1.0
    for s in M.products[o["product"]]["route"][from_idx:]:
        y *= 1 - B.scrap_rate(s, o["product"], d)
    return y


def start_target(M, B, o, d):
    """How many more units to start at the first station so the expected good output covers the order."""
    route = M.products[o["product"]]["route"]
    done = o["done"]
    expected = done[route[-1]]
    for i in range(1, len(route)):
        waiting = done[route[i - 1]] - done[route[i]]
        expected += waiting * yield_chain(M, B, o, i, d)
    short = o["qty"] - expected
    if short <= 0:
        return 0
    want = math.ceil(short / yield_chain(M, B, o, 0, d)) + 2
    hard = math.ceil(o["qty"] * START_CAP) - done[route[0]]
    return max(0, min(want, hard))


def still_needed(M, B, o, i, d):
    """Units worth processing at route position i: enough that the expected good output reaches the order qty
    (never push surplus WIP, e.g. after a customer cuts the quantity)."""
    route = M.products[o["product"]]["route"]
    s = route[i]
    after = yield_chain(M, B, o, i + 1, d)
    want_through = math.ceil(o["qty"] / after) + (1 if i < len(route) - 1 else 0)
    more = want_through - o["done"][s]
    if more <= 0:
        return 0
    return math.ceil(more / (1 - B.scrap_rate(s, o["product"], d))) + 1


def remaining_minutes(M, o):
    p = M.products[o["product"]]
    route, ct = p["route"], p["ct"]
    return {s: max(0, o["qty"] - o["done"][s]) * ct[s] for s in route}


def remaining_days(M, o):
    rm = remaining_minutes(M, o)
    return max((m / M.cap[s] for s, m in rm.items()), default=0)


# ------------------------------------------------------------------ priority rules

def _key_edd(M, o, d):
    return (o["due"], -o["penalty"], o["id"])


def _key_overdue(M, o, d):
    late = o["due"] <= d
    return (0 if late else 1, -o["penalty"] if late else o["due"], o["due"], o["id"])


def _key_slack(M, o, d):
    slack = o["due"] - d + 1 - remaining_days(M, o)
    w = o["penalty"] / 250.0
    return (slack / w if slack > 0 else slack * w, o["id"])


def _key_atc(M, o, d, k=2.0):
    rm = sum(remaining_minutes(M, o).values()) + 1
    slack = o["due"] - d + 1 - remaining_days(M, o)
    return (-(o["penalty"] / rm) * math.exp(-max(0.0, slack) / k), o["id"])


RULES = {"EDD": _key_edd, "OVERDUE": _key_overdue, "SLACK": _key_slack, "ATC": _key_atc}
RULE_TEXT = {"EDD": "earliest due date first", "OVERDUE": "late orders first by penalty, then due date",
             "SLACK": "least slack (weighted by penalty) first", "ATC": "penalty-weighted urgency (ATC) first"}


# ------------------------------------------------------------------ one day: dispatch policy

@dataclass
class Policy:
    rule: str = "EDD"
    ot_mode: str = "urgent"           # none | urgent | max
    boost: frozenset = frozenset()    # {(product, station, before_day)} to pull forward (ECN: use old stock)
    ot_when_down: bool = False        # simulator gives overtime minutes even on a DOWN station; off = realistic


def capacity(M, B, s, d, ot=0):
    return max(0, M.cap[s] + ot - B.loss.get((s, d), 0))


def apply_arrivals(B, st):
    if st.arrivals_applied:
        return
    for m, q in B.arrivals.get(st.day, {}).items():
        st.stock[m] = st.stock.get(m, 0) + q
    for m, q in B.holds.get(st.day, {}).items():
        st.stock[m] = max(0, st.stock.get(m, 0) - q)
    st.arrivals_applied = True


def _mat_ok(M, B, st, product, s, d, unlimited):
    lines = B.bom_at(M, product, s, d)
    if not lines:
        return 10 ** 9
    q = 10 ** 9
    for m, per in lines:
        if unlimited and m in unlimited:
            continue
        q = min(q, int(st.stock.get(m, 0) // per))
    return q


def allocate(M, B, st, pol: Policy, ot: dict, unlimited=None):
    """Greedy allocation in station order (units flow downstream the same day), grouped by product to save setups.
    Works on a scratch copy; returns runs in the order to submit, and per-station minutes used."""
    d = st.day
    w = st.copy()
    key = RULES[pol.rule]
    orders = [o for o in w.orders.values() if o["received"] <= d]
    boosted = {(p, s) for p, s, before in pol.boost if d < before}

    def k(o, s):
        return (0 if (o["product"], s) in boosted else 1,) + key(M, o, d)

    runs, used, unmet_urgent = [], {}, {}
    for s in M.stations:
        cap_left = capacity(M, B, s, d, ot.get(s, 0))
        setup_done = {w.last.get(s)}
        chosen = []
        cands = sorted([o for o in orders if s in M.products[o["product"]]["route"]], key=lambda o: k(o, s))
        for rank, o in enumerate(cands):
            p = M.products[o["product"]]
            route = p["route"]
            i = route.index(s)
            if i == 0:
                avail = start_target(M, B, o, d)
            else:
                avail = min(o["done"][route[i - 1]] - o["done"][s], still_needed(M, B, o, i, d))
            if avail <= 0:
                continue
            ct = p["ct"][s]
            setup = 0 if o["product"] in setup_done else M.setup[s]
            capq = int((cap_left - setup) // ct) if cap_left > setup else 0
            matq = _mat_ok(M, B, w, o["product"], s, d, unlimited)
            q = min(avail, capq, matq)
            if q < avail and o["due"] <= d + 1 and matq > q:
                unmet_urgent[s] = unmet_urgent.get(s, 0) + (min(avail, matq) - q) * ct + (M.setup[s] if q <= 0 else 0)
            if q <= 0:
                continue
            cap_left -= setup + q * ct
            setup_done.add(o["product"])
            for m, per in B.bom_at(M, o["product"], s, d):
                if not (unlimited and m in unlimited):
                    w.stock[m] = w.stock.get(m, 0) - per * q
            good = int(round(q * (1 - B.scrap_rate(s, o["product"], d))))
            o["done"][s] += good
            chosen.append((rank, o["product"], o["id"], q))
        # group by product: the product already set up goes first, then groups by best priority
        groups = {}
        for rank, prod, oid, q in chosen:
            groups.setdefault(prod, []).append((rank, oid, q))
        order_prod = sorted(groups, key=lambda pr: (0 if pr == w.last.get(s) else 1, min(r for r, _, _ in groups[pr])))
        for pr in order_prod:
            for _, oid, q in groups[pr]:
                runs.append(dict(order=oid, station=s, qty=int(q)))
        used[s] = capacity(M, B, s, d, ot.get(s, 0)) - cap_left
        if order_prod:
            w.last[s] = order_prod[-1]
    return runs, used, unmet_urgent


def choose_overtime(M, B, st, pol: Policy, unlimited=None):
    if pol.ot_mode == "none":
        return {}
    if pol.ot_mode == "max":
        base_runs, used, unmet = allocate(M, B, st, pol, {}, unlimited)
        ot = {}
        for s in M.stations:
            if used.get(s, 0) >= capacity(M, B, s, st.day) - 15 and (pol.ot_when_down or capacity(M, B, s, st.day) > 0):
                ot[s] = M.ot_max
        return ot
    _, _, unmet = allocate(M, B, st, pol, {}, unlimited)
    ot = {}
    for s, mins in unmet.items():
        if mins >= 10 and (pol.ot_when_down or capacity(M, B, s, st.day) > 0):
            ot[s] = int(min(M.ot_max, math.ceil(mins / 10) * 10))
    return ot


def execute(M, B, st, runs, ot, unlimited=None, consumption=None):
    """Mirror of the simulator's day execution (cut, never reject). Mutates st, returns (penalty, ot_cost, completed ids)."""
    d = st.day
    apply_arrivals(B, st)
    cap = {s: capacity(M, B, s, d, ot.get(s, 0)) for s in M.stations}
    used = {s: 0 for s in M.stations}
    for r in sorted(runs, key=lambda r: M.stations.index(r["station"])):
        o = st.orders.get(r["order"])
        s = r["station"]
        if not o:
            continue
        p = M.products[o["product"]]
        route = p["route"]
        if s not in route:
            continue
        i = route.index(s)
        avail = (math.ceil(o["qty"] * START_CAP) - o["done"][s]) if i == 0 else o["done"][route[i - 1]] - o["done"][s]
        ct = p["ct"][s]
        setup = 0 if st.last.get(s) == o["product"] else M.setup[s]
        left = cap[s] - used[s]
        capq = int((left - setup) // ct) if left > setup else 0
        lines = B.bom_at(M, o["product"], s, d)
        matq = min([10 ** 9] + [int(st.stock.get(m, 0) // per) for m, per in lines if not (unlimited and m in unlimited)])
        q = min(int(r["qty"]), max(avail, 0), capq, matq)
        if q <= 0:
            continue
        used[s] += setup + q * ct
        st.last[s] = o["product"]
        for m, per in lines:
            if consumption is not None:
                consumption.setdefault(m, {}).setdefault(d, 0)
                consumption[m][d] += per * q
            if not (unlimited and m in unlimited):
                st.stock[m] = st.stock.get(m, 0) - per * q
        o["done"][s] += int(round(q * (1 - B.scrap_rate(s, o["product"], d))))
    completed, penalty = [], 0.0
    for oid, o in list(st.orders.items()):
        last = M.products[o["product"]]["route"][-1]
        if o["done"][last] >= o["qty"]:
            completed.append((oid, d))
            del st.orders[oid]
    for o in st.orders.values():
        if d >= o["due"]:
            penalty += o["penalty"]
    ot_cost = sum(ot.values()) * M.ot_cost
    st.day += 1
    st.arrivals_applied = False
    return penalty, ot_cost, completed


def plan_today(M, B, st, pol: Policy, unlimited=None):
    s2 = st.copy()
    apply_arrivals(B, s2)
    ot = choose_overtime(M, B, s2, pol, unlimited)
    runs, used, _ = allocate(M, B, s2, pol, ot, unlimited)
    return runs, ot, used


@dataclass
class RolloutResult:
    cost: float
    penalty: float
    ot_cost: float
    obsolete: float
    completion: dict              # order id -> projected completion day (None = beyond horizon)
    late_orders: list
    consumption: dict
    first_day: dict               # runs/ot of the first day
    timeline: list                # per day: dict(day, runs, ot)


def rollout(M, B, st0, pol: Policy, horizon_end, today_override=None, unlimited_all_from=None, terminal_weight=0.3,
            record=False):
    """Roll the policy forward from st0.day to horizon_end (inclusive)."""
    st = st0.copy()
    pen = otc = 0.0
    completion = {}
    consumption = {} if record or unlimited_all_from is not None else None
    timeline = []
    first = None
    while st.day <= horizon_end:
        d = st.day
        unlimited = {m for m, d0 in B.unlimited_from.items() if d0 is not None and d >= d0}
        if unlimited_all_from is not None and d >= unlimited_all_from:
            unlimited = set(M.materials)
        if first is None and today_override is not None:
            runs, ot = today_override
        else:
            runs, ot, _ = plan_today(M, B, st, pol, unlimited)
        if first is None:
            first = dict(runs=runs, ot=ot)
        if record:
            timeline.append(dict(day=d, runs=runs, ot=ot))
        p, c, done = execute(M, B, st, runs, ot, unlimited, consumption)
        pen += p
        otc += c
        for oid, dd in done:
            completion[oid] = dd
    for oid in st.orders:
        completion.setdefault(oid, None)
    term = sum(o["penalty"] * (1 + remaining_days(M, o)) for o in st.orders.values() if o["due"] <= horizon_end + 3) * terminal_weight
    used_mats = {m for p in M.products for m, _, _ in B.bom(M, p, horizon_end)}
    obsolete = sum(max(0, v) * M.materials[m]["cost"] for m, v in st.stock.items() if m not in used_mats and m in M.materials)
    late = [oid for oid, dd in completion.items() if (dd is None or dd > st0.orders[oid]["due"]) and oid in st0.orders]
    return RolloutResult(pen + otc + obsolete + term, pen, otc, obsolete, completion, late, consumption or {}, first or {}, timeline)
