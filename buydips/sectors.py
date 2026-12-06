"""Sector performance: how each sector's stocks did over a week, a month, three months, six months and a year, so it is easy to see which sectors are leading
and which are lagging.

A sector's figure is the MIDDLE (median) move of its stocks, not the average, so one stock that doubled or collapsed cannot make a whole sector look hot or cold.
Alongside it: how many of its stocks are up, and the best and worst stocks. Stocks come from the nightly market list (thinly traded and penny stocks are left
out, and so is any stock with a one-day jump big enough to be a split or demerger); each stock's sector is Yahoo's, stored with its other details."""
import statistics
import csv
import json
import pathlib
import re
from typing import Dict, List, Optional

from . import catalog, movers, tracker

DATA = pathlib.Path(__file__).parent / "sectordata"


def _load_india() -> Dict[str, str]:
    """{symbol: NSE industry} from NSE's Nifty 500 list (committed in sectordata/, refreshed by tools/refresh_sectors.py)."""
    try:
        with open(DATA / "nifty500.csv", newline="") as f:
            return {r["symbol"]: r["industry"] for r in csv.DictReader(f) if r.get("symbol") and r.get("industry")}
    except OSError:
        return {}


def _load_us() -> Dict[str, str]:
    try:
        return json.loads((DATA / "us_sectors.json").read_text())
    except (OSError, ValueError):
        return {}


INDIA_MAP = _load_india()
US_MAP = _load_us()


def _load_events() -> list:
    try:
        return json.loads((DATA / "events.json").read_text())
    except (OSError, ValueError):
        return []


EVENTS = _load_events()
RESULTS_DAYS = 14
HORIZON_DAYS = 75
SHOWN_AT_FIRST = 5

# Things that come round every month or season on a known pattern. Their dates are "expected" (the agencies move them by a day or two), and the page says so.
# (title, note, which sectors it usually matters to). Sector names are the page's own friendly names, or "All sectors".
_RECURRING = {
    "India": {
        "first": ("Monthly sales and business figures", "Carmakers report last month's sales, and the GST collection and factory-activity (PMI) figures come out around the 1st.", ["Autos", "Consumer durables", "Capital goods"]),
        "cpi": ("India's inflation figure for last month", "Inflation affects what the RBI does with interest rates, and so banks, property and consumer companies.", ["Financials", "Real estate", "Consumer: everyday goods"]),
        "trade": ("India's trade figures for last month", "Exports and imports, which matter for IT, chemicals, textiles and oil.", ["Technology", "Chemicals", "Textiles", "Oil and gas"]),
        "iip": ("India's factory output for last month", "How much industry produced, which matters for capital goods, metals and cement.", ["Capital goods", "Metals and mining", "Cement and materials"]),
        "expiry": ("Monthly futures and options expiry", "The day the month's derivative contracts end. Trading can be busier and swingier.", ["All sectors"]),
    },
    "US": {
        "jobs": ("US jobs report for last month", "How many jobs were added, which shapes what people expect the Fed to do with interest rates.", ["All sectors"]),
        "cpi": ("US inflation figure for last month", "Inflation affects what the Fed does with interest rates, and so banks, property and growth companies.", ["Financial Services", "Real Estate", "Technology"]),
        "witch": ("Quarterly options and futures expiry", "Contracts on the big indexes end on the same day, so trading can be heavy.", ["All sectors"]),
    },
}


def _nth_weekday(year: int, month: int, weekday: int, n: int):
    """The n-th (1 = first, -1 = last) given weekday (Monday = 0) of a month."""
    import calendar
    from datetime import date
    days = [d for d in range(1, calendar.monthrange(year, month)[1] + 1) if date(year, month, d).weekday() == weekday]
    return date(year, month, days[n - 1] if n > 0 else days[-1])


def recurring(today, market: str) -> list:
    """Dated events from the patterns above, for the next HORIZON_DAYS, each marked expected. Nothing here is a forecast of what the market will do."""
    from datetime import date, timedelta
    out = []
    end = today + timedelta(days=HORIZON_DAYS)
    for k in range(4):
        y, m = today.year + (today.month - 1 + k) // 12, (today.month - 1 + k) % 12 + 1
        rules = _RECURRING[market]
        picks = []
        if market == "India":
            picks = [("first", date(y, m, 1)), ("cpi", date(y, m, 12)), ("trade", date(y, m, 15)), ("iip", date(y, m, 28)), ("expiry", _nth_weekday(y, m, 1, -1))]
        else:
            picks = [("jobs", _nth_weekday(y, m, 4, 1)), ("cpi", date(y, m, 13))] + ([("witch", _nth_weekday(y, m, 4, 3))] if m in (3, 6, 9, 12) else [])
        closed = {e["date"] for e in EVENTS if e.get("market") == market and "closed" in e.get("title", "")}
        for key, d in picks:
            if key == "expiry":
                while d.isoformat() in closed:                                       # expiry falls on a holiday: the day before
                    d -= timedelta(days=1)
            elif key == "jobs":
                while d.isoformat() in closed:                                       # the first Friday is a holiday: the next Friday
                    d += timedelta(days=7)
            else:
                while d.weekday() >= 5 or d.isoformat() in closed:                   # a figure due on a weekend or a market holiday comes the next working day
                    d += timedelta(days=1)
            if today <= d <= end:
                title, note, sectors = rules[key]
                out.append({"date": d.isoformat(), "market": market, "title": title, "note": note, "sectors": sectors, "expected": True})
    return out


def _load_events() -> list:
    try:
        return json.loads((DATA / "events.json").read_text())
    except (OSError, ValueError):
        return []


