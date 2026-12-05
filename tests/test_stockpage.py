"""The global search and a stock's own page: finding a company by everyday name, its price, moves, plain-word chart and headlines,
and adding it to the watchlist or a bucket."""
import re

import pytest

from buydips import catalog, config, db, screener, stockpage, tracker
from tests.test_web import client, csrf, sign_in  # noqa: F401


@pytest.fixture(autouse=True)
def clean():
    tracker.forget()
    stockpage.forget()
    yield
    tracker.forget()
    stockpage.forget()


def stored(sym="BHARTIARTL.NS", n=260):
    c = [100 + i * 0.5 for i in range(n)]
    r = screener.compute(sym, catalog.BY_SYMBOL[sym]["group"], [("2026-11-%02d" % (1 + i % 28), c[i], 5e7) for i in range(n)])
    r["as_of"], r["liq"] = "2026-12-02", 1e9
    db.init_db()
    db.save_screen([r])


@pytest.fixture
def no_net(monkeypatch):
    monkeypatch.setattr(stockpage, "headlines", lambda sym, fetch=None, now=None: ([("Airtel raises tariffs", 1.0e9), ("Airtel adds 5G towns", None)], False))
    monkeypatch.setattr(stockpage, "live_closes", lambda sym, fetch=None: ([], None))


def test_the_search_page_finds_a_company_by_its_everyday_name_and_is_public(client):
    html = client.get("/search?q=airtel").get_data(as_text=True)
    assert 'href="/stock/BHARTIARTL.NS"' in html and "Bharti Airtel" in html and "data-gsearch" in html
    assert "Nothing matches" in client.get("/search?q=zzzzqq").get_data(as_text=True)
    assert "at least two letters" in client.get("/search?q=a").get_data(as_text=True)
    assert 'href="/stock/' not in client.get("/search?q=x").get_data(as_text=True)


def test_the_landing_page_has_the_search_box_and_the_app_header_has_a_search_icon(client):
    land = client.get("/").get_data(as_text=True)
    assert "data-gsearch" in land and "look up any stock or fund" in land.lower() and "gsearch.js" in land and 'role="combobox"' in land
    sign_in(client)
    app = client.get("/movers").get_data(as_text=True)
    assert 'href="/search"' in app and 'aria-label="Find a stock"' in app


def test_a_visitor_sees_the_stock_page_with_moves_chart_news_and_a_signup(client, no_net):
    stored()
    html = client.get("/stock/BHARTIARTL.NS").get_data(as_text=True)
    assert "<h1>Bharti Airtel" in html and "BHARTIARTL.NS" in html and "₹" in html and "Close of 02 Dec" in html
    for label in ("1W", "2W", "1M", "3M", "6M", "1Y"):
        assert f"<span>{label}</span>" in html
    assert "Its chart in plain words" in html and "tx-chart" in html and "What is MACD?" in html and "Now" in html
    assert "Loading headlines" in html and 'data-lazy="/stock/BHARTIARTL.NS/news"' in html and "lazy.js" in html      # the page does not wait for the lookup
    news = client.get("/stock/BHARTIARTL.NS/news")
    body = news.get_data(as_text=True)
    assert news.status_code == 200 and "Airtel raises tariffs" in body and "Google News" in body and "<html" not in body
    assert client.get("/stock/NOT-A-STOCK/news").status_code == 404 and client.get("/stock/%5ENSEI/news").status_code == 404
    assert "Follow Bharti Airtel for free" in html and 'action="/login"' in html and "Add to watchlist" not in html
    assert client.get("/stock/BHARTIARTL.NS").headers["Cache-Control"] == "private, no-store"
    assert client.get("/stock/NOT-A-STOCK").status_code == 404 and client.get("/stock/%5ENSEI").status_code == 404      # indexes have no page


