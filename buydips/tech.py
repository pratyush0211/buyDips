"""Technical patterns: every stock's chart described in plain words (the 50 and 200-day averages, MACD, RSI, the 52-week range), with tags to
filter by each and counts that match what a tag would list. Descriptive only: a five-year test on Nifty 50 prices found none of these signals
predicted the next month, and the page says so."""

from typing import Dict, Iterable, List, Optional, Set

from . import catalog, charts, movers, patterns, screener, themes, tracker

TREND = (("up", "Above both"), ("mixed", "In between"), ("down", "Below both"))
MACD = (("rising", "Rising"), ("falling", "Falling"), ("turned_up", "Just turned up"), ("turned_down", "Just turned down"))
RSI = (("high", "Stretched up"), ("calm", "Calm"), ("low", "Stretched down"))
RANGE = (("near_high", "Near 52-week high"), ("near_low", "Near 52-week low"))
SORTS = {"new": "Something new first", "up": "Strongest uptrend first", "down": "Weakest first", "az": "A to Z", "za": "Z to A"}
TREND_WORDS = {"up": ("Uptrend", "Price is above both its 50-day and 200-day average"), "down": ("Downtrend", "Price is below both its 50-day and 200-day average"),
               "mixed": ("Mixed", "Price is between its 50-day and 200-day average")}
INFO = {
    "macd": "MACD compares how fast the price has moved lately with how fast it moved over a longer time. Rising means recent moves have been picking up. Falling means they have been fading.",
    "rsi": "RSI scores the last two weeks of price moves from 0 to 100. Above 70 means the price has risen a lot lately. Below 30 means it has fallen a lot. In between is calm.",
    "avg": "An average line is the typical price over the last 50 or 200 days. Price above a line means it has been doing better than usual lately. Below means worse.",
}


def trend_of(n: dict) -> Optional[str]:
    d50, d200 = n.get("d50"), n.get("d200")
    if d50 is None:
        return None
    if d200 is None:
        return "up" if d50 > 0 else "down"
    return "up" if d50 > 0 and d200 > 0 else "down" if d50 < 0 and d200 < 0 else "mixed"


def macd_of(n: dict) -> Set[str]:
    if n.get("macd") is None or n.get("signal") is None:
        return set()
    out = {"rising" if n["macd"] > n["signal"] else "falling"}
    if n.get("cross"):
        out.add("turned_up" if n["cross"] > 0 else "turned_down")
    return out


def rsi_of(n: dict) -> Optional[str]:
    r = n.get("rsi")
    return None if r is None else "high" if r >= 70 else "low" if r <= 30 else "calm"


def range_of(n: dict) -> Set[str]:
    out = set()
    if n.get("from_high") is not None and n["from_high"] <= 10:
        out.add("near_high")
    if n.get("from_low") is not None and n["from_low"] <= 10:
        out.add("near_low")
    return out


def score(n: dict) -> int:
    """How much 'something new' a chart has: a fresh MACD turn, a stretched RSI, or sitting at a 52-week extreme."""
    s = 0
    if n.get("cross") and abs(n["cross"]) <= 3:
        s += 2
    if n.get("rsi") is not None and (n["rsi"] >= 70 or n["rsi"] <= 30):
        s += 2
    if (n.get("from_high") is not None and n["from_high"] <= 1) or (n.get("from_low") is not None and n["from_low"] <= 1):
        s += 3
    return s


def news_line(n: dict) -> Optional[str]:
    """The one new thing worth a line on the row, or None."""
    if n.get("from_high") is not None and n["from_high"] <= 1:
        return "At its 52-week high"
    if n.get("from_low") is not None and n["from_low"] <= 1:
        return "At its 52-week low"
    c = n.get("cross")
    if c and abs(c) <= 3:
        ago = abs(c) - 1
        return f"MACD turned {'up' if c > 0 else 'down'} {'today' if ago == 0 else 'yesterday' if ago == 1 else f'{ago} days ago'}"
    if n.get("rsi") is not None and (n["rsi"] >= 70 or n["rsi"] <= 30):
        return "RSI is stretched " + ("up" if n["rsi"] >= 70 else "down")
    return None


