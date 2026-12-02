"""Rebuild the stock parts of buydips/catalog.json: every company listed on the NSE (NSE's official equity list,
regular and trade-for-trade series, plus its SME board), every company listed only on the BSE (BSE's daily price
file, matched by ISIN so no company appears twice), with the Nifty 500 marked "core" (they start at a 3% alert) and
the Nifty 50 marked "n50" (the only Indian stocks the watchlist page lists up front), plus the Nasdaq-100 (from
Nasdaq's). Only symbols that currently return prices on Yahoo are kept. Indexes are never touched.

    .venv/bin/python tools/refresh_catalog.py            # preview what would change
    .venv/bin/python tools/refresh_catalog.py --write    # update catalog.json

Run it about once a month: companies get renamed, merged and delisted.
"""

import csv
import io
import json
import logging
import re
import sys
import warnings
from pathlib import Path

import requests
import yfinance as yf

warnings.filterwarnings("ignore")
logging.disable(logging.CRITICAL)

LIST_URL = "https://archives.nseindia.com/content/indices/ind_nifty500list.csv"
TOP_URL = "https://archives.nseindia.com/content/indices/ind_nifty50list.csv"
ALL_URL = "https://archives.nseindia.com/content/equities/EQUITY_L.csv"
SME_URL = "https://archives.nseindia.com/emerge/corporates/content/SME_EQUITY_L.csv"
BSE_URL = "https://www.bseindia.com/download/BhavCopy/Equity/BhavCopy_BSE_CM_0_0_0_{day}_F_0000.CSV"
ALL_SERIES = ("EQ", "BE")        # BZ (suspended or not complying with listing rules) is left out
SME_SERIES = ("SM", "ST")        # SZ (suspended) is left out
# BSE series that are not ordinary tradeable shares: Z suspended or not complying, P partly paid, F bonds and debentures,
# IF infrastructure and real-estate trusts, G government securities, R rights entitlements, and so on.
BSE_SERIES = ("A", "B", "T", "X", "XT", "M", "MT", "MS", "TS")
UA = {"User-Agent": "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/605.1.15 Chrome/124 Safari/537.36",
      "Referer": "https://www.bseindia.com/"}
NASDAQ_URL = "https://api.nasdaq.com/api/quote/list-type/nasdaq100"
CATALOG = Path(__file__).resolve().parent.parent / "buydips" / "catalog.json"
SUFFIX = re.compile(r"\s+(Ltd\.?|Limited)$", re.I)
# Share-type wording on Nasdaq's names ("Apple Inc. Common Stock", "ASML ... New York Registry Shares").
US_NOISE = re.compile(
    r"\s*[-,]?\s*(Common (Stock|Shares)|Ordinary Shares?|New York Registry Shares|"
    r"American Depositary (Shares|Receipts?)|Capital Stock)\b.*$", re.I
)
US_SUFFIX = re.compile(
    r"[\s,]+(Inc\.?|Incorporated|Corporation|Corp\.?|Company|plc|N\.V\.|Ltd\.?|Limited|\(DE\))$", re.I
)


def nifty500(url: str = LIST_URL) -> dict:
    resp = requests.get(url, headers={"User-Agent": "Mozilla/5.0"}, timeout=30)
    resp.raise_for_status()
    rows = csv.DictReader(io.StringIO(resp.content.decode("utf-8-sig")))
    out = {}
    for r in rows:
        sym = r["Symbol"].strip()
        if r.get("Series", "EQ").strip() != "EQ" or sym.upper().startswith("DUMMY"):
            continue
        out[f"{sym}.NS"] = SUFFIX.sub("", r["Company Name"].strip())
    return out


def _rows(url: str, headers: dict) -> list:
    resp = requests.get(url, headers=headers, timeout=60)
    resp.raise_for_status()
    return [{k.strip(): (v or "").strip() for k, v in r.items() if k}      # NSE's SME file ends every line with a comma: a nameless column
            for r in csv.DictReader(io.StringIO(resp.content.decode("utf-8-sig")))]


