"""Company results: the next results date and the last five quarters of revenue and profit, as Yahoo Finance reports them, for the most traded Indian stocks and the
Nasdaq-100. A batch job (run_results.py) fills the `earnings` table a hundred or so stocks at a time; pages and the daily email only read it.

Limits, shown on the page: Yahoo gives about five quarters (not two years), has no upcoming date for roughly half the stocks until a company announces one, and can be
late or wrong, especially for small companies. A date is marked "expected" when Yahoo gives a window of dates instead of one."""
import logging
import time
from concurrent.futures import ThreadPoolExecutor
from datetime import date, datetime, timedelta
from typing import Callable, Dict, List, Optional

from . import catalog, config, db

log = logging.getLogger("buyDips.results")
UNIVERSE = {"India": 600, "US": 150}
BATCH = 120                                             # stocks refreshed per run
SOON_DAYS = 14
LATEST_DAYS = 130                                       # a quarter ended within this many days still counts as "the latest"
REVENUE_ROWS, PROFIT_ROWS = ("Total Revenue", "Operating Revenue"), ("Net Income", "Net Income Common Stockholders")
EXTRA_ROWS = {"op": ("Operating Income",), "ebitda": ("EBITDA", "Normalized EBITDA"), "gross": ("Gross Profit",), "pretax": ("Pretax Income",)}     # banks have none of the first three


def universe(cache: Dict[str, dict]) -> List[str]:
    """The most traded stocks of each market, most traded first."""
    out = []
    for market, n in UNIVERSE.items():
        rows = [(s, r["liq"]) for s, r in cache.items() if r.get("market") == market and r.get("liq") and catalog.BY_SYMBOL.get(s, {}).get("type") == "stock"]
        out += [s for s, _ in sorted(rows, key=lambda t: -t[1])[:n]]
    return out


def _num(x) -> Optional[float]:
    try:
        f = float(x)
    except (TypeError, ValueError):
        return None
    return None if f != f or f in (float("inf"), float("-inf")) else f


def quarters_from(stmt) -> List[dict]:
    """[{q: "2026-09-30", rev, profit, op, ebitda, gross, pretax}] newest first, at most five, from Yahoo's quarterly income statement (rows are line items, columns are
    period ends). A line a company does not report (a bank has no gross profit) is None."""
    if stmt is None or getattr(stmt, "empty", True):
        return []
    rows = set(stmt.index)
    rev_row = next((r for r in REVENUE_ROWS if r in rows), None)
    profit_row = next((r for r in PROFIT_ROWS if r in rows), None)
    out = []
    for col in stmt.columns:
        try:
            q = str(col)[:10]
            date.fromisoformat(q)
        except ValueError:
            continue
        rev = _num(stmt.at[rev_row, col]) if rev_row else None
        profit = _num(stmt.at[profit_row, col]) if profit_row else None
        if rev is not None or profit is not None:
            extra = {}
            for key, names in EXTRA_ROWS.items():
                row = next((r for r in names if r in rows), None)
                extra[key] = _num(stmt.at[row, col]) if row else None
            out.append({"q": q, "rev": rev, "profit": profit, **extra})
    return sorted(out, key=lambda r: r["q"], reverse=True)[:5]


def next_date_from(calendar, today: date) -> tuple:
    """(next results date "YYYY-MM-DD" or None, estimated?) from Yahoo's calendar. Two dates means a window, so the date is only an estimate."""
    try:
        dates = [str(d)[:10] for d in ((calendar or {}).get("Earnings Date") or [])]
        dates = sorted(d for d in dates if date.fromisoformat(d) >= today)
    except (TypeError, ValueError, AttributeError):
        return None, False
    return (dates[0], len(dates) > 1) if dates else (None, False)