def build(cache: Dict[str, dict], *, own_closes: Dict[str, list], watch: Set[str], buckets: Set[str], trend: str, macd: Set[str], rsi: Set[str],
          rng: Set[str], markets: Set[str], themed: Set[str], q: str, sort: str, only_mine: bool = False) -> dict:
    """Stocks with a chart read, filtered and counted like the Early tracker: tags in one group add together, groups narrow each other, and every
    count is what choosing that tag would list. Returns {yours, rest, facets, unread (your stocks too new to read)}."""
    q = q.strip().lower()
    mine = watch | buckets
    cand: List[dict] = []
    unread = 0
    for sym in (set(cache) | mine):
        item = catalog.BY_SYMBOL.get(sym)
        if not item or item["type"] != "stock":
            continue
        is_mine = sym in mine
        hit = cache.get(sym)
        c = own_closes.get(sym) if is_mine else None
        if is_mine and c and len(c) >= screener.MIN_CLOSES:
            nums, closes = screener.numbers([float(x) for x in c]), c
        elif hit and hit.get("nums") and hit["nums"].get("d50") is not None:
            nums, closes = hit["nums"], hit["closes"]
        else:
            nums, closes = None, None
        if not nums or nums.get("d50") is None:
            unread += is_mine
            continue
        group = item["group"]
        if not is_mine:
            if float(closes[-1]) < movers.MIN_PRICE.get(group, 1.0) or ((hit or {}).get("liq") or 0) < movers.MIN_TURNOVER.get(group, 1_000_000.0):
                continue
        if q and not tracker.search_hit(q, item["name"], sym):
            continue
        cand.append({"symbol": sym, "name": item["name"], "group": group, "nums": nums, "closes": closes, "mine": is_mine, "watch": sym in watch,
                     "bucket": sym in buckets, "themes": tracker.THEME_OF.get(sym, set()), "trend": trend_of(nums), "macd": macd_of(nums),
                     "rsi": rsi_of(nums), "range": range_of(nums), "score": score(nums), "price": float(closes[-1])})

    def one(key):
        return lambda r: {r[key]} if r[key] else set()
    sets = {"trend": one("trend"), "macd": lambda r: r["macd"], "rsi": one("rsi"), "range": lambda r: r["range"], "market": lambda r: {r["group"]},
            "theme": lambda r: r["themes"]}
    chosen = {"trend": {trend} if trend else set(), "macd": macd, "rsi": rsi, "range": rng, "market": markets, "theme": themed}
    ok = {k: (lambda r, k=k: not chosen[k] or bool(sets[k](r) & chosen[k])) for k in sets}
    ok["mine"] = lambda r: not only_mine or r["mine"]

    def others(skip: str):
        tests = [f for k, f in ok.items() if k != skip]
        return [r for r in cand if all(f(r) for f in tests)]

    def count(group, keys):
        rows = others(group)
        return {k: sum(k in sets[group](r) for r in rows) for k in keys}
    facets = {"mine": sum(r["mine"] for r in others("mine")), "all": len(others("trend")),
              "trend": count("trend", [k for k, _ in TREND]), "macd": count("macd", [k for k, _ in MACD]), "rsi": count("rsi", [k for k, _ in RSI]),
              "range": count("range", [k for k, _ in RANGE]), "market": count("market", tracker.MARKETS),
              "theme": count("theme", [t["slug"] for t in themes.THEMES])}
    shown = [r for r in cand if all(f(r) for f in ok.values())]
    rank = {"up": 0, "mixed": 1, "down": 2}
    keys = {"new": lambda r: (-r["score"], r["name"].lower()), "up": lambda r: (rank[r["trend"]], -(r["nums"].get("d200") or r["nums"]["d50"]), r["name"].lower()),
            "down": lambda r: (-rank[r["trend"]], (r["nums"].get("d200") or r["nums"]["d50"]), r["name"].lower()), "az": lambda r: r["name"].lower()}
    for lst in (shown,):
        if sort == "za":
            lst.sort(key=lambda r: r["name"].lower(), reverse=True)
        else:
            lst.sort(key=keys.get(sort, keys["new"]))
    return {"yours": [r for r in shown if r["mine"]], "rest": [r for r in shown if not r["mine"]], "facets": facets, "unread": unread}


