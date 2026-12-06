"""How a bucket has moved over time: each stock's path since it was added, the equal-weight average of those paths, a chart of it, and the
"if you had put in X" figure. Everything works from the daily closes already stored for followed stocks, so none of it asks Yahoo for anything.
Pure functions, so they are easy to test."""
import json
from datetime import date, datetime, timezone
from typing import Dict, List, Optional, Tuple

Point = Tuple[str, float]
WINDOW = 63            # trading days in "last 3 months"
MIN_POINTS = 10        # fewer days than this is too little to draw as a line


def series_of(perf_row: Optional[dict]) -> List[Tuple[str, float]]:
    """[(YYYY-MM-DD, close)] from a stored price history, oldest first."""
    try:
        return [(str(p[0])[:10], float(p[1])) for p in json.loads((perf_row or {}).get("series") or "[]") if p and p[1] and p[1] > 0]
    except (ValueError, TypeError, IndexError):
        return []


def series_of_fund(packed: Optional[str]) -> List[Tuple[str, float]]:
    """[(YYYY-MM-DD, NAV)] from a fund's stored history, oldest first."""
    from . import funds
    return sorted(funds.unpack(packed).items())


def path_since(series: List[Tuple[str, float]], added: Optional[datetime]) -> List[Point]:
    """The stock's move in percent from its first close on or after the day it was added."""
    if not series or added is None:
        return []
    day = added.date().isoformat() if isinstance(added, datetime) else str(added)[:10]
    start = next((i for i, (d, _) in enumerate(series) if d >= day), None)
    if start is None:
        return []
    base = series[start][1]
    return [(d, (c / base - 1) * 100) for d, c in series[start:]]


def path_window(series: List[Tuple[str, float]], n: int = WINDOW) -> List[Point]:
    """The stock's move in percent over its last `n` trading days."""
    s = series[-(n + 1):]
    if len(s) < 2:
        return []
    base = s[0][1]
    return [(d, (c / base - 1) * 100) for d, c in s]


def average(paths: Dict[str, List[Point]]) -> List[Point]:
    """The equal-weight average of the stocks' paths, day by day. A stock counts from the day its own path starts, and keeps its last value on days
    its market was closed, so US and Indian holidays do not leave gaps. The last point is the average of the stocks' latest moves."""
    maps = {s: dict(p) for s, p in paths.items() if p}
    dates = sorted({d for m in maps.values() for d in m})
    cur: Dict[str, float] = {}
    out: List[Point] = []
    for d in dates:
        for s, m in maps.items():
            if d in m:
                cur[s] = m[d]
        if cur:
            out.append((d, sum(cur.values()) / len(cur)))
    return out


def _day(d: str) -> str:
    return datetime.fromisoformat(d).strftime("%d %b")


def _pct(v: float) -> str:
    return ("+" if v > 0.005 else "−" if v < -0.005 else "") + f"{abs(v):.1f}%"


def chart(points: List[Point], w: int = 350, h: int = 190, pl: int = 46, pr: int = 12, pt: int = 12, pb: int = 26) -> Optional[dict]:
    """Paths and labels for the bucket chart: percent on the left, dates along the bottom, a line at 0% so up and down are obvious."""
    if len(points) < MIN_POINTS:
        return None
    vals = [v for _, v in points]
    lo, hi = min(vals + [0.0]), max(vals + [0.0])
    span = (hi - lo) or 1.0
    lo, hi, span = lo - span * 0.08, hi + span * 0.08, span * 1.16
    x = lambda i: pl + (w - pl - pr) * i / (len(points) - 1)          # noqa: E731
    y = lambda v: pt + (h - pt - pb) * (1 - (v - lo) / span)          # noqa: E731
    pts = [(x(i), y(v)) for i, (_, v) in enumerate(points)]
    zero = y(0.0)
    line = "M" + " L".join(f"{a:.1f} {b:.1f}" for a, b in pts)
    area = f"{line} L{pts[-1][0]:.1f} {zero:.1f} L{pts[0][0]:.1f} {zero:.1f} Z"
    ticks = [{"y": round(y(v), 1), "text": _pct(v) if abs(v) > 0.05 else "0%"} for v in sorted({max(vals), 0.0, min(vals)}, reverse=True)]
    if len(ticks) > 1:                                                  # labels closer than this would overlap: keep the zero line and the larger end
        ticks = [t for i, t in enumerate(ticks) if i == 0 or abs(t["y"] - ticks[i - 1]["y"]) >= 16]
    mid = len(points) // 2
    xl = [{"x": round(x(0), 1), "text": _day(points[0][0]), "anchor": "start"}, {"x": round(x(len(points) - 1), 1), "text": _day(points[-1][0]), "anchor": "end"}]
    if len(points) > 24:
        xl.insert(1, {"x": round(x(mid), 1), "text": _day(points[mid][0]), "anchor": "middle"})
    return {"w": w, "h": h, "line": line, "area": area, "zero_y": round(zero, 1), "pl": pl, "plot_r": w - pr, "ticks": ticks, "x_labels": xl, "label_y": h - 6,
            "dot_x": round(pts[-1][0], 1), "dot_y": round(pts[-1][1], 1), "tone": "up" if vals[-1] >= 0 else "down", "end_text": _pct(vals[-1]),
            "start": _day(points[0][0]), "end": _day(points[-1][0]), "first": 0.0, "last": vals[-1]}


def invested(amount: float, moves: List[Optional[float]]) -> Optional[dict]:
    """What `amount` split equally across the stocks would be worth now: {amount, n, value, gain, pct}. Percent moves, so the currency does not matter."""
    known = [m for m in moves if m is not None]
    if not known or amount <= 0:
        return None
    each = amount / len(known)
    value = sum(each * (1 + m / 100) for m in known)
    return {"amount": amount, "n": len(known), "each": each, "value": value, "gain": value - amount, "pct": (value / amount - 1) * 100}


def age_text(created: datetime, now: Optional[datetime] = None) -> str:
    """'Created 12 Nov 2026 · 22 days ago'."""
    now = now or datetime.now(timezone.utc).replace(tzinfo=None)
    days = max(0, (now.date() - created.date()).days)
    ago = "today" if days == 0 else "yesterday" if days == 1 else f"{days} days ago" if days < 60 else f"{days // 30} months ago"
    return f"Created {created.strftime('%d %b %Y')} · {ago}"
