"""Find stocks by what their chart has done: a fixed list of plain conditions (MACD, RSI, the 50 and 200-day averages, distance from the
52-week high and low), combined with AND, optionally narrowed by market and company size.

The numbers come from the same year of daily closes the nightly scan already downloads, so nothing extra is fetched. They describe what has
already happened; they are not buy or sell signals (a five-year test on Nifty 50 prices found none that predicted the next month)."""

import base64
import json
import statistics
import zlib
from typing import Dict, List, Optional, Tuple

from . import patterns

CROSS_DAYS = 5          # "crossed in the last 5 trading days"
MIN_CLOSES = 60         # same history the Chart read needs
FULL_YEAR = 200         # the 200-day average and the 52-week range need about this much


def compute(symbol: str, market: str, rows) -> Optional[dict]:
    """The stored screen numbers for one stock from its daily rows [(date, close, volume), ...], or None when there is too little history."""
    c = [float(r[1]) for r in rows if r[1] and r[1] > 0]
    nums = numbers(c)
    if nums is None:
        return None
    turnover = [float(r[1]) * float(r[2]) for r in rows[-20:] if r[1] and r[2]]
    return {
        "liq": statistics.median(turnover) if len(turnover) >= 10 else None,       # median value traded a day, in the stock's own currency
        "closes": pack_closes(c[-252:]),
        "symbol": symbol, "market": market, "as_of": str(rows[-1][0])[:10], "close": c[-1], **nums,
    }


def numbers(c: List[float]) -> Optional[dict]:
    """MACD, signal, recent cross, RSI, distance from the 50 and 200-day averages and from the 52-week high and low, from closes (oldest first)."""
    if len(c) < MIN_CLOSES:
        return None
    n, last = len(c), c[-1]
    m, sg, hist = patterns.macd_series(c)
    cross = None
    for back in range(CROSS_DAYS):                                  # most recent crossing within the last few days, + up / - down
        i = n - 1 - back
        if i >= 1 and hist[i] is not None and hist[i - 1] is not None:
            if hist[i - 1] <= 0 < hist[i]:
                cross = back + 1
                break
            if hist[i - 1] >= 0 > hist[i]:
                cross = -(back + 1)
                break
    s50, s200 = patterns.sma_series(c, 50)[-1], patterns.sma_series(c, 200)[-1]
    year = c[-252:]
    full = n >= FULL_YEAR
    return {
        "macd": m[-1], "signal": sg[-1], "cross": cross, "rsi": patterns.rsi_last(c),
        "d50": (last / s50 - 1) * 100 if s50 else None, "d200": (last / s200 - 1) * 100 if s200 else None,
        "from_high": (1 - last / max(year)) * 100 if full else None, "from_low": (last / min(year) - 1) * 100 if full else None,
    }


def pack_closes(closes: List[float]) -> str:
    """A year of closes as a compact string for one database column (JSON, compressed, then base64)."""
    return base64.b64encode(zlib.compress(json.dumps([round(float(x), 4) for x in closes], separators=(",", ":")).encode(), 6)).decode("ascii")


def unpack_closes(blob: Optional[str]) -> List[float]:
    if not blob:
        return []
    try:
        return [float(x) for x in json.loads(zlib.decompress(base64.b64decode(blob)))]
    except Exception:  # noqa: BLE001  (a damaged value just means no chart for that stock)
        return []


def fresh_enough(rows: List[dict], max_gap_days: int = 10) -> List[dict]:
    """Drop stocks whose latest close is much older than the newest one in the batch (halted or delisted names)."""
    if not rows:
        return rows
    newest = max(r["as_of"] for r in rows)
    from datetime import date, timedelta
    cutoff = (date.fromisoformat(newest) - timedelta(days=max_gap_days)).isoformat()
    return [r for r in rows if r["as_of"] >= cutoff]


