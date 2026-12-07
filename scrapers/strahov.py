"""
scrapers/strahov.py
Bazén Strahov – krytý 25m bazén, 6 drah.

Zdroj: týdenní PDF https://bazenstrahov.cz/wp-content/uploads/rozpis.pdf
(soubor se každý týden přepisuje, nadpis „07.12. - 13.12.2026“).

Mřížka: dny Po–So po 6 drahách, 64 sloupců po 15 min (6:00–22:00).
Obsazení je barevný obdélník s názvem nájemce:
  - barva bloku „Veřejnost“ (modrošedá) → dráha pro veřejnost
  - bílá / bez výplně                  → nepřiděleno, pro veřejnost zavřeno
  - jakákoli jiná barva                 → pronajato (klub, škola, kurz…)
Neděle v PDF není → zavřeno.

Rozvrh pro veřejnost se mění každý týden, proto scraper zapisuje i
public_hours (časy, kdy je aspoň jedna dráha pro veřejnost) – frontend jimi
přepíše open_hours z pools.json.

Název nájemce je v bloku přes víc drah uvedený jen jednou, proto buňky
stejné barvy spojujeme do souvislých oblastí a popisek bereme z oblasti.
"""
from __future__ import annotations

import io, json, re, sys
from datetime import datetime, date, timedelta
from pathlib import Path
from zoneinfo import ZoneInfo

try:
    import requests
    import pdfplumber
except ImportError as e:
    print(f"[Strahov] Chybí knihovna: {e}", file=sys.stderr)
    sys.exit(1)

PRAGUE_TZ = ZoneInfo("Europe/Prague")
PDF_URL = "https://bazenstrahov.cz/wp-content/uploads/rozpis.pdf"
HEADERS = {"User-Agent": "Mozilla/5.0 (compatible; pool-schedule-scraper/1.0)"}

TOTAL_LANES = 6
START_MIN = 6 * 60
SLOT_MIN = 15
SLOTS = (22 * 60 - START_MIN) // SLOT_MIN  # 64
DAY_KEYS = ["po", "ut", "st", "ct", "pa", "so", "ne"]
WEEK_RE = re.compile(r"(\d{1,2})\.(\d{1,2})\.\s*-\s*(\d{1,2})\.(\d{1,2})\.(\d{4})")

WHITE = (1.0, 1.0, 1.0)


def fetch(url: str) -> bytes:
    r = requests.get(url, headers=HEADERS, timeout=30)
    r.raise_for_status()
    return r.content


def window_start(now: datetime) -> date:
    return now.date() + timedelta(days=1 if now.hour >= 20 else 0)


def rgb(c) -> tuple | None:
    if isinstance(c, (int, float)):
        c = (c, c, c)
    if not isinstance(c, (tuple, list)) or len(c) != 3:
        return None
    return tuple(round(float(v), 3) for v in c)


def fmt(slot: int) -> str:
    m = START_MIN + slot * SLOT_MIN
    return f"{m // 60:02d}:{m % 60:02d}"


# ─── PDF parsing ─────────────────────────────────────────────────────────────

