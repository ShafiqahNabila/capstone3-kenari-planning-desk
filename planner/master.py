"""Master data loaded from GET /master, in a shape the planner can use quickly."""
from __future__ import annotations

import re


class Master:
    def __init__(self, m: dict):
        self.raw = m
        self.stations = sorted(m["stations"])
        self.station_name = {s: v["name"] for s, v in m["stations"].items()}
        self.cap = {s: v["capacity_min_per_day"] for s, v in m["stations"].items()}
        self.setup = {s: v["setup_min"] for s, v in m["stations"].items()}
        self.ot_max = m["overtime"]["max_min_per_station_per_day"]
        self.ot_cost = m["overtime"]["cost_per_min"]
        self.products = {}
        for p, v in m["products"].items():
            route = sorted(v["routing_min_per_unit"])
            self.products[p] = dict(name=v["name"], route=route, ct=dict(v["routing_min_per_unit"]),
                                    bom=[(b["material"], b["qty"], b["station"]) for b in v["bom"]])
        self.materials = {}
        for k, v in m["materials"].items():
            self.materials[k] = dict(name=v["name"], cost=v["unit_cost"], options=v["supplier_options"])
        self.suppliers = m["suppliers"]
        self.exp_lead = m["expedite"]["lead_days"]
        self.exp_factor = m["expedite"]["price_factor"]
        self.hold_rate = m["costs"]["holding_rate_per_day"]
        self.calendar = {int(k): v for k, v in (m.get("calendar") or {}).items()}

    # ---- helpers
    def option(self, material, supplier):
        for o in self.materials[material]["options"]:
            if o["supplier"] == supplier:
                return o
        return None

    def preferred_option(self, material):
        """Score-aware supplier choice: the base purchase price is not part of the score, so the shortest lead wins."""
        opts = self.materials[material]["options"]
        return sorted(opts, key=lambda o: (o["lead_days"], o["moq"]))[0] if opts else None

    def round_qty(self, opt, qty):
        qty = max(qty, opt["moq"])
        mult = opt["order_multiple"]
        return int(-(-qty // mult) * mult)

    def day_label(self, d):
        if d in self.calendar:
            parts = self.calendar[d].split()
            return f"Day {d} ({' '.join(parts[:3])})"
        return f"Day {d}"

    def day_from_date_text(self, text):
        """'Thu 24 Dec' -> working day number, if it is in the calendar."""
        for d, lbl in self.calendar.items():
            parts = lbl.split()
            if len(parts) >= 3 and re.search(rf"\b{int(parts[1])}\s+{parts[2]}\b", text, re.I):
                return d
        return None
