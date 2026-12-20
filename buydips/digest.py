"""The daily market email: what moved, what is rising and falling, what broke today, one lesson in chart reading and one in company numbers, and a look back at a
little-followed stock that climbed. Built once for everyone (shared), then a short personal part per person (their own stocks, or a nudge to start a watchlist).

Everything is a fact worked out from stored prices, filings and headlines. Nothing here says what to buy or sell, and nothing predicts."""
import logging
import re
from datetime import date, datetime, timedelta, timezone
from typing import Dict, List, Optional

from . import catalog, config, db, emails, flows, fundstats, lessons, links, newsdesk, sectors, tracker

log = logging.getLogger("buyDips.digest")
LIQUID_TOP = {"India": 600, "US": 200}                  # movers are picked from the most traded stocks only: a rise in a thinly traded stock tells little
JUMP_PCT = tracker.JUMP * 100                           # a one-day move this big is far more likely a split than trading
WAKE_WEEK, WAKE_QUIET_RANGE = 8.0, 20.0                 # "woke up": +8% in a week after three quiet months (price range inside 20%)
DIP_WEEK = -5.0                                         # "new dip": fell 5% in a week, having been within 5% of the year's high a week ago
DARK_MIN_RETURN, DARK_MIN_PRICE = 60.0, 20.0            # "look back": at least +60% over the year, not a penny stock
SHOW = 5
DISCLAIMER = [
    "This email is information only. It is not investment, tax or legal advice, and it is not a recommendation to buy, sell or hold any stock, fund or other security.",
    "buyDips is not a SEBI-registered investment adviser or research analyst, and nothing here is a research report.",
    "A stock appears here because of how its price moved or because it met a rule (for example, the most traded, or up several weeks in a row). It does not appear because we think you should act on it.",
    "Charts, patterns and the 'looking back' section describe what already happened. They do not predict what will happen, and past returns do not guarantee future returns.",
    "Prices, news and filings come from third-party sources and may be delayed, incomplete or wrong. Check the original source before you rely on anything.",
    "Investing in markets carries the risk of losing money. Speak to a SEBI-registered adviser about your own situation before you decide.",
]
DESK_PLAN = {"India": {"warnings": 1, "policy": 1, "data": 1, "deals": 1, "leaders": 1, "global": 1, "coverage": 1},
             "US": {"warnings": 1, "policy": 1, "data": 1, "deals": 1, "coverage": 1}}                      # how many headlines from each News section go in the email
SHORT = 3                                               # the pattern lists (streaks, woke up, dips, signals) stay short: three is enough to act on
STREAK_POOL = 400                                       # streaks and "woke up" come from the 400 most traded Indian stocks, not the thin tail
SOFT_NEWS = newsdesk.SOFT


def _liquid(cache: Dict[str, dict], market: str, lo: int = 0, hi: Optional[int] = None) -> List[tuple]:
    rows = [(s, r) for s, r in cache.items() if r.get("market") == market and r.get("liq") and len(r["closes"]) >= 70 and s in catalog.BY_SYMBOL and catalog.BY_SYMBOL[s].get("type") == "stock"]
    rows.sort(key=lambda kv: -kv[1]["liq"])
    return rows[lo:(hi if hi is not None else LIQUID_TOP[market])]


def _row(sym: str, move: float, line: str) -> dict:
    return {"symbol": sym, "name": catalog.name_of(sym), "move": round(move, 1), "line": line, "url": f"{config.BASE_URL}/stock/{sym}"}


def _sector_block(cache: Dict[str, dict], market: str, details: Dict[str, str]) -> dict:
    data = sectors.build(cache, sectors.sector_map(market, details), market, "1m")
    rows = [r for r in data["rows"] if r["stats"].get("1d")]
    news = db.sector_notes_latest(sectors.tag(market, "n"))
    for r in rows:
        r["news"] = (news.get(r["key"]) or {}).get("points", [])
    rows.sort(key=lambda r: -r["stats"]["1d"]["med"])
    big = max([abs(r["stats"]["1d"]["med"]) for r in rows] or [1.0]) or 1.0
    cells = [{"name": r["name"], "med": round(r["stats"]["1d"]["med"], 1), "bar": max(4, round(abs(r["stats"]["1d"]["med"]) / big * 100))} for r in rows]
    return {"cells": cells, "rows": rows, "as_of": data.get("as_of")}


