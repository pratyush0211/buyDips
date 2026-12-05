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


def default_alert(category: Optional[str]) -> Optional[float]:
    """The alert level a newly followed fund starts with: the percent its NAV may fall in a day before an email. Debt, liquid and similar funds
    barely move, so they start with no alert (a 1% fall would be a crisis)."""
    c = (category or "").lower()
    if c.startswith("debt") or any(w in c for w in ("liquid", "overnight", "money market", "gilt", "fmp", "fixed maturity")):
        return None
    return 0.75 if c.startswith("hybrid") else 1.0


def day_change(series: Dict[str, float]) -> Optional[float]:
    ordered = sorted(series.items())
    return (ordered[-1][1] / ordered[-2][1] - 1) * 100 if len(ordered) >= 2 and ordered[-2][1] > 0 else None


def _add_months(d: date, n: int) -> date:
    m = d.month - 1 + n
    y, m = d.year + m // 12, m % 12 + 1
    from calendar import monthrange
    return date(y, m, min(d.day, monthrange(y, m)[1]))


def _nav_on_or_after(ordered: List[Tuple[str, float]], day: str) -> Optional[Tuple[str, float]]:
    return next(((d, v) for d, v in ordered if d >= day), None)


def what_if(series: Dict[str, float], amount: float, months: int) -> Optional[dict]:
    """What `amount` would be worth now had it been put in `months` months ago, as one lump sum and as a monthly SIP of the same amount (each instalment on
    the first NAV on or after that day of the month). None if the stored history does not reach back that far. Percent figures are plain gains on money in,
    not yearly rates, and no fees, taxes or exit loads are taken off."""
    ordered = sorted(series.items())
    if len(ordered) < 2 or amount <= 0:
        return None
    end_day, end_nav = ordered[-1]
    start = _add_months(date.fromisoformat(end_day), -months)
    first = _nav_on_or_after(ordered, start.isoformat())
    if first is None or (date.fromisoformat(first[0]) - start).days > 7 or first[1] <= 0:
        return None
    lump_value = amount * end_nav / first[1]
    units, put = 0.0, 0.0
    for k in range(months):
        buy = _nav_on_or_after(ordered, _add_months(start, k).isoformat())
        if buy is None or buy[1] <= 0:
            continue
        units += amount / buy[1]
        put += amount
    sip_value = units * end_nav
    return {"months": months, "from": first[0], "lump_in": amount, "lump_value": lump_value, "lump_pct": (lump_value / amount - 1) * 100,
            "sip_in": put, "sip_value": sip_value, "sip_pct": (sip_value / put - 1) * 100 if put else 0.0, "sip_months": months}


WHAT_IF_PERIODS = [(6, "6 months"), (12, "1 year"), (24, "2 years"), (36, "3 years")]


def modal_date(dates: Iterable[str]) -> Optional[str]:
    """The NAV date most funds share. Not the newest date in the data: a few fund houses publish early, or carry a stray future date, and comparing every
    fund on those would leave out nearly all of them."""
    from collections import Counter
    c = Counter(d for d in dates if d)
    return c.most_common(1)[0][0] if c else None


TER_BASE = "https://www.amfiindia.com/api"
TER_NOTE = "Expense ratio: AMFI India. It is the yearly fee taken out of the fund, already reflected in its NAV."


def norm_name(name: str) -> str:
    """A scheme name boiled down for matching across AMFI's two files: lower case, letters and digits only."""
    return re.sub(r"[^a-z0-9]", "", (name or "").lower())


def _pct(v) -> Optional[float]:
    try:
        x = float(v)
    except (TypeError, ValueError):
        return None
    return x if 0 < x < 10 else None


def parse_ter(rows: Iterable[dict]) -> Dict[str, dict]:
    """{normalised scheme name: {"d": Direct TER %, "r": Regular TER %, "on": date}} from AMFI's daily TER rows, keeping each scheme's newest day.
    A name that two different schemes share with different figures is dropped rather than guessed at."""
    best: Dict[str, dict] = {}
    clash = set()
    for r in rows:
        key = norm_name(r.get("Scheme_Name"))
        d, g, on = _pct(r.get("D_TER")), _pct(r.get("R_TER")), (r.get("TER_Date") or "")[:10]
        if not key or not on or (d is None and g is None):
            continue
        cur = best.get(key)
        if cur is None or on > cur["on"]:
            best[key] = {"d": d, "r": g, "on": on, "cat": r.get("SchemeCat_Desc")}
        elif on == cur["on"] and (cur["d"], cur["r"]) != (d, g) and cur.get("cat") != r.get("SchemeCat_Desc"):
            clash.add(key)
    return {k: v for k, v in best.items() if k not in clash}


def match_ter(fund_rows: Iterable[dict], ter: Dict[str, dict]) -> List[dict]:
    """[{code, ter_direct, ter_regular, as_of}] for each stored fund whose name appears in `ter` (both plans of a scheme get the same pair)."""
    out = []
    for f in fund_rows:
        t = ter.get(norm_name(f["name"]))
        if t:
            out.append({"code": f["code"], "ter_direct": t["d"], "ter_regular": t["r"], "as_of": t["on"]})
    return out


def fee_cost(direct: float, regular: float, amount: float = 10000.0, years: int = 10, growth: float = 10.0) -> dict:
    """What the Regular plan's extra fee costs: `amount` growing at `growth`% a year before costs, for `years`, under each plan's fee."""
    fv = lambda ter: amount * (1 + (growth - ter) / 100) ** years  # noqa: E731
    d, r = fv(direct), fv(regular)
    return {"amount": amount, "years": years, "growth": growth, "direct": d, "regular": r, "gap": d - r, "gap_pct": (d / r - 1) * 100 if r else 0.0}
