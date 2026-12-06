"""The Early tracker: every stock ranked by how far it has moved over a chosen period, worked out from the year of closes the nightly scan stores.

Periods count trading days back from the latest close (a week is 5, a month 21), the same convention the weekly lists use. Rows for the
person's own stocks (watchlist and buckets) are built from their fresher prices and skip the liquidity bar, because they asked to see them."""

import logging
import threading
import time
from array import array
from typing import Dict, Iterable, List, Optional, Set

from . import catalog, config, db, movers, screener, themes

PERIODS = (("today", 1, "Today", "today"), ("1d", 1, "1D", "1 day"), ("1w", 5, "1W", "1 week"), ("2w", 10, "2W", "2 weeks"), ("3w", 15, "3W", "3 weeks"), ("1m", 21, "1M", "1 month"),
           ("2m", 42, "2M", "2 months"), ("3m", 63, "3M", "3 months"), ("6m", 126, "6M", "6 months"))
UNITS = {"days": 1, "weeks": 5, "months": 21}
MAX_DAYS = 250
SORTS = {"move": "Biggest move", "az": "A to Z", "za": "Z to A"}
SIZES = ("mega", "large", "mid", "small", "unknown")           # "unknown": no market value on file yet (never guessed as small)
SIZE_LABEL = {**movers.SIZE_LABELS, "unknown": "Size unknown"}
JUMP = 0.35                                                       # a one-day move this big inside the window is far more likely a split or demerger than trading
MARKETS = ("India", "US")
PAGE = 20


