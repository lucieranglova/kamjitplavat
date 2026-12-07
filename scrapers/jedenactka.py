"""
scrapers/jedenactka.py
Plavecký areál Jedenáctka (Aqua Sport Club) – 25m bazén, 5 drah.

Zdroj: týdenní PDF „Rozpis obsazenosti bazénu 25M od <datum>“, odkaz je na
https://www.aquasportclub.cz/obsazenost-bazenu/ (název souboru se každý
týden mění).

Obsazenost je v PDF vyjádřená BARVOU buněk (legenda: „Modré a barevně
neoznačené dráhy jsou určené pro veřejnost“):
  modrá   – kondiční dráha pro veřejnost → volno
  bílá    – veřejnost                    → volno
  zelená  – plavecký oddíl               → klub
  růžová  – kurzy plavání                → kurzy
  červená – plavání ZŠ                   → celý bazén zavřený pro veřejnost
            (web: „V době výuky základních škol jsou všechny bazény pro
            veřejnost uzavřeny“)

Časové sloupce mají různou šířku (6:30–7:00, 7:00–8:00, 8:00–8:45, …),
x-souřadnici proto převádíme na čas podle hlaviček buněk, uvnitř buňky
lineárně (barevný blok může začínat v půlce buňky).
"""
from __future__ import annotations

import io, json, re, sys
from datetime import datetime, date, timedelta
from pathlib import Path
from zoneinfo import ZoneInfo

try:
    import requests
    import pdfplumber
    from bs4 import BeautifulSoup
except ImportError as e:
    print(f"[Jedenáctka] Chybí knihovna: {e}", file=sys.stderr)
    sys.exit(1)

PRAGUE_TZ = ZoneInfo("Europe/Prague")
PAGE_URL = "https://www.aquasportclub.cz/obsazenost-bazenu/"
# Pozor: web vrací HTTP 455 na plný „Windows Chrome“ User-Agent
HEADERS = {
    "User-Agent": "Mozilla/5.0 (compatible; pool-schedule-scraper/1.0)",
    "Accept-Language": "cs-CZ,cs;q=0.9",
}

TOTAL_LANES = 5
SLOT_MIN = 5
DAY_KEYS = ["po", "ut", "st", "ct", "pa", "so", "ne"]

# Barvy výplně (RGB) → kategorie
COLORS = {
    (0.0, 0.69, 0.941):    "public",   # modrá – kondiční dráhy pro veřejnost
    (1.0, 1.0, 1.0):       "public",   # bílá
    (0.0, 0.69, 0.314):    "club",     # zelená – plavecký oddíl
    (0.902, 0.722, 0.718): "course",   # růžová – kurzy plavání
    (1.0, 0.0, 0.0):       "school",   # červená – plavání ZŠ
}
TIME_RE = re.compile(r"^(\d{1,2}):(\d{2})$")
WEEK_RE = re.compile(r"od\s+(\d{1,2})\.\s*(\d{1,2})\.\s*(\d{4})")


def fetch(url: str) -> bytes:
    r = requests.get(url, headers=HEADERS, timeout=30)
    r.raise_for_status()
    return r.content


def find_pdf_link(html: bytes) -> str | None:
    soup = BeautifulSoup(html, "html.parser")
    for a in soup.find_all("a", href=True):
        h = a["href"]
        if h.lower().endswith(".pdf") and "rozpis-obsazenosti" in h.lower() and "25" in h:
            return h
    return None


def window_start(now: datetime) -> date:
    return now.date() + timedelta(days=1 if now.hour >= 20 else 0)


def color_key(c) -> tuple | None:
    if isinstance(c, (int, float)):
        c = (c, c, c)
    if not isinstance(c, (tuple, list)) or len(c) != 3:
        return None
    return tuple(round(float(v), 3) for v in c)


def mins(t: str) -> int:
    h, m = t.split(":")
    return int(h) * 60 + int(m)


