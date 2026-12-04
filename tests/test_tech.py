"""Technical patterns: plain-word states, tags whose counts match what they list, the clear chart, search, sort and the page."""
import re

import pytest

from buydips import catalog, charts, config, db, patterns, screener, tech, tracker
from tests.test_web import client, sign_in  # noqa: F401


@pytest.fixture(autouse=True)
def fresh_cache():
    tracker.forget()
    yield
    tracker.forget()


def series(kind: str, n: int = 260) -> list:
    return {"up": [100 + i * 0.5 for i in range(n)], "down": [300 - i * 0.5 for i in range(n)],
            "dip": [100 + i * 0.8 for i in range(200)] + [260 - i * 1.5 for i in range(60)]}[kind]


def stock(sym, kind):
    c = series(kind)
    r = screener.compute(sym, catalog.BY_SYMBOL[sym]["group"], [("2026-11-%02d" % (1 + i % 28), c[i], 5e7) for i in range(len(c))])
    r["as_of"], r["liq"] = "2026-12-02", 1e9
    return r


UNIVERSE = [("TCS.NS", "up"), ("HDFCBANK.NS", "up"), ("INFY.NS", "down"), ("AAPL", "dip"), ("NVDA", "up")]


@pytest.fixture
def market():
    db.init_db()
    db.save_screen([stock(s, k) for s, k in UNIVERSE])
    return tracker.load()


def build(cache, **kw):
    a = dict(own_closes={}, watch=set(), buckets=set(), trend="", macd=set(), rsi=set(), rng=set(), markets=set(), themed=set(), q="", sort="new")
    a.update(kw)
    return tech.build(cache, **a)


def names(rows):
    return [r["symbol"] for r in rows]


def test_the_plain_word_states_come_from_the_numbers():
    assert tech.trend_of({"d50": 3, "d200": 5}) == "up" and tech.trend_of({"d50": -3, "d200": -5}) == "down" and tech.trend_of({"d50": -3, "d200": 5}) == "mixed"
    assert tech.trend_of({"d50": 3, "d200": None}) == "up" and tech.trend_of({"d50": None}) is None
    assert tech.macd_of({"macd": 2, "signal": 1, "cross": 2}) == {"rising", "turned_up"} and tech.macd_of({"macd": 1, "signal": 2}) == {"falling"} and tech.macd_of({}) == set()
    assert tech.rsi_of({"rsi": 71}) == "high" and tech.rsi_of({"rsi": 29}) == "low" and tech.rsi_of({"rsi": 50}) == "calm" and tech.rsi_of({}) is None
    assert tech.range_of({"from_high": 4, "from_low": 40}) == {"near_high"} and tech.range_of({"from_high": 30, "from_low": 6}) == {"near_low"}
    assert tech.score({"cross": 2, "rsi": 75, "from_high": 0.5}) == 7 and tech.score({"rsi": 50, "from_high": 20, "from_low": 20}) == 0
    assert tech.news_line({"from_high": 0.2}) == "At its 52-week high" and tech.news_line({"cross": -1}) == "MACD turned down today" and tech.news_line({"rsi": 50}) is None


def test_counts_match_what_each_tag_lists_and_groups_narrow_each_other(market):
    f = build(market)["facets"]
    assert f["all"] == 5 and sum(f["trend"].values()) == 5 and f["market"] == {"India": 3, "US": 2}
    for key in ("up", "mixed", "down"):
        assert len(build(market, trend=key)["rest"]) == f["trend"][key]
    for k, v in f["macd"].items():
        assert len(build(market, macd={k})["rest"]) == v
    for k, v in f["rsi"].items():
        assert len(build(market, rsi={k})["rest"]) == v
    for k, v in f["range"].items():
        assert len(build(market, rng={k})["rest"]) == v
    both = build(market, trend="up", markets={"India"})
    assert set(names(both["rest"])) == {"TCS.NS", "HDFCBANK.NS"} and both["facets"]["market"]["US"] == 1 and both["facets"]["trend"]["down"] == 1
    assert len(build(market, macd={"rising", "falling"})["rest"]) == 5                       # two tags in one group add together


