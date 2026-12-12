"""The daily market email, sent each weekday at 7:45 AM IST. Usage: python run_digest.py [--to ADDRESS] [--limit N]
  --to ADDRESS   send only to that person (a test: nothing is marked as sent, so tomorrow's real send is unaffected)
  --limit N      send to the first N people only
Exits non-zero if nothing could be sent to anyone who should have got it."""
import argparse
import logging
import os
import sys
from datetime import datetime, timedelta, timezone

from buydips import db, digest
from buydips.mailer import send_email

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")

if __name__ == "__main__":
    ap = argparse.ArgumentParser()
    ap.add_argument("--to", default="")
    ap.add_argument("--limit", type=int, default=0)
    args = ap.parse_args()
    ist = datetime.now(timezone.utc) + timedelta(hours=5, minutes=30)
    if os.getenv("GITHUB_EVENT_NAME") == "schedule" and ist.hour >= 11:
        # GitHub can start a scheduled run many hours late. A morning email is no use at night, so a late scheduled run does nothing: whoever is due is emailed tomorrow morning.
        print(f"Scheduled run started at {ist:%H:%M} IST, too late for the morning email: skipped.")
        sys.exit(0)
    db.init_db()
    try:
        out = digest.send_all(send_email, only=args.to or None, limit=args.limit or None)
        print(out)
        if out["people"] and not out["sent"]:
            logging.error("no email could be sent: check the email settings")
            sys.exit(1)
    except Exception as exc:  # noqa: BLE001
        logging.error("Daily email problem: %s", exc)
        sys.exit(1)
