"""Deterministic message parser. Used (1) as the fallback when the LLM is unavailable, slow or returns invalid
output, and (2) as a cross-check on the LLM: when both parse a message and disagree, the fact is flagged for review."""
from __future__ import annotations

import math
import re

from .facts import Fact

STATION_ALIASES = [
    (r"\bS([1-6])\b", None),
    (r"\b(smt|print(er)?|stencil|pick[- ]and[- ]place|placement|mounter|chip ?shooter)\b", "S1"),
    (r"\b(reflow|aoi|oven)\b", "S2"),
    (r"\b(manual insertion|insertion|hand ?insert|tht line)\b", "S3"),
    (r"\b(wave( solder)?|solder pot|solder wave)\b", "S4"),
    (r"\b(ict|fct|tester|test(ing)? (station|line|bench)|test supervisor)\b", "S5"),
    (r"\b(final assembly|pack(ing)?|assembly line|packaging)\b", "S6"),
]
SUPPLIER_ALIASES = [(r"pacific[\s-]*asia|pacific", "PACIFIC-ASIA"), (r"kl[\s-]*trade|kltrade", "KLTRADE")]
NUM_WORDS = {"one": 1, "two": 2, "three": 3, "four": 4, "five": 5, "six": 6, "seven": 7, "eight": 8, "nine": 9, "ten": 10,
             "half": 0.5, "a couple of": 2, "couple of": 2, "a few": 3, "few": 3, "satu": 1, "dua": 2, "tiga": 3, "empat": 4, "lima": 5}
HEDGES = r"\b(about|around|approx|roughly|maybe|might|probably|estimate|thinks?|hopefully|not sure|tbc|will update|kira-kira|mungkin|lebih kurang|agaknya|~)"


def _num(s):
    s = s.strip().lower()
    if s in NUM_WORDS:
        return NUM_WORDS[s]
    try:
        return float(s)
    except ValueError:
        return None


def find_station(text, M, prefer_first=True):
    hits = []
    for rx, st in STATION_ALIASES:
        for m in re.finditer(rx, text, re.I):
            hits.append((m.start(), st or f"S{m.group(1)}"))
    hits.sort()
    return hits[0][1] if hits else None


def find_days(text, M, today):
    """All explicit day references, in order of appearance."""
    out = []
    for m in re.finditer(r"\bday\s*(\d{1,2})\s*(?:[-–to]+|until|till|sampai|hingga)\s*(?:day\s*)?(\d{1,2})\b", text, re.I):
        out.append((m.start(), "range", int(m.group(1)), int(m.group(2))))
    for m in re.finditer(r"\bday\s*(\d{1,2})\b", text, re.I):
        if not any(a <= m.start() <= a + 20 for a, k, *_ in out if k == "range"):
            out.append((m.start(), "day", int(m.group(1))))
    if not out:
        d = M.day_from_date_text(text)
        if d:
            out.append((0, "day", d))
    out.sort()
    return out


def rel_day(text, today):
    t = text.lower()
    if re.search(r"\b(yesterday|semalam)\b", t):
        return today - 1
    if re.search(r"\b(tomorrow|esok)\b", t) and not re.search(r"back tomorrow|ok tomorrow|siap esok|esok ok", t):
        return today + 1
    return today


def duration_days(text):
    t = text.lower()
    m = re.search(r"(\d+(?:\.\d+)?|one|two|three|four|five|six|seven|eight|nine|ten|half|a couple of|a few|satu|dua|tiga|empat|lima)\s*(?:working\s*)?(days?|hari|shifts?)", t)
    if m:
        n = _num(m.group(1)) or 1
        if m.group(2).startswith("shift"):
            n = n / 2
        return n
    m = re.search(r"(\d+(?:\.\d+)?|one|two|three|four|half)\s*(hours?|hrs?|jam)", t)
    if m:
        return (_num(m.group(1)) or 1) * 60 / 480
    if re.search(r"\b(a|one|1)\s*week|seminggu|minggu\b", t):
        return 5
    if re.search(r"back (tomorrow|by tomorrow)|ok tomorrow|siap esok|until tomorrow|rest of (the )?(day|shift)|today only|hari ini sahaja", t):
        return 1
    return None


def loss_fraction(text):
    t = text.lower()
    m = re.search(r"(\d{1,3})\s*%\s*(capacity|speed|output)", t)
    if m:
        return max(0.0, min(1.0, 1 - int(m.group(1)) / 100))
    m = re.search(r"(lose|lost|losing|down|minus|kurang)\s*(\d{1,3})\s*%", t)
    if m:
        return int(m.group(2)) / 100
    if re.search(r"\b(half|separuh|50 ?%)", t):
        return 0.5
    if re.search(r"\b(one of (two|2)|1 of 2|one tester|one head)\b", t):
        return 0.5
    if re.search(r"\b(weak|slow|degraded|reduced|partial|perlahan)\b", t) and not re.search(r"\b(down|stopped|berhenti|rosak teruk)\b", t):
        return 0.5
    return 1.0