EVENTS = _load_events()


def upcoming(today, market: str, sector_of: Dict[str, str], next_dates: Dict[str, Optional[str]], limit: int = 14) -> dict:
    """What is scheduled, as facts and not predictions: dated events for this market (confirmed ones from sectordata/events.json, the monthly and seasonal ones
    from patterns, marked expected) and, for each sector, how many of its stocks report results in the next two weeks (from the stored next-results dates)."""
    from datetime import date, timedelta
    events = []
    for e in EVENTS + recurring(today, market):
        if e.get("market") != market:
            continue
        try:
            d = date.fromisoformat(e["date"])
        except (KeyError, ValueError):
            continue
        if today <= d <= today + timedelta(days=HORIZON_DAYS):
            days = (d - today).days
            events.append({**e, "day": d, "when": "today" if days == 0 else "tomorrow" if days == 1 else f"in {days} days",
                           "text": f"{d.day} {d.strftime('%B %Y')}" if not e.get("expected") else f"Around {d.day} {d.strftime('%B %Y')}"})
    events.sort(key=lambda e: (e["day"], not e.get("source")))
    due: Dict[str, int] = {}
    for sym, sector in sector_of.items():
        nxt = next_dates.get(sym)
        try:
            gap = (date.fromisoformat(nxt[:10]) - today).days if nxt else None
        except ValueError:
            gap = None
        if gap is not None and 0 <= gap <= RESULTS_DAYS:
            due[sector] = due.get(sector, 0) + 1
    return {"events": events[:limit], "due": due}


def sector_map(market: str, from_details: Dict[str, str]) -> Dict[str, str]:
    """{symbol: sector} for a market. India uses NSE's own industry list for the 500 biggest companies and nothing else (mixing in Yahoo's differently named sectors
    would split one sector in two). The US list is Yahoo's sector for each Nasdaq-100 stock, topped up from the stored details."""
    if market == "India" and INDIA_MAP:
        return dict(INDIA_MAP)
    return {**from_details, **US_MAP} if market == "US" else dict(from_details)

PERIODS = (("1w", 5, "1W", "1 week"), ("1m", 21, "1M", "1 month"), ("3m", 63, "3M", "3 months"), ("6m", 126, "6M", "6 months"), ("1y", 250, "1Y", "1 year"))
BY_KEY = {k: (n, short, label) for k, n, short, label in PERIODS}
BY_KEY["1d"] = (1, "Today", "today")      # the last session: for the "what's happening today" heat map (not one of the period chips)
ALL_KEYS = [k for k, *_ in PERIODS] + ["1d"]
PERIOD_ITEMS = [(k, (n, short, label)) for k, n, short, label in PERIODS]
MIN_STOCKS = 5                     # a sector with fewer stocks than this (for a period) is not summarised: three stocks are not "a sector"
MIN_YEAR_CLOSES = 240              # a stock needs about a full year of closes to count in the 1-year column
NAMES = {                          # Yahoo's sector -> (what we call it, what is in it)
    "Technology": ("Technology", "Software, IT services and chips"),
    "Financial Services": ("Financials", "Banks, lenders, insurers and asset managers"),
    "Healthcare": ("Healthcare", "Medicine makers, hospitals and labs"),
    "Consumer Cyclical": ("Consumer: big-ticket", "Cars, shops, travel, hotels and homes"),
    "Consumer Defensive": ("Consumer: everyday goods", "Food, drink, soap and groceries"),
    "Industrials": ("Industrials", "Machinery, construction, defence and transport"),
    "Basic Materials": ("Metals and materials", "Steel, cement, chemicals and mining"),
    "Energy": ("Energy", "Oil, gas and coal"),
    "Utilities": ("Power and utilities", "Electricity, gas and water"),
    "Real Estate": ("Real estate", "Property developers and landlords"),
    "Communication Services": ("Communication and media", "Telecom, media and internet platforms"),
    # NSE's industry names (India)
    "Capital Goods": ("Capital goods", "Machinery, electricals, defence and engineering"),
    "Automobile and Auto Components": ("Autos", "Vehicle makers and their parts suppliers"),
    "Fast Moving Consumer Goods": ("Consumer: everyday goods", "Food, drink, soap and personal care"),
    "Chemicals": ("Chemicals", "Specialty and commodity chemicals and fertilisers"),
    "Information Technology": ("Technology", "Software and IT services"),
    "Consumer Services": ("Consumer services", "Retail, food delivery, hotels and travel"),
    "Metals & Mining": ("Metals and mining", "Steel, aluminium, copper and coal"),
    "Power": ("Power and utilities", "Electricity producers and distributors"),
    "Oil Gas & Consumable Fuels": ("Oil and gas", "Refiners, explorers and gas utilities"),
    "Consumer Durables": ("Consumer durables", "Appliances, jewellery, paints and furniture"),
    "Services": ("Logistics and services", "Ports, airlines, logistics and other services"),
    "Realty": ("Real estate", "Property developers and landlords"),
    "Construction": ("Construction", "Roads, buildings and infrastructure"),
    "Construction Materials": ("Cement and materials", "Cement and building materials"),
    "Telecommunication": ("Telecom", "Mobile, broadband and towers"),
    "Textiles": ("Textiles", "Yarn, fabric and clothing makers"),
    "Media Entertainment & Publication": ("Media and entertainment", "Broadcasters, films and publishing"),
    "Diversified": ("Diversified", "Companies spread across several businesses"),
}


def slug(sector: str) -> str:
    return "".join(ch if ch.isalnum() else "-" for ch in sector.lower()).strip("-")


