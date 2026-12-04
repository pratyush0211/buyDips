"""Mutual fund alerts: after each NAV load, email the people whose followed fund's NAV fell past their level since the previous NAV.
A NAV is published once a day, so a fund is alerted at most once per NAV date (recorded in fund_alerts_sent)."""

import logging
from collections import defaultdict
from typing import Callable, Optional

from . import db, emails, funds, links
from .mailer import send_email

log = logging.getLogger("buyDips.fundalerts")


def run(send: Callable[..., bool] = send_email, newest: Optional[str] = None) -> dict:
    """Send fund alerts. `newest` is the NAV date most funds share (found from the stored funds if not given); a fund whose own NAV is older
    than that did not publish today and is skipped, so a stale NAV is never reported as a fresh fall."""
    cands = db.fund_alert_candidates()
    if not cands:
        return {"people": 0, "emails": 0}
    newest = newest or funds.modal_date(c["nav_date"] for c in cands)
    due = defaultdict(list)
    for c in cands:
        if c["nav_date"] != newest:
            continue
        ordered = sorted(funds.unpack(c["series"]).items())
        if len(ordered) < 2 or ordered[-1][0] != c["nav_date"] or ordered[-2][1] <= 0:
            continue
        change = (c["nav"] / ordered[-2][1] - 1) * 100
        if change <= -c["threshold_pct"]:
            due[(c["user_id"], c["email"])].append({"code": c["code"], "name": c["name"], "plan": c["plan"], "nav": c["nav"], "prev_nav": ordered[-2][1],
                                                    "nav_date": c["nav_date"], "change_pct": change, "threshold": c["threshold_pct"]})
    already = db.fund_alerts_sent_for([u for u, _ in due])
    sent = 0
    for (uid, email), items in due.items():
        items = [i for i in items if (uid, i["code"], i["nav_date"]) not in already]
        if not items:
            continue
        unsub = links.unsubscribe_url(uid)
        subject, body, html = emails.fund_alert(items, unsub)
        try:
            ok = send(email, subject, body, unsubscribe_url=unsub, html=html)
        except Exception as exc:  # noqa: BLE001  (one person's failed email must not stop the rest)
            log.warning("fund alert email failed: %s", exc)
            ok = False
        if ok:
            db.fund_alerts_record(uid, items)
            sent += 1
    return {"people": len(due), "emails": sent}
