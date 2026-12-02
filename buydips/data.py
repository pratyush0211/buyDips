"""Market data. Everything else talks to a provider through `fetch()`, so swapping Yahoo
for a licensed provider later means writing one new class here and nothing else."""

import logging
import re
import time
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from typing import Dict, Iterable, Optional, Protocol

log = logging.getLogger("buyDips.data")


@dataclass(frozen=True)
class Quote:
    symbol: str
    price: float
    prev_close: float
    change_pct: float
    session: str  # trading day (YYYY-MM-DD) this price belongs to


class Provider(Protocol):
    def fetch(self, symbols: Iterable[str]) -> Dict[str, Quote]:
        """Return quotes for the symbols it could load. Missing symbols are simply absent."""


class YahooProvider:
    """Unofficial Yahoo Finance data via the `yfinance` library (personal / beta use)."""

    def __init__(self, workers: int = 4):
        self.workers = workers

    def _one(self, symbol: str) -> Optional[Quote]:
        try:
            import yfinance as yf

            closes = yf.Ticker(symbol).history(period="7d", interval="1d")["Close"].dropna()
            if len(closes) < 2:
                raise ValueError("not enough price history")
            price, prev = float(closes.iloc[-1]), float(closes.iloc[-2])
            return Quote(
                symbol=symbol,
                price=price,
                prev_close=prev,
                change_pct=(price - prev) / prev * 100,
                session=closes.index[-1].date().isoformat(),
            )
        except Exception as exc:  # noqa: BLE001
            log.error("Failed to fetch %s: %s", symbol, exc)
            return None

    def splits(self, symbol: str):
        """[(ex-date, ratio)] for stock splits and bonus issues (a 1:1 bonus is 2.0, a 10-for-1 split is 10.0, a
        reverse split is below 1). Raises if Yahoo can't be reached, so callers never mistake "unknown" for "none"."""
        import yfinance as yf

        series = yf.Ticker(symbol).splits
        return [(d.date(), float(v)) for d, v in series.items() if v and v == v and v > 0]

    def _history_one(self, symbol: str):
        try:
            import yfinance as yf

            # auto_adjust (the default) restates old prices for splits and dividends, so returns are like for like
            hist = yf.Ticker(symbol).history(period="1y", interval="1d")
            vol = hist["Volume"] if "Volume" in hist else None
            rows = []
            for i, c in hist["Close"].dropna().items():
                v = float(vol.get(i, 0) or 0) if vol is not None else 0.0
                rows.append((i.date().isoformat(), float(c), v if v > 0 else None))
            return symbol, rows
        except Exception as exc:  # noqa: BLE001
            log.error("Failed to fetch history for %s: %s", symbol, exc)
            return symbol, None

    def analyst(self, symbols: Iterable[str]) -> Dict[str, dict]:
        """{symbol: {mean, low, high}} analyst price-target consensus where Yahoo has one (patchy for Indian stocks)."""
        out = {}
        for s in dict.fromkeys(symbols):
            try:
                import yfinance as yf

                t = yf.Ticker(s).analyst_price_targets or {}
                mean = t.get("mean")
                if mean and mean == mean and mean > 0:
                    out[s] = {k: round(float(t[k]), 2) for k in ("mean", "low", "high") if t.get(k) and t[k] == t[k]}
            except Exception as exc:  # noqa: BLE001
                log.info("No analyst targets for %s: %s", s, exc)
        return out

    _last_news = 0.0
    NEWS_GAP = 1.5          # seconds between headline requests: Google answers a quick burst with "too many requests"

    def _google_news(self, name: str, india: bool, days: int):
        import time
        import xml.etree.ElementTree as ET
        from email.utils import parsedate_to_datetime
        from urllib.parse import quote

        import requests

        region = "hl=en-IN&gl=IN&ceid=IN:en" if india else "hl=en-US&gl=US&ceid=US:en"
        url = f"https://news.google.com/rss/search?q={quote(f'{name} stock when:{days}d')}&{region}"
        for attempt in (0, 1):
            wait = YahooProvider._last_news + self.NEWS_GAP - time.monotonic()
            if wait > 0:
                time.sleep(wait)
            YahooProvider._last_news = time.monotonic()
            r = requests.get(url, headers={"User-Agent": "Mozilla/5.0"}, timeout=15)
            if r.status_code == 429 and attempt == 0:
                time.sleep(8)
                continue
            r.raise_for_status()
            break
        out = []
        for it in ET.fromstring(r.content).iter("item"):
            try:
                when = parsedate_to_datetime(it.findtext("pubDate")).timestamp()
            except (TypeError, ValueError):
                when = None
            out.append((" ".join((it.findtext("title") or "").split()), when))
        return out

    def _yahoo_news(self, name: str, base: str, days: int):
        import time
        import yfinance as yf

        cutoff = time.time() - days * 86400
        out = []
        for n in yf.Search(name, news_count=10, max_results=0).news or []:
            when = n.get("providerPublishTime")
            if when is not None and when < cutoff:
                continue
            related = {str(t).upper().split(":")[-1].split(".")[0] for t in n.get("relatedTickers") or []}
            if base in related:
                out.append((" ".join(str(n.get("title") or "").split()), when))
        return out

    def news(self, symbol: str, days: int = 7):
        """[(headline, unix time)] about this company in the last `days` days, free. Google News is the main source (Yahoo
        lists almost nothing recent for Indian companies, and its per-ticker call is broken in current yfinance); Yahoo's
        search is the fallback. Only headlines that name the company or its ticker are kept."""
        import time
        from . import catalog, importer

        item = catalog.BY_SYMBOL.get(symbol) or {}
        name = catalog.name_of(symbol)
        base = symbol.split(".")[0].upper()
        words = importer.norm(name).split()
        phrase = " ".join(words[:2]) if len(words) >= 2 else (words[0] if words and len(words[0]) >= 5 else None)
        ticker = re.compile(rf"\b{re.escape(base)}\b", 0 if len(base) < 4 else re.I)       # short tickers (TCS) must be written in capitals
        try:
            found = self._google_news(name, item.get("group") != "US", days)
        except Exception as exc:  # noqa: BLE001
            log.info("Google News failed for %s (%s); using Yahoo search", symbol, exc)
            return self._yahoo_news(name, base, days)
        cutoff = time.time() - days * 86400
        keep = []
        for title, when in found:
            if not title or (when is not None and when < cutoff):
                continue
            if (phrase and phrase in importer.norm(title)) or ticker.search(title):
                keep.append((title, when))
        return keep

    def history(self, symbols: Iterable[str]) -> Dict[str, list]:
        """{symbol: [(YYYY-MM-DD, adjusted close, volume or None), ...] oldest first} for roughly the last year. Failed symbols are absent."""
        symbols = list(dict.fromkeys(symbols))
        with ThreadPoolExecutor(self.workers) as pool:
            results = list(pool.map(self._history_one, symbols))
        return {s: rows for s, rows in results if rows}

    def fetch(self, symbols: Iterable[str]) -> Dict[str, Quote]:
        symbols = list(dict.fromkeys(symbols))
        with ThreadPoolExecutor(self.workers) as pool:
            results = list(pool.map(self._one, symbols))
        return {q.symbol: q for q in results if q}


