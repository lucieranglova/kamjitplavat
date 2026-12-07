"""
scrapers/axa.py
Lázně AXA – krytý 25m bazén, 6 drah.

Zdroj: PDF „Rozvrh hodin AXA – Bazén“ https://www.bazenaxa.cz/rozpis_%20hodin.pdf
Pravidelný týden Po–Pá, sloupce po hodinách (7-8 … 16-17, 17-22), řádky drah 1–6.
Význam barev (legenda v PDF):
  žlutá    – garantované hodiny pro veřejnost  → volno
  oranžová – dočasně volné dráhy pro veřejnost → volno
  azurová  – rezervované / obsazené hodiny     → rezervováno
Víkend: text „SOBOTA A NEDĚLE PROVOZ BAZÉNU PRO VEŘEJNOST 9 - 21 hod.“ → vše volno.

Scraper zapisuje i public_hours (časy s aspoň jednou volnou dráhou),
frontend jimi přepíše open_hours z pools.json.
"""
from __future__ import annotations

import io, json, re, sys
from datetime import datetime
from pathlib import Path
from zoneinfo import ZoneInfo

try:
    import requests
    import pdfplumber
except ImportError as e:
    print(f"[AXA] Chybí knihovna: {e}", file=sys.stderr)
    sys.exit(1)

PRAGUE_TZ = ZoneInfo("Europe/Prague")
PDF_URL = "https://www.bazenaxa.cz/rozpis_%20hodin.pdf"
HEADERS = {"User-Agent": "Mozilla/5.0 (compatible; pool-schedule-scraper/1.0)"}

TOTAL_LANES = 6
SLOT_MIN = 15
DAY_KEYS = ["po", "ut", "st", "ct", "pa", "so", "ne"]

COLORS = {
    (1.0, 1.0, 0.0): "public",     # žlutá – garantované hodiny
    (1.0, 0.6, 0.0): "temp",       # oranžová – dočasně volné dráhy
    (0.0, 1.0, 1.0): "reserved",   # azurová – rezervováno
}
COL_RE = re.compile(r"^(\d{1,2})-(\d{1,2})$")
WEEKEND_RE = re.compile(r"SOBOTA\s+A\s+NEDĚLE.*?VEŘEJNOST\s+(\d{1,2})\s*-\s*(\d{1,2})", re.I)


def fetch(url: str) -> bytes:
    r = requests.get(url, headers=HEADERS, timeout=30)
    r.raise_for_status()
    return r.content


def rgb(c) -> tuple | None:
    if isinstance(c, (int, float)):
        c = (c, c, c)
    if not isinstance(c, (tuple, list)) or len(c) != 3:
        return None
    return tuple(round(float(v), 3) for v in c)


def fmt(m: int) -> str:
    return f"{m // 60:02d}:{m % 60:02d}"


def parse_pdf(data: bytes):
    """→ (t_start, n_slots, [ {dráha: [kategorie|None]*n} pro Po–Pá ], víkend (od, do) | None)"""
    with pdfplumber.open(io.BytesIO(data)) as pdf:
        page = pdf.pages[0]
        text = page.extract_text() or ""
        words = page.extract_words()

        heads = sorted((w for w in words if COL_RE.match(w["text"])), key=lambda w: w["x0"])
        if not heads:
            raise ValueError("nenalezena hlavička s hodinami")
        # silné svislé čáry = hranice sloupců
        vlines = sorted({round((r["x0"] + r["x1"]) / 2, 1) for r in page.rects
                         if r["width"] < 3 and r["height"] > 100})
        cells = []
        for w in heads:
            xc = (w["x0"] + w["x1"]) / 2
            left = max((x for x in vlines if x < xc), default=None)
            right = min((x for x in vlines if x > xc), default=None)
            if left is None or right is None:
                raise ValueError(f"sloupec {w['text']} bez hranic")
            a, b = map(int, COL_RE.match(w["text"]).groups())
            cells.append((left, right, a * 60, b * 60))
        t_start, t_end = cells[0][2], cells[-1][3]
        n_slots = (t_end - t_start) // SLOT_MIN

        def x_to_slot(x: float) -> int:
            for x0, x1, m0, m1 in cells:
                if x0 - 1 <= x <= x1 + 1:
                    frac = min(max((x - x0) / (x1 - x0), 0), 1)
                    return int(round((m0 + frac * (m1 - m0) - t_start) / SLOT_MIN))
            return 0 if x < cells[0][0] else n_slots

        digits = sorted((w for w in words if w["text"] in {"1", "2", "3", "4", "5", "6"}
                         and w["x1"] <= cells[0][0]), key=lambda w: w["top"])
        rows, day, prev = [], -1, None
        for w in digits:
            n = int(w["text"])
            if prev is None or n <= prev:
                day += 1
            rows.append((day, n, (w["top"] + w["bottom"]) / 2))
            prev = n
        days = [{n: [None] * n_slots for n in range(1, TOTAL_LANES + 1)} for _ in range(day + 1)]

        for r in page.rects:
            cat = COLORS.get(rgb(r.get("non_stroking_color")))
            if cat is None or r["width"] < 3:
                continue
            s0, s1 = max(x_to_slot(r["x0"]), 0), min(x_to_slot(r["x1"]), n_slots)
            for d, n, yc in rows:
                if r["top"] - 0.5 <= yc <= r["bottom"] + 0.5:
                    for s in range(s0, s1):
                        days[d][n][s] = cat

        wm = WEEKEND_RE.search(text)
        weekend = (int(wm.group(1)) * 60, int(wm.group(2)) * 60) if wm else None

    return t_start, n_slots, days, weekend


