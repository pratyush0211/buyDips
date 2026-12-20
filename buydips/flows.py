"""Insiders' buying and selling in US stocks, from SEC Form 4 filings.

There is no daily US count of "foreign" or "domestic" institutions. What the SEC does publish every day is each company's own directors and officers reporting their
trades (Form 4, within two business days). Only open-market purchases (code P) and sales (code S) are counted: grants, option exercises and tax withholding are not trades.
The SEC allows automated access if the tool names itself and keeps under ten requests a second, which this does (see SEC_UA and SEC_PAUSE).
India's FII/DII figures are not collected here: NSE's terms forbid automated collection and republishing, so the India page links to NSE's own pages instead.
Nothing here guesses or predicts: it reports what was filed."""
import logging
from datetime import date
from typing import Dict, List, Optional

from . import db

log = logging.getLogger("buyDips.flows")
HISTORY_DAYS = 30


def _num(v) -> Optional[float]:
    try:
        return float(str(v).replace(",", "").strip())
    except ValueError:
        return None


def nice(iso: str) -> str:
    try:
        d = date.fromisoformat(iso)
    except (TypeError, ValueError):
        return iso or ""
    return f"{d.day} {d.strftime('%b %Y')}"


SEC_UA = "buyDips alerts@buydips.in"                                   # the SEC requires automated tools to name themselves and give a contact address
SEC_PAUSE = 0.2                                                        # seconds between requests (the SEC allows ten a second)
TAG_US_DAY, TAG_US_DEALS, TAG_US_NEWS = "US-ins", "US-ind", "US-insn"
US_TOP = 8


def parse_form4(text: str) -> List[dict]:
    """[{"sym", "who", "role", "side": "BUY"|"SELL", "shares", "price"}] for the open-market trades in one Form 4 (the full submission text or the bare XML)."""
    import re
    import xml.etree.ElementTree as ET
    m = re.search(r"<ownershipDocument>.*?</ownershipDocument>", text, re.S)
    if not m:
        return []
    try:
        root = ET.fromstring(m.group(0))
    except ET.ParseError:
        return []
    sym = (root.findtext("issuer/issuerTradingSymbol") or "").strip().upper()
    who = " ".join((root.findtext("reportingOwner/reportingOwnerId/rptOwnerName") or "").split())
    rel = root.find("reportingOwner/reportingOwnerRelationship")
    role = ""
    if rel is not None:
        role = (rel.findtext("officerTitle") or "").strip() or ("Director" if (rel.findtext("isDirector") or "").strip() in ("1", "true") else "10% owner" if (rel.findtext("isTenPercentOwner") or "").strip() in ("1", "true") else "")
    out = []
    for t in root.findall("nonDerivativeTable/nonDerivativeTransaction"):
        code = (t.findtext("transactionCoding/transactionCode") or "").strip().upper()
        shares, price = _num(t.findtext("transactionAmounts/transactionShares/value")), _num(t.findtext("transactionAmounts/transactionPricePerShare/value"))
        if code in ("P", "S") and sym and shares and price:
            out.append({"sym": sym, "who": who[:48], "role": role[:40], "side": "BUY" if code == "P" else "SELL", "shares": shares, "price": price})
    return out


def parse_daily_index(text: str, ciks: Dict[str, str]) -> List[dict]:
    """[{"cik", "sym", "url"}] for the day's Form 4 filings (not 4/A) by companies whose CIK is in `ciks` ({cik: ticker})."""
    out = []
    for line in text.splitlines():
        if not line.startswith("4 ") or line.startswith("4/A"):
            continue
        parts = line.split()
        path = next((p for p in parts if p.startswith("edgar/data/")), None)
        cik = parts[-3] if len(parts) >= 3 and path else None
        if path and cik in ciks:
            out.append({"cik": cik, "sym": ciks[cik], "url": "https://www.sec.gov/Archives/" + path})
    return out


def summarise_insiders(trades: List[dict], names: Dict[str, str], top: int = US_TOP) -> dict:
    """{"bought": [...], "sold": [...], "buy", "sell", "buyers", "sellers"}: per stock, dollars in millions, with each insider's own total."""
    by: Dict[str, dict] = {}
    for t in trades:
        s = by.setdefault(t["sym"], {"sym": t["sym"], "name": names.get(t["sym"], t["sym"]), "buy": 0.0, "sell": 0.0, "who": {}})
        v = t["shares"] * t["price"] / 1e6
        s["buy" if t["side"] == "BUY" else "sell"] += v
        k = (t["who"], t["role"], t["side"])
        s["who"][k] = s["who"].get(k, 0.0) + v
    rows = []
    for s in by.values():
        who = sorted(s["who"].items(), key=lambda kv: -kv[1])
        rows.append({"sym": s["sym"], "name": s["name"], "buy": round(s["buy"], 2), "sell": round(s["sell"], 2), "net": round(s["buy"] - s["sell"], 2),
                     "buyers": [{"c": f"{w}{', ' + r if r else ''}", "v": round(v, 2)} for (w, r, side), v in who if side == "BUY"][:2],
                     "sellers": [{"c": f"{w}{', ' + r if r else ''}", "v": round(v, 2)} for (w, r, side), v in who if side == "SELL"][:2]})
    return {"bought": sorted([r for r in rows if r["net"] > 0.01], key=lambda r: -r["net"])[:top], "sold": sorted([r for r in rows if r["net"] < -0.01], key=lambda r: r["net"])[:top],
            "buy": round(sum(r["buy"] for r in rows), 2), "sell": round(sum(r["sell"] for r in rows), 2),
            "buyers": sum(1 for r in rows if r["buy"] > 0), "sellers": sum(1 for r in rows if r["sell"] > 0), "stocks": len(rows), "filings": 0}