def nse_all(isins: set = None) -> dict:
    """Every NSE company in a regular (EQ) or trade-for-trade (BE) series: {SYMBOL.NS: name}. Their ISINs are added to
    `isins` when one is given."""
    out = {}
    for r in _rows(ALL_URL, {"User-Agent": "Mozilla/5.0"}):
        sym = r.get("SYMBOL", "")
        if isins is not None:
            isins.add(r.get("ISIN NUMBER", ""))
        if r.get("SERIES") not in ALL_SERIES or not re.fullmatch(r"[A-Z0-9&\-]{1,20}", sym) or sym.upper().startswith("DUMMY"):
            continue
        out[f"{sym}.NS"] = SUFFIX.sub("", r["NAME OF COMPANY"])
    return out


def nse_sme(isins: set = None) -> dict:
    """The NSE SME board: {SYMBOL.NS: name}. Rights entitlements (symbols ending -RE, -RE1...) are not shares."""
    out = {}
    for r in _rows(SME_URL, {"User-Agent": "Mozilla/5.0"}):
        sym = r.get("SYMBOL", "")
        if isins is not None:
            isins.add(r.get("ISIN_NUMBER", ""))
        if r.get("SERIES") not in SME_SERIES or not re.fullmatch(r"[A-Z0-9&]{1,20}", sym):
            continue
        out[f"{sym}.NS"] = SUFFIX.sub("", r["NAME_OF_COMPANY"])
    return out


def bse_name(raw: str) -> str:
    name = SUFFIX.sub("", raw.strip().rstrip(".").strip())
    name = SUFFIX.sub("", name)
    return name.title() if name.isupper() else name


def bse_only(isins: set) -> dict:
    """Companies listed on the BSE and not on the NSE (by ISIN): {TICKER.BO: name}. Ordinary equity shares only: the
    ISIN's security-type digits must say equity, and bonds, trusts, rights and suspended shares are skipped."""
    from datetime import date, timedelta

    rows = None
    for back in range(0, 10):                     # the file for the latest trading day; weekends and holidays have none
        day = (date.today() - timedelta(days=back)).strftime("%Y%m%d")
        try:
            got = _rows(BSE_URL.format(day=day), UA)
        except requests.RequestException:
            continue
        if got and "TckrSymb" in got[0] and "ISIN" in got[0]:       # a day with no file answers 200 with a web page
            rows = got
            break
    if not rows:
        sys.exit("BSE's price file could not be downloaded. Not changing anything.")
    out = {}
    for r in rows:
        isin, tick = r.get("ISIN", ""), r.get("TckrSymb", "")
        if (r.get("SctySrs") not in BSE_SERIES or not isin.startswith("INE") or isin[7:9] != "01" or isin in isins
                or not re.fullmatch(r"[A-Z0-9&]{1,20}", tick)):
            continue
        out[f"{tick}.BO"] = bse_name(r["FinInstrmNm"])
    return out


def clean_us_name(raw: str) -> tuple:
    """(plain company name, share class or None)."""
    name = raw.strip()
    cls = re.search(r"\b(Class [A-C])\b", name)
    name = US_NOISE.sub("", name).strip(" ,-")
    name = re.sub(r"\s*[-,]?\s*Class [A-C]\b.*$", "", name).strip(" ,-")
    while US_SUFFIX.search(name):
        name = US_SUFFIX.sub("", name).strip(" ,")
    return name, (cls.group(1) if cls else None)


def nasdaq100() -> dict:
    resp = requests.get(NASDAQ_URL, headers={"User-Agent": "Mozilla/5.0", "Accept": "application/json"}, timeout=30)
    resp.raise_for_status()
    parsed = {r["symbol"].strip(): clean_us_name(r["companyName"])
              for r in resp.json()["data"]["data"]["rows"] if r["symbol"].strip()}
    bases = [base for base, _ in parsed.values()]
    # Show the share class only where two listings share a company name (Alphabet's A and C).
    return {sym: f"{base} ({cls})" if cls and bases.count(base) > 1 else base
            for sym, (base, cls) in parsed.items()}