def _price(market: str, x: float) -> str:
    return f"{'₹' if market == 'India' else '$'}{x:,.2f}"


def _movers(cache: Dict[str, dict], market: str, sector_of: Dict[str, str]) -> dict:
    ups, downs = [], []
    for sym, r in _liquid(cache, market):
        mv = tracker.change(r["closes"], 1)
        if mv is None or abs(mv) >= JUMP_PCT:
            continue
        (ups if mv > 0 else downs).append((mv, sym))
    ups.sort(key=lambda t: -t[0])
    downs.sort(key=lambda t: t[0])
    n = SHOW if market == "India" else 3
    def line(sym):
        sec = sector_of.get(sym)
        return (sec + " · " if sec else "") + f"closed at {_price(market, float(cache[sym]['closes'][-1]))}"
    return {"up": [_row(s, mv, line(s)) for mv, s in ups[:n]], "down": [_row(s, mv, line(s)) for mv, s in downs[:n]]}


def _waking_and_dipping(cache: Dict[str, dict]) -> dict:
    wake, dip = [], []
    for sym, r in _liquid(cache, "India", 0, STREAK_POOL):
        c = r["closes"]
        week = tracker.change(c, 5)
        if week is None:
            continue
        quiet = c[-66:-5]
        lo, hi = min(quiet), max(quiet)
        if lo > 0 and week >= WAKE_WEEK and (hi / lo - 1) * 100 <= WAKE_QUIET_RANGE and tracker.biggest_day(c, 5) < tracker.JUMP:
            wake.append((week, sym, (hi / lo - 1) * 100))
        peak, prev = max(c[-252:]), c[-6]
        if peak > 0 and prev >= 0.95 * peak and week <= DIP_WEEK:
            dip.append((week, sym, (c[-1] / peak - 1) * 100))
    wake.sort(key=lambda t: -t[0])
    dip.sort(key=lambda t: t[0])
    return {"wake": [_row(s, w, f"flat for about three months (inside a {rng:.0f}% range), then this week's jump") for w, s, rng in wake[:SHORT]],
            "dip": [_row(s, w, f"within 5% of its yearly high a week ago, now {abs(off):.0f}% below it") for w, s, off in dip[:SHORT]]}


def _volume_wakes() -> List[dict]:
    """Quiet stocks of ANY size that jumped on far more trading than usual in the last couple of weeks, found by the nightly scan (movers, span "wake").
    This is how a little-followed, thinly traded stock gets seen before it has run a long way: the weekly-streak rules and the most-traded pool both miss it."""
    day = db.latest_movers_day()
    if not day:
        return []
    out = []
    for m in sorted(db.movers_on(day, "wake"), key=lambda m: -m["score"]):
        if m["symbol"] not in catalog.BY_SYMBOL or catalog.BY_SYMBOL[m["symbol"]].get("group") != "India":
            continue
        ago = int(m["w3"] or 0)
        woke = datetime.fromisoformat(m["woke_on"]).strftime("%a %d %b") if m.get("woke_on") else None
        when = "today" if ago == 0 else f"on {woke}" if woke else "recently"
        out.append(_row(m["symbol"], m["move"] or 0.0, f"flat for about three months, then up {m['w1']:.1f}% {when} on {m['w2']:.0f}x normal trading; now {m['move']:+.0f}% above its usual price"))
    return out


def _signals(cache: Dict[str, dict]) -> List[dict]:
    from . import tech
    out = []
    for sym, r in _liquid(cache, "India", 0, 400):
        n = r.get("nums") or {}
        if n.get("cross") and 0 < n["cross"] <= 3 and tech.trend_of(n) in ("up", "mixed"):
            days = int(n["cross"])
            out.append(_row(sym, tracker.change(r["closes"], 5) or 0.0, f"MACD turned up {days} day{'s' if days != 1 else ''} ago; trend {'up' if tech.trend_of(n) == 'up' else 'mixed'}"))
    return out[:SHORT]


