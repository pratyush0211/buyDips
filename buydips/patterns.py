"""The "chart read": plain arithmetic on a stock's stored daily closes (about a year). Trend against the 50 and 200 day averages, MACD, RSI,
the 52-week position, and a few chart patterns that have a clear rule. No AI. Everything is descriptive ("closed below ...", "crossed above
..."), never a view on what happens next, and a pattern counts only after its confirming close. closes are oldest first."""

from typing import Callable, List, Optional, Tuple

RECENT_DAYS = 15          # a pattern is shown only if its confirming close was this recent
BREAKOUT_LOOKBACK = 60    # about three months of trading days
PIVOT_WINDOW = 5          # a swing high or low is the highest or lowest close within this many days either side


def sma_series(v: List[float], n: int) -> List[Optional[float]]:
    out: List[Optional[float]] = [None] * len(v)
    if len(v) < n:
        return out
    total = sum(v[:n])
    out[n - 1] = total / n
    for i in range(n, len(v)):
        total += v[i] - v[i - n]
        out[i] = total / n
    return out


def ema_series(v: List[float], n: int) -> List[Optional[float]]:
    out: List[Optional[float]] = [None] * len(v)
    if len(v) < n:
        return out
    k = 2.0 / (n + 1)
    e = sum(v[:n]) / n
    out[n - 1] = e
    for i in range(n, len(v)):
        e = v[i] * k + e * (1 - k)
        out[i] = e
    return out


def macd_series(v: List[float]) -> Tuple[List[Optional[float]], List[Optional[float]], List[Optional[float]]]:
    """The usual 12, 26, 9: (MACD line, signal line, histogram), each as long as v, None where not yet defined."""
    fast, slow = ema_series(v, 12), ema_series(v, 26)
    line = [(f - s) if f is not None and s is not None else None for f, s in zip(fast, slow)]
    first = next((i for i, x in enumerate(line) if x is not None), None)
    sig: List[Optional[float]] = [None] * len(v)
    if first is not None:
        tail = ema_series([x for x in line[first:]], 9)
        for i, x in enumerate(tail):
            sig[first + i] = x
    hist = [(m - s) if m is not None and s is not None else None for m, s in zip(line, sig)]
    return line, sig, hist


def rsi_last(closes: List[float], n: int = 14) -> Optional[float]:
    if len(closes) < n + 1:
        return None
    gains = losses = 0.0
    for i in range(1, n + 1):
        d = closes[i] - closes[i - 1]
        gains += max(d, 0)
        losses += max(-d, 0)
    avg_g, avg_l = gains / n, losses / n
    for i in range(n + 1, len(closes)):
        d = closes[i] - closes[i - 1]
        avg_g = (avg_g * (n - 1) + max(d, 0)) / n
        avg_l = (avg_l * (n - 1) + max(-d, 0)) / n
    return 100.0 if avg_l == 0 else 100 - 100 / (1 + avg_g / avg_l)


def pivots(c: List[float], k: int = PIVOT_WINDOW) -> List[Tuple[int, str, float]]:
    """Swing highs and lows as (index, "H" or "L", price), alternating. The last k days cannot be swings yet (they need k days after them)."""
    raw: List[Tuple[int, str, float]] = []
    for i in range(k, len(c) - k):
        w = c[i - k:i + k + 1]
        if c[i] == max(w) and c[i] != c[i - 1]:
            raw.append((i, "H", c[i]))
        elif c[i] == min(w) and c[i] != c[i - 1]:
            raw.append((i, "L", c[i]))
    out: List[Tuple[int, str, float]] = []
    for p in raw:
        if out and out[-1][1] == p[1]:                       # two highs (or lows) in a row: keep the more extreme
            if (p[1] == "H" and p[2] > out[-1][2]) or (p[1] == "L" and p[2] < out[-1][2]):
                out[-1] = p
        else:
            out.append(p)
    return out


def _when(days_ago: int) -> str:
    return "today" if days_ago == 0 else "yesterday" if days_ago == 1 else f"{days_ago} days ago"


def _breakout(c: List[float], sign: int, fmt: Callable[[float], str]) -> Optional[dict]:
    """A close above the highest close of the previous three months (sign 1), or below the lowest (sign -1), within the last three days."""
    v = [sign * x for x in c]
    n = len(v)
    if n < BREAKOUT_LOOKBACK + 5:
        return None
    for ago in range(0, 3):
        j = n - 1 - ago
        prior = max(v[j - BREAKOUT_LOOKBACK:j])
        if v[j] > prior:
            level = sign * prior
            return {"k": "breakout" if sign > 0 else "breakdown", "tone": "up" if sign > 0 else "down", "days_ago": ago,
                    "text": f"Closed {'above its 3-month high' if sign > 0 else 'below its 3-month low'} ({fmt(level)}) {_when(ago)}",
                    "levels": [("3-month " + ("high" if sign > 0 else "low"), level)]}
    return None


