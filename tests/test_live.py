"""Near-live prices: served from the shared table, refreshed for open markets only, never more often than the budget allows."""
from datetime import datetime, timedelta, timezone

import pytest
from sqlalchemy import update

from buydips import config, db, live
from buydips.data import Quote
from tests.test_web import client, sign_in  # noqa: F401

OPEN = datetime(2026, 12, 2, 6, 0, tzinfo=timezone.utc)        # a Wednesday, 11:30 in Mumbai: NSE open, US closed
SHUT = datetime(2026, 12, 5, 6, 0, tzinfo=timezone.utc)        # a Saturday


def quote(sym, price, prev=100.0, session="2026-12-02"):
    return Quote(symbol=sym, price=price, prev_close=prev, change_pct=(price - prev) / prev * 100, session=session)


def save(sym, price, age_s=0, prev=100.0):
    db.save_quotes([quote(sym, price, prev)])
    at = OPEN.replace(tzinfo=None) - timedelta(seconds=age_s)
    with db.engine().begin() as c:
        c.execute(update(db.quotes_cache).where(db.quotes_cache.c.symbol == sym).values(updated_at=at))


def test_a_fresh_price_is_served_without_asking_yahoo():
    db.init_db()
    save("TCS.NS", 101.0, age_s=30)
    asked = []
    got = live.get(["TCS.NS"], now=OPEN, fetch=lambda s: asked.append(list(s)) or {}, wait=True)
    assert asked == [] and got["TCS.NS"]["price"] == 101.0 and round(got["TCS.NS"]["chg"], 1) == 1.0 and got["TCS.NS"]["open"] is True


def test_a_stale_price_in_an_open_market_is_refreshed_once_for_everyone():
    db.init_db()
    save("TCS.NS", 101.0, age_s=config.LIVE_TTL_SECONDS + 60)
    asked = []
    fetch = lambda s: asked.append(list(s)) or {x: quote(x, 105.0) for x in s}   # noqa: E731
    first = live.get(["TCS.NS"], now=OPEN, fetch=fetch, wait=True)
    assert asked == [["TCS.NS"]] and first["TCS.NS"]["price"] == 105.0
    again = live.get(["TCS.NS"], now=OPEN + timedelta(seconds=1), fetch=fetch, wait=True)
    assert len(asked) == 1 and again["TCS.NS"]["price"] == 105.0          # the next visitor reads what the first one fetched


def test_a_closed_market_is_never_refreshed_but_a_missing_price_is_fetched_once():
    db.init_db()
    save("TCS.NS", 101.0, age_s=10 * 3600)
    asked = []
    fetch = lambda s: asked.append(list(s)) or {x: quote(x, 110.0) for x in s}   # noqa: E731
    got = live.get(["TCS.NS", "INFY.NS"], now=SHUT, fetch=fetch, wait=True)
    assert asked == [["INFY.NS"]] and got["TCS.NS"]["price"] == 101.0 and got["TCS.NS"]["open"] is False


def test_many_stocks_in_one_call_are_capped_and_the_budget_is_shared(monkeypatch):
    db.init_db()
    monkeypatch.setattr(config, "LIVE_MAX_PER_CALL", 3)
    monkeypatch.setattr(config, "LIVE_BUDGET", 5)
    asked = []
    fetch = lambda s: asked.append(list(s)) or {x: quote(x, 100.0) for x in s}   # noqa: E731
    names = ["TCS.NS", "INFY.NS", "WIPRO.NS", "HDFCBANK.NS", "ITC.NS", "SBIN.NS"]
    live.get(names, now=OPEN, fetch=fetch, wait=True)
    live.get(names[3:], now=OPEN, fetch=fetch, wait=True)
    live.get(names[5:], now=OPEN, fetch=fetch, wait=True)
    assert [len(a) for a in asked] == [3, 2]                                # 3 first, then only the 2 the budget has left, then none


def test_yahoo_failing_pauses_live_fetches(monkeypatch):
    db.init_db()
    calls = []
    def boom(s):
        calls.append(1)
        raise RuntimeError("429")
    live.get(["TCS.NS"], now=OPEN, fetch=boom, wait=True)
    live.get(["INFY.NS"], now=OPEN, fetch=boom, wait=True)
    assert len(calls) == 1                                                # the second visit does not hammer Yahoo


def test_the_api_answers_from_the_table_and_ignores_unknown_symbols(client):
    save("TCS.NS", 3500.5, age_s=5)
    r = client.get("/api/quotes?s=TCS.NS,NOPE,^NSEI")
    body = r.get_json()
    assert r.status_code == 200 and list(body) == ["TCS.NS"] and body["TCS.NS"]["p"] == 3500.5 and body["TCS.NS"]["cur"] == "₹"
    assert "max-age" in r.headers["Cache-Control"]
    assert client.get("/api/quotes").get_json() == {}


def test_the_stock_page_shows_a_saved_price_newer_than_the_last_close(client):
    from tests.test_tracker import stock
    db.save_screen([{**stock("TCS.NS", 2.0), "as_of": "2026-12-01"}])
    from buydips import tracker
    tracker.forget()
    db.save_quotes([quote("TCS.NS", 123.45, 120.0, "2026-12-02")])
    html = client.get("/stock/TCS.NS").get_data(as_text=True)
    assert 'data-live="TCS.NS"' in html and "₹123.45" in html and "+2.88% today" in html and "live.js" in html