def _streaks(cache: Dict[str, dict]) -> dict:
    """Stocks up or down for two or more whole weeks, among the most traded only (a streak in a thinly traded stock is mostly noise)."""
    liquid = {s for s, _ in _liquid(cache, "India", 0, STREAK_POOL)} | {s for s, _ in _liquid(cache, "US", 0, 150)}
    out: Dict[str, list] = {"up": [], "down": []}
    for m in sorted(db.movers_latest("weeks", 0), key=lambda m: (-m["tier"], -abs(m["move"] or 0))):
        if m["tier"] >= 2 and m["symbol"] in liquid and len(out[m["kind"]]) < SHORT:
            out[m["kind"]].append(_row(m["symbol"], m["move"] or 0.0, f"{m['kind']} {m['tier']} weeks in a row"))
    return out


def _dark_horse(cache: Dict[str, dict], today: date) -> Optional[dict]:
    """A look back at one little-followed stock that climbed a lot over the past year, rotating daily. History, not a pick."""
    pool = []
    for sym, r in _liquid(cache, "India", 150, 1500):
        c = r["closes"]
        span = min(len(c), 251)                              # about a year of closes (the stored history is a little under 252 days)
        if span < 240 or c[-span] <= 0 or c[-1] < DARK_MIN_PRICE:
            continue
        base = float(c[-span])
        ret = (c[-1] / base - 1) * 100
        if ret < DARK_MIN_RETURN or tracker.biggest_day(c, span - 1) >= tracker.JUMP:
            continue
        peak, worst = base, 0.0
        for x in c[-span + 1:]:
            peak = max(peak, float(x))
            worst = min(worst, (x / peak - 1) * 100)
        pool.append((ret, sym, base, float(c[-1]), worst, r["liq"]))
    pool.sort(reverse=True)
    pool = pool[:15]
    if not pool:
        return None
    ret, sym, then, now, worst, liq = pool[today.toordinal() % len(pool)]
    return {"symbol": sym, "name": catalog.name_of(sym), "ret": round(ret), "then": round(then, 1), "now": round(now, 1), "worst": round(worst), "turnover": (f"₹{liq / 1e7:.1f} crore" if liq >= 1e7 else f"₹{liq / 1e5:.0f} lakh"), "url": f"{config.BASE_URL}/stock/{sym}"}


def _funds(rows: List[dict]) -> List[dict]:
    if not rows:
        return []
    return [{"name": r["name"], "move": round(r["move"], 1), "url": f"{config.BASE_URL}/fund/{r['code']}"} for r in fundstats.movers(rows, "1w", "equity", "up", SHOW)]


def _insiders() -> Optional[dict]:
    day = db.sector_notes_newest(flows.TAG_US_DAY)
    if not day or not day["points"]:
        return None
    deals = db.sector_notes_days(flows.TAG_US_DEALS, 1)
    notes = deals[0]["notes"] if deals else {}
    d = day["points"][0]
    return {"day": flows.nice(day["week"]), "buy": flows.usd(d["buy"]), "sell": flows.usd(d["sell"]), "bought": notes.get("bought", [])[:3], "sold": notes.get("sold", [])[:3], "url": f"{config.BASE_URL}/movers/flows"}


def _news(rows: List[dict], limit: int, now=None) -> List[dict]:
    """Headlines from the last 24 hours, with previews and opinion pieces dropped, newest first."""
    found = sectors.top_news(rows, limit * 4, now)
    return [{**h, "ago": sectors.ago_text(h["at"])} for h in found if not SOFT_NEWS.search(h["t"])][:limit]


def _world(market: str, limit: int) -> List[dict]:
    notes = db.sector_notes_latest(sectors.tag(market, "w"))
    out = []
    for key, _q, label, _matters in sectors.WORLD[market]:
        fresh = [h for h in sectors.fresh_items((notes.get(key) or {}).get("points", [])) if not SOFT_NEWS.search(h["t"])]
        if fresh:
            out.append({"t": fresh[0]["t"], "u": fresh[0]["u"], "d": fresh[0]["d"], "ago": sectors.ago_text(fresh[0].get("at", "")), "label": label})
    return out[:limit]


