"""Fill the stock-details table (sector, PE, P/B, ROE, debt to equity, margin) for the stocks the Rankings use, about 300 per run, never-fetched and oldest first.
Prints how much of the list is covered. Exits non-zero if Yahoo answered for under half of what was asked, so a red run means the data is not arriving."""
import logging
import sys

from buydips import db, fundamentals, tracker

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")

if __name__ == "__main__":
    db.init_db()
    try:
        out = fundamentals.refresh(tracker.load())
        print(out)
        if fundamentals.is_failure(out):
            logging.error("Yahoo answered for only %s of the stocks asked: the details are not arriving", out["answered"])
            sys.exit(1)
    except Exception as exc:  # noqa: BLE001
        logging.error("Fundamentals refresh problem: %s", exc)
        sys.exit(1)