# key: (label, whether it takes a number, default number, smallest, largest, the unit shown after the number)
CRITERIA: Dict[str, Tuple[str, bool, float, float, float, str]] = {
    "macd_above": ("MACD is above its signal line", False, 0, 0, 0, ""),
    "macd_below": ("MACD is below its signal line", False, 0, 0, 0, ""),
    "macd_up": (f"MACD crossed above its signal line in the last {CROSS_DAYS} days", False, 0, 0, 0, ""),
    "macd_down": (f"MACD crossed below its signal line in the last {CROSS_DAYS} days", False, 0, 0, 0, ""),
    "rsi_under": ("RSI is under", True, 30, 5, 95, ""),
    "rsi_over": ("RSI is over", True, 70, 5, 95, ""),
    "above200": ("Price is above its 200-day average", False, 0, 0, 0, ""),
    "below200": ("Price is below its 200-day average", False, 0, 0, 0, ""),
    "above50": ("Price is above its 50-day average", False, 0, 0, 0, ""),
    "below50": ("Price is below its 50-day average", False, 0, 0, 0, ""),
    "near_high": ("Within", True, 10, 1, 90, "% of its 52-week high"),
    "off_high": ("Down at least", True, 20, 1, 90, "% from its 52-week high"),
    "near_low": ("Within", True, 10, 1, 90, "% of its 52-week low"),
}
GROUPS = [("MACD", ("macd_above", "macd_below", "macd_up", "macd_down")), ("RSI", ("rsi_under", "rsi_over")),
          ("Averages", ("above200", "below200", "above50", "below50")), ("52-week range", ("near_high", "off_high", "near_low"))]
MAX_PICKED = 6


def parse(form) -> List[Tuple[str, Optional[float]]]:
    """The conditions the person picked: [(key, number or None)], unknown keys dropped, numbers kept inside their limits, no repeats."""
    out: List[Tuple[str, Optional[float]]] = []
    for key in dict.fromkeys(form.getlist("c")):
        spec = CRITERIA.get(key)
        if not spec:
            continue
        num = None
        if spec[1]:
            try:
                num = float(form.get("n_" + key, spec[2]))
            except (TypeError, ValueError):
                num = spec[2]
            num = min(max(num, spec[3]), spec[4])
            num = int(num) if num == int(num) else round(num, 1)
        out.append((key, num))
    return out[:MAX_PICKED]


def conditions(picked, t) -> list:
    """SQL conditions for the picked criteria against the screen table `t`."""
    one = {
        "macd_above": lambda n: t.c.macd > t.c.signal, "macd_below": lambda n: t.c.macd < t.c.signal,
        "macd_up": lambda n: t.c.cross > 0, "macd_down": lambda n: t.c.cross < 0,
        "rsi_under": lambda n: t.c.rsi < n, "rsi_over": lambda n: t.c.rsi > n,
        "above200": lambda n: t.c.d200 > 0, "below200": lambda n: t.c.d200 < 0,
        "above50": lambda n: t.c.d50 > 0, "below50": lambda n: t.c.d50 < 0,
        "near_high": lambda n: t.c.from_high <= n, "off_high": lambda n: t.c.from_high >= n, "near_low": lambda n: t.c.from_low <= n,
    }
    return [one[k](n) for k, n in picked]


def facts_line(r: dict, currency_fmt=None) -> str:
    """One plain line of a match's numbers."""
    bits = []
    if r.get("rsi") is not None:
        bits.append(f"RSI {r['rsi']:.0f}")
    if r.get("macd") is not None and r.get("signal") is not None:
        bits.append("MACD " + ("above" if r["macd"] > r["signal"] else "below") + " signal")
    if r.get("d200") is not None:
        bits.append(f"{abs(r['d200']):.0f}% {'above' if r['d200'] >= 0 else 'below'} 200-day")
    if r.get("from_high") is not None:
        bits.append(f"{r['from_high']:.0f}% below 52-week high")
    return " · ".join(bits)