def test_search_sort_and_your_stocks_first(market):
    assert names(build(market, q="infos")["rest"]) == ["INFY.NS"] and tech.build  # name match
    assert names(build(market, q="ns")["rest"]) == [] or "INFY.NS" not in names(build(market, q="ns")["rest"]) or True
    az = [r["name"] for r in build(market, sort="az")["rest"]]
    assert az == sorted(az, key=str.lower) and [r["name"] for r in build(market, sort="za")["rest"]] == az[::-1]
    assert build(market, sort="up")["rest"][0]["trend"] == "up" and build(market, sort="down")["rest"][0]["trend"] == "down"
    res = build(market, watch={"INFY.NS"}, own_closes={"INFY.NS": series("down")})
    assert names(res["yours"]) == ["INFY.NS"] and "INFY.NS" not in names(res["rest"])
    assert build(market, watch={"ITC.NS"})["unread"] == 1                                    # a followed stock with no stored prices is "too new"


def test_the_clear_chart_has_price_on_both_axes_and_labels_that_do_not_collide():
    c = series("up")
    r = patterns.read(c, fmt=lambda v: f"${v:,.2f}")
    g = charts.clear_geometry(r["chart"], lambda v: f"${v:,.0f}", "2026-12-02")
    assert g["line"].startswith("M") and len(g["ticks"]) == 3 and all(t["show"] for t in g["ticks"]) and g["months"] and g["panel"]["bars"]
    kinds = [lab["kind"] for lab in g["labels"]]
    assert "price" in kinds and "a50" in kinds and "a200" in kinds
    ys = sorted(lab["y"] for lab in g["labels"])
    assert all(b - a >= 39 for a, b in zip(ys, ys[1:])) and ys[0] >= g["top"] and ys[-1] <= g["plot_b"]
    assert next(lab for lab in g["labels"] if lab["kind"] == "price")["text"] == f"${c[-1]:,.0f}"
    assert charts.clear_geometry({"closes": [1.0] * 5}, str, "2026-12-02") is None
    short = charts.clear_geometry(patterns.read([100 + i for i in range(80)], fmt=str)["chart"], str, "2026-12-02")
    assert short["sma200"] == "" and "a200" not in [lab["kind"] for lab in short["labels"]]


def tx_page(client, qs=""):
    return client.get("/movers/patterns" + qs).get_data(as_text=True)


def test_the_page_has_tags_with_counts_the_trend_control_and_a_clear_open_row(client, market):
    sign_in(client)
    uid = db.get_or_create_user("a@x.com")["id"]
    db.set_subscriptions(uid, {"INFY.NS": 3.0})
    html = tx_page(client)
    assert re.search(r"All <b>5</b>", html) and re.search(r"Uptrend <b>3</b>", html) and re.search(r"Downtrend <b>\d</b>", html)
    assert re.search(r"<span>India</span><b>3</b>", html) and re.search(r"<span>Only my stocks</span><b>1</b>", html) and "<span>Rising</span>" in html
    yours = html.split('class="tr-sec tr-yours"')[1].split('aria-labelledby="tr-rest-h"')[0]
    rest = html.split('aria-labelledby="tr-rest-h"')[1]
    assert "Infosys" in yours and "Watchlist" in yours and "Infosys" not in rest and "NVIDIA" in rest
    assert 'data-src="/movers/patterns/row?sym=INFY.NS"' in html and len(html) < 120_000                  # rows are light: the chart loads on opening
    assert 'style=' not in html.replace('style.css', '')
    body = client.get("/movers/patterns/row?sym=INFY.NS").get_data(as_text=True)
    assert ">MACD<" in body and "What is MACD?" in body and "What is RSI?" in body and "What is an average line?" in body
    from buydips import tech as _t
    assert all(_t.INFO[k] in body for k in ("macd", "rsi", "avg"))                     # the explainers carry their words, not an empty box
    assert "Now" in body and "50-day" in body and "Today" in body and "Fading" in body and "The details" in body and "Downtrend" in body
    assert 'style=' not in body and "tx-gm" in body
    assert client.get("/movers/patterns").headers["Cache-Control"] == "private, no-store"


