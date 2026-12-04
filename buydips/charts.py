"""Price-chart geometry for the pages: a smooth one-year line as SVG path strings (drawn by the template and coloured by
the stylesheet). The email and share images draw the same series with Pillow in card.py."""

import json
from typing import List, Optional


def closes(series_json: Optional[str]) -> List[float]:
    try:
        return [float(p[1]) for p in json.loads(series_json or "[]") if p and p[1] and p[1] > 0]
    except (ValueError, TypeError, IndexError):
        return []


def geometry(values: List[float], w: int = 320, h: int = 120, pad: int = 8) -> Optional[dict]:
    """{line, area, dot_x, dot_y, tone} for a series of closes, or None if there is too little to draw."""
    if len(values) < 10:
        return None
    lo, hi = min(values), max(values)
    span = (hi - lo) or 1.0
    n = len(values)
    pts = [(pad + (w - 2 * pad) * i / (n - 1), pad + (h - 2 * pad) * (1 - (v - lo) / span)) for i, v in enumerate(values)]
    line = "M" + " L".join(f"{x:.1f} {y:.1f}" for x, y in pts)
    area = f"{line} L{pts[-1][0]:.1f} {h} L{pts[0][0]:.1f} {h} Z"
    return {"line": line, "area": area, "dot_x": round(pts[-1][0], 1), "dot_y": round(pts[-1][1], 1),
            "tone": "up" if values[-1] >= values[0] else "down", "w": w, "h": h}


def _segments(xs: List[float], ys: List[Optional[float]]) -> str:
    """A path through the points that exist; a gap (None) starts a new piece, so a 200-day average that only begins part way draws only there."""
    d, pen = [], False
    for x, y in zip(xs, ys):
        if y is None:
            pen = False
            continue
        d.append(f"{'L' if pen else 'M'}{x:.1f} {y:.1f}")
        pen = True
    return " ".join(d)


def read_geometry(ch: dict, w: int = 360, h: int = 130, mh: int = 54, pad: int = 6) -> Optional[dict]:
    """Paths for the chart read: the price with its 50 and 200 day averages, and a small MACD panel (two lines and the histogram bars)."""
    cl = ch.get("closes") or []
    n = len(cl)
    if n < 20:
        return None
    vals = [v for v in cl + (ch.get("sma50") or []) + (ch.get("sma200") or []) if v is not None]
    lo, hi = min(vals), max(vals)
    span = (hi - lo) or 1.0
    xs = [pad + (w - 2 * pad) * i / (n - 1) for i in range(n)]
    y = lambda v: None if v is None else pad + (h - 2 * pad) * (1 - (v - lo) / span)   # noqa: E731
    out = {"w": w, "h": h, "mh": mh, "price": _segments(xs, [y(v) for v in cl]), "sma50": _segments(xs, [y(v) for v in ch["sma50"]]),
           "sma200": _segments(xs, [y(v) for v in ch["sma200"]]), "dot_x": round(xs[-1], 1), "dot_y": round(y(cl[-1]), 1),
           "tone": "up" if cl[-1] >= cl[0] else "down", "has50": any(v is not None for v in ch["sma50"]), "has200": any(v is not None for v in ch["sma200"])}
    m, s, hi_ = ch.get("macd") or [], ch.get("signal") or [], ch.get("hist") or []
    present = [abs(v) for v in m + s + hi_ if v is not None]
    if present:
        top = max(present) or 1.0
        mid = mh / 2
        my = lambda v: None if v is None else mid - (mid - pad) * (v / top)   # noqa: E731
        bw = max(1.0, (w - 2 * pad) / n * 0.7)
        out["macd_panel"] = {"zero": round(mid, 1), "macd": _segments(xs, [my(v) for v in m]), "signal": _segments(xs, [my(v) for v in s]),
                             "bars": [{"x": round(x - bw / 2, 1), "y": round(min(mid, my(v)), 1), "h": round(abs(my(v) - mid), 1), "up": v >= 0}
                                      for x, v in zip(xs, hi_) if v is not None]}
    return out


def _bday_back(end: str, n: int) -> list:
    """About `n` trading dates ending on `end` (weekends skipped; holidays are not known, so a label can be a day or two out). Oldest first."""
    from datetime import date, timedelta
    d = date.fromisoformat(end[:10])
    out = []
    while len(out) < n:
        if d.weekday() < 5:
            out.append(d)
        d -= timedelta(days=1)
    return out[::-1]