def fetch_one(sym: str, today: Optional[date] = None) -> Optional[dict]:
    """One stock's row from Yahoo, or None if Yahoo gave nothing usable. One retry, because Yahoo's first answer to a cold request is often a refusal."""
    import yfinance as yf
    today = today or datetime.utcnow().date()
    for attempt in (1, 2):
        try:
            t = yf.Ticker(sym)
            quarters = quarters_from(t.quarterly_income_stmt)
            nxt, est = next_date_from(t.calendar, today)
            if quarters or nxt:
                item = catalog.BY_SYMBOL.get(sym, {})
                home = "INR" if item.get("group") == "India" else "USD"
                try:                                                    # the currency the company reports in, which is not always the one its shares trade in (Infosys reports in dollars)
                    currency = (t.info or {}).get("financialCurrency") or home
                except Exception:  # noqa: BLE001
                    currency = home
                return {"symbol": sym, "market": "India" if item.get("group") == "India" else "US", "next_date": nxt, "estimated": est, "quarters": quarters, "currency": currency}
            return None
        except Exception as e:  # noqa: BLE001
            log.warning("results lookup failed (try %d) %s: %s %s", attempt, sym, type(e).__name__, str(e)[:120])
            if attempt == 1:
                time.sleep(1.5)
    return None


def pick_batch(symbols: List[str], updated: Dict[str, datetime], n: int = BATCH) -> List[str]:
    """Never-fetched stocks first (most traded first), then the longest-ago, so every stock gets refreshed in turn."""
    new = [s for s in symbols if s not in updated]
    old = sorted((s for s in symbols if s in updated), key=lambda s: updated[s])
    return (new + old)[:n]


def refresh(cache: Dict[str, dict], fetch: Callable = fetch_one, batch: int = BATCH, workers: int = 4, budget_seconds: float = 600, pause: float = 0.3) -> dict:
    symbols = pick_batch(universe(cache), db.earnings_updated(), batch)
    started = time.monotonic()

    def one(sym):
        if time.monotonic() - started > budget_seconds:
            return None
        time.sleep(pause)
        return fetch(sym)

    with ThreadPoolExecutor(workers) as pool:
        rows = [r for r in pool.map(one, symbols) if r]
    saved = db.earnings_save(rows) if rows else 0
    return {"asked": len(symbols), "saved": saved, "with_date": sum(1 for r in rows if r["next_date"]), "with_quarters": sum(1 for r in rows if r["quarters"])}


# ---- showing it ----

def money(x: Optional[float], currency: str) -> str:
    if x is None:
        return "not available"
    sign = "-" if x < 0 else ""
    a = abs(x)
    if currency == "INR":
        return f"{sign}₹{a / 1e7:,.0f} crore" if a >= 1e7 else f"{sign}₹{a / 1e5:,.1f} lakh"
    mark = "$" if currency == "USD" else f"{currency} "
    return f"{sign}{mark}{a / 1e9:,.2f} billion" if a >= 1e9 else f"{sign}{mark}{a / 1e6:,.0f} million"


def change(now: Optional[float], then: Optional[float]) -> Optional[float]:
    """Percent change, only when last year's figure was positive (a change from a loss or from nothing is not a percentage)."""
    if now is None or then is None or then <= 0:
        return None
    return (now / then - 1) * 100


def margin(part: Optional[float], rev: Optional[float]) -> Optional[float]:
    """part as a percent of revenue, or None when either is missing or revenue is not positive."""
    return None if part is None or rev is None or rev <= 0 else part / rev * 100


def trend_text(quarters: List[dict], key: str = "profit", noun: str = "Profit") -> str:
    """"Profit has risen 3 quarters in a row" (or fallen), from the stored quarters; "" when there is no run of at least two."""
    vals = [q.get(key) for q in quarters]
    for up in (True, False):
        n = 0
        while n + 1 < len(vals) and vals[n] is not None and vals[n + 1] is not None and ((vals[n] > vals[n + 1]) if up else (vals[n] < vals[n + 1])):
            n += 1
        if n >= 2:
            return f"{noun} has {'risen' if up else 'fallen'} {n} quarters in a row."
    return ""


def pct(x: Optional[float]) -> str:
    return "–" if x is None else f"{x:.1f}%"


def quarter_label(q: str) -> str:
    d = date.fromisoformat(q)
    return f"{d.strftime('%b %Y')} quarter"