def _move(closes, key: str) -> Optional[float]:
    n = BY_KEY[key][0]
    if key == "1y":
        if len(closes) < MIN_YEAR_CLOSES:
            return None
        n = min(n, len(closes) - 1)
    ret = tracker.change(closes, n)
    if ret is None or tracker.biggest_day(closes, n) > tracker.JUMP:
        return None
    return ret


def trend(series: list, key: str, points: int = 40) -> Optional[dict]:
    """A sector's trend line over the period: for each day, the middle (median) move so far of its stocks since the period began, drawn in a 120 x 36 box.
    {"path": svg path, "zero": y of the zero line or None, "up": whether it ended above where it began}."""
    if len(series) < MIN_STOCKS:
        return None
    n = BY_KEY[key][0]
    length = min(n, min(len(c) - 1 for c in series))
    if length < 3:
        return None
    idx = sorted({round(length * i / (points - 1)) for i in range(points)})
    line = []
    for t in idx:
        base = [float(c[-1 - length]) for c in series]
        line.append(statistics.median((float(c[-1 - length + t]) / b - 1) * 100 for c, b in zip(series, base) if b > 0))
    lo, hi = min(line + [0.0]), max(line + [0.0])
    span = (hi - lo) or 1.0
    pts = [(round(120 * i / (len(line) - 1), 1), round(32 - 28 * (v - lo) / span, 1)) for i, v in enumerate(line)]
    return {"path": "M" + " L".join(f"{x} {y}" for x, y in pts), "zero": round(32 - 28 * (0 - lo) / span, 1), "up": line[-1] >= 0, "end": pts[-1]}