def build_shared(today: Optional[date] = None, cache: Optional[dict] = None, fund_rows: Optional[list] = None) -> dict:
    """Everything that is the same for every reader."""
    today = today or datetime.now(timezone.utc).date()
    cache = tracker.load() if cache is None else cache
    light = db.facts_light()
    details = {s: f["sector"] for s, f in light.items() if f.get("sector")}
    maps = {m: sectors.sector_map(m, details) for m in ("India", "US")}
    sect = {m: _sector_block(cache, m, details) for m in ("India", "US")}
    news, world = {}, {}
    for m in ("India", "US"):
        desk = newsdesk.pick(m, DESK_PLAN[m])
        if desk:                                                    # the News tile's sections, one or two headlines from each kind of news
            news[m], world[m] = desk, []
        else:                                                       # before its first run: the older sector-based headlines
            news[m] = _news([{"key": r["key"], "name": r["name"], "news": r["news"]} for r in sect[m]["rows"]], 5 if m == "India" else 3)
            world[m] = _world(m, 2)
    coming = []
    for m, n in (("India", 2), ("US", 2)):
        coming += [{**e, "market": m} for e in sectors.upcoming(today, m, maps[m], {})["events"][:n]]
    coming.sort(key=lambda e: e["day"])
    wd = _waking_and_dipping(cache)
    seen, wake = set(), []
    for r in _volume_wakes() + wd["wake"]:                          # volume-backed finds first, from every size of company; then the weekly-jump ones from the most traded
        if r["symbol"] not in seen:
            seen.add(r["symbol"])
            wake.append(r)
    wd["wake"] = wake[:SHORT + 2]
    shared = {"day": today, "sectors": sect, "movers": {m: _movers(cache, m, maps[m]) for m in ("India", "US")}, **wd, "signals": _signals(cache), "streaks": _streaks(cache),
              "news": news, "world": world, "dark": _dark_horse(cache, today), "funds": _funds(fundstats.load() if fund_rows is None else fund_rows), "insiders": _insiders(),
              "lesson": lessons.lesson_for(today), "events": coming, "results": _results_due(cache, today, light)}
    shared["takeaways"] = _takeaways(shared)
    shared["as_of"] = {m: _day_text(sect[m]["as_of"]) for m in ("India", "US") if sect[m]["as_of"]}
    return shared


def _day_text(iso: str) -> str:
    """"2026-12-04" as "Fri 4 Dec"."""
    try:
        d = date.fromisoformat(iso[:10])
    except (TypeError, ValueError):
        return ""
    return f"{d.strftime('%a')} {d.day} {d.strftime('%b')}"


RESULTS_DAYS = 7


def _results_due(cache: Dict[str, dict], today: date, light: Optional[Dict[str, dict]] = None) -> Dict[str, List[dict]]:
    """Companies reporting results in the next week, the most traded first, from the stored results dates (an estimate is marked): {"India": [...], "US": [...]}."""
    end = (today + timedelta(days=RESULTS_DAYS)).isoformat()
    out: Dict[str, List[dict]] = {"India": [], "US": []}
    for m, n in (("India", 4), ("US", 4)):
        rows = [r for r in db.earnings_all(m) if r["next_date"] and today.isoformat() <= r["next_date"] <= end and r["symbol"] in catalog.BY_SYMBOL]
        rows.sort(key=lambda r: -(cache.get(r["symbol"], {}).get("liq") or 0))
        for r in rows[:n]:
            d = date.fromisoformat(r["next_date"])
            out[m].append({"name": catalog.name_of(r["symbol"]), "when": f"{d.strftime('%a')} {d.day} {d.strftime('%b')}" + (" (expected)" if r["estimated"] else ""), "url": f"{config.BASE_URL}/stock/{r['symbol']}"})
    return out


