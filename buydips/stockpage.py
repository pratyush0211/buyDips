"""One stock's own page: its price and moves over several periods, its chart in plain words (from tech.py) and recent headlines.

Prices come from what the nightly scan already stores (or the person's own fresher series); a stock the scan does not hold is fetched once and
kept for a few hours. Headlines come from the free news source and are kept for half an hour, with a cap on live lookups for the whole site so a
busy day cannot hammer it."""

import threading
import time
from typing import Dict, List, Optional, Tuple

from . import tracker

MOVES = (("1W", 5), ("2W", 10), ("1M", 21), ("3M", 63), ("6M", 126), ("1Y", 250))
_lock = threading.Lock()
_hist: Dict[str, Tuple[float, list]] = {}
_news: Dict[str, Tuple[float, list]] = {}
_live_news: List[float] = []
HIST_TTL, NEWS_TTL = 6 * 3600.0, 1800.0
NEWS_LIVE_PER_5MIN = 20


def moves(closes) -> List[dict]:
    """Percent change over 1 week to 1 year, from the closes; a period the history is too short for is simply left out."""
    out = []
    for label, n in MOVES:
        pct = tracker.change(closes, n)
        if pct is not None:
            out.append({"label": label, "pct": pct, "text": f"{pct:+.1f}%", "tone": "up" if pct >= 0 else "down"})
    return out


def day_change(closes) -> Optional[float]:
    return tracker.change(closes, 1)


def live_closes(sym: str, fetch=None) -> Tuple[List[float], Optional[str]]:
    """A year of closes fetched for one stock the scan does not hold (kept six hours), as (closes, last date)."""
    now = time.monotonic()
    with _lock:
        hit = _hist.get(sym)
        if hit and now - hit[0] < HIST_TTL:
            rows = hit[1]
        else:
            rows = None
    if rows is None:
        try:
            if fetch is None:
                from .data import YahooProvider
                fetch = YahooProvider().history
            rows = (fetch([sym]) or {}).get(sym) or []
        except Exception:  # noqa: BLE001  (no prices: the page says so)
            rows = []
        with _lock:
            _hist[sym] = (now, rows)
    c = [float(r[1]) for r in rows if r[1] and r[1] > 0]
    return c, (str(rows[-1][0])[:10] if rows else None)


def headlines(sym: str, fetch=None, now=None) -> Tuple[list, bool]:
    """([(title, unix time)] newest first, busy). `busy` is True when the live lookup limit was reached and nothing is saved for this stock."""
    t = time.monotonic()
    with _lock:
        hit = _news.get(sym)
        if hit and t - hit[0] < NEWS_TTL:
            return hit[1], False
        _live_news[:] = [x for x in _live_news if t - x < 300]
        if len(_live_news) >= NEWS_LIVE_PER_5MIN:
            return (hit[1] if hit else []), not hit
        _live_news.append(t)
    try:
        if fetch is None:
            from .data import YahooProvider
            fetch = YahooProvider().news
        items = sorted(fetch(sym, 14) or [], key=lambda x: -(x[1] or 0))[:8]
    except Exception:  # noqa: BLE001  (the page still works without headlines)
        items = []
    with _lock:
        _news[sym] = (t, items)
    return items, False


def ago(when: Optional[float], now: Optional[float] = None) -> str:
    if not when:
        return ""
    d = max(0.0, (now or time.time()) - when)
    return "just now" if d < 3600 else f"{int(d // 3600)} hours ago" if d < 86400 else "yesterday" if d < 172800 else f"{int(d // 86400)} days ago"


def forget() -> None:
    with _lock:
        _hist.clear()
        _news.clear()
        _live_news.clear()
