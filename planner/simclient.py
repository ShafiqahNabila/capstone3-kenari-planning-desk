"""Two ways to talk to the simulator with the same interface:
  HttpSim   - the real HTTP API (used by the service and the live run)
  LocalSim  - imports the simulator in-process (only for fast offline evaluation)."""
from __future__ import annotations

import json
import os
import sys
import urllib.error
import urllib.request


class HttpSim:
    def __init__(self, base="http://127.0.0.1:8090", timeout=10.0):
        self.base = base.rstrip("/")
        self.timeout = timeout

    def _call(self, path, body=None, method=None):
        data = json.dumps(body).encode() if body is not None else None
        req = urllib.request.Request(self.base + path, data=data, method=method or ("POST" if data is not None else "GET"),
                                     headers={"Content-Type": "application/json"})
        try:
            with urllib.request.urlopen(req, timeout=self.timeout) as r:
                return json.load(r)
        except urllib.error.HTTPError as e:
            try:
                return dict(json.load(e), http_status=e.code)
            except Exception:
                return dict(error=str(e), http_status=e.code)

    def master(self):
        return self._call("/master")

    def briefing(self):
        return self._call("/briefing")

    def submit(self, plan, dry_run=False):
        return self._call("/plan" + ("?dry_run=1" if dry_run else ""), plan)

    def report(self):
        return self._call("/report")

    def reset(self, scenario):
        return self._call("/reset", dict(scenario=scenario))

    def clock(self):
        return self._call("/clock")


class LocalSim:
    def __init__(self, sim_app_dir, scenario_path):
        if sim_app_dir not in sys.path:
            sys.path.insert(0, sim_app_dir)
        import master as SM  # noqa: E402  (the simulator's own module)
        from sim import Sim  # noqa: E402
        self.SM = SM
        self.sim = Sim(scenario_path)

    def master(self):
        SM = self.SM
        return dict(stations={k: dict(name=v[0], capacity_min_per_day=v[1], setup_min=v[2]) for k, v in SM.STATIONS.items()},
                    overtime=dict(max_min_per_station_per_day=SM.OT_MAX_MIN, cost_per_min=SM.OT_COST_PER_MIN),
                    products={k: dict(name=v[0], routing_min_per_unit=v[1], bom=[dict(material=m, qty=q, station=s) for m, q, s in v[2]]) for k, v in SM.PRODUCTS.items()},
                    materials={k: dict(name=v[0], unit_cost=v[1], supplier_options=[dict(supplier=o[0], lead_days=o[1], moq=o[2], order_multiple=o[3], price_factor=o[4]) for o in v[2]]) for k, v in SM.MATERIALS.items()},
                    suppliers=SM.SUPPLIERS, expedite=dict(lead_days=SM.EXPEDITE_LEAD, price_factor=SM.EXPEDITE_PREMIUM),
                    costs=dict(holding_rate_per_day=SM.HOLD_RATE), calendar=self.sim.sc.get("calendar", {}))

    def briefing(self):
        b = json.loads(json.dumps(self.sim.briefing()))
        for m in b["inbox"]:
            m.setdefault("from", m.get("from_"))
        return b

    def submit(self, plan, dry_run=False):
        return json.loads(json.dumps(self.sim.submit(plan, dry_run=dry_run)))

    def report(self):
        return self.sim.report()

    def inject(self, e):
        return self.sim.inject(e)