def parse_pdf(data: bytes) -> tuple[date, list[dict]]:
    """
    → (pondělí týdne, [den]) kde den = {"cells": {(dráha, slot): barva},
                                         "labels": {(dráha, slot): [znaky]}}
    """
    with pdfplumber.open(io.BytesIO(data)) as pdf:
        page = pdf.pages[0]
        text = page.extract_text() or ""
        wm = WEEK_RE.search(text)
        if not wm:
            raise ValueError("nenalezen týden v nadpisu PDF")
        week = date(int(wm.group(5)), int(wm.group(2)), int(wm.group(1)))

        words = page.extract_words()
        # Řádky drah: číslice 1–6 ve sloupci vlevo od mřížky (pod hlavičkou)
        digits = [w for w in words if w["text"] in {"1", "2", "3", "4", "5", "6"}
                  and w["x1"] < 50 and w["x0"] > 30]
        digits.sort(key=lambda w: w["top"])
        if not digits:
            raise ValueError("nenalezeny řádky drah")
        grid_x0 = max(w["x1"] for w in digits)

        # Pravý okraj mřížky = nejpravější svislá čára
        vlines = [r for r in page.rects if r["width"] < 1.5 and r["height"] > 20]
        grid_x1 = max(r["x1"] for r in vlines)
        # Levý okraj = první svislá čára vpravo od čísel drah
        left = [r["x0"] for r in vlines if r["x0"] >= grid_x0 - 1.5]
        grid_x0 = min(left) if left else grid_x0
        slot_w = (grid_x1 - grid_x0) / SLOTS

        rows = []  # (den, dráha, y_střed)
        day, prev = -1, None
        for w in digits:
            n = int(w["text"])
            if prev is None or n <= prev:
                day += 1
            rows.append((day, n, (w["top"] + w["bottom"]) / 2))
            prev = n
        days = [{"cells": {}, "labels": {}} for _ in range(day + 1)]

        def slot_of(x: float) -> int:
            return int(round((x - grid_x0) / slot_w))

        for r in page.rects:
            if r["width"] < 1.5 or r["height"] < 1.5:
                continue  # čáry mřížky
            if r["x1"] <= grid_x0 + 1 or r["top"] < rows[0][2] - 10:
                continue  # sloupec čísel drah, hlavička
            color = rgb(r.get("non_stroking_color"))
            if color is None:
                continue
            s0, s1 = max(slot_of(r["x0"]), 0), min(slot_of(r["x1"]), SLOTS)
            for d, n, yc in rows:
                if r["top"] - 0.5 <= yc <= r["bottom"] + 0.5:
                    for s in range(s0, s1):
                        days[d]["cells"][(n, s)] = color

        # Popisky skládáme ze znaků (extract_words trhá stěsnané popisky)
        for c in page.chars:
            if c["x0"] < grid_x0 or c["top"] < rows[0][2] - 10:
                continue
            xc, yc = (c["x0"] + c["x1"]) / 2, (c["top"] + c["bottom"]) / 2
            s = int((xc - grid_x0) // slot_w)
            best = min(rows, key=lambda r: abs(r[2] - yc))
            if abs(best[2] - yc) > 8 or not 0 <= s < SLOTS:
                continue
            d, n, _ = best
            days[d]["labels"].setdefault((n, s), []).append(c)

    return week, days


def chars_to_text(chars: list) -> str:
    """Složí znaky do textu: řádky podle výšky, mezera podle rozestupu."""
    lines: list[list] = []
    for c in sorted(chars, key=lambda c: (round(c["top"]), c["x0"])):
        if lines and abs(lines[-1][0]["top"] - c["top"]) <= 2:
            lines[-1].append(c)
        else:
            lines.append([c])
    out = []
    for ln in lines:
        txt, prev = "", None
        for c in sorted(ln, key=lambda c: c["x0"]):
            if prev is not None and c["x0"] - prev["x1"] > 0.2 * c["size"]:
                txt += " "
            txt += c["text"]
            prev = c
        out.append(txt)
    return re.sub(r"\s+", " ", " ".join(out)).strip()


def public_color(days: list[dict]) -> tuple | None:
    """Barva buněk, ve kterých je popisek „Veřejnost“ (nejčastější)."""
    votes: dict = {}
    for d in days:
        for key, label in regions(d).items():
            if "veřejnost" in label.lower():
                col = d["cells"][key]
                votes[col] = votes.get(col, 0) + 1
    return max(votes, key=votes.get) if votes else None


def regions(day: dict) -> dict:
    """(dráha, slot) → popisek souvislé oblasti stejné barvy."""
    cells, labels = day["cells"], day["labels"]
    seen, out = set(), {}
    for start in cells:
        if start in seen:
            continue
        color = cells[start]
        comp, stack = [], [start]
        seen.add(start)
        while stack:
            n, s = stack.pop()
            comp.append((n, s))
            for nb in ((n + 1, s), (n - 1, s), (n, s + 1), (n, s - 1)):
                if nb not in seen and cells.get(nb) == color:
                    seen.add(nb)
                    stack.append(nb)
        label = chars_to_text([ch for c in comp for ch in labels.get(c, [])])
        for c in comp:
            out[c] = label
    return out


# ─── Schedule ────────────────────────────────────────────────────────────────

def day_blocks(day: dict, pub: tuple) -> list[dict]:
    cells = day["cells"]
    names = regions(day)
    per_slot = []
    for s in range(SLOTS):
        colors = {n: cells.get((n, s)) for n in range(1, TOTAL_LANES + 1)}
        if all(c in (None, WHITE) for c in colors.values()):
            per_slot.append(None)  # zavřeno / nepřiděleno
            continue
        free = tuple(n for n, c in colors.items() if c == pub)
        res = tuple(n for n, c in colors.items() if c != pub)
        tenants = sorted({names.get((n, s), "") for n in res
                          if colors[n] not in (None, WHITE)} - {""})
        per_slot.append((free, res, ", ".join(tenants)))

    blocks, i = [], 0
    while i < SLOTS:
        j = i + 1
        while j < SLOTS and per_slot[j] == per_slot[i]:
            j += 1
        if per_slot[i] is not None:
            free, res, note = per_slot[i]
            blocks.append({
                "from": fmt(i), "to": fmt(j),
                "type": "klub" if res else "volno",
                "free_lanes": list(free), "reserved_lanes": list(res),
                "note": ("Pronajato: " + note) if note else "",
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

    print("[Strahov] Fetching PDF…")
    week, days = parse_pdf(fetch(PDF_URL))
    pub = public_color(days)
    if pub is None or not 5 <= len(days) <= 7:
        print(f"[Strahov] Neočekávaný formát PDF (dní: {len(days)}, barva veřejnosti: {pub})",
              file=sys.stderr)
        sys.exit(1)
    print(f"  Týden od {week}, dní v PDF: {len(days)}")

    now = datetime.now(PRAGUE_TZ)
    start = window_start(now)
    schedule, hours = {}, {}
    for i in range(7):
        d = start + timedelta(days=i)
        key = DAY_KEYS[d.weekday()]
        wd = d.weekday()
        blocks = day_blocks(days[wd], pub) if wd < len(days) else []
        schedule[key] = blocks
        hours[key] = public_ranges(blocks)
        src = "PDF" if week <= d < week + timedelta(days=7) else f"dle týdne od {week}"
        txt = ", ".join("–".join(r) for r in hours[key]) or "zavřeno"
        print(f"  {key}: {d} {src:22s} veřejnost {txt}")

    existing["pools"]["strahov"] = {
        "25m": {
            "name": "Krytý 25m",
            "total_lanes": TOTAL_LANES,
            "schedule": schedule,
            "public_hours": hours,
        }
    }
    existing["updated_at"] = now.isoformat()
    lanes_path.write_text(json.dumps(existing, ensure_ascii=False, indent=2), "utf-8")
    print("[Strahov] Done.")


if __name__ == "__main__":
    main()