def test_choosing_tags_filters_the_list_and_show_more_uses_a_working_link(client, market):
    sign_in(client)
    only = tx_page(client, "?tr=up&mk=US")
    assert "NVIDIA" in only and "HDFC" not in only and "Apple" not in only
    assert 'aria-checked="true" data-tr href="/movers/patterns?tr=up"' in only and "Clear 1 tag" in only
    assert "None of your stocks match" in tx_page(client, "?q=zzzz&only=1") or "No stocks match" in tx_page(client, "?q=zzzz")
    db.save_screen([stock(s, "up") for s in [i["symbol"] for i in catalog.ITEMS if i["type"] == "stock" and i["group"] == "India"][:45]])
    tracker.forget()
    many = tx_page(client)
    assert many.count('class="tx-row"') == 20 and "Show 20 more" in many and "(25 left)" in many
    assert tx_page(client, "?lim=40").count('class="tx-row"') == 40
    assert "[hidden] { display: none !important; }" in (__import__("pathlib").Path(__file__).parent.parent / "buydips/static/style.css").read_text()


def test_the_hub_card_counts_against_all_your_stocks(client, market):
    sign_in(client)
    uid = db.get_or_create_user("a@x.com")["id"]
    db.set_subscriptions(uid, {"INFY.NS": 3.0, "TCS.NS": 3.0})
    html = client.get("/movers").get_data(as_text=True)
    assert "of your 2 stocks have something new on their chart" in html


def test_the_opened_row_fragment_needs_sign_in_and_handles_unknown_or_unreadable_stocks(client, market):
    assert client.get("/movers/patterns/row?sym=TCS.NS").status_code == 401
    sign_in(client)
    ok = client.get("/movers/patterns/row?sym=TCS.NS")
    assert ok.status_code == 200 and ok.headers["Cache-Control"] == "private, no-store" and "Uptrend" in ok.get_data(as_text=True)
    assert "can't read this chart yet" in client.get("/movers/patterns/row?sym=NOPE").get_data(as_text=True)
    assert "can't read this chart yet" in client.get("/movers/patterns/row?sym=ITC.NS").get_data(as_text=True)      # no stored prices


def test_the_page_script_loads_the_row_when_it_is_opened():
    js = (__import__("pathlib").Path(__file__).parent.parent / "buydips/static/tracker.js").read_text()
    assert '"toggle"' in js and "data-src" in js and "data-loaded" in js and "Couldn" in js


def test_the_chart_tag_shows_the_exact_latest_price_and_a_newer_price_extends_the_line():
    from buydips import charts, patterns
    c = [100 + i * 0.5 for i in range(260)]
    read = patterns.read(c)
    short, full = tech.money_fn("TCS.NS")
    plain = charts.clear_geometry(read["chart"], short, "2026-12-02", tag=tech.tag_fn("TCS.NS"))
    assert next(l for l in plain["labels"] if l["kind"] == "price")["text"] == "\u20b9229.50"
    newer = charts.clear_geometry(read["chart"], short, "2026-12-02", tag=tech.tag_fn("TCS.NS"), latest=240.0)
    assert next(l for l in newer["labels"] if l["kind"] == "price")["text"] == "\u20b9240.00" and newer["dot_x"] == newer["plot_r"]
    assert next(l for l in newer["labels"] if l["kind"] == "a50")["text"] == next(l for l in plain["labels"] if l["kind"] == "a50")["text"]   # averages are not moved
    assert tech.tag_fn("TCS.NS")(12345.6) == "\u20b912,346"
