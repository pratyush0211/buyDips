"""The Sectors page's news, every two hours: each sector's newest Google News headlines, what is happening in India and the world, and (once a day) the government's
and regulators' announcements. No AI. Exits non-zero only if the whole run fails, so a red run means the news is stale."""

import logging
import sys
from datetime import datetime, timezone

from buydips import db, newsdesk, sectors

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")

if __name__ == "__main__":
    db.init_db()
    now = datetime.now(timezone.utc)
    try:
        out = sectors.refresh_feeds(now, with_gov=now.hour < 2)          # government announcements once a day (the first run after midnight UTC)
        print(out)
        desk = newsdesk.refresh(now)                                     # the News tile: ten sections, India and US
        print(desk)
        got = sum(v["news"] + v["world"] for v in out["feeds"].values()) + sum(sum(v.values()) for v in desk.values())
        if not got:
            logging.error("no headlines came back: Google News may be refusing this network")
            sys.exit(1)
    except Exception as exc:  # noqa: BLE001
        logging.error("News refresh problem: %s", exc)
        sys.exit(1)
