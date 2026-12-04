"""Near-live prices at a small, fixed cost.

Nobody's page ever calls Yahoo. Prices live in one shared table (`quotes_cache`) that the alert job already refreshes for every followed stock
while its market is open. When a page asks for a stock whose market is open and whose price is older than TTL, one background fetch updates it for
everybody. Closed markets are never refetched, and a budget plus a back-off after failures cap what Yahoo ever sees."""
import logging
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone
from typing import Dict, Iterable, List, Optional

from . import catalog, config, db, markets

log = logging.getLogger("buyDips.live")

_lock = threading.Lock()
_inflight: set = set()
_spent: List[float] = []                 # when each recent symbol fetch started (monotonic), for the budget
_blocked_until = 0.0
_pool = ThreadPoolExecutor(1)


def forget() -> None:
    """Reset the in-memory limits (tests)."""
    global _blocked_until
    with _lock:
        _inflight.clear()
        _spent.clear()
        _blocked_until = 0.0


def _is_open(symbol: str, now: datetime) -> bool:
    return markets.is_live(symbol, now)


def view(symbol: str, q: dict, now: datetime) -> dict:
    """One stock's price as the pages use it: {price, prev, chg, session, t (ISO UTC), open, age (seconds)}."""
    at = q["updated_at"].replace(tzinfo=timezone.utc)
    return {"price": q["price"], "prev": q["prev_close"], "chg": (q["price"] - q["prev_close"]) / q["prev_close"] * 100 if q["prev_close"] else 0.0,
            "session": q["session"], "t": at.isoformat().replace("+00:00", "Z"), "open": _is_open(symbol, now), "age": max(0.0, (now - at).total_seconds())}


def _claim(symbols: List[str]) -> List[str]:
    """The symbols this call may fetch now: not already being fetched, within the budget, and not during a back-off."""
    t = time.monotonic()
    with _lock:
        if t < _blocked_until:
            return []
        _spent[:] = [x for x in _spent if t - x < config.LIVE_WINDOW_SECONDS]
        room = max(0, config.LIVE_BUDGET - len(_spent))
        take = [s for s in symbols if s not in _inflight][:min(config.LIVE_MAX_PER_CALL, room)]
        _inflight.update(take)
        _spent.extend([t] * len(take))
        return take


def _run(symbols: List[str], fetch=None) -> int:
    """Fetch and save these prices. Returns how many came back. Too many misses back the whole thing off for a while."""
    global _blocked_until
    got = 0
    try:
        if fetch is None:
            from .data import YahooProvider
            fetch = YahooProvider(workers=4).fetch
        quotes = fetch(symbols) or {}
        got = len(quotes)
        if quotes:
            db.save_quotes(quotes.values())
        if len(symbols) >= 3 and got * 2 < len(symbols):         # Yahoo is refusing or failing: stop asking for a while
            with _lock:
                _blocked_until = time.monotonic() + config.LIVE_BACKOFF_SECONDS
            log.warning("Live prices: only %s of %s came back; pausing for %ss", got, len(symbols), config.LIVE_BACKOFF_SECONDS)
    except Exception as exc:  # noqa: BLE001
        with _lock:
            _blocked_until = time.monotonic() + config.LIVE_BACKOFF_SECONDS
        log.warning("Live prices failed (%s); pausing for %ss", exc, config.LIVE_BACKOFF_SECONDS)
    finally:
        with _lock:
            _inflight.difference_update(symbols)
    return got


def get(symbols: Iterable[str], *, refresh: bool = True, now: Optional[datetime] = None, fetch=None, wait: bool = False) -> Dict[str, dict]:
    """{symbol: view} for the stocks with a saved price, straight from the table. With `refresh`, the open-market ones that are older than TTL
    (and any with no price at all) are updated in the background for the next look. `wait` runs that update first (tests)."""
    now = now or datetime.now(timezone.utc)
    syms = [s for s in dict.fromkeys(symbols) if s in catalog.BY_SYMBOL and catalog.BY_SYMBOL[s]["type"] in catalog.TRADED][:config.LIVE_MAX_SYMBOLS]
    saved = db.quotes_for(syms)
    if refresh:
        todo = [s for s in syms if (s not in saved and markets.market_of(s)) or (s in saved and _is_open(s, now) and view(s, saved[s], now)["age"] > config.LIVE_TTL_SECONDS)]
        todo = _claim(todo)
        if todo:
            if wait:
                _run(todo, fetch)
                saved = db.quotes_for(syms)
            else:
                _pool.submit(_run, todo, fetch)
    return {s: view(s, saved[s], now) for s in syms if s in saved}
