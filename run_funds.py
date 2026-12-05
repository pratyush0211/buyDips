"""The nightly mutual-fund update: read AMFI's NAV file, add each fund's newest NAV to its stored history, save. With --backfill it first loads
about a year of history (AMFI only serves 90 days per download, and each is about 70 MB, so this is for the first run or a repair)."""

import logging
import sys
from datetime import date, timedelta

import requests

from buydips import db, fundalerts, funds

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
HEADERS = {"User-Agent": "buyDips/1.0 (+https://buydips.in)"}


def fetch_text(url: str) -> str:
    r = requests.get(url, headers=HEADERS, timeout=120)
    r.raise_for_status()
    return r.text


def backfill(wanted: set, windows: int = 5) -> dict:
    """{code: {date: nav}} for `wanted` over the last windows x 90 days, one streamed download per window."""
    got: dict = {}
    end = date.today()
    for _ in range(windows):
        start = end - timedelta(days=89)
        url = funds.HISTORY_URL.format(a=start.strftime("%d-%b-%Y"), b=end.strftime("%d-%b-%Y"))
        logging.info("history %s to %s", start, end)
        with requests.get(url, headers=HEADERS, timeout=300, stream=True) as r:
            r.raise_for_status()
            part = funds.parse_history((ln.decode("utf-8", "ignore") for ln in r.iter_lines()), wanted)
        for code, days in part.items():
            got.setdefault(code, {}).update(days)
        end = start - timedelta(days=1)
    return got


def _get_json(url: str, params: dict, tries: int = 6):
    """One AMFI API call, politely: on a 429 or a bad reply wait (longer each time) and try again."""
    import time
    for k in range(tries):
        r = requests.get(url, params=params, headers=HEADERS, timeout=120)
        if r.status_code == 200:
            try:
                return r.json()
            except ValueError:
                pass
        time.sleep(5 * (k + 1))
    raise RuntimeError(f"AMFI would not answer {params.get('page')}")


def fetch_ter(budget_seconds: int = 1800) -> list:
    """AMFI's expense-ratio rows for the newest month that has any. The server hands out 100 rows a page and rate-limits, so pages are fetched one at a time with a
    short pause; a late-month run is a few hundred pages."""
    import time
    from datetime import date as _d
    today = _d.today()
    fy = f"{today.year}-{today.year + 1}" if today.month >= 4 else f"{today.year - 1}-{today.year}"
    months = _get_json(f"{funds.TER_BASE}/populate-ter-month", {"year": fy})
    url = f"{funds.TER_BASE}/populate-te-rdata-revised"
    for m in months[:2]:
        q = {"MF_ID": "All", "Month": m["MonthNumber"], "strCat": "-1", "strType": "-1", "pageSize": 100}
        first = _get_json(url, {**q, "page": 1})
        count = (first.get("meta") or {}).get("pageCount", 0)
        if not count:
            continue
        rows, started = list(first.get("data", [])), time.monotonic()
        for n in range(2, count + 1):
            if time.monotonic() - started > budget_seconds:       # keep what we have: the stored fees of the schemes not reached stay as they were
                logging.warning("expense ratios: out of time at page %d of %d, saving the part fetched", n, count)
                break
            rows += _get_json(url, {**q, "page": n}).get("data", [])
            time.sleep(0.4)
        logging.info("expense ratios: %d rows for %s", len(rows), m["MonthNumber"])
        return rows
    return []


def main(do_backfill: bool) -> int:
    db.init_db()
    rows = funds.parse_navall(fetch_text(funds.NAV_ALL_URL))
    if len(rows) < 3000:
        logging.error("AMFI file looks wrong: only %d Growth schemes", len(rows))
        return 1
    old = {c: funds.unpack(b) for c, b in db.funds_series().items()}
    history = backfill({r["code"] for r in rows}) if do_backfill else {}
    out = []
    for r in rows:
        series = {**old.get(r["code"], {}), **history.get(r["code"], {}), r["nav_date"]: r["nav"]}
        out.append({**r, "series": funds.pack(series)})
    print({"funds": db.funds_save(out), "backfill": do_backfill})
    try:                                    # alerts are an extra: a problem here must not fail the NAV load that already succeeded
        from buydips.mailer import send_email
        print({"fund_alerts": fundalerts.run(send_email, newest=funds.modal_date(r["nav_date"] for r in rows))})
    except Exception as exc:  # noqa: BLE001
        logging.error("fund alerts failed: %s", exc)
    try:                                    # expense ratios are an extra too, and change slowly: refreshed on Saturdays (or when none are stored yet)
        if date.today().weekday() == 5 or "--fees" in sys.argv or not db.fund_fees_count():
            matched = funds.match_ter(out, funds.parse_ter(fetch_ter()))
            print({"fees_matched": db.fund_fees_save(matched), "of": len(out)})
    except Exception as exc:  # noqa: BLE001
        logging.error("expense ratios failed: %s", exc)
    return 0


if __name__ == "__main__":
    sys.exit(main("--backfill" in sys.argv))