def parse_period(args) -> dict:
    """The chosen period: {key, n (trading days), short, label, custom (number, unit) or None}."""
    key = args.get("p", "1w")
    for k, n, short, label in PERIODS:
        if k == key:
            return {"key": k, "n": n, "short": short, "label": label, "custom": None}
    if key == "custom":
        unit = args.get("cu") if args.get("cu") in UNITS else "weeks"
        try:
            num = int(float(args.get("cn", 6)))
        except (TypeError, ValueError):
            num = 6
        num = max(1, min(num, MAX_DAYS // UNITS[unit]))
        n = max(2, min(num * UNITS[unit], MAX_DAYS))
        return {"key": "custom", "n": n, "short": "Custom", "label": f"{num} {unit[:-1] if num == 1 else unit}", "custom": (num, unit)}
    return {"key": "1w", "n": 5, "short": "1W", "label": "1 week", "custom": None}


# ---- the stored closes, kept in memory (about 5 MB) and reloaded only when the nightly run has saved something new ----
log = logging.getLogger("buyDips.tracker")
_cache: Dict[str, object] = {"sig": None, "checked": 0.0, "rows": {}}
_generation = [0]                                            # goes up each time the loaded prices are replaced, so anything worked out from them knows when to start again


def generation() -> int:
    return _generation[0]
_lock = threading.Lock()
CHECK_EVERY = 30.0


def _read_all(sig) -> Dict[str, dict]:
    """The whole market list from the database. A few seconds (a few MB of stored prices over a long link), so it is never done while a visitor waits
    if there is an older copy to show; see load()."""
    rows = {}
    for r in db.screen_all():
        c = screener.unpack_closes(r["closes"])
        if c:
            rows[r["symbol"]] = {"market": r["market"], "liq": r["liq"], "closes": array("f", c), "as_of": r["as_of"],
                                 "nums": {k: r[k] for k in ("macd", "signal", "cross", "rsi", "d50", "d200", "from_high", "from_low")}}
    return rows


def _refresh(blocking: bool = False) -> None:
    """Check whether the stored list changed and, if so, reload it; one at a time per process."""
    if not _lock.acquire(blocking):
        return
    try:
        sig = db.screen_signature()
        if sig != _cache["sig"] or not _cache["rows"]:
            _cache.update(sig=None, rows={})                       # drop the old copy first: two at once is too much memory for a small server
            _cache.update(sig=sig, rows=_read_all(sig))
            _generation[0] += 1
        _cache["checked"] = time.monotonic()
    except Exception as exc:  # noqa: BLE001  (keep serving the copy we have; try again at the next look)
        log.warning("Market list refresh failed: %s", exc)
    finally:
        _lock.release()


def load() -> Dict[str, dict]:
    """{symbol: {market, liq, closes (array of floats, oldest first), as_of, nums}} for every stock with stored closes.

    A copy is kept in this process. Once it is older than CHECK_EVERY seconds the database is asked whether it changed, but in the background: the
    visitor gets the copy we already have and the next one gets the new one. Only the very first call after a start has to wait (and preload()
    makes that happen before anyone arrives)."""
    now = time.monotonic()
    if _cache["rows"] and now - float(_cache["checked"]) < CHECK_EVERY:
        return _cache["rows"]                                       # type: ignore[return-value]
    if _cache["rows"] and config.BACKGROUND_REFRESH:
        _cache["checked"] = now                                     # one background check per interval, not one per visitor
        threading.Thread(target=_refresh, daemon=True).start()
        return _cache["rows"]                                       # type: ignore[return-value]
    _refresh(blocking=True)
    return _cache["rows"]                                           # type: ignore[return-value]


def preload() -> None:
    """Start loading the market list now, in the background, so the first visitor after a start or a deploy does not wait for it."""
    if config.BACKGROUND_REFRESH and config.DATABASE_URL.startswith("postgres"):
        threading.Thread(target=_refresh, kwargs={"blocking": True}, daemon=True).start()


def forget() -> None:
    _generation[0] += 1
    _cache.update(sig=None, checked=0.0, rows={})


def change(closes, n: int) -> Optional[float]:
    """Percent change over the last `n` trading days, or None when there is too little history."""
    if len(closes) <= n or closes[-1 - n] <= 0:
        return None
    return (closes[-1] / closes[-1 - n] - 1) * 100


def biggest_day(closes, n: int) -> float:
    """The largest one-day move (as a fraction) among the last n days of closes."""
    lo = max(1, len(closes) - n)
    return max((abs(closes[i] / closes[i - 1] - 1) for i in range(lo, len(closes)) if closes[i - 1] > 0), default=0.0)


def search_hit(q: str, name: str, sym: str) -> bool:
    """Match on the name or the symbol; the exchange ending (.NS, .BO) is not searchable unless the person types a dot."""
    return q in name.lower() or q in (sym.lower() if "." in q else sym.rsplit(".", 1)[0].lower())


def weekly_moves(closes) -> List[float]:
    """The last three weekly moves, latest first (for the news question)."""
    out = []
    for i in range(3):
        a, b = len(closes) - 1 - 5 * i, len(closes) - 6 - 5 * i
        out.append(((closes[a] / closes[b]) - 1) * 100 if b >= 0 and closes[b] > 0 else 0.0)
    return out


def synth_mover(sym: str, n: int, closes) -> Optional[dict]:
    """A result shaped like a stored weekly mover, for 'Why?' on any stock the tracker lists."""
    ret = change(closes, n)
    if ret is None or sym not in catalog.BY_SYMBOL:
        return None
    w = weekly_moves(closes)
    high = max(closes[-252:])
    return {"symbol": sym, "span": "weeks", "kind": "up" if ret >= 0 else "down", "tier": 1, "move": ret, "w1": w[0], "w2": w[1], "w3": w[2],
            "dd52": (closes[-1] / high - 1) * 100, "price": float(closes[-1]), "severe": False, "extended": False, "label": _label(n)}


def _label(n: int) -> str:
    for key, k, _, label in PERIODS:
        if k == n and key != "today":
            return label
    return f"{n} trading days"


def _spark(closes, n: int, points: int = 30) -> List[float]:
    """The last max(n, 29)+1 closes thinned to at most `points`, for the little chart on a row."""
    window = [float(x) for x in closes[-(max(n, 29) + 1):]]
    if len(window) <= points:
        return window
    step = (len(window) - 1) / (points - 1)
    return [window[round(i * step)] for i in range(points)]


THEME_OF: Dict[str, Set[str]] = {}
for _t in themes.THEMES:
    for _s in _t["symbols"]:
        THEME_OF.setdefault(_s, set()).add(_t["slug"])


def build(cache: Dict[str, dict], *, direction: str, n: int, sizes: Set[str], markets: Set[str], themed: Set[str], q: str, sort: str, watch: Set[str],
          buckets: Set[str], own_closes: Dict[str, list], cap_by: dict, only_mine: bool = False, quotes: Optional[dict] = None) -> dict:
    """Rank the stocks that moved the chosen way over `n` trading days.

    Returns {"yours": [...], "rest": [...], "facets": {...}}. A row is {symbol, name, group, ret, size, size_label, sized, watch, bucket, themes, closes}.
    Four filter groups combine with AND between groups and OR within one: your lists only, size, market, theme. `facets` holds, for every tag, how
    many stocks would be listed if that tag were chosen with the other groups left as they are, so a count is always what the person would get.

    With `quotes` ({symbol: {price, prev_close, session}}) the move is today's: the live price against the last close, for the stocks that have a price
    from today's session. Only stocks someone follows have one, so this is a shorter list than the market-wide ones."""
    q = q.strip().lower()
    newest: Dict[str, str] = {}
    if quotes is not None:
        for sym, qt in quotes.items():
            g = (catalog.BY_SYMBOL.get(sym) or {}).get("group")
            if g and qt["session"] > newest.get(g, ""):
                newest[g] = qt["session"]
    mine = watch | buckets
    cand: List[dict] = []
    for sym in ((set(quotes) & (set(cache) | mine)) if quotes is not None else (set(cache) | mine)):
        item = catalog.BY_SYMBOL.get(sym)
        if not item or item["type"] != "stock":
            continue
        is_mine = sym in mine
        c = own_closes.get(sym) if is_mine else None
        if not c:
            hit = cache.get(sym)
            c = hit["closes"] if hit else None
        if not c:
            continue
        if quotes is not None:
            qt = quotes[sym]
            if qt["session"] != newest.get(item["group"]) or not qt["prev_close"]:
                continue
            ret = (qt["price"] / qt["prev_close"] - 1) * 100
        else:
            ret = change(c, n)
        if ret is None or (direction == "up" and ret <= 0) or (direction == "down" and ret >= 0):
            continue
        group = item["group"]
        if not is_mine:                                              # the market list leaves out thinly traded and penny stocks
            hit = cache[sym]
            if float(c[-1]) < movers.MIN_PRICE.get(group, 1.0) or (hit["liq"] or 0) < movers.MIN_TURNOVER.get(group, 1_000_000.0):
                continue
        if q and not search_hit(q, item["name"], sym):
            continue
        jump = abs(ret) / 100 > JUMP if quotes is not None else biggest_day(c, n) > JUMP
        if jump and not is_mine:                                     # likely a split or demerger: not ranked, so it cannot fake a move
            continue
        size = movers.size_of(cap_by.get(sym)) if sym in cap_by else "unknown"
        cand.append({"symbol": sym, "name": item["name"], "group": group, "ret": ret, "size": size, "size_label": SIZE_LABEL[size], "jump": jump,
                     "dvr": "DVR" in sym.rsplit(".", 1)[0], "sized": sym in cap_by, "watch": sym in watch, "bucket": sym in buckets, "mine": is_mine,
                     "themes": THEME_OF.get(sym, set()), "closes": c})

    ok = {"mine": lambda r: not only_mine or r["mine"], "size": lambda r: not sizes or r["size"] in sizes,
          "market": lambda r: not markets or r["group"] in markets, "theme": lambda r: not themed or bool(r["themes"] & themed)}

    def others(skip: str):
        tests = [f for k, f in ok.items() if k != skip]
        return [r for r in cand if all(f(r) for f in tests)]

    facets = {"mine": sum(r["mine"] for r in others("mine")),
              "size": {k: sum(r["size"] == k for r in others("size")) for k in SIZES},
              "market": {k: sum(r["group"] == k for r in others("market")) for k in MARKETS},
              "theme": {t["slug"]: 0 for t in themes.THEMES}}
    for r in others("theme"):
        for slug in r["themes"]:
            facets["theme"][slug] += 1
    shown = [r for r in cand if all(f(r) for f in ok.values())]
    yours = [r for r in shown if r["mine"]]
    rest = [r for r in shown if not r["mine"]]
    for lst in (yours, rest):
        if sort == "az":
            lst.sort(key=lambda r: r["name"].lower())
        elif sort == "za":
            lst.sort(key=lambda r: r["name"].lower(), reverse=True)
        else:
            lst.sort(key=lambda r: -abs(r["ret"]))
    return {"yours": yours, "rest": rest, "facets": facets, "candidates": len(cand)}