# ─── PDF parsing ─────────────────────────────────────────────────────────────

def header_cells(page) -> list[tuple[float, float, int, int]]:
    """Vrátí [(x0, x1, od_min, do_min)] pro časové sloupce hlavičky."""
    words = page.extract_words()
    first = next(w for w in words if TIME_RE.match(w["text"]))
    row = sorted((w for w in words if abs(w["top"] - first["top"]) < 2
                  and TIME_RE.match(w["text"])), key=lambda w: w["x0"])
    # svislé hranice buněk v pásu hlavičky
    edges = set()
    for obj in page.lines + page.rects:
        if obj["width"] < 1.5 and obj["top"] <= first["top"] + 1 and obj["bottom"] >= first["bottom"] - 1:
            edges.add(round((obj["x0"] + obj["x1"]) / 2, 1))
    edges = sorted(edges)

    pairs = [(row[i], row[i + 1]) for i in range(0, len(row) - 1, 2)]
    cells = []
    for left, right in zip(edges, edges[1:]):
        inside = [(a, b) for a, b in pairs if left <= (a["x0"] + b["x1"]) / 2 <= right]
        # Některé sousední buňky nemají v hlavičce oddělovací čáru
        # (11:55–12:15 | 12:15–13:00) – dělíme mezi jejich popisky.
        bounds = [left]
        for (_, b1), (a2, _) in zip(inside, inside[1:]):
            bounds.append((b1["x1"] + a2["x0"]) / 2)
        bounds.append(right)
        for (a, b), x0, x1 in zip(inside, bounds, bounds[1:]):
            cells.append((x0, x1, mins(a["text"]), mins(b["text"])))
    if len(cells) != len(pairs):
        raise ValueError(f"hlavička: {len(pairs)} časů, ale {len(cells)} buněk")
    return cells


def x_to_min(x: float, cells) -> float:
    if x <= cells[0][0]:
        return cells[0][2]
    for x0, x1, t0, t1 in cells:
        if x0 - 0.5 <= x <= x1 + 0.5:
            frac = min(max((x - x0) / (x1 - x0), 0), 1)
            return t0 + frac * (t1 - t0)
    return cells[-1][3]


def parse_pdf(data: bytes) -> tuple[date | None, list[dict], int]:
    """→ (pondělí týdne, [{dráha: [kategorie]*n} pro Po…Ne], začátek mřížky v min)"""
    with pdfplumber.open(io.BytesIO(data)) as pdf:
        page = pdf.pages[0]
        text = page.extract_text() or ""
        wm = WEEK_RE.search(text)
        week = date(int(wm.group(3)), int(wm.group(2)), int(wm.group(1))) if wm else None

        cells = header_cells(page)
        t_start, t_end = cells[0][2], cells[-1][3]
        n_slots = (t_end - t_start) // SLOT_MIN

        # řádky drah: číslice 1–5 v levém sloupci, po pěti = jeden den
        digits = sorted((w for w in page.extract_words()
                         if w["text"] in {"1", "2", "3", "4", "5"} and w["x1"] < cells[0][0]),
                        key=lambda w: w["top"])
        rows = []  # (den, dráha, y_střed)
        day, prev = -1, None
        for w in digits:
            n = int(w["text"])
            if n == 1 or prev is None or n <= prev:
                day += 1
            rows.append((day, n, (w["top"] + w["bottom"]) / 2))
            prev = n

        days = [{n: ["public"] * n_slots for n in range(1, TOTAL_LANES + 1)}
                for _ in range(max(day + 1, 0))]

        # barevné buňky v pořadí kreslení (pozdější přepisuje dřívější)
        for r in page.rects:
            if r["width"] < 1.5 or r["height"] < 1.5:
                continue
            cat = COLORS.get(color_key(r.get("non_stroking_color")))
            if cat is None:
                continue
            a = x_to_min(r["x0"], cells)
            b = x_to_min(r["x1"], cells)
            s0 = int(round((a - t_start) / SLOT_MIN))
            s1 = int(round((b - t_start) / SLOT_MIN))
            if s1 <= s0:
                continue
            for d, n, yc in rows:
                if r["top"] - 0.5 <= yc <= r["bottom"] + 0.5 and r["x1"] > cells[0][0]:
                    lane = days[d][n]
                    for s in range(max(s0, 0), min(s1, n_slots)):
                        lane[s] = cat

    return week, days, t_start


