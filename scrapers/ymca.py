"""
scrapers/ymca.py
YMCA zveřejňuje rozvrh bazénu jako veřejný Google Calendar (iCal feed).

Pravidelný rozvrh je v kalendáři uložený jako opakované události (RRULE)
s výjimkami (EXDATE, RECURRENCE-ID), proto je rozbalujeme knihovnou
recurring-ical-events, která to i časová pásma řeší správně.

Klasifikace událostí:
  - „uzavřen“, „odstávka“, „closed“      → bazén zavřený (celodenní = celý den)
  - „Veřejnost“ / „Public swimming“      → volno, „N dráhy“ = jen N drah volných
  - „ZRUŠENO“, „NENÍ“, STATUS:CANCELLED → ignorováno
  - ostatní (aquaerobik, floatfit, …)    → celý bazén obsazený (kurzy / klub)
Mezi událostmi je bazén pro veřejnost zavřený (žádný blok).

Bereme 7 dní dopředu od dneška (po 20:00 od zítřka – noční běh je ve 22:00),
takže každý klíč dne (po…ne) odpovídá nejbližšímu nadcházejícímu dni.
"""
from __future__ import annotations

import json, re, sys
from datetime import datetime, date, timedelta
from pathlib import Path
from zoneinfo import ZoneInfo

try:
    import requests
    import icalendar
    import recurring_ical_events
except ImportError as e:
    print(f"[YMCA] Chybí knihovna: {e}", file=sys.stderr)
    sys.exit(1)

PRAGUE_TZ = ZoneInfo("Europe/Prague")
ICAL_URL = (
    "https://calendar.google.com/calendar/ical/"
    "k8pk9qrn84290s101ss3mn7eqk%40group.calendar.google.com/public/basic.ics"
)
HEADERS = {"User-Agent": "Mozilla/5.0 Chrome/124.0.0.0"}

TOTAL_LANES = 3
SLOT_MIN = 5
SLOTS_PER_DAY = 24 * 60 // SLOT_MIN
DAY_KEYS = ["po", "ut", "st", "ct", "pa", "so", "ne"]

CLOSED_RE    = re.compile(r"uzav|odstáv|closed", re.I)
CANCELLED_RE = re.compile(r"zrušen|\bnení\b|cancel", re.I)
PUBLIC_RE    = re.compile(r"veřejnost|verejnost|public", re.I)
LANES_RE     = re.compile(r"(\d+)\s*(?:dráh|drah|lane)", re.I)
COURSE_RE    = re.compile(r"aqua|aqa|float|kurz|lekc|cvič|škol", re.I)


def fetch_ical() -> bytes:
    r = requests.get(ICAL_URL, headers=HEADERS, timeout=30)
    r.raise_for_status()
    print(f"  iCal: {len(r.content)} B")
    return r.content


def window_start(now: datetime) -> date:
    return now.date() + timedelta(days=1 if now.hour >= 20 else 0)


def classify(summary: str) -> dict | None:
    """Vrátí stav slotu pro událost, nebo None pro zrušenou událost."""
    if CLOSED_RE.search(summary):
        return {"kind": "closed"}
    if CANCELLED_RE.search(summary):
        return None
    if PUBLIC_RE.search(summary):
        m = LANES_RE.search(summary)
        free = min(int(m.group(1)), TOTAL_LANES) if m else TOTAL_LANES
        return {"kind": "public", "free": free}
    label = re.split(r"\s+-\s*|\s+–\s*", summary)[0].strip() or summary
    return {
        "kind": "busy",
        "type": "kurzy" if COURSE_RE.search(summary) else "klub",
        "note": label,
    }


# Priorita, když se události překrývají: zavřeno > obsazeno > veřejnost
PRIORITY = {"closed": 3, "busy": 2, "public": 1}