def build(cache: Dict[str, dict], sector_of: Dict[str, str], market: str, sort: str = "1m") -> dict:
    """{"rows": [...], "covered": stocks whose sector is known, "total": stocks in this market's list, "as_of": newest close date}.
    Each row: key, name, blurb, stocks, per period {"med", "up" (share of stocks up, percent), "n"}, and for the sorted period the best and worst three."""
    sort = sort if sort in BY_KEY else "1m"
    groups: Dict[str, Dict[str, list]] = {}
    srcs: Dict[str, list] = {}                               # each sector's stocks that count in the sorted period, for its trend line
    total = covered = 0
    as_of = ""
    for sym, hit in cache.items():
        item = catalog.BY_SYMBOL.get(sym)
        if not item or item["type"] != "stock" or item["group"] != market:
            continue
        c = hit["closes"]
        if float(c[-1]) < movers.MIN_PRICE.get(market, 1.0) or (hit["liq"] or 0) < movers.MIN_TURNOVER.get(market, 1_000_000.0):
            continue
        total += 1
        as_of = max(as_of, str(hit["as_of"])[:10])
        sector = sector_of.get(sym)
        if not sector:
            continue
        covered += 1
        per = groups.setdefault(sector, {k: [] for k in ALL_KEYS})
        for k in ALL_KEYS:
            ret = _move(c, k)
            if ret is not None:
                per[k].append((ret, sym, item["name"]))
                if k == sort:
                    srcs.setdefault(sector, []).append(c)
    rows = []
    for sector, per in groups.items():
        stats = {}
        for k in ALL_KEYS:
            moves = per[k]
            stats[k] = {"med": statistics.median(m[0] for m in moves), "up": round(100 * sum(1 for m in moves if m[0] > 0) / len(moves)), "n": len(moves)} if len(moves) >= MIN_STOCKS else None
        if stats[sort] is None:
            continue
        ranked = sorted(per[sort], reverse=True)
        name, blurb = NAMES.get(sector, (sector, ""))
        rows.append({"key": slug(sector), "sector": sector, "name": name, "blurb": blurb, "stocks": max(len(v) for v in per.values()), "stats": stats,
                     "best": [{"symbol": s, "name": nm, "ret": r} for r, s, nm in ranked[:3]], "worst": [{"symbol": s, "name": nm, "ret": r} for r, s, nm in ranked[::-1][:3]],
                     "spark": trend(srcs.get(sector, []), sort)})
    rows.sort(key=lambda r: r["stats"][sort]["med"], reverse=True)
    counts = sorted(r["stats"][sort]["n"] for r in rows)       # block size on the pulse strip: the bigger third of sectors (by stock count), the middle third, the rest
    for r in rows:
        n = r["stats"][sort]["n"]
        r["tier"] = 3 if n >= counts[(2 * len(counts)) // 3] and len(counts) > 2 else (2 if n >= counts[len(counts) // 3] and len(counts) > 2 else 1)
    top = max((abs(r["stats"][sort]["med"]) for r in rows), default=1.0) or 1.0
    for r in rows:
        r["bar"] = round(abs(r["stats"][sort]["med"]) / top * 100, 1)
    for k in ALL_KEYS:                                       # how strong each cell is compared with the rest of its column: 1 (faint) to 3 (strong), for the colour
        col = max((abs(r["stats"][k]["med"]) for r in rows if r["stats"][k]), default=1.0) or 1.0
        for r in rows:
            if r["stats"][k]:
                r["stats"][k]["lvl"] = 1 + (abs(r["stats"][k]["med"]) / col > 0.33) + (abs(r["stats"][k]["med"]) / col > 0.66)
    for r in rows:                                           # up (or down) over every period: the steadiest outcome there is
        meds = [r["stats"][k]["med"] for k, *_ in PERIODS if r["stats"][k]]
        r["steady"] = "up" if len(meds) == len(PERIODS) and all(m > 0 for m in meds) else ("down" if len(meds) == len(PERIODS) and all(m < 0 for m in meds) else "")
    return {"rows": rows, "covered": covered, "total": total, "as_of": as_of}


_built: Dict[tuple, tuple] = {}
BUILD_KEEP_SECONDS = 600


def build_cached(cache: Dict[str, dict], sector_of: Dict[str, str], market: str, sort: str = "1m") -> dict:
    """build() remembered for ten minutes (it goes through every stock's year of prices, about 50 ms) and handed out as a copy, so a page can add to it.
    A new load of prices (tracker.generation) or a change in the sector list makes a new answer straight away."""
    import copy
    import time
    key = (market, sort, tracker.generation(), len(sector_of), hash(frozenset(sector_of.items())))
    now = time.monotonic()
    hit = _built.get(key)
    if hit and now - hit[0] < BUILD_KEEP_SECONDS:
        return copy.deepcopy(hit[1])
    got = build(cache, sector_of, market, sort)
    if len(_built) > 24:
        _built.clear()
    _built[key] = (now, got)
    return copy.deepcopy(got)


# ---------------------------------------------------------------- the weekly "what the news said" note (the only place AI is used: once a week, headlines in, two lines out)

QUERIES = {                        # what to ask Google News about each sector, per market
    "India": {"Technology": "Indian IT services stocks", "Financial Services": "Indian banks NBFC stocks", "Healthcare": "Indian pharma healthcare stocks",
              "Consumer Cyclical": "Indian auto retail consumer stocks", "Consumer Defensive": "Indian FMCG stocks", "Industrials": "Indian capital goods defence infrastructure stocks",
              "Basic Materials": "Indian metals steel cement chemicals stocks", "Energy": "Indian oil gas energy stocks", "Utilities": "Indian power utilities stocks",
              "Real Estate": "Indian real estate stocks", "Communication Services": "Indian telecom media stocks"},
    "US": {"Technology": "US technology stocks Nasdaq", "Financial Services": "US bank financial stocks", "Healthcare": "US healthcare biotech stocks",
           "Consumer Cyclical": "US consumer discretionary retail auto stocks", "Consumer Defensive": "US consumer staples stocks", "Industrials": "US industrial stocks",
           "Basic Materials": "US materials mining stocks", "Energy": "US oil gas energy stocks", "Utilities": "US utilities stocks",
           "Real Estate": "US real estate REIT stocks", "Communication Services": "US communication services media stocks"},
}
NOTE_TOP = 2                       # the notes cover this many leading and this many lagging sectors per market (one-month view)
HEADLINES = 14                     # headlines read per sector: enough to see the story, few enough to keep the request small
NOTE_SYSTEM = ("You summarise news headlines about one sector of the stock market, for a plain-language dashboard. Use ONLY the numbered headlines given. "
               "Write at most 2 short points (under 22 words each) saying what the news was about this past week, each with the number of the headline that supports it. "
               "Report what happened; never predict, never advise, never use numbers that are not in the headlines. If the headlines say nothing useful, reply with {\"points\": []}. "
               "Reply with JSON only: {\"points\": [{\"t\": \"...\", \"i\": 3}]}")


_JUNK = re.compile(r"stocks? to (buy|watch)|\bbuy now\b|\btop \d+|^list of|\bbest .{0,25} stocks|\bshare price\b|\bhoroscope\b|\((?:ASX|NASDAQ|NYSE|NSEI|BSE|LSE|TSX):|^stock price|official exchange rates|stock analysis|market indices", re.I)      # listicles, tips and auto-made pages, not news
_JUNK_SOURCES = ("simply wall st", "scanx.trade", "stockinvest", "marketbeat", "tradingview", "bank of russia", "zacks")      # sites whose pages are generated for every stock, not reported


def _rss_time(text) -> str:
    """An RSS pubDate as UTC to the minute, "2026-12-07T09:30", or "" when it has no time we can read."""
    from datetime import timezone
    from email.utils import parsedate_to_datetime
    try:
        d = parsedate_to_datetime((text or "").strip())
        return (d.astimezone(timezone.utc) if d.tzinfo else d).strftime("%Y-%m-%dT%H:%M")
    except (TypeError, ValueError, IndexError):
        return ""


def _rss_date(text) -> str:
    """An RSS pubDate ("Fri, 04 Dec 2026 21:30:00 GMT") as 2026-12-04, or "" when it cannot be read."""
    from datetime import date as _d
    from email.utils import parsedate_to_datetime
    text = (text or "").strip()
    try:
        return parsedate_to_datetime(text).date().isoformat()
    except (TypeError, ValueError, IndexError):
        pass
    m = re.search(r"(\d{1,2})\s+([A-Za-z]{3})[a-z]*,?\s+(\d{4})", text)               # SEBI writes "04 Dec, 2026 +0530"
    mon = holdings_months().get(m.group(2).lower()) if m else None
    try:
        return _d(int(m.group(3)), mon, int(m.group(1))).isoformat() if m and mon else ""
    except ValueError:
        return ""


def holdings_months() -> Dict[str, int]:
    return {m: i for i, m in enumerate(["jan", "feb", "mar", "apr", "may", "jun", "jul", "aug", "sep", "oct", "nov", "dec"], 1)}


def fetch_headlines(query: str, market: str, days: int = 7, limit: int = HEADLINES, cap: int = 160) -> List[dict]:
    """[{title, url, source}] newest first, from Google News's search feed. One request; [] on any problem."""
    import xml.etree.ElementTree as ET
    from urllib.parse import quote

    import requests

    region = "hl=en-IN&gl=IN&ceid=IN:en" if market == "India" else "hl=en-US&gl=US&ceid=US:en"
    try:
        r = requests.get(f"https://news.google.com/rss/search?q={quote(f'{query} when:{days}d')}&{region}", headers={"User-Agent": "Mozilla/5.0"}, timeout=15)
        r.raise_for_status()
        out, seen = [], set()
        for it in ET.fromstring(r.content).iter("item"):
            title = " ".join((it.findtext("title") or "").split())
            link = (it.findtext("link") or "").strip()
            src = " ".join((it.findtext("source") or "").split())[:40]
            if not title or not link.startswith("https://") or title.lower() in seen or (cap == 160 and (_JUNK.search(title) or src.lower().startswith(_JUNK_SOURCES))):
                continue
            seen.add(title.lower())
            if src and title.endswith(f" - {src}"):                                  # Google News adds the outlet to the title; we show it separately
                title = title[:-len(src) - 3]
            out.append({"title": title[:cap], "url": link, "source": src, "when": _rss_date(it.findtext("pubDate")), "at": _rss_time(it.findtext("pubDate"))})
            if len(out) >= limit:
                break
        return out
    except Exception:  # noqa: BLE001  (a sector without a note is fine)
        return []


def parse_note(text: str, headlines: List[dict]) -> List[dict]:
    """The points from the model's reply, each tied to one of OUR headlines (its link and source come from us, never from the model). Anything malformed is dropped."""
    import json
    a, b = (text or "").find("{"), (text or "").rfind("}")
    if a < 0 or b <= a:
        return []
    try:
        raw = json.loads(text[a:b + 1]).get("points")
    except (ValueError, AttributeError):
        return []
    out = []
    for p in raw if isinstance(raw, list) else []:
        if not isinstance(p, dict) or not isinstance(p.get("t"), str) or not isinstance(p.get("i"), int) or isinstance(p.get("i"), bool):
            continue
        t = " ".join(p["t"].split())
        if not 8 <= len(t) <= 200 or not 1 <= p["i"] <= len(headlines):
            continue
        h = headlines[p["i"] - 1]
        out.append({"t": t, "u": h["url"], "d": h["source"] or "news"})
    return out[:2]


def write_note(client, model: str, sector_name: str, market: str, headlines: List[dict]) -> List[dict]:
    """Two short points about a sector's week from its headlines: one small request (a few hundred tokens each way). [] if nothing usable."""
    if len(headlines) < 3:
        return []
    listing = "\n".join(f"{i}. {h['title']}" for i, h in enumerate(headlines, 1))
    reply = client.messages.create(model=model, max_tokens=300, system=NOTE_SYSTEM, thinking={"type": "disabled"} if "haiku" in model else {"type": "disabled"},
                                   messages=[{"role": "user", "content": f"Sector: {sector_name} ({market} stocks)\nHeadlines from the past week:\n{listing}"}])
    text = "".join(getattr(b, "text", "") for b in reply.content)
    return parse_note(text, headlines)


def weekly_notes(today=None, fetch=fetch_headlines, write=write_note, client=None, force: bool = False, pause: float = 1.5) -> dict:
    """Once a week: for each market's best and worst two sectors over the past month, fetch the week's headlines and have the model write two short points.
    About 8 small requests in all. Runs only with an API key; does nothing again the same week unless forced."""
    import time
    from datetime import date as _date, timedelta

    from . import config, db
    if not config.ANTHROPIC_API_KEY and client is None:
        return {"skipped": "no key"}
    today = today or _date.today()
    week = (today - timedelta(days=today.weekday())).isoformat()
    if client is None:
        import anthropic
        client = anthropic.Anthropic(api_key=config.ANTHROPIC_API_KEY, timeout=60.0, max_retries=1)
    details = {sym: f["sector"] for sym, f in db.facts_light().items() if f.get("sector")}
    cache = tracker.load()
    done = {}
    for market in ("India", "US"):
        if not force and db.sector_notes_have(market, week):
            continue
        rows = build(cache, sector_map(market, details), market, "1m")["rows"]
        picks = list({r["key"]: r for r in rows[:NOTE_TOP] + rows[-NOTE_TOP:]}.values())
        notes = {}
        for r in picks:
            query = QUERIES[market].get(r["sector"]) or f"{'Indian' if market == 'India' else 'US'} {r['name']} stocks"
            heads = fetch(query, market)
            try:
                notes[r["key"]] = write(client, config.BRIEF_MODEL, r["name"], market, heads)
            except Exception:  # noqa: BLE001  (one sector failing must not lose the rest)
                notes[r["key"]] = []
            time.sleep(pause)
        if notes:
            db.sector_notes_save(market, week, notes)
        done[market] = sum(1 for v in notes.values() if v)
    return {"week": week, "notes": done}



# ---------------------------------------------------------------- what the government said, what the news said, and what sectors depend on (no AI in any of it)
# Stored in sector_notes under short market tags (its market column is 8 characters): "IN-n" India news, "IN-g" India government, "US-n", "US-g", and "drv" for the drivers.

def tag(market: str, kind: str) -> str:
    return f"{'IN' if market == 'India' else 'US'}-{kind}"


NEWS_PER_SECTOR = 4
GOV_PER_SECTOR = 3
GOV_DAYS = 14
# India, by NSE industry: what to ask Google News for among the Press Information Bureau's releases (site:pib.gov.in), and the words a title must contain to count.
# (The Bureau's own feed refuses automated requests, so this goes through Google's public index of it. Financial Services uses the RBI and SEBI feeds directly.)
GOV_INDIA = {
    "Capital Goods": ("defence OR railway OR manufacturing OR shipbuilding", ["defence", "railway", "manufactur", "shipbuild", "aerospace", "engineering"]),
    "Automobile and Auto Components": ("electric vehicle OR automobile OR e-mobility", ["vehicle", "automobile", "auto component", "e-mobility", "mobility"]),
    "Healthcare": ("pharmaceutical OR medicines OR health ministry", ["pharma", "drug", "health", "medicine", "medical", "hospital", "vaccine"]),
    "Fast Moving Consumer Goods": ("food processing OR consumer affairs OR edible oil", ["food", "consumer", "fmcg", "edible", "sugar", "agri"]),
    "Chemicals": ("chemicals OR fertilizer OR petrochemicals", ["chemical", "fertili", "petrochem"]),
    "Information Technology": ("digital OR semiconductor OR software OR electronics", ["digital", "semiconductor", "software", "cyber", "meity", "technology"]),
    "Consumer Services": ("tourism OR hotels OR e-commerce OR retail", ["tourism", "hotel", "retail", "e-commerce", "travel"]),
    "Metals & Mining": ("steel OR coal OR mines OR aluminium", ["steel", "coal", "mining", "mines", "aluminium", "copper", "metal"]),
    "Power": ("power ministry OR renewable energy OR electricity OR solar", ["power minister", "power ministry", "power sector", "power plant", "power generation", "power demand", "electricity", "renewable", "solar", "grid", "transmission", "energy"]),
    "Oil Gas & Consumable Fuels": ("petroleum OR natural gas OR crude oil OR LNG", ["petroleum", "oil", "gas", "crude", "lng", "refin", "fuel"]),
    "Consumer Durables": ("electronics OR appliances OR jewellery OR gold", ["electronic", "appliance", "jewel", "gold"]),
    "Services": ("logistics OR ports OR civil aviation OR shipping", ["logistic", "port", "aviation", "airport", "shipping", "airline", "cargo", "freight"]),
    "Realty": ("housing OR real estate OR urban development", ["housing", "real estate", "urban", "pmay", "rera"]),
    "Construction": ("highways OR infrastructure OR roads OR metro", ["highway", "infrastructure", "road", "bridge", "expressway", "metro", "construction"]),
    "Construction Materials": ("cement OR building materials", ["cement", "building material"]),
    "Telecommunication": ("telecom OR spectrum OR broadband OR satellite", ["telecom", "spectrum", "5g", "trai", "broadband", "satellite"]),
    "Textiles": ("textile OR apparel OR cotton OR handloom", ["textile", "apparel", "cotton", "garment", "handloom", "jute"]),
    "Media Entertainment & Publication": ("broadcasting OR films OR media OR OTT", ["broadcast", "film", "media", "ott", "entertainment", "cinema"]),
}
OFFICIAL_FEEDS = {"India": [("Reserve Bank of India", "https://www.rbi.org.in/pressreleases_rss.xml"), ("SEBI", "https://www.sebi.gov.in/sebirss.xml")],
                  "US": [("Federal Reserve", "https://www.federalreserve.gov/feeds/press_all.xml")]}
_ROUTINE = re.compile(r"auction|money market operations|treasury bill|weekly statistical|result of|cut-off|reference rate|liquidity|rtgs|ccil|repo|withdrawal", re.I)     # the RBI's daily housekeeping, not announcements
_SITE_TAIL = re.compile(r"\s*[-|]\s*(www\.)?pib\.gov\.in\s*$", re.I)


def fetch_official(market: str, per_feed: int = 2) -> List[dict]:
    """[{title, url, source, when}] newest first from the regulators' own feeds (the Financial Services sector): routine notices left out. [] on any problem."""
    import xml.etree.ElementTree as ET

    import requests
    out: List[dict] = []
    for name, url in OFFICIAL_FEEDS.get(market, []):
        try:
            r = requests.get(url, headers={"User-Agent": "Mozilla/5.0 (compatible; buyDips/1.0; +https://buydips.in)"}, timeout=20)
            r.raise_for_status()
            taken = 0
            for it in ET.fromstring(r.content.lstrip(b"\xef\xbb\xbf")).iter("item"):
                title = " ".join((it.findtext("title") or "").split())
                link = (it.findtext("link") or "").strip().replace("http://", "https://")
                if not title or not link.startswith("https://") or _ROUTINE.search(title):
                    continue
                out.append({"title": title[:160], "url": link, "source": name, "when": _rss_date(it.findtext("pubDate")), "at": _rss_time(it.findtext("pubDate"))})
                taken += 1
                if taken >= per_feed:
                    break
        except Exception:  # noqa: BLE001
            continue
    return sorted(out, key=lambda x: x["when"], reverse=True)


def fetch_gov(market: str, sector: str, fetch=fetch_headlines, official=fetch_official) -> List[dict]:
    """What the government and regulators published that touches a sector, newest first, at most GOV_PER_SECTOR."""
    if sector == "Financial Services":
        return official(market)[:GOV_PER_SECTOR + 1]
    if market != "India" or sector not in GOV_INDIA:
        return []
    terms, words = GOV_INDIA[sector]
    rx = re.compile(r"\b(?:" + "|".join(re.escape(w) for w in words) + ")", re.I)
    got = []
    for h in fetch(f"site:pib.gov.in ({terms})", "India", days=GOV_DAYS, limit=20, cap=300):
        title = _SITE_TAIL.sub("", h["title"])[:160]
        if rx.search(title):
            got.append({"title": title, "url": h["url"], "source": "Press Information Bureau", "when": h.get("when", ""), "at": h.get("at", "")})
    return sorted(got, key=lambda x: x["when"], reverse=True)[:GOV_PER_SECTOR]


# Wider than any one sector: what is happening in India and around the world that can move markets. Each topic is one Google News search for the last day, shown with
# the sectors it often matters to. (Listed as published; we do not say what it will do to prices.)
WORLD = {
    "India": [
        ("markets", "Sensex Nifty market today", "Indian markets", ["All sectors"]),
        ("flows", "FII DII flows India stocks", "Foreign and domestic investors", ["Financials", "Technology"]),
        ("policy", "RBI SEBI government policy announcement India economy", "Policy and the economy", ["Financials", "Real estate", "Autos"]),
        ("budget", "India budget GST tax reform infrastructure spending", "Budget, tax and spending", ["Capital goods", "Construction", "Consumer: everyday goods"]),
        ("crude", "crude oil price OPEC Brent", "Oil and energy", ["Oil and gas", "Autos", "Chemicals"]),
        ("rupee", "rupee dollar forex India", "The rupee", ["Technology", "Healthcare", "Textiles"]),
        ("fed", "US Federal Reserve interest rates inflation", "US interest rates", ["Technology", "Financials"]),
        ("trade", "tariffs trade deal exports India US China", "Trade and tariffs", ["Technology", "Textiles", "Autos", "Chemicals"]),
        ("world", "geopolitical conflict war sanctions global markets", "Conflict and global markets", ["Oil and gas", "Capital goods"]),
    ],
    "US": [
        ("markets", "Wall Street stocks Nasdaq S&P 500 today", "US markets", ["All sectors"]),
        ("fed", "Federal Reserve interest rates inflation jobs report", "Interest rates and the economy", ["Financial Services", "Real Estate", "Technology"]),
        ("trade", "tariffs trade war China chips export controls", "Trade and tariffs", ["Technology", "Industrials"]),
        ("crude", "oil price OPEC natural gas", "Oil and energy", ["Energy", "Industrials"]),
        ("policy", "Congress White House regulation antitrust policy stocks", "Policy and regulation", ["Technology", "Healthcare", "Financial Services"]),
        ("world", "geopolitical conflict war sanctions global markets", "Conflict and global markets", ["Energy", "Industrials"]),
    ],
}
FRESH_HOURS = 24


def refresh_feeds(now=None, fetch=fetch_headlines, official=fetch_official, with_gov: bool = True, pause: float = 0.7) -> dict:
    """The Sectors page's news, meant to run every two hours: for every sector shown, the newest Google News headlines (the last day, widened to a week only when a
    sector is quiet, each marked with its time); for the wider picture, what is happening in India and the world; and, once a day (`with_gov`), the government's and
    regulators' announcements. Each run replaces the day's rows. About 80 small requests, no AI."""
    import time
    from datetime import datetime as _dt, timezone

    from . import db
    now = now or _dt.now(timezone.utc)
    day = now.strftime("%Y-%m-%d")
    details = {sym: f["sector"] for sym, f in db.facts_light().items() if f.get("sector")}
    cache = tracker.load()
    done = {}
    for market in ("India", "US"):
        news, gov, world = {}, {}, {}
        for key, query, label, matters in WORLD[market]:
            heads = fetch(query, market, days=1)
            heads = sorted(heads, key=lambda h: h.get("at", ""), reverse=True)
            world[key] = [{"t": h["title"], "u": h["url"], "d": h["source"], "w": h.get("when", ""), "at": h.get("at", ""), "k": label, "s": matters} for h in heads[:4]]
            time.sleep(pause)
        for r in build(cache, sector_map(market, details), market, "1m")["rows"]:
            query = QUERIES[market].get(r["sector"]) or f"{'Indian' if market == 'India' else 'US'} {r['name']} sector stocks"
            got = fetch(query, market, days=1)
            if len(got) < 3:                                                         # a quiet sector: look back a week rather than show nothing (each item shows its time)
                got = fetch(query, market, days=7)
                time.sleep(pause)
            got = sorted(got, key=lambda h: h.get("at", ""), reverse=True)
            news[r["key"]] = [{"t": h["title"], "u": h["url"], "d": h["source"], "w": h.get("when", ""), "at": h.get("at", "")} for h in got[:NEWS_PER_SECTOR]]
            time.sleep(pause)
            if with_gov:
                try:
                    gov[r["key"]] = [{"t": g["title"], "u": g["url"], "d": g["source"], "w": g.get("when", ""), "at": g.get("at", "")} for g in fetch_gov(market, r["sector"], fetch, official)]
                except Exception:  # noqa: BLE001  (one sector failing must not lose the rest)
                    gov[r["key"]] = []
                time.sleep(pause)
        if news:
            db.sector_notes_save(tag(market, "n"), day, news)
            db.sector_notes_save(tag(market, "w"), day, world)
            if with_gov:
                db.sector_notes_save(tag(market, "g"), day, gov)
        done[market] = {"news": sum(1 for v in news.values() if v), "world": sum(1 for v in world.values() if v), "gov": sum(1 for v in gov.values() if v)}
    return {"day": day, "feeds": done}


def hours_ago(at: str, now=None) -> Optional[float]:
    """Hours since a stored UTC time ("2026-12-07T09:30"), or None when it is missing."""
    from datetime import datetime as _dt, timezone
    try:
        then = _dt.strptime(at, "%Y-%m-%dT%H:%M").replace(tzinfo=timezone.utc)
    except (TypeError, ValueError):
        return None
    return ((now or _dt.now(timezone.utc)) - then).total_seconds() / 3600


def ago_text(at: str, when: str = "", now=None) -> str:
    """"just now", "3 hours ago", "yesterday", or a date: how long ago a headline was published, so no headline passes as today's when it is not."""
    h = hours_ago(at, now)
    if h is None:
        return ""
    if h < 0.75:
        return "just now"
    if h < 24:
        return f"{round(h)} hour{'s' if round(h) != 1 else ''} ago"
    if h < 48:
        return "yesterday"
    return f"{int(h // 24)} days ago"


def top_news(rows: List[dict], limit: int = 10, now=None) -> List[dict]:
    """Today's headlines only: those published in the last FRESH_HOURS hours, across all sectors, newest first, one per title, at most 2 per sector:
    [{t, u, d, at, sector, key}]. A headline with no readable time is left out of "today"."""
    seen, per, out = set(), {}, []
    for r in rows:
        for h in r.get("news", []):
            hrs = hours_ago(h.get("at", ""), now)
            if hrs is None or hrs > FRESH_HOURS or hrs < -1 or h["t"].lower() in seen or per.get(r["key"], 0) >= 2:
                continue
            seen.add(h["t"].lower())
            per[r["key"]] = per.get(r["key"], 0) + 1
            out.append({**h, "sector": r["name"], "key": r["key"]})
    return sorted(out, key=lambda h: h["at"], reverse=True)[:limit]


def fresh_count(points: List[dict], now=None) -> int:
    """How many of a sector's headlines are from the last FRESH_HOURS hours."""
    return sum(1 for h in points if (hrs := hours_ago(h.get("at", ""), now)) is not None and -1 <= hrs <= FRESH_HOURS)


# What sectors are often watched alongside: the move in each over the same periods as the sectors. Not a cause, only what moved at the same time.
DRIVERS = [
    {"key": "crude", "name": "Crude oil", "ticker": "CL=F", "unit": "%", "India": ["Oil Gas & Consumable Fuels", "Chemicals", "Automobile and Auto Components", "Services"], "US": ["Energy", "Industrials"]},
    {"key": "gold", "name": "Gold", "ticker": "GC=F", "unit": "%", "India": ["Consumer Durables", "Financial Services"], "US": ["Basic Materials"]},
    {"key": "copper", "name": "Copper", "ticker": "HG=F", "unit": "%", "India": ["Metals & Mining", "Capital Goods", "Power", "Construction"], "US": ["Basic Materials", "Industrials"]},
    {"key": "usdinr", "name": "US dollar in rupees (up = weaker rupee)", "ticker": "INR=X", "unit": "%", "India": ["Information Technology", "Healthcare", "Textiles"], "US": []},
    {"key": "us10y", "name": "US 10-year interest rate (change in points)", "ticker": "^TNX", "unit": "pts", "India": ["Information Technology"], "US": ["Financial Services", "Real Estate", "Technology", "Utilities"]},
]
DRIVER_BY_KEY = {d["key"]: d for d in DRIVERS}


def driver_moves(closes) -> Dict[str, float]:
    """{period: change} from a driver's daily closes: percent, or for an interest rate see driver_changes. Needs the period's days of history."""
    out = {}
    series = [float(x) for x in closes if x == x]
    for key, (n, _, _) in PERIOD_ITEMS:
        n = min(n, len(series) - 1)                       # a year is about 250 trading days: a little short is fine (240), as for stocks
        if n >= (239 if key == "1y" else n_for(key)) and series[-1 - n] > 0:
            out[key] = round((series[-1] / series[-1 - n] - 1) * 100, 2)
    return out


def n_for(key: str) -> int:
    return BY_KEY[key][0]


def refresh_drivers(today=None, download=None) -> dict:
    """Nightly: the move in each driver over 1 week to 1 year, from one Yahoo request, stored for the page. {} (and nothing stored) when Yahoo gives nothing."""
    from datetime import date as _date

    from . import db
    today = today or _date.today()
    try:
        if download is None:
            import yfinance as yf
            frame = yf.download([d["ticker"] for d in DRIVERS], period="1y", interval="1d", progress=False, auto_adjust=True)["Close"]
        else:
            frame = download([d["ticker"] for d in DRIVERS])
        out = {}
        for d in DRIVERS:
            col = frame[d["ticker"]].dropna()
            if d["unit"] == "pts":                          # an interest rate: the change in percentage points, not percent of percent
                series = [float(x) for x in col]
                moves = {k: round(series[-1] - series[-1 - min(n, len(series) - 1)], 2) for k, (n, _, _) in PERIOD_ITEMS if len(series) > (239 if k == "1y" else n)}
            else:
                moves = driver_moves(col.tolist())
            if moves:
                out[d["key"]] = moves
    except Exception:  # noqa: BLE001  (an extra: the page just shows no drivers)
        return {}
    if out:
        db.sector_notes_save("drv", today.isoformat(), {k: [m] for k, m in out.items()})
    return out


def drivers_for(market: str, period: str, stored: Dict[str, dict]) -> List[dict]:
    """The drivers that matter to this market, with their move over the chosen period: [{key, name, text, tone, sectors}]."""
    out = []
    for d in DRIVERS:
        raws = d.get(market) or []
        move = ((stored.get(d["key"]) or {}).get("points") or [{}])[0].get(period)
        if not raws or move is None:
            continue
        names = [NAMES[r][0] for r in raws if r in NAMES]
        out.append({"key": d["key"], "name": d["name"], "move": move, "text": f"{move:+.2f} pts" if d["unit"] == "pts" else f"{move:+.1f}%",
                    "tone": "up" if move >= 0 else "down", "raws": raws, "sectors": names})
    return out