def nice_date(iso: str, today: date) -> str:
    d = date.fromisoformat(iso)
    gap = (d - today).days
    return f"{d.strftime('%a')} {d.day} {d.strftime('%b')}" + (" (today)" if gap == 0 else " (tomorrow)" if gap == 1 else f" (in {gap} days)")


def latest_line(row: dict) -> dict:
    """The newest quarter in plain words: revenue and profit, each with the change on the same quarter a year before when the data has it."""
    qs, cur = row["quarters"], row["currency"]
    if not qs:
        return {}
    a = qs[0]
    b = qs[4] if len(qs) >= 5 and (date.fromisoformat(a["q"]) - date.fromisoformat(qs[4]["q"])).days in range(350, 380) else None
    rev_c, prof_c = change(a["rev"], b["rev"]) if b else None, change(a["profit"], b["profit"]) if b else None
    op_m, op_then = margin(a.get("op"), a["rev"]), margin(b.get("op"), b["rev"]) if b else None
    net_m = margin(a["profit"], a["rev"])
    return {"op_margin": op_m, "op_margin_then": op_then, "net_margin": net_m, "trend": trend_text(qs), "op_trend": trend_text(qs, "op", "Operating profit"), "quarter": quarter_label(a["q"]), "q": a["q"], "revenue": money(a["rev"], cur), "profit": money(a["profit"], cur), "rev_change": rev_c, "profit_change": prof_c,
            "loss": a["profit"] is not None and a["profit"] < 0, "stale": (datetime.utcnow().date() - date.fromisoformat(a["q"])).days > LATEST_DAYS}


def _cell(x: Optional[float], cur: str) -> str:
    return "–" if x is None else money(x, cur)


def history_rows(row: dict) -> List[dict]:
    cur = row["currency"]
    return [{"quarter": quarter_label(q["q"]), "revenue": _cell(q["rev"], cur), "profit": _cell(q["profit"], cur), "op": _cell(q.get("op"), cur), "ebitda": _cell(q.get("ebitda"), cur),
             "gross": _cell(q.get("gross"), cur), "op_margin": pct(margin(q.get("op"), q["rev"])), "net_margin": pct(margin(q["profit"], q["rev"])),
             "ebitda_margin": pct(margin(q.get("ebitda"), q["rev"])), "gross_margin": pct(margin(q.get("gross"), q["rev"]))} for q in row["quarters"]]


def _item(row: dict) -> dict:
    sym = row["symbol"]
    return {"symbol": sym, "name": catalog.name_of(sym), "url": f"{config.BASE_URL}/stock/{sym}", "estimated": row["estimated"], "next_date": row["next_date"], "latest": latest_line(row),
            "when": nice_date(row["next_date"], datetime.utcnow().date()) if row["next_date"] else "",
            "history": history_rows(row), "currency": row["currency"]}


def view(market: str, cache: Dict[str, dict], today: Optional[date] = None, query: str = "") -> dict:
    """{soon: reporting in the next two weeks (by date), latest: the newest quarters on file, found: search matches with full history, counts}."""
    today = today or datetime.utcnow().date()
    rows = [r for r in db.earnings_all(market) if r["symbol"] in catalog.BY_SYMBOL]
    liq = lambda r: -(cache.get(r["symbol"], {}).get("liq") or 0)  # noqa: E731
    end = (today + timedelta(days=SOON_DAYS)).isoformat()
    soon = sorted((r for r in rows if r["next_date"] and today.isoformat() <= r["next_date"] <= end), key=lambda r: (r["next_date"], liq(r)))
    cutoff = (today - timedelta(days=LATEST_DAYS)).isoformat()
    latest = sorted((r for r in rows if r["quarters"] and r["quarters"][0]["q"] >= cutoff), key=liq)             # the most traded stocks whose newest quarter is recent
    found = []
    q = query.strip().lower()
    if q:
        found = [r for r in sorted(rows, key=liq) if q in catalog.search_text(catalog.BY_SYMBOL[r["symbol"]])][:5]
    return {"market": market, "soon": [_item(r) for r in soon[:20]], "latest": [_item(r) for r in latest[:12]], "found": [_item(r) for r in found], "query": query.strip(),
            "stored": len(rows), "with_date": sum(1 for r in rows if r["next_date"]), "today": today}
