"""Last-resort plan when the engine fails or times out: earliest-due-date dispatch on the briefing alone plus a
simple reorder from the local distributor. Always valid, never smart. Mirrors the provided baseline client."""
from __future__ import annotations

import math


def fallback_plan(M, b):
    cap = {s: M.cap[s] * {"UP": 1, "DEGRADED": 0.5, "DOWN": 0}[b["station_status"].get(s, "UP")] for s in M.stations}
    stock = dict(b["stock"])
    last = dict(b["last_product_on_station"])
    done = {o["id"]: dict(o["wip"]) for o in b["orders"]}
    runs = []
    for o in sorted(b["orders"], key=lambda o: (o["due"], -o["penalty_per_day"])):
        p = M.products[o["product"]]
        for i, s in enumerate(p["route"]):
            ct = p["ct"][s]
            avail = math.ceil(o["qty"] * 1.03) - done[o["id"]][s] if i == 0 else min(done[o["id"]][p["route"][i - 1]], math.ceil(o["qty"] * 1.03)) - done[o["id"]][s]
            setup = 0 if last.get(s) == o["product"] else M.setup[s]
            capq = int((cap[s] - setup) // ct) if cap[s] > setup else 0
            lines = [(m, q) for m, q, st in p["bom"] if st == s]
            matq = min([int(stock.get(m, 0) // q) for m, q in lines] or [10 ** 9])
            q = min(avail, capq, matq)
            if q <= 0:
                continue
            runs.append(dict(order=o["id"], station=s, qty=int(q)))
            cap[s] -= setup + q * ct
            last[s] = o["product"]
            done[o["id"]][s] += q
            for m, qq in lines:
                stock[m] -= qq * q
    need, onorder = {}, {}
    for o in b["orders"]:
        p = M.products[o["product"]]
        rem = max(0, o["qty"] - o["wip"].get(p["route"][0], 0))
        for m, q, _ in p["bom"]:
            need[m] = need.get(m, 0) + rem * q
    for p in b["purchase_orders"]:
        onorder[p["material"]] = onorder.get(p["material"], 0) + p["qty"]
    buys = []
    for m, n in need.items():
        short = n - b["stock"].get(m, 0) - onorder.get(m, 0)
        opt = M.preferred_option(m)
        if short > 0 and opt:
            buys.append(dict(material=m, supplier=opt["supplier"], qty=M.round_qty(opt, int(short * 1.1)), expedite=False))
    return dict(day=b["day"], runs=runs, overtime={}, purchases=buys)
