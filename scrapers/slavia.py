"""
scrapers/slavia.py
Plavecký stadion Slavia Praha – krytý 25m bazén.

Zdroj: PDF harmonogramy na https://sk-slavia.cz/plavecky-stadion
  - měsíční harmonogram („Harmonogram prosinec 2026“): pro každé datum
    mřížka Dráha 1–6 × 15min sloty 6:00–22:00, v obsazeném slotu je
    dvoupísmenný kód nájemce (PL = Plavci, VP = Vodní pólo, …)
  - sezónní rozpis: totéž pro pravidelný týden Po–Ne; použije se jen pro dny,
    ke kterým ještě není měsíční harmonogram.
Dny, které v měsíčním harmonogramu chybějí (svátky, uzavírky), jsou zavřené.

PDF má textovou vrstvu, kódy čteme po znacích a podle x-souřadnice je
přiřazujeme do slotů. Popisek „06:00“ je vycentrovaný nad hodinovou buňkou
(4 sloty), začátek mřížky = jeho střed − 2 sloty, přichycený ke svislé čáře.

Pozor: sezónní rozpis uvádí „Prázdná pole nejsou automaticky veřejnost“ –
prázdná dráha znamená „nepronajato“. Veřejné časy omezuje frontend podle
open_hours v pools.json.
"""
from __future__ import annotations

import io, json, re, sys
from datetime import datetime, date, timedelta
from pathlib import Path
from urllib.parse import urljoin
from zoneinfo import ZoneInfo

try:
    import requests
    import pdfplumber
    from bs4 import BeautifulSoup
except ImportError as e:
    print(f"[Slavia] Chybí knihovna: {e}", file=sys.stderr)
    sys.exit(1)

PRAGUE_TZ = ZoneInfo("Europe/Prague")
PAGE_URL = "https://sk-slavia.cz/plavecky-stadion"
HEADERS = {
    "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
                  "(KHTML, like Gecko) Chrome/124.0.0.0 Safari/537.36",
    "Accept-Language": "cs-CZ,cs;q=0.9",
}

START_HOUR = 6
SLOT_MIN = 15
SLOTS = (22 - START_HOUR) * 60 // SLOT_MIN  # 64
DAY_KEYS = ["po", "ut", "st", "ct", "pa", "so", "ne"]

MONTHS = {
    "leden": 1, "únor": 2, "březen": 3, "duben": 4, "květen": 5, "červen": 6,
    "červenec": 7, "srpen": 8, "září": 9, "říjen": 10, "listopad": 11, "prosinec": 12,
}
WEEKDAYS = {"pondělí": 0, "úterý": 1, "středa": 2, "čtvrtek": 3,
            "pátek": 4, "sobota": 5, "neděle": 6}

DAY_LABEL_RE = re.compile(r"^(po|út|st|čt|pá|so|ne)\s+(\d{1,2})\.\s*(\d{1,2})\.$", re.I)
LANE_RE = re.compile(r"^Dráha\s*(\d+)$")
LEGEND_RE = re.compile(r"([A-ZÁ-Ž]{2})\s*=\s*([^•\n]+?)\s*(?=•|$)", re.M)


def fetch(url: str) -> bytes:
    r = requests.get(url, headers=HEADERS, timeout=30)
    r.raise_for_status()
    return r.content


def find_pdf_links(html: bytes) -> list[str]:
    soup = BeautifulSoup(html, "html.parser")
    links = []
    for a in soup.find_all("a", href=True):
        href = a["href"]
        if "harmonogram" in href.lower() and href.lower().endswith(".pdf"):
            links.append(urljoin(PAGE_URL, href))
    return list(dict.fromkeys(links))


def window_start(now: datetime) -> date:
    return now.date() + timedelta(days=1 if now.hour >= 20 else 0)


# ─── PDF parsing ─────────────────────────────────────────────────────────────

def group_lines(chars: list, tol: float = 2.0) -> list[list]:
    """Seskupí znaky do řádků podle svislé pozice."""
    lines: list[list] = []
    for c in sorted(chars, key=lambda c: (round(c["top"]), c["x0"])):
        if lines and abs(lines[-1][0]["top"] - c["top"]) <= tol:
            lines[-1].append(c)
        else:
            lines.append([c])
    return [sorted(l, key=lambda c: c["x0"]) for l in lines]