# ─── Schedule ────────────────────────────────────────────────────────────────

def fmt(m: int) -> str:
    return f"{m // 60:02d}:{m % 60:02d}"


def day_blocks(lanes: dict, t_start: int) -> list[dict]:
    n_slots = len(lanes[1])
    per_slot = []
    for s in range(n_slots):
        cats = {n: lanes[n][s] for n in lanes}
        if "school" in cats.values():
            per_slot.append(((), tuple(range(1, TOTAL_LANES + 1)), "kurzy",
                             "Plavání ZŠ – pro veřejnost zavřeno"))
            continue
        free = tuple(n for n, c in cats.items() if c == "public")
        res = tuple(n for n, c in cats.items() if c != "public")
        kinds = {cats[n] for n in res}
        notes = []
        if "club" in kinds:
            notes.append("Plavecký oddíl")
        if "course" in kinds:
            notes.append("Kurzy plavání")
        typ = "volno" if not res else ("kurzy" if kinds == {"course"} else "klub")
        per_slot.append((free, res, typ, ", ".join(notes)))

    blocks, i = [], 0
    while i < n_slots:
        j = i + 1
        while j < n_slots and per_slot[j] == per_slot[i]:
            j += 1
        free, res, typ, note = per_slot[i]
        blocks.append({
            "from": fmt(t_start + i * SLOT_MIN), "to": fmt(t_start + j * SLOT_MIN),
            "type": typ, "free_lanes": list(free), "reserved_lanes": list(res),
            "note": note,
        })
        i = j
    return blocks


def main():
    lanes_path = Path(__file__).parent.parent / "data" / "lanes.json"
    existing = json.loads(lanes_path.read_text("utf-8")) if lanes_path.exists() \
        else {"updated_at": "", "pools": {}}
    existing.setdefault("pools", {})

    print("[Jedenáctka] Fetching page…")
    url = find_pdf_link(fetch(PAGE_URL))
    if not url:
        print("[Jedenáctka] Odkaz na PDF nenalezen", file=sys.stderr)
        sys.exit(1)
    print(f"  PDF: {url.rsplit('/', 1)[-1]}")

    week, days, t_start = parse_pdf(fetch(url))
    if len(days) != 7 or week is None:
        print(f"[Jedenáctka] Neočekávaný formát PDF (dní: {len(days)}, týden: {week})",
              file=sys.stderr)
        sys.exit(1)
    print(f"  Týden od {week}")

    now = datetime.now(PRAGUE_TZ)
    start = window_start(now)
    schedule = {}
    for i in range(7):
        d = start + timedelta(days=i)
        key = DAY_KEYS[d.weekday()]
        schedule[key] = day_blocks(days[d.weekday()], t_start)
        src = "PDF" if week <= d < week + timedelta(days=7) else f"dle týdne od {week}"
        free = sum(1 for b in schedule[key] if b["free_lanes"])
        print(f"  {key}: {d} {src:22s} {len(schedule[key])} bloků ({free} s volnými drahami)")

    existing["pools"]["jedenactka"] = {
        "25m": {
            "name": "25m bazén",
            "total_lanes": TOTAL_LANES,
            "schedule": schedule,
        }
    }
    existing["updated_at"] = now.isoformat()
    lanes_path.write_text(json.dumps(existing, ensure_ascii=False, indent=2), "utf-8")
    print("[Jedenáctka] Done.")


if __name__ == "__main__":
    main()
