"""Mutual funds from AMFI (the industry body that publishes every scheme's NAV each evening). Nothing here is fetched while a page loads: a
scheduled job (run_funds.py) downloads AMFI's files, this module reads them, and pages read what was stored.

Only the Growth option of each scheme is kept (Direct and Regular plans). Dividend (IDCW), bonus and matured schemes are left out: they
are rarely what people look up, and they would triple the table."""

import base64
import json
import re
import zlib
from datetime import date, datetime, timedelta
from typing import Dict, Iterable, List, Optional, Tuple

NAV_ALL_URL = "https://portal.amfiindia.com/spages/NAVAll.txt"
HISTORY_URL = "https://portal.amfiindia.com/DownloadNAVHistoryReport_Po.aspx?frmdt={a}&todt={b}"
SERIES_DAYS = 800                 # about three years of daily NAVs are kept per fund
STALE_DAYS = 45                   # a scheme whose latest NAV is older than this (compared with the newest in the file) has closed
_CATEGORY = re.compile(r"^(open ended|close ended|interval fund)[^(]*\((.*)\)\s*$", re.I)
SOURCE_NOTE = "Source: AMFI India. NAVs are published each evening; NAV is a fund's price per unit, not a market price."


def _num(text: str) -> Optional[float]:
    try:
        v = float(text.strip())
    except ValueError:
        return None
    return v if v > 0 else None


def _day(text: str) -> Optional[str]:
    try:
        return datetime.strptime(text.strip(), "%d-%b-%Y").date().isoformat()
    except ValueError:
        return None


def is_growth(option: str, name: str = "") -> bool:
    o = f"{option} {name}".lower()
    return "growth" in o and not any(w in o for w in ("idcw", "dividend", "bonus", "payout", "reinvest"))


def plan_of(plan: str) -> Optional[str]:
    p = plan.lower()
    return "Direct" if "direct" in p else "Regular" if "regular" in p else None


def parse_navall(text: str) -> List[dict]:
    """Every Growth scheme in AMFI's NAVAll.txt: {code, name, amc, category, plan, isin, nav, nav_date}. Category and fund-house names are
    heading lines between the data rows."""
    out, category, amc, newest = [], "", "", ""
    for raw in text.splitlines():
        line = raw.strip()
        if not line or line.startswith("Scheme Code"):
            continue
        if ";" not in line:
            m = _CATEGORY.match(line)
            if m:
                category = m.group(2).strip()
            else:
                amc = line
            continue
        f = [x.strip() for x in line.split(";")]
        if len(f) < 8 or not f[0].isdigit():
            continue
        nav, day, plan = _num(f[6]), _day(f[7]), plan_of(f[4])
        if nav is None or not day or not plan or not is_growth(f[5], f[3]):
            continue
        out.append({"code": f[0], "name": f[3], "amc": amc, "category": category, "plan": plan, "isin": f[1] if f[1] != "-" else None, "nav": nav, "nav_date": day})
        newest = max(newest, day)
    if newest:
        cutoff = (date.fromisoformat(newest) - timedelta(days=STALE_DAYS)).isoformat()
        out = [r for r in out if r["nav_date"] >= cutoff]
    return out


def parse_history(lines: Iterable[str], wanted: Optional[set] = None) -> Dict[str, Dict[str, float]]:
    """{code: {date: nav}} from AMFI's history download (`code;name;plan;option;isin;isin;nav;date` rows), for the codes in `wanted` if given."""
    out: Dict[str, Dict[str, float]] = {}
    for raw in lines:
        f = raw.split(";")
        if len(f) < 8 or not f[0].strip().isdigit():
            continue
        code = f[0].strip()
        if wanted is not None and code not in wanted:
            continue
        nav, day = _num(f[6]), _day(f[7])
        if nav is not None and day:
            out.setdefault(code, {})[day] = nav
    return out


def pack(series: Dict[str, float]) -> str:
    """{date: nav} as one compact string for a database column (the newest SERIES_DAYS days)."""
    items = sorted(series.items())[-SERIES_DAYS:]
    return base64.b64encode(zlib.compress(json.dumps([[d, round(v, 4)] for d, v in items], separators=(",", ":")).encode(), 6)).decode("ascii")


def unpack(blob: Optional[str]) -> Dict[str, float]:
    if not blob:
        return {}
    try:
        return {d: float(v) for d, v in json.loads(zlib.decompress(base64.b64decode(blob)))}
    except Exception:  # noqa: BLE001  (a damaged value just means no chart for that fund)
        return {}


def navs(series: Dict[str, float]) -> List[float]:
    return [v for _, v in sorted(series.items())]


def change_since(series: Dict[str, float], days: int) -> Optional[float]:
    """Percent change from the NAV on (or just before) `days` calendar days before the newest one; None if the history does not reach back that far."""
    if not series:
        return None
    ordered = sorted(series.items())
    end_day, end_nav = ordered[-1]
    start = (date.fromisoformat(end_day) - timedelta(days=days)).isoformat()
    if ordered[0][0] > start:
        return None if (date.fromisoformat(ordered[0][0]) - date.fromisoformat(start)).days > 5 else (end_nav / ordered[0][1] - 1) * 100
    base = [v for d, v in ordered if d <= start][-1]
    return (end_nav / base - 1) * 100 if base > 0 else None


MOVES: List[Tuple[str, int]] = [("1D", 1), ("1W", 7), ("1M", 30), ("3M", 91), ("6M", 182), ("1Y", 365), ("3Y", 1095)]


def moves(series: Dict[str, float]) -> List[dict]:
    out = []
    for label, d in MOVES:
        pct = change_since(series, d)
        if pct is not None:
            out.append({"label": label, "pct": pct, "text": f"{pct:+.1f}%", "tone": "up" if pct >= 0 else "down"})
    return out
