"""Structured facts extracted from free-text messages. Both the LLM parser and the rule parser must produce these,
and every fact is validated against master data before the planner may use it."""
from __future__ import annotations

from typing import Literal, Optional

from pydantic import BaseModel, Field, field_validator

KINDS = ("breakdown", "past_loss", "supplier_delay", "ecn", "quality_hold", "yield_drop", "order_change", "new_order", "info")


class Fact(BaseModel):
    kind: Literal["breakdown", "past_loss", "supplier_delay", "ecn", "quality_hold", "yield_drop", "order_change", "new_order", "info"]
    message_id: str = ""
    summary: str = Field("", max_length=400)
    confidence: Literal["high", "medium", "low"] = "high"
    # breakdown / past_loss
    station: Optional[str] = None
    start_day: Optional[int] = None
    est_days: Optional[float] = Field(None, ge=0, le=30)
    loss_fraction: Optional[float] = Field(None, ge=0, le=1)
    lost_minutes: Optional[int] = Field(None, ge=0, le=2000)
    # supplier delay
    supplier: Optional[str] = None
    arr_from: Optional[int] = None
    arr_to: Optional[int] = None
    delay_days: Optional[int] = Field(None, ge=0, le=60)
    # ecn
    ecn_id: Optional[str] = None
    product: Optional[str] = None
    effective_day: Optional[int] = None
    remove_material: Optional[str] = None
    add_material: Optional[str] = None
    add_qty: Optional[float] = Field(None, gt=0, le=100)
    add_station: Optional[str] = None
    # quality hold
    material: Optional[str] = None
    qty: Optional[int] = Field(None, ge=0, le=10 ** 6)
    day: Optional[int] = None
    # yield
    scrap: Optional[float] = Field(None, ge=0, le=0.9)
    days: Optional[list[int]] = None
    # orders (informational: the order book is the source of truth)
    order_id: Optional[str] = None
    new_qty: Optional[int] = None
    new_due: Optional[int] = None
    cancel: Optional[bool] = None
    # flags
    needs_review: bool = False
    review_reason: str = ""

    @field_validator("station", "add_station")
    @classmethod
    def _st(cls, v):
        return v.upper() if isinstance(v, str) else v


def normalise_fact(f: Fact, M) -> Fact:
    """Deterministic clean-ups applied to every fact, whoever produced it."""
    if f.kind == "ecn" and not f.remove_material and f.product in M.products and f.add_material:
        bom = {m: s for m, _, s in M.products[f.product]["bom"]}
        if f.add_material in bom:              # adding a part the product already uses = a quantity change
            f.remove_material = f.add_material
            f.add_station = f.add_station or bom[f.add_material]
    return f


def validate_fact(f: Fact, M, today: int, last_day: int) -> list[str]:
    """Returns a list of problems; empty means the fact may be used by the planner."""
    errs = []
    lo, hi = today - 5, last_day + 30

    def day_ok(name, v, required=False):
        if v is None:
            if required:
                errs.append(f"{name} missing")
            return
        if not (lo <= v <= hi):
            errs.append(f"{name}={v} outside plausible range {lo}..{hi}")

    if f.kind in ("breakdown", "past_loss"):
        if f.station not in M.cap:
            errs.append(f"unknown station {f.station}")
        day_ok("start_day", f.start_day, True)
        if f.kind == "breakdown" and f.loss_fraction is None:
            errs.append("loss_fraction missing")
    elif f.kind == "supplier_delay":
        if f.supplier not in M.suppliers:
            errs.append(f"unknown supplier {f.supplier}")
        if f.arr_to is not None and f.arr_to > hi:      # "from Day 20" / "until further notice" = open-ended window
            f.arr_to = hi
        day_ok("arr_from", f.arr_from, True)
        day_ok("arr_to", f.arr_to, True)
        if f.delay_days is None:
            errs.append("delay_days missing")
        if f.arr_from is not None and f.arr_to is not None and f.arr_to < f.arr_from:
            errs.append("arr_to before arr_from")
    elif f.kind == "ecn":
        if f.product not in M.products:
            errs.append(f"unknown product {f.product}")
        if f.add_material not in M.materials:
            errs.append(f"unknown material {f.add_material}")
        if f.remove_material and f.remove_material not in M.materials:
            errs.append(f"unknown material {f.remove_material}")
        if f.add_station not in M.cap:
            errs.append(f"unknown station {f.add_station}")
        if f.add_qty is None:
            errs.append("add_qty missing")
        day_ok("effective_day", f.effective_day, True)
        if f.product in M.products and f.remove_material and f.remove_material not in {m for m, _, _ in M.products[f.product]["bom"]}:
            errs.append(f"{f.remove_material} is not in the {f.product} BOM")
    elif f.kind == "quality_hold":
        if f.material not in M.materials:
            errs.append(f"unknown material {f.material}")
        if not f.qty:
            errs.append("qty missing")
        day_ok("day", f.day, True)
    elif f.kind == "yield_drop":
        if f.station not in M.cap:
            errs.append(f"unknown station {f.station}")
        if f.product and f.product not in M.products:
            errs.append(f"unknown product {f.product}")
        if f.scrap is None:
            errs.append("scrap missing")
        if not f.days:
            errs.append("days missing")
        for d in f.days or []:
            day_ok("days", d)
    return errs