def build_schedule(cal, start: date) -> dict:
    end = start + timedelta(days=7)
    occurrences = recurring_ical_events.of(cal).between(start, end)

    # day_key -> pole slotů (stav nebo None)
    days = {}
    day_dates = {}
    for i in range(7):
        d = start + timedelta(days=i)
        key = DAY_KEYS[d.weekday()]
        days[key] = [None] * SLOTS_PER_DAY
        day_dates[key] = d

    def put(key, a, b, state):
        slots = days[key]
        for s in range(max(a, 0), min(b, SLOTS_PER_DAY)):
            if slots[s] is None or PRIORITY[state["kind"]] >= PRIORITY[slots[s]["kind"]]:
                slots[s] = state

    for ev in occurrences:
        if str(ev.get("STATUS", "")).upper() == "CANCELLED":
            continue
        summary = str(ev.get("SUMMARY", "")).strip()
        state = classify(summary)
        if state is None:
            continue

        dtstart = ev["DTSTART"].dt
        dtend = ev["DTEND"].dt if "DTEND" in ev else None

        if not isinstance(dtstart, datetime):  # celodenní událost
            if state["kind"] != "closed":
                continue
            last = dtend - timedelta(days=1) if dtend else dtstart
            d = dtstart
            while d <= last:
                key = DAY_KEYS[d.weekday()]
                if day_dates.get(key) == d:
                    put(key, 0, SLOTS_PER_DAY, state)
                d += timedelta(days=1)
            continue

        s_dt = dtstart.astimezone(PRAGUE_TZ)
        e_dt = (dtend or dtstart).astimezone(PRAGUE_TZ)
        d = s_dt.date()
        while d <= e_dt.date():
            key = DAY_KEYS[d.weekday()]
            if day_dates.get(key) == d:
                a = (s_dt.hour * 60 + s_dt.minute) // SLOT_MIN if d == s_dt.date() else 0
                b = -(-(e_dt.hour * 60 + e_dt.minute) // SLOT_MIN) if d == e_dt.date() else SLOTS_PER_DAY
                put(key, a, b, state)
            d += timedelta(days=1)

    return {key: slots_to_blocks(slots) for key, slots in days.items()}


def fmt(slot: int) -> str:
    m = slot * SLOT_MIN
    return f"{m // 60:02d}:{m % 60:02d}"


def state_block(state: dict) -> dict:
    if state["kind"] == "public":
        n = state["free"]
        return {
            "type": "volno" if n == TOTAL_LANES else "klub",
            "free_lanes": list(range(1, n + 1)),
            "reserved_lanes": list(range(n + 1, TOTAL_LANES + 1)),
            "note": "" if n == TOTAL_LANES else "Část drah rezervována",
        }
    return {
        "type": state["type"],
        "free_lanes": [],
        "reserved_lanes": list(range(1, TOTAL_LANES + 1)),
        "note": state["note"],
    }


def slots_to_blocks(slots: list) -> list:
    blocks = []
    i = 0
    while i < len(slots):
        st = slots[i]
        j = i + 1
        while j < len(slots) and slots[j] == st:
            j += 1
        if st is not None and st["kind"] != "closed":
            blocks.append({"from": fmt(i), "to": fmt(j) if j < SLOTS_PER_DAY else "24:00",
                           **state_block(st)})
        i = j
    return blocks


def main():
    lanes_path = Path(__file__).parent.parent / "data" / "lanes.json"
    existing = json.loads(lanes_path.read_text("utf-8")) if lanes_path.exists() \
        else {"updated_at": "", "pools": {}}
    existing.setdefault("pools", {})

    print("[YMCA] Fetching iCal…")
    cal = icalendar.Calendar.from_ical(fetch_ical())

    now = datetime.now(PRAGUE_TZ)
    start = window_start(now)
    schedule = build_schedule(cal, start)

    for key in DAY_KEYS:
        blocks = schedule.get(key, [])
        volno = sum(1 for b in blocks if b["free_lanes"])
        print(f"  {key}: {len(blocks)} bloků ({volno} s volnými drahami)")

    if not any(schedule.values()):
        print("[YMCA] Prázdný rozvrh – data nezapisuji", file=sys.stderr)
        sys.exit(1)

    existing["pools"]["ymca"] = {
        "25m": {
            "name": "Podzemní 25m",
            "total_lanes": TOTAL_LANES,
            "schedule": schedule,
        }
    }
    existing["updated_at"] = now.isoformat()
    lanes_path.write_text(json.dumps(existing, ensure_ascii=False, indent=2), "utf-8")
    print(f"[YMCA] Done ({start} – {start + timedelta(days=6)}).")


if __name__ == "__main__":
    main()