def _flip(x: float, sign: int) -> float:
    """Looking for bottoms is looking for tops in the mirror image. 1/price keeps prices positive, so the percentage tests mean the same thing."""
    return x if sign > 0 else 1.0 / x


def _double(c: List[float], piv, sign: int, fmt: Callable[[float], str]) -> Optional[dict]:
    """Double top (sign 1) or double bottom (sign -1): two peaks within 3% of each other, a clear dip between, then a close through the dip."""
    v = [_flip(x, sign) for x in c]
    n = len(v)
    tag, other = ("H", "L") if sign > 0 else ("L", "H")
    pv = [(i, t, _flip(p, sign)) for i, t, p in piv]          # in the mirror image, "tops" are the thing we look for
    for a in range(len(pv) - 3, -1, -1):
        (i1, t1, h1), (iv, tv, val), (i2, t2, h2) = pv[a], pv[a + 1], pv[a + 2]
        if t1 != tag or tv != other or t2 != tag:
            continue
        if i2 < n - 60:
            break
        if abs(h2 - h1) / max(h1, h2) > 0.03 or not 10 <= i2 - i1 <= 80:
            continue
        if (min(h1, h2) - val) / min(h1, h2) < 0.05:
            continue
        j = next((x for x in range(i2 + 1, n) if v[x] < val), None)
        ago = n - 1 - j if j is not None else None
        if ago is None or ago > RECENT_DAYS or v[-1] > max(h1, h2):
            continue
        top, mid = _flip((h1 + h2) / 2, sign), _flip(val, sign)
        return {"k": "double_top" if sign > 0 else "double_bottom", "tone": "down" if sign > 0 else "up", "days_ago": ago,
                "text": (f"Double top: two peaks near {fmt(top)}, then a close below the dip between them ({fmt(mid)}) {_when(ago)}" if sign > 0 else
                         f"Double bottom: two lows near {fmt(top)}, then a close above the rise between them ({fmt(mid)}) {_when(ago)}"),
                "levels": [("Peaks" if sign > 0 else "Lows", top), ("Line between", mid)]}
    return None


def _head_shoulders(c: List[float], piv, sign: int, fmt: Callable[[float], str]) -> Optional[dict]:
    """Head and shoulders (sign 1) or its upside-down twin (sign -1): the middle of three peaks clearly highest, the shoulders about level, and a close
    through the line joining the two dips between them."""
    v = [_flip(x, sign) for x in c]
    n = len(v)
    tag, other = ("H", "L") if sign > 0 else ("L", "H")
    pv = [(i, t, _flip(p, sign)) for i, t, p in piv]
    for a in range(len(pv) - 5, -1, -1):
        seq = pv[a:a + 5]
        if [s[1] for s in seq] != [tag, other, tag, other, tag]:
            continue
        (il, _, left), (_, _, d1), (ih, _, head), (_, _, d2), (ir, _, right) = seq
        if ir < n - 70:
            break
        if head < 1.03 * max(left, right) or abs(left - right) / max(left, right) > 0.06:
            continue
        neck = (d1 + d2) / 2
        if abs(d1 - d2) / max(d1, d2, 1e-9) > 0.05 or (min(left, right) - neck) / min(left, right) < 0.03:
            continue
        j = next((x for x in range(ir + 1, n) if v[x] < neck), None)
        ago = n - 1 - j if j is not None else None
        if ago is None or ago > RECENT_DAYS or v[-1] > right:
            continue
        line, hd = _flip(neck, sign), _flip(head, sign)
        return {"k": "head_shoulders" if sign > 0 else "inverse_head_shoulders", "tone": "down" if sign > 0 else "up", "days_ago": ago,
                "text": (f"Head and shoulders: three peaks, the middle one highest ({fmt(hd)}), then a close below the line joining the dips ({fmt(line)}) {_when(ago)}" if sign > 0 else
                         f"Upside-down head and shoulders: three lows, the middle one lowest ({fmt(hd)}), then a close above the line joining the rises ({fmt(line)}) {_when(ago)}"),
                "levels": [("Line joining the " + ("dips" if sign > 0 else "rises"), line)]}
    return None


