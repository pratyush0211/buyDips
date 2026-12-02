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