def _takeaways(s: dict) -> List[str]:
    """Three plain facts for the top of the email: what the markets did, what is unusual, what is near. No advice."""
    out = []
    ind, us = s["sectors"]["India"]["cells"], s["sectors"]["US"]["cells"]
    if ind:
        t = f"India: {ind[0]['name']} led ({ind[0]['med']:+.1f}%)" + (f", {ind[-1]['name']} lagged ({ind[-1]['med']:+.1f}%)" if ind[-1]["med"] < 0 and len(ind) > 1 else "")
        if us:
            t += f". US: {us[0]['name']} led ({us[0]['med']:+.1f}%)" + (f", {us[-1]['name']} lagged ({us[-1]['med']:+.1f}%)" if us[-1]["med"] < 0 and len(us) > 1 else "")
        out.append(t + ".")
    ups, downs = s["movers"]["India"]["up"], s["movers"]["India"]["down"]
    if ups and downs:
        out.append(f"Biggest moves among India's most traded stocks: {ups[0]['name']} {ups[0]['move']:+.1f}% and {downs[0]['name']} {downs[0]['move']:+.1f}%.")
    fresh = len(s["news"]["India"]) + len(s["news"]["US"])
    if s["events"]:
        e = s["events"][0]
        out.append(f"Next on the calendar: {e['title']} ({e['when']}). {fresh} headlines from the last 24 hours are below.")
    elif fresh:
        out.append(f"{fresh} headlines from the last 24 hours are below.")
    return out[:3]


def build_personal(user_id: int, cache: Dict[str, dict]) -> dict:
    """The reader's own stocks: how each did in the last session. Empty watchlist: a nudge instead."""
    mine = sorted(db.followed_symbols(user_id))
    rows = []
    for sym in mine:
        r = cache.get(sym)
        mv = tracker.change(r["closes"], 1) if r else None
        if mv is not None and abs(mv) < JUMP_PCT:
            rows.append(_row(sym, mv, f"{mv:+.1f}% in the last session"))
    rows.sort(key=lambda r: -abs(r["move"]))
    return {"count": len(mine), "rows": rows, "up": sum(1 for r in rows if r["move"] > 0), "down": sum(1 for r in rows if r["move"] < 0)}


def subject_for(shared: dict, personal: dict) -> str:
    cells = shared["sectors"]["India"]["cells"]
    parts = []
    if cells:
        top, low = cells[0], cells[-1]
        parts.append(f"{top['name']} {top['med']:+.1f}% led" + (f", {low['name']} {low['med']:+.1f}% lagged" if low["med"] < 0 and low is not top else ""))
    if personal["count"] and personal["rows"]:
        parts.append(f"{personal['up']} of your stocks up, {personal['down']} down")
    elif shared["movers"]["India"]["up"]:
        top_mover = shared["movers"]["India"]["up"][0]
        parts.append(f"{top_mover['name']} {top_mover['move']:+.1f}%")
    subject = "Your market morning: " + " · ".join(parts) if parts else "Your market morning"
    return subject if len(subject) <= 80 or len(parts) < 2 else "Your market morning: " + parts[0]               # inbox lists cut long subjects, so the main fact comes first and alone when it is long


def build(user_id: int, shared: dict, cache: dict) -> dict:
    p = build_personal(user_id, cache)
    return {"shared": shared, "personal": p, "subject": subject_for(shared, p), "base": config.BASE_URL, "unsubscribe_url": links.unsubscribe_url(user_id),
            "settings_url": f"{config.BASE_URL}/settings", "disclaimer": DISCLAIMER}