def _sec_get(url: str, get=None):
    import requests
    r = (get or requests.get)(url, headers={"User-Agent": SEC_UA, "Accept-Encoding": "gzip, deflate"}, timeout=25)
    r.raise_for_status()
    return r


def _sec_names(symbols=None, get=None):
    """({cik: ticker}, {ticker: name}) for our US stocks, or None when the SEC's ticker list is not reachable."""
    from . import sectors
    wanted = set(symbols if symbols is not None else sectors.US_MAP)
    try:
        tick = _sec_get("https://www.sec.gov/files/company_tickers.json", get).json()
    except Exception as exc:  # noqa: BLE001
        log.warning("SEC ticker list not fetched: %s", exc)
        return None
    ciks = {str(v["cik_str"]): v["ticker"].upper() for v in tick.values() if v.get("ticker", "").upper() in wanted}
    names = {v["ticker"].upper(): v.get("title", "").title() for v in tick.values() if v.get("ticker", "").upper() in wanted}
    return ciks, names


def _fetch_day(day: date, ciks, names, get=None, pause: float = SEC_PAUSE) -> Optional[dict]:
    """{"day", "summary"} for one day's Form 4 index, or None when the SEC has no index for that day."""
    import time
    url = f"https://www.sec.gov/Archives/edgar/daily-index/{day.year}/QTR{(day.month - 1) // 3 + 1}/form.{day.strftime('%Y%m%d')}.idx"
    try:
        text = _sec_get(url, get).text
    except Exception:  # noqa: BLE001  (no index for that day: a holiday, or not out yet)
        return None
    filings = parse_daily_index(text, ciks)
    trades: List[dict] = []
    for f in filings:
        try:
            trades += parse_form4(_sec_get(f["url"], get).text)
        except Exception as exc:  # noqa: BLE001  (one filing we cannot read does not lose the day)
            log.warning("Form 4 %s not read: %s", f["url"], exc)
        time.sleep(pause)
    summary = summarise_insiders(trades, names)
    summary["filings"] = len(filings)
    return {"day": day.isoformat(), "summary": summary}


def fetch_insiders(today: Optional[date] = None, get=None, pause: float = SEC_PAUSE, symbols=None) -> Optional[dict]:
    """The newest day with a Form 4 index (looking back up to five days): {"day", "summary"} for our US stocks, or None when the SEC gave nothing."""
    from datetime import timedelta
    got = _sec_names(symbols, get)
    if not got:
        return None
    d = today or date.today()
    for back in range(0, 6):
        day = d - timedelta(days=back)
        if day.weekday() > 4:
            continue
        r = _fetch_day(day, *got, get=get, pause=pause)
        if r:
            return r
    return None


BACKFILL_DAYS = 14                                                     # weekdays with no stored figures are fetched again for this many days back


def fetch_missing(have: set, today: Optional[date] = None, get=None, pause: float = SEC_PAUSE, symbols=None, newest: Optional[str] = None) -> List[dict]:
    """[{"day", "summary"}] for weekdays in the last BACKFILL_DAYS days that are not in `have` (ISO dates already stored), oldest first. Days with no index (holidays) are skipped."""
    from datetime import timedelta
    got = _sec_names(symbols, get)
    if not got:
        return []
    d = today or date.today()
    out = []
    for back in range(BACKFILL_DAYS, -1, -1):
        day = d - timedelta(days=back)
        if day.weekday() > 4 or day.isoformat() in have or day.isoformat() == newest:
            continue
        r = _fetch_day(day, *got, get=get, pause=pause)
        if r:
            out.append(r)
    return out


def _store_day(got: dict) -> None:
    s = got["summary"]
    db.sector_notes_save(TAG_US_DAY, got["day"], {"day": [{"buy": s["buy"], "sell": s["sell"], "buyers": s["buyers"], "sellers": s["sellers"], "stocks": s["stocks"], "filings": s["filings"]}]})
    db.sector_notes_save(TAG_US_DEALS, got["day"], {"bought": s["bought"], "sold": s["sold"]})