def day_blocks(lanes: dict, t_start: int, n_slots: int) -> list[dict]:
    per_slot = []
    for s in range(n_slots):
        cats = {n: lanes[n][s] for n in lanes}
        if all(c is None for c in cats.values()):
            per_slot.append(None)
            continue
        free = tuple(n for n, c in cats.items() if c in ("public", "temp"))
        res = tuple(n for n, c in cats.items() if c not in ("public", "temp"))
        temp = any(c == "temp" for c in cats.values())
        per_slot.append((free, res, temp))

    blocks, i = [], 0
    while i < n_slots:
        j = i + 1
        while j < n_slots and per_slot[j] == per_slot[i]:
            j += 1
        if per_slot[i] is not None:
            free, res, temp = per_slot[i]
            blocks.append({
                "from": fmt(t_start + i * SLOT_MIN), "to": fmt(t_start + j * SLOT_MIN),
                "type": "klub" if res else "volno",
                "free_lanes": list(free), "reserved_lanes": list(res),
                "note": "Dočasně volné dráhy" if temp else ("Rezervováno" if res else ""),
            })
        i = j
    return blocks


def public_ranges(blocks: list[dict]) -> list[list[str]]:
    ranges: list[list[str]] = []
    for b in blocks:
        if not b["free_lanes"]:
            continue
        if ranges and ranges[-1][1] == b["from"]:
            ranges[-1][1] = b["to"]
        else:
            ranges.append([b["from"], b["to"]])
    return ranges


def main():
    lanes_path = Path(__file__).parent.parent / "data" / "lanes.json"
    existing = json.loads(lanes_path.read_text("utf-8")) if lanes_path.exists() \
        else {"updated_at": "", "pools": {}}
    existing.setdefault("pools", {})

    print("[AXA] Fetching PDF…")
    t_start, n_slots, days, weekend = parse_pdf(fetch(PDF_URL))
    if len(days) != 5:
        print(f"[AXA] Neočekávaný formát PDF (všedních dní: {len(days)})", file=sys.stderr)
        sys.exit(1)

    schedule, hours = {}, {}
    for i, key in enumerate(DAY_KEYS[:5]):
        schedule[key] = day_blocks(days[i], t_start, n_slots)
    for key in ("so", "ne"):
        if weekend:
            schedule[key] = [{
                "from": fmt(weekend[0]), "to": fmt(weekend[1]), "type": "volno",
                "free_lanes": list(range(1, TOTAL_LANES + 1)), "reserved_lanes": [],
                "note": "",
            }]
        else:
            print(f"[AXA] Víkendový provoz v PDF nenalezen", file=sys.stderr)
            schedule[key] = []
    for key in DAY_KEYS:
        hours[key] = public_ranges(schedule[key])
        txt = ", ".join("–".join(r) for r in hours[key]) or "zavřeno"
        print(f"  {key}: {len(schedule[key])} bloků, veřejnost {txt}")

    existing["pools"]["axa"] = {
        "25m": {
            "name": "Krytý 25m",
            "total_lanes": TOTAL_LANES,
            "schedule": schedule,
            "public_hours": hours,
        }
    }
    existing["updated_at"] = datetime.now(PRAGUE_TZ).isoformat()
    lanes_path.write_text(json.dumps(existing, ensure_ascii=False, indent=2), "utf-8")
    print("[AXA] Done.")


if __name__ == "__main__":
    main()