def clear_geometry(ch: dict, money, as_of: str, w: int = 350, h: int = 214, pr: int = 76, pl: int = 52, top: int = 14, bottom: int = 30,
                   mh: int = 70, tag=None, latest: Optional[float] = None) -> Optional[dict]:
    """The picture for a stock's page: price up the left-hand axis (three marked prices), months along the bottom, the 50 and 200-day averages and
    today's price labelled right at the end of their lines, and a momentum (MACD) panel of plain up/down bars underneath. `money(v)` writes a price."""
    cl = ch.get("closes") or []
    n = len(cl)
    if n < 20:
        return None
    a50, a200 = ch.get("sma50") or [], ch.get("sma200") or []
    last50, last200 = (a50[-1] if a50 else None), (a200[-1] if a200 else None)
    if latest and latest > 0:                                           # a newer price than the last close: one more point on the line, the averages stay as they were
        cl = cl + [float(latest)]
        a50, a200 = (a50 + [None] if a50 else a50), (a200 + [None] if a200 else a200)
        n = len(cl)
    vals = [v for v in cl + a50 + a200 if v is not None]
    lo, hi = min(vals), max(vals)
    pad = (hi - lo) * 0.06 or 1.0
    lo, hi = lo - pad, hi + pad
    pw, ph = w - pl - pr, h - top - bottom
    xs = [pl + pw * i / (n - 1) for i in range(n)]
    y = lambda v: None if v is None else top + ph * (1 - (v - lo) / (hi - lo))   # noqa: E731
    # labels at the end of the lines, kept clear of each other
    want = [("price", "Now", cl[-1]), ("a50", "50-day", last50), ("a200", "200-day", last200)]
    labels = [{"kind": k, "name": nm, "text": (tag(v) if (tag and k == "price") else money(v)),
               "line_y": round(y(v), 1), "y": y(v)} for k, nm, v in want if v is not None]
    labels.sort(key=lambda lab: lab["y"])
    gap, half = 40.0, 20.0
    for i, lab in enumerate(labels):
        lab["y"] = max(top + half, min(lab["y"], h - bottom - half))
        if i and lab["y"] < labels[i - 1]["y"] + gap:
            lab["y"] = labels[i - 1]["y"] + gap
    for i in range(len(labels) - 1, -1, -1):                           # pushed past the bottom: shift the stack back up
        limit = h - bottom - half - (len(labels) - 1 - i) * gap
        labels[i]["y"] = min(labels[i]["y"], limit)
    for lab in labels:
        lab["y"] = round(lab["y"], 1)
    ticks = []
    for v in (hi - pad, (hi + lo) / 2, lo + pad):
        ty = y(v)
        ticks.append({"y": round(ty, 1), "text": money(v), "show": True})
    dates = _bday_back(as_of, n)
    months, last_m = [], None
    for i in (0, n // 3, 2 * n // 3):
        m = dates[i].strftime("%b")
        if m != last_m:
            months.append({"x": round(xs[i], 1), "text": m})
        last_m = m
    line = _segments(xs, [y(v) for v in cl])
    out = {"w": w, "h": h, "pl": pl, "pr": pr, "plot_r": round(pl + pw, 1), "top": top, "plot_b": round(top + ph, 1), "line": line,
           "area": f"{line} L{xs[-1]:.1f} {top + ph:.1f} L{xs[0]:.1f} {top + ph:.1f} Z", "sma50": _segments(xs, [y(v) for v in a50]),
           "sma200": _segments(xs, [y(v) for v in a200]), "dot_x": round(xs[-1], 1), "dot_y": round(y(cl[-1]), 1), "labels": labels, "ticks": ticks,
           "months": months, "month_y": h - 8, "tone": "up" if cl[-1] >= cl[0] else "down", "mh": mh, "start": money(cl[0])}
    hist = [(x, v) for x, v in zip(xs, ch.get("hist") or []) if v is not None]
    if hist:
        topv = max(abs(v) for _, v in hist) or 1.0
        mid, bw = mh / 2, max(1.5, pw / n * 0.7)
        out["panel"] = {"zero": round(mid, 1), "bars": [{"x": round(x - bw / 2, 1), "y": round(min(mid, mid - (mid - 6) * v / topv), 1),
                                                        "h": round(max(1.0, abs((mid - 6) * v / topv)), 1), "up": v >= 0, "w": round(bw, 1)} for x, v in hist]}
    return out
