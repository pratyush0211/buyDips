"""Sector performance: how each sector's stocks did over a week, a month, three months, six months and a year, so it is easy to see which sectors are leading
and which are lagging.

A sector's figure is the MIDDLE (median) move of its stocks, not the average, so one stock that doubled or collapsed cannot make a whole sector look hot or cold.
Alongside it: how many of its stocks are up, and the best and worst stocks. Stocks come from the nightly market list (thinly traded and penny stocks are left
out, and so is any stock with a one-day jump big enough to be a split or demerger); each stock's sector is Yahoo's, stored with its other details."""
import statistics
import csv
import json
import pathlib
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


def sector_map(market: str, from_details: Dict[str, str]) -> Dict[str, str]:
    """{symbol: sector} for a market. India uses NSE's own industry list for the 500 biggest companies and nothing else (mixing in Yahoo's differently named sectors
    would split one sector in two). The US list is Yahoo's sector for each Nasdaq-100 stock, topped up from the stored details."""
    if market == "India" and INDIA_MAP:
        return dict(INDIA_MAP)
    return {**from_details, **US_MAP} if market == "US" else dict(from_details)

PERIODS = (("1w", 5, "1W", "1 week"), ("1m", 21, "1M", "1 month"), ("3m", 63, "3M", "3 months"), ("6m", 126, "6M", "6 months"), ("1y", 250, "1Y", "1 year"))
BY_KEY = {k: (n, short, label) for k, n, short, label in PERIODS}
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
        per = groups.setdefault(sector, {k: [] for k, *_ in PERIODS})
        for k, *_ in PERIODS:
            ret = _move(c, k)
            if ret is not None:
                per[k].append((ret, sym, item["name"]))
                if k == sort:
                    srcs.setdefault(sector, []).append(c)
    rows = []
    for sector, per in groups.items():
        stats = {}
        for k, *_ in PERIODS:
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
    for k, *_ in PERIODS:                                    # how strong each cell is compared with the rest of its column: 1 (faint) to 3 (strong), for the colour
        col = max((abs(r["stats"][k]["med"]) for r in rows if r["stats"][k]), default=1.0) or 1.0
        for r in rows:
            if r["stats"][k]:
                r["stats"][k]["lvl"] = 1 + (abs(r["stats"][k]["med"]) / col > 0.33) + (abs(r["stats"][k]["med"]) / col > 0.66)
    for r in rows:                                           # up (or down) over every period: the steadiest outcome there is
        meds = [r["stats"][k]["med"] for k, *_ in PERIODS if r["stats"][k]]
        r["steady"] = "up" if len(meds) == len(PERIODS) and all(m > 0 for m in meds) else ("down" if len(meds) == len(PERIODS) and all(m < 0 for m in meds) else "")
    return {"rows": rows, "covered": covered, "total": total, "as_of": as_of}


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


def fetch_headlines(query: str, market: str, days: int = 7, limit: int = HEADLINES) -> List[dict]:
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
            if not title or not link.startswith("https://") or title.lower() in seen:
                continue
            seen.add(title.lower())
            out.append({"title": title[:160], "url": link, "source": " ".join((it.findtext("source") or "").split())[:40]})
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