def market_caps(symbols: Iterable[str], workers: int = 8, budget_seconds: float = 300) -> Dict[str, float]:
    """Market value in US dollars for each symbol Yahoo can tell us about (rupee values are converted at today's rate). Symbols it
    cannot answer for, or that are left when the time budget ends, are simply absent. About 0.4 s per symbol, `workers` at a time."""
    from . import config
    import yfinance as yf
    symbols = list(symbols)
    if not symbols:
        return {}
    try:
        rate = float(yf.Ticker("INR=X").fast_info["last_price"])
        rate = rate if 50 < rate < 200 else config.USD_INR
    except Exception:  # noqa: BLE001
        rate = config.USD_INR
    started = time.monotonic()

    def one(sym):
        if time.monotonic() - started > budget_seconds:
            return sym, None
        try:
            fi = yf.Ticker(sym).fast_info
            cap, cur = float(fi["market_cap"]), fi["currency"]
        except Exception:  # noqa: BLE001  (Yahoo has nothing for this one: it stays unclassified)
            return sym, None
        if not cap or cap <= 0:
            return sym, None
        return sym, cap / rate if cur == "INR" else cap if cur == "USD" else None

    with ThreadPoolExecutor(workers) as pool:
        return {s: c for s, c in pool.map(one, symbols) if c}


def _num(v):
    try:
        f = float(v)
    except (TypeError, ValueError):
        return None
    return None if f != f or f in (float("inf"), float("-inf")) else f