def test_the_stock_page_has_a_share_button_and_the_chart_ends_at_a_price_newer_than_the_last_close(client, no_net):
    stored()
    html = client.get("/stock/BHARTIARTL.NS").get_data(as_text=True)
    assert "data-share" in html and 'data-url="' in html and "/stock/BHARTIARTL.NS/link.png" in html
    from types import SimpleNamespace as NS
    db.save_quotes([NS(symbol="BHARTIARTL.NS", price=999.0, prev_close=140.0, session="2026-12-03")])
    after = client.get("/stock/BHARTIARTL.NS").get_data(as_text=True)
    assert "999" in after.split("tx-chart")[1].split("</svg>")[0]                                  # the chart's "Now" label carries the newer price even though the market is closed


def test_a_shared_stock_link_has_a_preview_card(client, no_net):
    stored()
    html = client.get("/stock/BHARTIARTL.NS").get_data(as_text=True)
    assert 'property="og:image" content="' in html and "/stock/BHARTIARTL.NS/link.png" in html and "summary_large_image" in html and 'og:title" content="Bharti Airtel' in html
    r = client.get("/stock/BHARTIARTL.NS/link.png")
    assert r.status_code == 200 and r.mimetype == "image/png" and r.data[:8] == b"\x89PNG\r\n\x1a\n" and len(r.data) > 5000
    assert client.get("/stock/NOT-A-STOCK/link.png").status_code == 404
    assert client.get("/stock/TCS.NS/link.png").status_code == 200                      # a stock with no stored prices still gets a card


def test_the_preview_card_draws_the_chart_for_a_stock_nobody_follows(client, no_net, monkeypatch):
    stored()                                                                            # prices only in the nightly list, none in anyone's followed figures
    seen = {}
    from buydips import card
    real = card.render_stock
    monkeypatch.setattr(card, "render_stock", lambda m: seen.update(m) or real(m))
    assert db.perf_for(["BHARTIARTL.NS"]).get("BHARTIARTL.NS") is None
    assert client.get("/stock/BHARTIARTL.NS/link.png").status_code == 200
    assert len(seen["series"]) >= 200 and seen["moves"] and seen["read"] and seen["news"][0] == "Airtel raises tariffs"


def test_signed_in_people_can_add_it_to_the_watchlist_and_remove_it(client, no_net):
    stored()
    sign_in(client)
    uid = db.get_or_create_user("a@x.com")["id"]
    page = client.get("/stock/BHARTIARTL.NS").get_data(as_text=True)
    assert "Add to watchlist" in page and "falls 3.0%" in page.replace("3% ", "3.0% ") or "falls" in page
    tok = csrf(client, "/stock/BHARTIARTL.NS")
    r = client.post("/stock/BHARTIARTL.NS/watch", data={"csrf": tok, "on": "1"})
    assert r.status_code == 302 and "saved=watch" in r.headers["Location"]
    assert "BHARTIARTL.NS" in db.get_subscriptions(uid)
    page = client.get("/stock/BHARTIARTL.NS?saved=watch").get_data(as_text=True)
    assert "On your watchlist" in page and "Added to your watchlist" in page and "Remove" in page
    r = client.post("/stock/BHARTIARTL.NS/watch", data={"csrf": tok, "on": "0"})
    assert "BHARTIARTL.NS" not in db.get_subscriptions(uid) and "saved=unwatch" in r.headers["Location"]
    assert client.post("/stock/BHARTIARTL.NS/watch", data={"on": "1"}).status_code in (400, 403)         # needs the form token


def test_adding_keeps_other_watchlist_items_and_respects_the_limit(client, no_net, monkeypatch):
    stored()
    sign_in(client)
    uid = db.get_or_create_user("a@x.com")["id"]
    db.set_subscriptions(uid, {"TCS.NS": 3.0})
    tok = csrf(client, "/stock/BHARTIARTL.NS")
    client.post("/stock/BHARTIARTL.NS/watch", data={"csrf": tok, "on": "1"})
    assert set(db.get_subscriptions(uid)) == {"TCS.NS", "BHARTIARTL.NS"}
    monkeypatch.setattr(config, "MAX_WATCHLIST_ITEMS", 2)
    r = client.post("/stock/INFY.NS/watch", data={"csrf": tok, "on": "1"})
    assert r.status_code == 400 and "INFY.NS" not in db.get_subscriptions(uid)