def material_in(text, M):
    hits = [m for m in M.materials if re.search(rf"(?<![A-Z0-9-]){re.escape(m)}(?![A-Z0-9-])", text, re.I)]
    return sorted(hits, key=lambda m: text.upper().find(m.upper()))


def product_in(text, M):
    hits = [p for p in M.products if re.search(rf"\b{p}\b", text, re.I)]
    if not hits:
        for p, v in M.products.items():
            if re.search(rf"\b{re.escape(v['name'])}\b", text, re.I):
                hits.append(p)
    return sorted(hits, key=lambda p: text.upper().find(p.upper()))


def parse_message(msg: dict, M, today: int) -> list[Fact]:
    text = msg.get("text", "")
    t = text.lower()
    mid = msg.get("id", "")
    day = msg.get("day", today)
    hedged = bool(re.search(HEDGES, t))
    conf = "medium" if hedged else "high"
    facts = []

    # ---- ECN / BOM change
    if re.search(r"\becn\b|\bbom\b|engineering change|now needs|replace .* with|switch to", t) and product_in(text, M):
        prod = product_in(text, M)[0]
        mats = material_in(text, M)
        ecn = re.search(r"\b(ECN[-\s]?\d+)", text, re.I)
        days = find_days(text, M, day)
        eff = days[0][2] if days else None
        bom = M.products[prod]["bom"]
        bom_mats = {m: (q, s) for m, q, s in bom}
        remove = add = None
        qty = 1.0
        m_rep = re.search(r"replace\s+([A-Z0-9-]+)\s+(?:with|by|dengan)\s+([A-Z0-9-]+)", text, re.I)
        m_rev = re.search(r"([A-Z0-9-]+)\s+(?:is\s+|will be\s+)?(?:replaced|swapped|substituted|diganti)\s+(?:by|with|dengan)\s+([A-Z0-9-]+)", text, re.I)
        m_qty = re.search(r"(\d+(?:\.\d+)?)\s*(?:x|pcs|pc|units?|nos)\s*(?:of\s+)?([A-Z][A-Z0-9]*-[A-Z0-9-]+)", text, re.I)
        if m_rev and not m_rep:
            m_rep = m_rev
        if m_rep:
            remove, add = m_rep.group(1).upper(), m_rep.group(2).upper()
            qty = bom_mats.get(remove, (1, None))[0]
            m_q = re.search(r"(\d+(?:\.\d+)?)\s*(?:x|pcs|units?)\s*(?:per unit)?\s*(?:of\s*)?" + re.escape(add), text, re.I)
            if m_q:
                qty = float(m_q.group(1))
        elif m_qty:
            add = m_qty.group(2).upper()
            remove = add if add in bom_mats else None
            qty = float(m_qty.group(1))
        elif mats:
            add = mats[0]
            fam = add.split("-")[0]
            same = [m for m in bom_mats if m.split("-")[0] == fam and m != add]
            remove = same[0] if same else None
            qty = bom_mats.get(remove, (1, None))[0] if remove else 1.0
        station = bom_mats.get(remove, (None, None))[1] if remove else None
        if not station and add:
            station = M.products[prod]["route"][0]
        review = remove is None or (m_rep is None and m_qty is None)
        qty = int(qty) if float(qty).is_integer() else qty
        facts.append(Fact(kind="ecn", message_id=mid, ecn_id=ecn.group(1).upper().replace(" ", "-") if ecn else None, product=prod,
                          effective_day=eff, remove_material=remove, add_material=add, add_qty=qty, add_station=station,
                          confidence="medium" if review else "high", needs_review=review,
                          review_reason="replaced part inferred from the part family" if review else "",
                          summary=f"{prod}: {('replace ' + str(remove) + ' with ') if remove and remove != add else ''}{qty} x {add} per unit from {M.day_label(eff) if eff else 'unknown day'}"))
        return facts

    # ---- supplier delay
    sup = next((s for rx, s in SUPPLIER_ALIASES if re.search(rx, t)), None)
    if sup and re.search(r"delay|slip|late|push|postpone|hold|\+\s*\d+\s*days?|lewat|tertangguh", t):
        days = find_days(text, M, day)
        rng = next((x for x in days if x[1] == "range"), None)
        if rng:
            f, to = rng[2], rng[3]
        elif days:
            f = days[0][2]
            to = days[1][2] if len(days) > 1 else (99 if re.search(r"\bfrom\b|onwards|after|mulai", t) else f)
        else:
            f, to = day, 99
        m = re.search(r"\+\s*(\d+)\s*(?:working\s*)?(?:days?|hari)", t) or re.search(r"(?:lewat|tertangguh|delay)\s*(\d+)\s*(?:working\s*)?(?:days?|hari)", t) or re.search(r"(?:by|about|roughly|around|pushed|slip(?:s|ped)?|delay(?:ed)?)\s*(?:about|around|roughly|by)?\s*(\d+)\s*(?:working\s*)?days?", t) \
            or re.search(r"\((\d+)\s*working days?\)", t) or re.search(r"(\d+)\s*(?:working\s*)?days?", t)
        dd = int(m.group(1)) if m else (5 if re.search(r"week|minggu", t) else None)
        facts.append(Fact(kind="supplier_delay", message_id=mid, supplier=sup, arr_from=f, arr_to=to, delay_days=dd, confidence=conf,
                          needs_review=dd is None, review_reason="delay length not stated" if dd is None else "",
                          summary=f"{sup}: deliveries due {M.day_label(f)} to {'end' if to >= 99 else M.day_label(to)} arrive about {dd} day{'s' if dd != 1 else ''} later"))
        return facts

    # ---- quality hold
    if re.search(r"quarantin|failed inspection|on hold|qa hold|reject(ed)? lot|ditahan|tidak lulus", t):
        mats = material_in(text, M)
        m = re.search(r"(\d[\d,]*)\s*(pcs|pieces|units|unit|pc|biji)?", text)
        q = None
        for mm in re.finditer(r"(\d[\d,]*)\s*(pcs|pieces|units|pc|biji)", text, re.I):
            q = int(mm.group(1).replace(",", ""))
            break
        if mats:
            facts.append(Fact(kind="quality_hold", message_id=mid, material=mats[0], qty=q, day=rel_day(text, day), confidence="high" if q else "low",
                              needs_review=q is None, review_reason="quantity not stated" if q is None else "",
                              summary=f"{q} {mats[0]} removed from stock (quality hold)"))
            return facts

    # ---- yield drop
    if re.search(r"yield|scrap|reject rate|fallout|defect", t):
        st = find_station(text, M)
        prods = product_in(text, M)
        sc = None
        m = re.search(r"yield[^%\d]{0,40}?(\d{1,3}(?:\.\d+)?)\s*%", t)
        if m:
            sc = max(0.0, 1 - float(m.group(1)) / 100)
        m2 = re.search(r"(scrap|reject|fallout|defect)[^%\d]{0,30}?(\d{1,2}(?:\.\d+)?)\s*%", t)
        if m2:
            sc = float(m2.group(2)) / 100
        days = find_days(text, M, day)
        rng = next((x for x in days if x[1] == "range"), None)
        if rng:
            dl = list(range(rng[2], rng[3] + 1))
        else:
            n = duration_days(text)
            dl = list(range(day, day + int(math.ceil(n or 3))))
        if st and sc is not None:
            allb = re.search(r"all (boards|products)|semua", t)
            facts.append(Fact(kind="yield_drop", message_id=mid, station=st, product=None if allb or not prods else prods[0], scrap=round(sc, 4),
                              days=dl, confidence=conf, summary=f"{st} scrap about {round(sc * 100)}% for {('all products' if allb or not prods else prods[0])}, {M.day_label(dl[0])} to {M.day_label(dl[-1])}"))
            return facts

    # ---- order messages (order book is authoritative; keep for the change log)
    oid = re.search(r"\b(O\d{3,5}|RUSH\w*)\b", text)
    if oid and re.search(r"reduce|increase|change|cancel|move|pull in|push out|urgent|rush|new order|keyed in|created|must ship|batal|tukar", t):
        kind = "new_order" if re.search(r"keyed in|created|new order|urgent|rush|must ship", t) else "order_change"
        facts.append(Fact(kind=kind, message_id=mid, order_id=oid.group(1), cancel=bool(re.search(r"cancel|batal", t)) or None,
                          summary=text[:200]))
        return facts

    # ---- breakdown / capacity loss
    st = find_station(text, M)
    if st and re.search(r"down|fail|fault|broke|stop|offline|weak|leak|jam|trip|error|lost|repair|rosak|berhenti|maintenance|capacity|alarm", t):
        start = rel_day(text, day)
        fixed = re.search(r"already (fixed|back|ok|running)|back (up|online|running) (now|this morning)|dah ok|sudah ok|fixed this morning", t)
        if fixed or start < day:
            mins = None
            m = re.search(r"(\d+(?:\.\d+)?)\s*(hours?|hrs?|jam)", t)
            if m:
                mins = int(float(m.group(1)) * 60)
            facts.append(Fact(kind="past_loss", message_id=mid, station=st, start_day=start, lost_minutes=mins, confidence=conf,
                              summary=f"{st} lost about {mins or '?'} min on {M.day_label(start)}; already fixed"))
            return facts
        frac = loss_fraction(text)
        n = duration_days(text)
        review = n is None
        if n is None:
            n = 1.0
        if re.search(r"next (\d+|one|two|three|four|five) days", t):
            pass
        facts.append(Fact(kind="breakdown", message_id=mid, station=st, start_day=start, est_days=n, loss_fraction=frac,
                          confidence="low" if review else conf, needs_review=review,
                          review_reason="no repair estimate given; assumed 1 day" if review else "",
                          summary=f"{st} {'down' if frac >= 1 else f'at {round((1 - frac) * 100)}% capacity'} for about {n:g} day(s) from {M.day_label(start)}"))
        return facts

    facts.append(Fact(kind="info", message_id=mid, summary=text[:200], confidence="low"))
    return facts