def _priced(symbols: list, size: int) -> set:
    ok = set()
    for k in range(0, len(symbols), size):
        chunk = symbols[k:k + size]
        df = yf.download(chunk, period="1mo", group_by="ticker", threads=True, progress=False, auto_adjust=False)
        for s in chunk:
            try:
                if len(df[s]["Close"].dropna()) >= 2:
                    ok.add(s)
            except Exception:  # noqa: BLE001
                pass
    return ok


def has_prices(symbols: list) -> set:
    """Symbols Yahoo returns recent prices for. Whatever missed is asked for again in smaller batches after a pause,
    because a throttled batch looks the same as a symbol that does not exist."""
    import time

    ok = _priced(symbols, 50)
    for size, pause in ((20, 5), (5, 15)):             # each pass is smaller and slower, for what Yahoo throttled
        missed = [s for s in symbols if s not in ok]
        if not missed:
            break
        time.sleep(pause)
        ok |= _priced(missed, size)
    return ok


def build(current: list, wanted: dict, group: str, core: set = frozenset(), top: set = frozenset()) -> tuple:
    """Stocks for one market: what the official list says, plus anything we already offer that still trades.
    `core` marks the well-known names (shown on the watchlist without searching); the health check looks at them
    alone, because small companies on Yahoo are patchier and must not hide a real outage."""
    old = {i["symbol"]: i["name"] for i in current if i["type"] == "stock" and i["group"] == group}
    wanted = dict(wanted)
    for sym, name in old.items():
        wanted.setdefault(sym, name)
    live = has_prices(sorted(wanted))
    basis = (set(wanted) & core) or set(wanted)
    if len(live & basis) < 0.97 * len(basis):
        sys.exit(f"{group}: only {len(live & basis)} of {len(basis)} main symbols returned prices; Yahoo looks unhealthy. "
                 "Not changing anything.")
    stocks = [{"symbol": s, "name": old.get(s, wanted[s]), "type": "stock", "group": group, **({"core": True} if s in core else {}), **({"n50": True} if s in top else {})}
              for s in sorted(live, key=lambda s: old.get(s, wanted[s]).lower())]
    added = sorted(set(live) - set(old))
    gone = sorted(set(old) - set(live))
    print(f"{group}: {len(stocks)} stocks | added {len(added)} | removed {len(gone)} {gone} | "
          f"no prices: {sorted(set(wanted) - live)}")
    return stocks


UNPRICED = CATALOG.parent / "unpriced.json"


def write_unpriced(everything: dict, india: list) -> int:
    """Real NSE/BSE companies Yahoo has no prices for, so the app can say why it can't follow them, not just that it can't."""
    have = {i["symbol"] for i in india}
    missing = {s: n for s, n in sorted(everything.items(), key=lambda p: p[1].lower()) if s not in have}
    UNPRICED.write_text(json.dumps(missing, indent=0, ensure_ascii=False) + "\n", encoding="utf-8")
    return len(missing)


def main(write: bool) -> None:
    current = json.loads(CATALOG.read_text(encoding="utf-8"))
    indexes = [i for i in current if i["type"] == "index"]
    etfs = [i for i in current if i["type"] == "etf"]  # hand-picked (gold and silver), not part of any index list
    core = set(nifty500())
    isins: set = set()
    everything = nse_all(isins)
    everything.update(nse_sme(isins))
    for sym, name in nifty500().items():
        everything.setdefault(sym, name)
    everything.update(bse_only(isins))
    india = build(current, everything, "India", core, set(nifty500(TOP_URL)))
    us = build(current, nasdaq100(), "US", set(nasdaq100()))
    print(f"{len(indexes)} indexes + {len(etfs)} ETFs + {len(india)} Indian + {len(us)} US stocks")
    if write:
        CATALOG.write_text(json.dumps(indexes + etfs + india + us, indent=1, ensure_ascii=False) + "\n", encoding="utf-8")
        print("catalog.json updated;", write_unpriced(everything, india), "companies without prices noted in unpriced.json")
    else:
        print("(preview only; use --write to save)")
        print("US names:", ", ".join(f"{s['symbol']}={s['name']}" for s in us))


if __name__ == "__main__":
    main("--write" in sys.argv)
