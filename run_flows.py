"""Insiders' trades in US stocks from SEC Form 4 filings, once each weekday morning. Exits non-zero if the SEC gave us nothing, so a red run means the page is going stale."""
import logging
import sys

from buydips import db, flows

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")

if __name__ == "__main__":
    db.init_db()
    try:
        out = flows.refresh_us()
        print(out)
        if not out["day"]:
            logging.error("the SEC gave nothing back: it may be refusing this network, or no filing index is out yet")
            sys.exit(1)
    except Exception as exc:  # noqa: BLE001
        logging.error("Insider refresh problem: %s", exc)
        sys.exit(1)