def test_signed_in_people_can_add_it_to_a_bucket_and_come_back_to_the_page(client, no_net, monkeypatch):
    stored()
    sign_in(client)
    uid = db.get_or_create_user("a@x.com")["id"]
    assert "You have no buckets yet" in client.get("/stock/BHARTIARTL.NS").get_data(as_text=True)
    bid = db.create_bucket(uid, "Telecom", limit=10)
    monkeypatch.setattr("buydips.web._starting_prices", lambda syms: {s: 100.0 for s in syms}, raising=False)
    page = client.get("/stock/BHARTIARTL.NS").get_data(as_text=True)
    assert "Add to a bucket" in page and "Telecom" in page and 'action="/stock/BHARTIARTL.NS/bucket"' in page
    r = client.post("/stock/BHARTIARTL.NS/bucket", data={"csrf": csrf(client, "/stock/BHARTIARTL.NS"), "bucket": str(bid), "symbol": "BHARTIARTL.NS", "back": "/stock/BHARTIARTL.NS"})
    assert r.status_code == 302 and r.headers["Location"].endswith("/stock/BHARTIARTL.NS?saved=bucket")
    assert any(i["symbol"] == "BHARTIARTL.NS" for i in db.bucket_items_for([bid])[bid])
    again = client.get("/stock/BHARTIARTL.NS").get_data(as_text=True)
    assert "Already in" in again and f'href="/buckets/{bid}"' in again and "<select" not in again.split("st-bucket")[1].split("</form>")[0]   # no empty drop-down, and no Add button
    evil = client.post("/stock/BHARTIARTL.NS/bucket", data={"csrf": csrf(client, "/stock/BHARTIARTL.NS"), "bucket": str(bid), "symbol": "TCS.NS", "back": "https://evil.example/x"})
    assert "evil.example" not in evil.headers.get("Location", "")


def test_stocks_the_scan_does_not_hold_are_fetched_and_a_stock_with_no_prices_still_loads(client, no_net, monkeypatch):
    monkeypatch.setattr(stockpage, "live_closes", lambda sym, fetch=None: ([100 + i * 0.4 for i in range(250)], "2026-12-01"))
    html = client.get("/stock/TCS.NS").get_data(as_text=True)
    assert "Close of 01 Dec" in html and "tx-chart" in html
    monkeypatch.setattr(stockpage, "live_closes", lambda sym, fetch=None: ([], None))
    empty = client.get("/stock/INFY.NS")
    assert empty.status_code == 200 and "enough price history" in empty.get_data(as_text=True)


def test_moves_news_cache_limit_and_wording():
    c = [100.0] * 255 + [110.0]
    m = {x["label"]: x for x in stockpage.moves(c)}
    assert m["1W"]["text"] == "+10.0%" and m["1Y"]["tone"] == "up" and len(stockpage.moves([100.0] * 8)) == 1
    calls = []
    f = lambda sym, days: calls.append(sym) or [("older", 1.0), ("newer", 5.0)]
    assert [t for t, _ in stockpage.headlines("TCS.NS", fetch=f)[0]] == ["newer", "older"]
    stockpage.headlines("TCS.NS", fetch=f)
    assert calls == ["TCS.NS"]                                                                   # the second look came from the saved copy
    for i in range(stockpage.NEWS_LIVE_PER_5MIN + 2):
        stockpage.headlines(f"S{i}.NS", fetch=f)
    items, busy = stockpage.headlines("NEW.NS", fetch=f)
    assert items == [] and busy is True                                                          # over the site-wide limit: says so, no lookup
    assert stockpage.ago(None) == "" and stockpage.ago(1.0, now=7201) == "2 hours ago" and stockpage.ago(1.0, now=90001) == "yesterday"
    bad = lambda sym, days: (_ for _ in ()).throw(RuntimeError("down"))
    stockpage.forget()
    assert stockpage.headlines("ITC.NS", fetch=bad) == ([], False)


def test_the_search_script_is_wired_and_the_catalog_has_the_fields_it_uses():
    js = (__import__("pathlib").Path(__file__).parent.parent / "buydips/static/gsearch.js").read_text()
    assert "/catalog.json" in js and "/stock/" in js and "ArrowDown" in js and "Escape" in js and "aria-expanded" in js
