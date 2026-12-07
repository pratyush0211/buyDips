"""Fill the company-results table from Yahoo, about 120 stocks per run (never-fetched ones first, then the longest ago), so the whole list is refreshed in turn.
Exits non-zero only if a run asked for stocks and stored none, so a red run means the data is going stale."""
import logging
import sys

from buydips import db, results, tracker

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")

if __name__ == "__main__":
    db.init_db()
    try:
        out = results.refresh(tracker.load())
        print(out)
        if out["asked"] and not out["saved"]:
            logging.error("Yahoo returned nothing usable for this batch")
            sys.exit(1)
    except Exception as exc:  # noqa: BLE001
        logging.error("Results refresh problem: %s", exc)
        sys.exit(1)