def text_of(chars: list) -> str:
    out, prev = "", None
    for c in chars:
        if prev is not None and c["x0"] - prev["x1"] > 1.5:
            out += " "
        out += c["text"]
        prev = c
    return out.strip()


def parse_page(page) -> list[dict]:
    """
    Vrátí seznam sekcí {"label": str, "lanes": {n: [kód|None]*SLOTS}}
    – jedna sekce = jeden den (datum nebo den v týdnu).
    """
    words = page.extract_words()
    headers = sorted((w for w in words if w["text"] == "06:00"), key=lambda w: w["top"])
    ends = {round(w["top"]): w for w in words if w["text"] == "21:00"}
    vlines = sorted({round(l["x0"], 2) for l in page.lines if abs(l["x0"] - l["x1"]) < 0.5})

    sections = []
    lines = group_lines(page.chars)
    for hi, h in enumerate(headers):
        h21 = ends.get(round(h["top"]))
        if not h21:
            continue
        slot_w = (h21["x0"] - h["x0"]) / ((21 - START_HOUR) * 60 / SLOT_MIN)
        # Popisek hodiny je vycentrovaný nad hodinovou buňkou (4 sloty)
        est = (h["x0"] + h["x1"]) / 2 - 2 * slot_w
        near = [x for x in vlines if abs(x - est) <= slot_w / 2]
        grid_x0 = min(near, key=lambda x: abs(x - est)) if near else est
        top_limit = headers[hi + 1]["top"] - 1 if hi + 1 < len(headers) else page.height

        label = None
        lanes: dict[int, list] = {}
        for ln in lines:
            top = ln[0]["top"]
            if abs(top - h["top"]) <= 2:
                label = text_of([c for c in ln if c["x1"] <= grid_x0 + 1])
                continue
            if not (h["top"] + 2 < top < top_limit):
                continue
            m = LANE_RE.match(text_of([c for c in ln if c["x1"] <= grid_x0 + 1]))
            if not m:
                continue  # Dětský bazén, poznámky…
            slots: list = [None] * SLOTS
            for c in ln:
                if c["x0"] < grid_x0 - 0.5 or not c["text"].strip():
                    continue
                center = (c["x0"] + c["x1"]) / 2
                s = int((center - grid_x0) // slot_w)
                if 0 <= s < SLOTS:
                    slots[s] = (slots[s] or "") + c["text"]
            lanes[int(m.group(1))] = slots
        if label and lanes:
            sections.append({"label": label, "lanes": lanes})
    return sections


def parse_pdf(data: bytes) -> dict:
    """
    → {"kind": "month"|"season", "days": {date|weekday: lanes}, "legend": {...}}
    """
    with pdfplumber.open(io.BytesIO(data)) as pdf:
        first = (pdf.pages[0].extract_text() or "")
        title = first.splitlines()[0] if first else ""
        sections = [s for p in pdf.pages for s in parse_page(p)]

    result = {"title": title, "legend": {}, "days": {}}
    # Kód může být v legendě dvakrát (HA = HARANT • HA = Harant) – platí první
    for code, name in LEGEND_RE.findall(first):
        result["legend"].setdefault(code, name.strip())

    m = re.match(r"\s*(\w+)\s+(\d{4})", title.lower())
    if m and m.group(1) in MONTHS:
        result["kind"] = "month"
        year, month = int(m.group(2)), MONTHS[m.group(1)]
        result["month"] = (year, month)
        for s in sections:
            dm = DAY_LABEL_RE.match(s["label"])
            if dm and int(dm.group(3)) == month:
                result["days"][date(year, month, int(dm.group(2)))] = s["lanes"]
    elif "sezón" in title.lower():
        result["kind"] = "season"
        for s in sections:
            wd = WEEKDAYS.get(s["label"].strip().lower())
            if wd is not None:
                result["days"][wd] = s["lanes"]
    else:
        result["kind"] = "unknown"
    return result


# ─── Schedule ────────────────────────────────────────────────────────────────

def fmt(slot: int) -> str:
    m = START_HOUR * 60 + slot * SLOT_MIN
    return f"{m // 60:02d}:{m % 60:02d}"


def lanes_to_blocks(lanes: dict, total: int, legend: dict) -> list[dict]:
    per_slot = []
    for s in range(SLOTS):
        free, res, codes = [], [], set()
        for n in range(1, total + 1):
            code = lanes.get(n, [None] * SLOTS)[s]
            if code:
                res.append(n)
                codes.add(code)
            else:
                free.append(n)
        names = sorted({legend.get(c, c) for c in codes})
        note = ("Pronajato: " + ", ".join(names)) if names else ""
        per_slot.append((tuple(free), tuple(res), note))

    blocks = []
    i = 0
    while i < SLOTS:
        j = i + 1
        while j < SLOTS and per_slot[j] == per_slot[i]:
            j += 1
        free, res, note = per_slot[i]
        blocks.append({
            "from": fmt(i), "to": fmt(j),
            "type": "klub" if res else "volno",
            "free_lanes": list(free), "reserved_lanes": list(res),
            "note": note,
        })
        i = j
    return blocks


def build_schedule(pdfs: list[dict], start: date) -> tuple[dict, int, dict]:
    months = {p["month"]: p for p in pdfs if p["kind"] == "month"}
    season = next((p for p in pdfs if p["kind"] == "season"), None)

    all_lanes = [n for p in pdfs for d in p["days"].values() for n in d]
    total = max(all_lanes) if all_lanes else 6
    legend: dict = {}
    for p in pdfs:
        for k, v in p["legend"].items():
            legend.setdefault(k, v)

    schedule, sources = {}, {}
    for i in range(7):
        d = start + timedelta(days=i)
        key = DAY_KEYS[d.weekday()]
        mp = months.get((d.year, d.month))
        if mp is not None:
            lanes = mp["days"].get(d)
            schedule[key] = lanes_to_blocks(lanes, total, legend) if lanes else []
            sources[key] = f"{d} měsíční" + ("" if lanes else " (zavřeno)")
        elif season is not None and d.weekday() in season["days"]:
            schedule[key] = lanes_to_blocks(season["days"][d.weekday()], total, legend)
            sources[key] = f"{d} sezónní"
        else:
            sources[key] = f"{d} bez dat"
    return schedule, total, sources


def main():
    lanes_path = Path(__file__).parent.parent / "data" / "lanes.json"
    existing = json.loads(lanes_path.read_text("utf-8")) if lanes_path.exists() \
        else {"updated_at": "", "pools": {}}
    existing.setdefault("pools", {})

    print("[Slavia] Fetching page…")
    links = find_pdf_links(fetch(PAGE_URL))
    print(f"  PDF: {len(links)}")

    pdfs = []
    for url in links:
        try:
            parsed = parse_pdf(fetch(url))
        except Exception as e:
            print(f"  ✗ {url}: {e}", file=sys.stderr)
            continue
        print(f"  {parsed['kind']:7s} {len(parsed['days']):2d} dní  {parsed['title'][:40]!r}")
        if parsed["kind"] != "unknown" and parsed["days"]:
            pdfs.append(parsed)

    now = datetime.now(PRAGUE_TZ)
    schedule, total, sources = build_schedule(pdfs, window_start(now))
    for key in DAY_KEYS:
        print(f"  {key}: {sources.get(key, '-'):28s} {len(schedule.get(key, []))} bloků")

    if not any(schedule.values()):
        print("[Slavia] Prázdný rozvrh – data nezapisuji", file=sys.stderr)
        sys.exit(1)

    existing["pools"]["slavia"] = {
        "25m": {
            "name": "Krytý 25m",
            "total_lanes": total,
            "schedule": schedule,
        }
    }
    existing["updated_at"] = now.isoformat()
    lanes_path.write_text(json.dumps(existing, ensure_ascii=False, indent=2), "utf-8")
    print("[Slavia] Done.")


if __name__ == "__main__":
    main()