def money_fn(sym: str):
    cur = catalog.currency_symbol(sym)
    return (lambda v: f"{cur}{v:,.0f}" if abs(v) >= 100 else f"{cur}{v:,.2f}"), (lambda v: f"{cur}{v:,.2f}")


def tag_fn(sym: str):
    """The latest price as written on the chart's "Now" tag: exact to the paisa under 1,000, whole units above (so it always fits)."""
    cur = catalog.currency_symbol(sym)
    return lambda v: f"{cur}{v:,.2f}" if abs(v) < 1000 else f"{cur}{v:,.0f}"


def detail(r: dict, as_of: str, latest: Optional[float] = None) -> dict:
    """What an opened row shows: the clear chart, the three plain cards (MACD, RSI, averages) and the written details."""
    sym, c = r["symbol"], [float(x) for x in r["closes"]]
    short, full = money_fn(sym)
    read = patterns.read(c, fmt=full) or {}
    geo = charts.clear_geometry(read["chart"], short, as_of, tag=tag_fn(sym), latest=latest) if read else None
    if geo:
        geo["live"] = bool(latest)
    n = r["nums"]
    facts = list(read.get("facts", []))
    hl = next((x for x in read.get("patterns", []) if x["k"] in ("breakout", "breakdown")), None)
    if hl:
        facts.insert(0, {"tone": hl["tone"], "text": hl["text"]})
    return {"geo": geo, "facts": facts, "rsi_pos": None if n.get("rsi") is None else round(n["rsi"], 0),
            "a50": full(read["chart"]["sma50"][-1]) if read and read["chart"]["sma50"] and read["chart"]["sma50"][-1] else None,
            "a200": full(read["chart"]["sma200"][-1]) if read and read["chart"]["sma200"] and read["chart"]["sma200"][-1] else None,
            "price": full(c[-1])}


def mine_summary(cache: Dict[str, dict], own_closes: Dict[str, list], mine: Iterable[str]) -> dict:
    """For the Movers tab card: how many of the person's stocks have a readable chart and how many of those have something new."""
    read = new = 0
    for sym in mine:
        item = catalog.BY_SYMBOL.get(sym)
        if not item or item["type"] != "stock":
            continue
        c = own_closes.get(sym)
        nums = screener.numbers([float(x) for x in c]) if c and len(c) >= screener.MIN_CLOSES else ((cache.get(sym) or {}).get("nums"))
        if nums and nums.get("d50") is not None:
            read += 1
            new += score(nums) > 0
    return {"read": read, "new": new}


def single(cache: Dict[str, dict], own_closes: Dict[str, list], sym: str, mine: bool) -> Optional[dict]:
    """One stock's row (same shape as in build) for the opened-row fragment, or None when it has no readable chart."""
    item = catalog.BY_SYMBOL.get(sym)
    if not item or item["type"] != "stock":
        return None
    hit = cache.get(sym)
    c = own_closes.get(sym) if mine else None
    if mine and c and len(c) >= screener.MIN_CLOSES:
        nums, closes = screener.numbers([float(x) for x in c]), c
    elif hit and hit.get("nums") and hit["nums"].get("d50") is not None:
        nums, closes = hit["nums"], hit["closes"]
    else:
        return None
    if not nums or nums.get("d50") is None:
        return None
    return {"symbol": sym, "name": item["name"], "group": item["group"], "nums": nums, "closes": closes, "mine": mine, "macd": macd_of(nums),
            "rsi": rsi_of(nums), "trend": trend_of(nums), "price": float(closes[-1])}


def from_closes(sym: str, closes, mine: bool = False) -> Optional[dict]:
    """A row (same shape as in build) straight from a list of closes, for a stock page whose prices did not come from the scan."""
    item = catalog.BY_SYMBOL.get(sym)
    c = [float(x) for x in closes if x and x > 0]
    nums = screener.numbers(c) if item else None
    if not nums or nums.get("d50") is None:
        return None
    return {"symbol": sym, "name": item["name"], "group": item["group"], "nums": nums, "closes": c, "mine": mine, "macd": macd_of(nums),
            "rsi": rsi_of(nums), "trend": trend_of(nums), "price": c[-1]}
