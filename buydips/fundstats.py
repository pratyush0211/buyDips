"""Rankings across every stored mutual fund (moves, dips, leaders, plan gaps), worked out from the stored NAV histories. The numbers are computed once per
process and reused until the funds are reloaded; a check for newer data runs in the background, so no visitor waits on it after the first."""
import logging
import statistics
import threading
import time
from datetime import date, timedelta
from typing import Dict, List, Optional

from . import db, funds

log = logging.getLogger("buyDips.fundstats")
CHECK_EVERY = 300.0
MIN_IN_CATEGORY = 5
GROUPS = [("equity", "Equity"), ("debt", "Debt"), ("hybrid", "Hybrid"), ("other", "Other")]
_cache: Dict[str, object] = {"sig": None, "checked": 0.0, "rows": [], "newest": None}
_lock = threading.Lock()


def group_of(category: Optional[str]) -> str:
    c = (category or "").lower()
    return "equity" if c.startswith("equity") else "debt" if c.startswith("debt") else "hybrid" if c.startswith("hybrid") else "other"


def sub_of(category: Optional[str]) -> str:
    return (category or "").split(" - ", 1)[-1].strip() or "Other"


def _row(r: dict) -> Optional[dict]:
    series = funds.unpack(r["series"])
    if len(series) < 2:
        return None
    ordered = sorted(series.items())
    end = date.fromisoformat(ordered[-1][0])
    year_ago = (end - timedelta(days=365)).isoformat()
    window = [v for d, v in ordered if d >= year_ago] or [ordered[-1][1]]
    peak = max(window)
    out = {"code": r["code"], "name": r["name"], "amc": r["amc"], "plan": r["plan"], "category": r["category"], "group": group_of(r["category"]), "sub": sub_of(r["category"]),
           "nav": r["nav"], "nav_date": r["nav_date"], "dd": (r["nav"] / peak - 1) * 100 if peak > 0 else 0.0, "points": len(ordered)}
    for key, days in (("r1d", 1), ("r1w", 7), ("r1m", 30), ("r3m", 91), ("r6m", 182), ("r1y", 365)):
        out[key] = funds.change_since(series, days)
    return out


def _build(raw: List[dict]) -> List[dict]:
    rows = [x for x in (_row(r) for r in raw) if x]
    common = funds.modal_date(r["nav_date"] for r in rows)
    return [r for r in rows if r["nav_date"] == common]            # a fund on another date cannot be compared with the rest


def _refresh(blocking: bool = False) -> None:
    if not _lock.acquire(blocking):
        return
    try:
        if not _cache["rows"]:                                      # first load: one read, and the signature comes from the rows themselves
            raw = db.funds_all()
            sig = (len(raw), max((r["updated_at"] for r in raw if r.get("updated_at")), default=None))
            rows = _build(raw)
            _cache.update(sig=sig, rows=rows, newest=funds.modal_date(r["nav_date"] for r in rows))
        else:
            sig = db.funds_signature()
            if sig != _cache["sig"]:
                raw = db.funds_all()
                rows = _build(raw)
                _cache.update(sig=sig, rows=rows, newest=funds.modal_date(r["nav_date"] for r in rows))
        _cache["checked"] = time.monotonic()
    except Exception as exc:  # noqa: BLE001  (keep the copy we have)
        log.warning("fund stats refresh failed: %s", exc)
    finally:
        _lock.release()


def load() -> List[dict]:
    now = time.monotonic()
    if _cache["rows"] and now - float(_cache["checked"]) < CHECK_EVERY:
        return _cache["rows"]                                       # type: ignore[return-value]
    if _cache["rows"]:
        _cache["checked"] = now
        threading.Thread(target=_refresh, daemon=True).start()
        return _cache["rows"]                                       # type: ignore[return-value]
    _refresh(blocking=True)
    return _cache["rows"]                                           # type: ignore[return-value]


def forget() -> None:
    _cache.update(sig=None, checked=0.0, rows=[], newest=None)


def _plan(rows: List[dict], plan: str = "Direct") -> List[dict]:
    return [r for r in rows if r["plan"] == plan]


def movers(rows: List[dict], period: str, group: str, direction: str, n: int = 25) -> List[dict]:
    """The funds whose NAV rose (or fell) most over `period` (r1d, r1w, r1m, r3m, r6m, r1y) within one group, Direct plans only."""
    key = {"1d": "r1d", "1w": "r1w", "1m": "r1m", "3m": "r3m", "6m": "r6m", "1y": "r1y"}.get(period, "r1m")
    pool = [r for r in _plan(rows) if r["group"] == group and r[key] is not None]
    pool.sort(key=lambda r: r[key], reverse=direction != "down")
    return [{**r, "move": r[key]} for r in pool[:n]]


