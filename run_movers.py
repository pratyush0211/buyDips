"""The daily Movers update: look at every stock, save what moved, explain the few that earn it, and on Saturdays send the
weekly email. Exits non-zero if too few prices loaded, so the scheduled run turns red instead of saving a partial list."""

import logging
import os
import sys
from datetime import datetime, timezone

from buydips import db, movers
from buydips.data import YahooProvider
from buydips.mailer import send_email

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")

if __name__ == "__main__":
    db.init_db()
    today = datetime.now(timezone.utc).date()
    emails = today.weekday() == 5 or os.getenv("MOVERS_EMAIL", "").strip().lower() in ("1", "true")      # Saturdays, or when asked
    try:
        print(movers.run_update(YahooProvider(), send_email, today, send_emails=emails))
    except RuntimeError as exc:
        logging.error("Movers update problem: %s", exc)
        sys.exit(1)