def refresh_us(fetch=None, news=None, backfill=None) -> dict:
    """Fetch and store the newest day of insider trades for our US stocks, fill in recent weekdays that were missed (a failed run leaves a gap), plus a few headlines.
    `backfill(have, newest)` returns the missed days; it defaults to the real SEC fetch only when `fetch` is also the real one."""
    from . import sectors
    out = {"day": None, "filings": 0, "news": 0, "filled": 0}
    got = (fetch or fetch_insiders)()
    if got:
        _store_day(got)
        out.update(day=got["day"], filings=got["summary"]["filings"])
    if backfill is None and fetch is None and got:
        def backfill(have, newest):
            return fetch_missing(have, newest=newest)
    if backfill and got:
        have = {d["week"] for d in db.sector_notes_days(TAG_US_DAY, 60)}
        for extra in backfill(have, got["day"]):
            _store_day(extra)
            out["filled"] += 1
    heads = (news or (lambda: sectors.fetch_headlines("insider buying selling stocks SEC Form 4", "US", 3, 8, 160)))()
    if heads:
        heads = sorted(heads, key=lambda h: h.get("at", ""), reverse=True)
        db.sector_notes_save(TAG_US_NEWS, date.today().isoformat(), {"news": [{"t": h["title"], "u": h["url"], "d": h["source"], "w": h.get("when", ""), "at": h.get("at", "")} for h in heads[:6]]})
        out["news"] = len(heads[:6])
    return out


def usd(x: float, sign: bool = False) -> str:
    """Dollars in millions: 12.4 / +3.1 / -0.8 (two decimals under one million so small trades are not shown as zero)."""
    n = abs(x)
    s = f"{n:,.1f}" if n >= 10 else f"{n:,.2f}"
    mark = ("+" if x > 0 else "−" if x < 0 else "") if sign else ("−" if x < 0 else "")
    return f"{mark}{s}"


def view_us(days: List[dict], deals: Optional[dict], news: List[dict]) -> dict:
    """The US page: days newest first, [{"date", "buy", "sell", ...}] in dollars millions."""
    from . import sectors
    window = days[:HISTORY_DAYS]
    chart = list(reversed(window))
    peak = max([abs(d["buy"] - d["sell"]) for d in chart] or [1]) or 1
    bars = [{"date": d["date"], "text": nice(d["date"]), "net": round(d["buy"] - d["sell"], 2), "h": round((d["buy"] - d["sell"]) / peak * 100, 1)} for d in chart]
    buy, sell = sum(d["buy"] for d in window), sum(d["sell"] for d in window)
    n = len(window)
    lines = []
    if window:
        lines.append(f"Over {n} session{'s' if n != 1 else ''}, insiders at the stocks we follow sold about ${usd(sell)} million and bought about ${usd(buy)} million in the open market.")
        net_buy_days = sum(1 for d in window if d["buy"] > d["sell"])
        lines.append(f"Buying outweighed selling on {net_buy_days} of {n} days.")
        lines.append("Insiders sell far more often than they buy, and many sales are set up months ahead as scheduled plans or to cover taxes, so a sale says little by itself. A purchase is rarer.")
        if n < 10:
            lines.append(f"Only {n} session{'s' if n != 1 else ''} stored so far: the picture fills out as each day is added, up to {HISTORY_DAYS}.")
    dl = deals["notes"] if deals else {}
    return {"today": window[0] if window else None, "today_text": nice(window[0]["date"]) if window else "", "bars": bars, "count": n, "first_text": bars[0]["text"] if bars else "", "last_text": bars[-1]["text"] if bars else "",
            "lines": lines, "bought": dl.get("bought", []), "sold": dl.get("sold", []), "deal_text": nice(deals["week"]) if deals else "",
            "news": [{**h, "ago": sectors.ago_text(h.get("at", "")) or h.get("w", "")} for h in news]}


def card_model(view: dict) -> Optional[dict]:
    """What the share picture draws, from the page's view; None when there is nothing stored yet."""
    if not view.get("today"):
        return None
    t = view["today"]
    series = [b["net"] for b in view["bars"]]
    return {"market_line": "US", "title": "Insider buying and selling", "sub": f"Company insiders in Nasdaq-100 stocks, {view['today_text']} (US dollars millions)",
            "foot": "buydips.in/movers/flows  \u00b7  SEC Form 4 filings. Past trades, not a forecast",
            "tiles": [{"label": "Insiders bought", "big": f"${usd(t['buy'])}m", "note": f"{t['buyers']} stock{'s' if t['buyers'] != 1 else ''}", "small": "Open-market purchases", "tone": "up", "series": []},
                      {"label": "Insiders sold", "big": f"${usd(t['sell'])}m", "note": f"{t['sellers']} stock{'s' if t['sellers'] != 1 else ''}", "small": f"Daily net, last {len(series)} sessions below" if len(series) > 1 else "Open-market sales", "tone": "down", "series": series}]}