def dips(rows: List[dict], group: str = "equity", n: int = 25, floor: float = -3.0) -> List[dict]:
    """Funds furthest below their own highest NAV of the past year (Direct plans), at least `floor` percent down."""
    pool = [r for r in _plan(rows) if r["group"] == group and r["dd"] <= floor]
    pool.sort(key=lambda r: r["dd"])
    return pool[:n]


def leaders(rows: List[dict], group: str = "equity", n: int = 15) -> dict:
    """Over one year, each fund against the median of its own category (Direct plans, categories of at least MIN_IN_CATEGORY funds with a 1-year figure).
    {"top": [...], "bottom": [...], "categories": count}; each row carries `edge` (percentage points above or below the median)."""
    by_cat: Dict[str, List[dict]] = {}
    for r in _plan(rows):
        if r["group"] == group and r["r1y"] is not None:
            by_cat.setdefault(r["sub"], []).append(r)
    out = []
    for sub, members in by_cat.items():
        if len(members) < MIN_IN_CATEGORY:
            continue
        med = statistics.median(m["r1y"] for m in members)
        out += [{**m, "median": med, "edge": m["r1y"] - med, "peers": len(members)} for m in members]
    out.sort(key=lambda r: r["edge"], reverse=True)
    return {"top": out[:n], "bottom": out[-n:][::-1] if len(out) > n else [], "categories": len({r["sub"] for r in out})}


def plan_gaps(rows: List[dict], n: int = 25) -> dict:
    """Direct against Regular for the same scheme: the 1-year return difference in percentage points. {"median": ..., "rows": [...], "count": n}."""
    pairs: Dict[tuple, Dict[str, dict]] = {}
    for r in rows:
        pairs.setdefault((r["amc"], r["name"], r["category"]), {})[r["plan"]] = r
    out = []
    for (amc, name, cat), p in pairs.items():
        d, g = p.get("Direct"), p.get("Regular")
        if d and g and d["r1y"] is not None and g["r1y"] is not None:
            out.append({"name": name, "amc": amc, "code": d["code"], "sub": d["sub"], "group": d["group"], "direct": d["r1y"], "regular": g["r1y"], "gap": d["r1y"] - g["r1y"]})
    out.sort(key=lambda r: r["gap"], reverse=True)
    return {"median": statistics.median(r["gap"] for r in out) if out else None, "rows": out[:n], "count": len(out)}


def peek() -> List[dict]:
    """The cached rankings if we have them, else nothing right now and a background build for the next visitor (a page that only adds context
    should never wait for the whole fund list to be read)."""
    if _cache["rows"]:
        return load()
    threading.Thread(target=_refresh, daemon=True).start()
    return []


CONTEXT_PERIODS = (("r1m", "1M"), ("r3m", "3M"), ("r6m", "6M"), ("r1y", "1Y"))


def context(rows: List[dict], code: str) -> Optional[dict]:
    """How one fund did against the middle fund of its own category (same plan, at least MIN_IN_CATEGORY funds with a figure): for each period the fund's
    move, the category's median and the difference in points, plus where it ranks over a year. None if the fund or its category cannot be compared."""
    me = next((r for r in rows if r["code"] == code), None)
    if not me:
        return None
    peers = [r for r in rows if r["plan"] == me["plan"] and r["sub"] == me["sub"] and r["group"] == me["group"]]
    if len(peers) < MIN_IN_CATEGORY:
        return None
    lines = []
    for key, label in CONTEXT_PERIODS:
        vals = [r[key] for r in peers if r[key] is not None]
        if me[key] is None or len(vals) < MIN_IN_CATEGORY:
            continue
        med = statistics.median(vals)
        lines.append({"label": label, "fund": me[key], "median": med, "edge": me[key] - med})
    if not lines:
        return None
    ranked = sorted((r for r in peers if r["r1y"] is not None), key=lambda r: r["r1y"], reverse=True)
    pos = next((i + 1 for i, r in enumerate(ranked) if r["code"] == code), None)
    return {"sub": me["sub"], "peers": len(peers), "plan": me["plan"], "lines": lines, "rank": pos, "rank_of": len(ranked) if pos else None}