_STATEMENT_ROWS = {
    "income": ("Total Revenue", "Operating Income", "Net Income", "Basic EPS"),
    "balance": ("Total Assets", "Total Debt", "Cash And Cash Equivalents", "Stockholders Equity"),
    "cash": ("Operating Cash Flow", "Capital Expenditure", "Free Cash Flow"),
}


def _statement(frame, wanted):
    """{"years": [2025, 2024, ...], "rows": {label: [value or None, ...]}} from a Yahoo statement table (newest year first), or None."""
    try:
        if frame is None or frame.empty:
            return None
        cols = list(frame.columns)[:4]
        rows = {}
        for label in wanted:
            if label in frame.index:
                rows[label] = [_num(frame.loc[label, c]) for c in cols]
        return {"years": [getattr(c, "year", None) for c in cols], "rows": rows} if rows else None
    except Exception:  # noqa: BLE001
        return None


def stock_facts(symbols: Iterable[str], workers: int = 6, budget_seconds: float = 600) -> Dict[str, dict]:
    """Everything Yahoo says about each stock that the details page shows: profile, valuation, risk, health, income, analysts, the next
    results date, ownership and the three financial statements. {symbol: {...}}. Symbols it cannot answer for, or that are left when the
    time budget ends, are simply absent. Pages never call this: a background job does, and pages read what it stored."""
    import yfinance as yf
    symbols = list(symbols)
    started = time.monotonic()

    def one(sym):
        if time.monotonic() - started > budget_seconds:
            return sym, None
        t, info = None, {}
        for attempt in (1, 2):                                                      # one retry: Yahoo's first answer to a cold request is often a refusal
            try:
                t = yf.Ticker(sym)
                info = t.info or {}
                break
            except Exception as e:  # noqa: BLE001
                log.warning("details lookup failed (try %d) %s: %s %s", attempt, sym, type(e).__name__, str(e)[:160])
                if attempt == 1:
                    time.sleep(1.5)
        if not info or not (info.get("sector") or info.get("marketCap") or info.get("trailingPE") or info.get("averageVolume")):
            log.warning("details lookup returned nothing usable for %s (%d fields)", sym, len(info))
            return sym, None
        nxt = None
        try:
            ed = (t.calendar or {}).get("Earnings Date") or []
            nxt = str(ed[0])[:10] if ed else None
        except Exception:  # noqa: BLE001
            pass
        g = lambda k: _num(info.get(k))  # noqa: E731
        out = {
            "profile": {"sector": info.get("sector"), "industry": info.get("industry"), "summary": (info.get("longBusinessSummary") or "")[:900],
                        "employees": g("fullTimeEmployees"), "country": info.get("country"), "website": info.get("website")},
            "valuation": {"pe": g("trailingPE"), "forward_pe": g("forwardPE"), "pb": g("priceToBook"), "eps": g("trailingEps"), "market_cap": g("marketCap")},
            "risk": {"beta": g("beta"), "avg_volume": g("averageVolume"), "high52": g("fiftyTwoWeekHigh"), "low52": g("fiftyTwoWeekLow")},
            "health": {"profit_margin": g("profitMargins"), "roe": g("returnOnEquity"), "debt_to_equity": g("debtToEquity"), "current_ratio": g("currentRatio")},
            "income": {"dividend_yield": g("dividendYield"), "payout": g("payoutRatio")},
            "analysts": {"target": g("targetMeanPrice"), "n": g("numberOfAnalystOpinions"),
                         "rating": info.get("recommendationKey") if info.get("recommendationKey") not in (None, "none") else None},
            "holders": {"institutions": g("heldPercentInstitutions"), "insiders": g("heldPercentInsiders")},
            "earnings": {"next": nxt},
            "currency": info.get("financialCurrency") or info.get("currency"), "price_currency": info.get("currency"),
            "statements": {},
        }
        for name, attr in (("income", "income_stmt"), ("balance", "balance_sheet"), ("cash", "cashflow")):
            try:
                st = _statement(getattr(t, attr), _STATEMENT_ROWS[name])
            except Exception:  # noqa: BLE001
                st = None
            if st:
                out["statements"][name] = st
        return sym, out

    with ThreadPoolExecutor(workers) as pool:
        return {s: f for s, f in pool.map(one, symbols) if f}