def _swing_trend(piv) -> Optional[dict]:
    highs = [p[2] for p in piv if p[1] == "H"][-2:]
    lows = [p[2] for p in piv if p[1] == "L"][-2:]
    if len(highs) < 2 or len(lows) < 2:
        return None
    if highs[1] > highs[0] and lows[1] > lows[0]:
        return {"k": "swing_up", "tone": "up", "text": "Higher highs and higher lows lately"}
    if highs[1] < highs[0] and lows[1] < lows[0]:
        return {"k": "swing_down", "tone": "down", "text": "Lower highs and lower lows lately"}
    return None


def read(closes: List[float], fmt: Optional[Callable[[float], str]] = None, show: int = 130) -> Optional[dict]:
    """The chart read for one stock, or None if there is too little history. `fmt` writes a price (with its currency sign)."""
    c = [float(x) for x in closes if x and x > 0]
    if len(c) < 60:
        return None
    fmt = fmt or (lambda x: f"{x:,.2f}")
    n, last = len(c), c[-1]
    s50, s200 = sma_series(c, 50), sma_series(c, 200)
    m, sg, hist = macd_series(c)
    facts: List[dict] = []

    a50, a200 = s50[-1], s200[-1]
    if a50 is not None:
        facts.append({"tone": "up" if last > a50 else "down", "text": f"{'Above' if last > a50 else 'Below'} its 50-day average ({fmt(a50)})"})
    if a200 is not None:
        facts.append({"tone": "up" if last > a200 else "down", "text": f"{'Above' if last > a200 else 'Below'} its 200-day average ({fmt(a200)})"})
    if a200 is not None and a50 is not None and last > a50 and last > a200:
        trend = ("up", "Above both averages")
    elif a200 is not None and a50 is not None and last < a50 and last < a200:
        trend = ("down", "Below both averages")
    elif a50 is not None and a200 is None:
        trend = ("up", "Above its 50-day average") if last > a50 else ("down", "Below its 50-day average")
    else:
        trend = ("mixed", "Between its averages")

    macd_now = None
    if m[-1] is not None and sg[-1] is not None:
        above = m[-1] > sg[-1]
        cross = None
        for ago in range(0, 5):
            i = n - 1 - ago
            if i >= 1 and None not in (m[i], sg[i], m[i - 1], sg[i - 1]):
                was, now = m[i - 1] - sg[i - 1], m[i] - sg[i]
                if was <= 0 < now:
                    cross = ("up", ago)
                    break
                if was >= 0 > now:
                    cross = ("down", ago)
                    break
        macd_now = {"above": above, "cross": cross}
        if cross:
            facts.append({"tone": cross[0], "text": f"MACD crossed {'above' if cross[0] == 'up' else 'below'} its signal line {_when(cross[1])}"})
        else:
            facts.append({"tone": "up" if above else "down", "text": f"MACD is {'above' if above else 'below'} its signal line"})

    r = rsi_last(c)
    if r is not None:
        words = "it has risen a lot recently" if r >= 70 else "it has fallen a lot recently" if r <= 30 else "neither stretched up nor down"
        facts.append({"tone": "down" if r >= 70 else "up" if r <= 30 else "mixed", "text": f"RSI is {r:.0f}: {words}"})

    year = c[-252:]
    lo, hi = min(year), max(year)
    pos = None
    if hi > lo:
        pos = (last - lo) / (hi - lo) * 100
        facts.append({"tone": "mixed", "text": f"At {pos:.0f}% of its 52-week range (0% is the lowest close, 100% the highest)"})

    piv = pivots(c)
    pats = [p for p in (_breakout(c, 1, fmt), _breakout(c, -1, fmt), _double(c, piv, 1, fmt), _double(c, piv, -1, fmt),
                        _head_shoulders(c, piv, 1, fmt), _head_shoulders(c, piv, -1, fmt)) if p]
    pats.sort(key=lambda p: p["days_ago"])
    swing = _swing_trend(piv)

    lo_i = max(0, n - show)
    cut = lambda xs: [None if x is None else round(x, 4) for x in xs[lo_i:]]
    return {"trend": {"tone": trend[0], "label": trend[1]}, "facts": facts, "patterns": pats, "swing": swing, "macd": macd_now, "rsi": r, "range_pos": pos,
            "chart": {"closes": [round(x, 4) for x in c[lo_i:]], "sma50": cut(s50), "sma200": cut(s200),
                      "macd": cut(m), "signal": cut(sg), "hist": cut(hist)}}