def plain_text(d: dict) -> str:
    s, p = d["shared"], d["personal"]
    out = [d["subject"], f"For {s['day'].strftime('%A %d %B %Y')}", "Information only, not investment advice.", "Prices as of the close: " + ", ".join(f"{m} {t}" for m, t in s.get("as_of", {}).items()) if s.get("as_of") else "", ""] + [f"* {t}" for t in s["takeaways"]] + [""]
    if p["count"]:
        out += ["YOUR STOCKS"] + [f"- {r['name']}: {r['line']}" for r in p["rows"][:6]] + [""]
    else:
        out += ["START A WATCHLIST", f"Follow the stocks you care about and this email will lead with them: {d['base']}/watchlist", ""]
    for m in ("India", "US"):
        cells = s["sectors"][m]["cells"]
        if cells:
            out += [f"SECTORS, {m.upper()} (last session)"] + [f"- {c['name']}: {c['med']:+.1f}%" for c in (cells[:3] + cells[-3:] if len(cells) > 6 else cells)] + [""]
    for title, rows in (("BIGGEST RISERS", s["movers"]["India"]["up"]), ("BIGGEST FALLERS", s["movers"]["India"]["down"]), ("ON A WEEKLY STREAK UP", s["streaks"]["up"]), ("ON A WEEKLY STREAK DOWN", s["streaks"]["down"]),
                        ("WOKE UP AFTER A QUIET SPELL", s["wake"]), ("NEW DIPS", s["dip"]), ("NEW BULLISH CHART SIGNALS", s["signals"])):
        if rows:
            out += [title] + [f"- {r['name']}: {r['line']}" for r in rows] + [""]
    for m in ("India", "US"):
        items = s["news"][m] + s["world"][m]
        if items:
            out += [f"NEWS THAT BROKE TODAY, {m.upper()}"] + [f"- {h['t']} ({h['d']}, {h['ago']}): {h['u']}" for h in items] + [""]
    if s["funds"]:
        out += ["FUNDS THAT ROSE THIS WEEK"] + [f"- {f['name']}: {f['move']:+.1f}%" for f in s["funds"]] + [""]
    if s["events"] or s["results"]["India"] or s["results"]["US"]:
        out += ["COMING UP"] + [f"- {e['market']}: {e['title']}, {e['text']} ({e['when']})" for e in s["events"]]
        out += [f"- Results due, {m}: " + ", ".join(f"{r['name']} ({r['when']})" for r in s["results"][m]) for m in ("India", "US") if s["results"][m]] + [""]
    tech, fund = s["lesson"]
    out += ["LEARN TODAY", f"Charts: {tech['title']}. {tech['body']}", f"Company numbers: {fund['title']}. {fund['body']}", ""]
    if s["dark"]:
        k = s["dark"]
        out += ["LOOKING BACK: A LITTLE-FOLLOWED STOCK THAT CLIMBED", f"{k['name']}: a year ago Rs {k['then']}, now Rs {k['now']} (+{k['ret']}%), with a worst fall of {abs(k['worst'])}% on the way. History, not a recommendation.", ""]
    out += [f"Watchlist: {d['base']}/watchlist", f"Buckets: {d['base']}/buckets", f"SIP calculator: {d['base']}/sip", "", "IMPORTANT: INFORMATION ONLY, NOT ADVICE"] + [f"- {x}" for x in DISCLAIMER] + ["", f"Settings: {d['settings_url']}", f"Unsubscribe from everything: {d['unsubscribe_url']}"]
    return "\n".join(out)


def render(d: dict) -> tuple:
    """(subject, plain text, html)."""
    return d["subject"], plain_text(d), emails._env.get_template("digest.html").render(**d)


def send_all(send, today: Optional[date] = None, only: Optional[str] = None, limit: Optional[int] = None) -> dict:
    """Send today's email to everyone who has not turned it off and has not had it today. `only`: one address (a test; marks nothing as sent)."""
    day = (today or datetime.now(timezone.utc).date()).isoformat()
    people = db.users_for_digest("never" if only else day)                      # a test send ignores whether they already had today's
    if only:
        people = [u for u in people if u["email"].lower() == only.lower()]
    if limit:
        people = people[:limit]
    out = {"people": len(people), "sent": 0, "failed": 0}
    if not people:
        return out
    cache = tracker.load()
    shared = build_shared(today, cache)
    for u in people:
        try:
            subject, body, html = render(build(u["user_id"], shared, cache))
            if send(u["email"], subject, body, unsubscribe_url=links.unsubscribe_url(u["user_id"]), html=html):
                out["sent"] += 1
                if not only:
                    db.mark_digest_sent(u["user_id"], day)
            else:
                out["failed"] += 1
        except Exception as exc:  # noqa: BLE001  (one person's problem must not stop the rest)
            out["failed"] += 1
            log.error("Daily email for user %s failed: %s", u["user_id"], exc)
    return out
