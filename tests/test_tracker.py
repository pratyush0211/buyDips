"""The Early tracker: ranking by period, Rising and Falling, tags (your lists, size, market, theme) with counts that match what they give,
search, sorting, the custom period, and Why? for any listed stock."""
import re
from array import array

import pytest

from buydips import catalog, config, db, movers, screener, themes, tracker
from tests.test_web import client, sign_in  # noqa: F401  (client is a fixture)


@pytest.fixture(autouse=True)
def fresh_cache():
    tracker.forget()
    yield
    tracker.forget()


def closes_with(ret_pct: float, last5: bool = True, n: int = 260) -> list:
    """Flat at 100, then a straight run over the last five days to 100 + ret_pct (so 1w, 2w, 3w, 1m... moves all equal ret_pct)."""
    return [100.0] * (n - 5) + [100.0 + ret_pct * i / 5 for i in range(1, 6)]


def stock(sym, ret, market=None, liq=1e9):
    item = catalog.BY_SYMBOL[sym]
    return {"symbol": sym, "market": market or item["group"], "as_of": "2026-12-02", "close": 100.0 + ret, "liq": liq,
            "closes": screener.pack_closes(closes_with(ret))}


UNIVERSE = [("TCS.NS", 8), ("HDFCBANK.NS", 5), ("SUNPHARMA.NS", 3), ("AAPL", 6), ("NVDA", 10), ("INFY.NS", -4), ("RELIANCE.NS", -9)]


@pytest.fixture
def market():
    db.init_db()
    db.save_screen([stock(s, r) for s, r in UNIVERSE])
    db.save_caps({"TCS.NS": 150e9, "HDFCBANK.NS": 250e9, "SUNPHARMA.NS": 5e9, "AAPL": 3000e9, "INFY.NS": 80e9})     # NVDA and RELIANCE: no size known
    return tracker.load()


def build(cache, **kw):
    args = dict(direction="up", n=5, sizes=set(), markets=set(), themed=set(), q="", sort="move", watch=set(), buckets=set(), own_closes={},
                cap_by=db.all_caps(), only_mine=False)
    args.update(kw)
    return tracker.build(cache, **args)


def names(rows):
    return [r["symbol"] for r in rows]


# ---------------------------------------------------------------- the numbers

def test_periods_parse_presets_custom_and_junk():
    assert tracker.parse_period({"p": "3m"})["n"] == 63 and tracker.parse_period({"p": "6m"})["n"] == 126
    assert tracker.parse_period({})["key"] == "1w" and tracker.parse_period({"p": "nonsense"})["key"] == "1w"
    c = tracker.parse_period({"p": "custom", "cn": "6", "cu": "weeks"})
    assert c["n"] == 30 and c["label"] == "6 weeks" and c["custom"] == (6, "weeks")
    assert tracker.parse_period({"p": "custom", "cn": "1", "cu": "months"})["label"] == "1 month"
    assert tracker.parse_period({"p": "custom", "cn": "9999", "cu": "days"})["n"] == tracker.MAX_DAYS            # never beyond the stored year
    assert tracker.parse_period({"p": "custom", "cn": "abc", "cu": "years"})["custom"] == (6, "weeks")


def test_change_uses_trading_days_back_from_the_latest_close():
    c = array("f", [100.0] * 20 + [110.0])
    assert tracker.change(c, 5) == pytest.approx(10.0) and tracker.change(c, 21) is None and tracker.change(array("f", [0.0, 5.0]), 1) is None


def test_stored_closes_round_trip_and_screen_rows_carry_them():
    assert screener.unpack_closes(screener.pack_closes([1.23456, 2.0])) == [1.2346, 2.0] and screener.unpack_closes("garbage") == []
    rows = [("2026-11-%02d" % (i % 28 + 1), 100.0 + i, 1000.0) for i in range(120)]
    r = screener.compute("TCS.NS", "India", rows)
    assert r["liq"] > 0 and len(screener.unpack_closes(r["closes"])) == 120 and screener.unpack_closes(r["closes"])[-1] == pytest.approx(219.0)


# ---------------------------------------------------------------- ranking, direction, filters

def test_rising_and_falling_are_ranked_by_size_of_move(market):
    up = build(market)
    assert names(up["rest"]) == ["NVDA", "TCS.NS", "AAPL", "HDFCBANK.NS", "SUNPHARMA.NS"]
    down = build(market, direction="down")
    assert names(down["rest"]) == ["RELIANCE.NS", "INFY.NS"] and all(r["ret"] < 0 for r in down["rest"])


def test_a_longer_period_changes_the_ranking_from_the_same_closes():
    quick = array("f", [100.0] * 229 + [102.0])                                       # +2% in the last day and over six months
    steady = array("f", [100 + i * 100 / 229 for i in range(230)])                    # climbing all along: about +1% a week, +38% over six months
    cache = {"TCS.NS": {"market": "India", "liq": 1e9, "closes": quick}, "HDFCBANK.NS": {"market": "India", "liq": 1e9, "closes": steady}}
    assert names(build(cache, n=5)["rest"]) == ["TCS.NS", "HDFCBANK.NS"]
    assert names(build(cache, n=126)["rest"]) == ["HDFCBANK.NS", "TCS.NS"] and build(cache, n=126)["rest"][0]["ret"] > 30


def test_sorting_by_name_either_way(market):
    a = [r["name"] for r in build(market, sort="az")["rest"]]
    assert a == sorted(a, key=str.lower) and [r["name"] for r in build(market, sort="za")["rest"]] == a[::-1]


def test_search_matches_names_and_symbols(market):
    assert names(build(market, q="tata")["rest"]) == ["TCS.NS"]
    assert names(build(market, q="aapl")["rest"]) == ["AAPL"] and build(market, q="zzzz")["rest"] == []


def test_thinly_traded_and_penny_stocks_are_left_out_of_the_market_list_but_never_your_own(market):
    db.save_screen([stock("TCS.NS", 8), stock("SUNPHARMA.NS", 3, liq=1000.0)])
    tracker.forget()
    thin = tracker.load()
    assert names(build(thin)["rest"]) == ["TCS.NS"]
    kept = build(thin, watch={"SUNPHARMA.NS"})
    assert names(kept["yours"]) == ["SUNPHARMA.NS"] and names(kept["rest"]) == ["TCS.NS"]


def test_your_stocks_come_first_with_their_own_fresher_closes_and_labels(market):
    fresh = array("f", closes_with(20.0))                                                                      # a bigger, newer move than the stored one (+20%)
    res = build(market, watch={"SUNPHARMA.NS"}, buckets={"SUNPHARMA.NS", "TCS.NS"}, own_closes={"SUNPHARMA.NS": fresh})
    assert names(res["yours"]) == ["SUNPHARMA.NS", "TCS.NS"] and "SUNPHARMA.NS" not in names(res["rest"]) and "TCS.NS" not in names(res["rest"])
    sun, tcs = res["yours"]
    assert sun["ret"] == pytest.approx(20.0) and sun["watch"] and sun["bucket"] and not tcs["watch"] and tcs["bucket"]
    assert names(build(market, watch={"SUNPHARMA.NS"}, only_mine=True)["rest"]) == []


# ---------------------------------------------------------------- tags and their counts

def test_every_count_is_what_choosing_that_tag_would_give(market):
    f = build(market)["facets"]
    assert f["size"] == {"mega": 2, "large": 1, "mid": 1, "small": 0, "unknown": 1}      # NVDA has no size on file: its own tag, never guessed as small
    assert f["market"] == {"India": 3, "US": 2}
    assert f["theme"]["it"] == 1 and f["theme"]["banks"] == 1 and f["theme"]["ai"] == 1 and f["theme"]["bluechip"] == 3 and f["theme"]["bluechip-us"] == 2
    assert f["mine"] == 0
    # choosing a tag really lists that many stocks
    assert len(build(market, sizes={"mega"})["rest"]) == f["size"]["mega"] and len(build(market, markets={"US"})["rest"]) == f["market"]["US"]
    assert len(build(market, themed={"bluechip"})["rest"]) == f["theme"]["bluechip"]


def test_tags_in_one_group_add_up_and_different_groups_narrow_each_other(market):
    assert set(names(build(market, themed={"it", "banks"})["rest"])) == {"TCS.NS", "HDFCBANK.NS"}               # two themes: either
    assert set(names(build(market, sizes={"mega", "large"})["rest"])) == {"HDFCBANK.NS", "AAPL", "TCS.NS"}
    both = build(market, sizes={"mega"}, markets={"India"})
    assert names(both["rest"]) == ["HDFCBANK.NS"]
    f = both["facets"]
    assert f["market"] == {"India": 1, "US": 1}                                                 # market counts ignore the market choice itself, keep the size one
    assert f["size"] == {"mega": 1, "large": 1, "mid": 1, "small": 0, "unknown": 0}            # size counts ignore the size choice, keep the India one
    assert f["theme"]["banks"] == 1 and f["theme"]["it"] == 0                                  # themes: mega and India only
    assert names(build(market, sizes={"large"}, markets={"India"}, themed={"it"})["rest"]) == ["TCS.NS"]


def test_counts_follow_the_direction_and_the_period_and_your_lists(market):
    down = build(market, direction="down")["facets"]
    assert down["size"] == {"mega": 0, "large": 1, "mid": 0, "small": 0, "unknown": 1}      # INFY is large (80B); RELIANCE has no size on file
    assert down["market"] == {"India": 2, "US": 0}
    mine = build(market, watch={"TCS.NS"}, buckets={"INFY.NS"})
    assert mine["facets"]["mine"] == 1 and names(mine["yours"]) == ["TCS.NS"]


# ---------------------------------------------------------------- the page

def tracker_page(client, qs=""):
    return client.get("/movers/tracker" + qs).get_data(as_text=True)


def test_the_page_needs_sign_in_and_explains_when_nothing_is_built_yet(client):
    assert client.get("/movers/tracker").status_code == 302
    sign_in(client)
    html = tracker_page(client)
    assert "<h1>Early tracker</h1>" in html and "being built" in html and "Choose some" in html


def test_the_page_lists_yours_first_highlighted_then_the_rest_with_tags_and_counts(client, market):
    sign_in(client)
    uid = db.get_or_create_user("a@x.com")["id"]
    db.set_subscriptions(uid, {"SUNPHARMA.NS": 3.0})
    bid = db.create_bucket(uid, "Dips", limit=10)
    db.add_bucket_items(bid, [("TCS.NS", 100.0)], limit=25)
    html = tracker_page(client)
    assert 'aria-current="true"><i class="dot dot-up"></i>Rising' in html and 'aria-current="true">1W</a>' in html
    for short in ("1W", "2W", "3W", "1M", "2M", "3M", "6M", "Custom"):
        assert f">{short}</a>" in html
    yours = html.split('class="tr-sec tr-yours"')[1].split("</section>")[0]
    rest = html.split('aria-labelledby="tr-rest-h"')[1].split("</section>")[0]
    assert "Sun Pharma" in yours and "Tata Consultancy" in yours and "Watchlist" in yours and "Bucket" in yours
    assert "Tata Consultancy" not in rest and "Sun Pharma" not in rest and "NVIDIA" in rest and "Apple" in rest
    assert re.search(r'<span>Mega</span><b>2</b>', html) and re.search(r'<span>India</span><b>3</b>', html) and re.search(r'<span>Only my stocks</span><b>2</b>', html)
    assert re.search(r"<span>IT services \(India\)</span><b>1</b>", html)
    assert "<b>7</b>" not in html and "<b>5</b> stocks rose over 1 week" in html and "<b>2</b> yours" in html


def test_choosing_tags_filters_the_lists_and_the_links_toggle_them(client, market):
    sign_in(client)
    html = tracker_page(client, "?size=mega&mk=US")
    assert "Apple" in html and "NVIDIA" not in html and "HDFC" not in html
    assert 'aria-checked="true" data-tr href="/movers/tracker?mk=US"' in html                      # the size tag is on; its link drops it and keeps the market
    assert "Clear 2 tags" in html
    themed = tracker_page(client, "?th=it&th=banks")
    assert "Tata Consultancy" in themed and "HDFC Bank" in themed and "Sun Pharma" not in themed
    theme_row = themed.split('aria-label="Theme"')[1].split("</div>")[0]
    assert 'aria-checked="true" data-tr href="/movers/tracker?th=banks"' in theme_row                   # the IT tag is on; its link leaves only banks


def test_falling_period_custom_search_and_sort(client, market):
    sign_in(client)
    down = tracker_page(client, "?dir=down&p=3m")
    assert 'aria-current="true"><i class="dot dot-down"></i>Falling' in down and "fell over 3 months" in down and "Reliance" in down and "Infosys" in down and "Tata Consultancy" not in down
    custom = tracker_page(client, "?p=custom&cn=2&cu=weeks")
    assert "over 2 weeks" in custom and 'name="cn"' in custom and 'value="2"' in custom and "tr-custom" in custom
    assert "tr-custom" not in tracker_page(client)
    found = tracker_page(client, "?q=infos&dir=down")
    assert "Infosys" in found and "Reliance" not in found
    az = tracker_page(client, "?sort=az")
    assert az.index("Apple") < az.index("HDFC Bank") < az.index("NVIDIA") and "A to Z" in az


def test_show_more_reveals_twenty_at_a_time_and_empty_results_say_so(client):
    sign_in(client)
    db.init_db()
    pool = [i["symbol"] for i in catalog.ITEMS if i["type"] == "stock" and i["group"] == "India"][:45]
    db.save_screen([stock(s, 1.0 + i * 0.1) for i, s in enumerate(pool)])
    html = tracker_page(client)
    assert html.count('class="tr-row') == 20 and "Show 20 more" in html and "(25 left)" in html
    assert tracker_page(client, "?lim=40").count('class="tr-row') == 40
    assert "No stocks match" in tracker_page(client, "?q=zzzzzz")
    assert "None of your" not in tracker_page(client)


def test_why_works_for_any_listed_stock_and_titles_the_period(client, market, monkeypatch):
    c = tracker.load()["TCS.NS"]["closes"]
    m = tracker.synth_mover("TCS.NS", 63, c)
    assert m["kind"] == "up" and m["label"] == "3 months" and movers.title(m) == "Up over 3 months"
    assert "Over 3 months: Up over 3 months" in movers.facts("TCS.NS", m, [])
    assert tracker.synth_mover("NOPE", 5, c) is None and tracker.synth_mover("TCS.NS", 9999, c) is None
    sign_in(client)
    html = tracker_page(client)
    monkeypatch.setattr(config, "ANTHROPIC_API_KEY", "test-key-not-real")
    html = tracker_page(client)
    assert 'data-why="NVDA" data-n="5"' in html and "left today" in html


def test_the_cache_reloads_after_every_new_nightly_save(client, market, monkeypatch):
    monkeypatch.setattr(tracker, "CHECK_EVERY", 0.0)                                       # normally it looks for news every two minutes
    assert "TCS.NS" in tracker.load()
    db.save_screen([stock("INFY.NS", 2.0)])
    assert "TCS.NS" not in tracker.load() and "INFY.NS" in tracker.load()


def test_the_scripts_and_styles_for_the_tracker_exist(client):
    root = __import__("pathlib").Path(__file__).parent.parent / "buydips"
    js = (root / "static/tracker.js").read_text()
    assert "replaceState" in js and "data-tr" in js and "DOMParser" in js and "/movers/tracker" in js
    sign_in(client)
    html = tracker_page(client)
    assert "tracker.js" in html and "movers.js" in html and 'id="tr-top"' in html and 'id="tr-rest"' in html and "data-tr-search" in html


def test_chosen_theme_tags_move_to_the_front_of_their_row_so_they_are_never_off_screen(client, market):
    sign_in(client)
    row = tracker_page(client, "?th=realty&th=metals").split('aria-label="Theme"')[1].split("</div>")[0]
    labels = re.findall(r"<span>([^<]+)</span><b>", row)
    assert labels[:2] == ["Real estate", "Metals &amp; mining"] and len(labels) == 7                       # the first seven show; the rest sit under "more themes"
    assert tracker_page(client).split('aria-label="Theme"')[1].split("</div>")[0].count('aria-checked="true"') == 0


def test_a_split_or_demerger_cannot_fake_a_move(market):
    split = array("f", [100.0] * 200 + [50.0] * 60)                           # one day at -50% (a 2:1 split) inside the window
    cache = {**market, "TCS.NS": {"market": "India", "liq": 1e9, "closes": split}}
    assert "TCS.NS" not in names(build(cache, direction="down", n=126)["rest"])           # not ranked among the market
    assert "TCS.NS" in names(build(cache, direction="down", n=126, watch={"TCS.NS"}, own_closes={"TCS.NS": split})["yours"])   # yours still shows
    mine = build(cache, direction="down", n=126, watch={"TCS.NS"}, own_closes={"TCS.NS": split})["yours"][0]
    assert mine["jump"] is True
    assert tracker.biggest_day(split, 126) == pytest.approx(0.5) and tracker.biggest_day(split, 5) == 0.0


def test_unknown_size_is_its_own_tag_and_never_called_small(client, market):
    sign_in(client)
    html = tracker_page(client)
    assert re.search(r"<span>Size unknown</span><b>1</b>", html) and re.search(r"<span>Small</span><b>0</b>", html)
    only_unknown = tracker_page(client, "?size=unknown")
    assert "NVIDIA" in only_unknown and "Apple" not in only_unknown and "Small company" not in only_unknown


def test_search_ignores_the_exchange_ending_unless_a_dot_is_typed(market):
    assert tracker.search_hit("ns", "Zeta Ltd", "ZETA.NS") is False and tracker.search_hit("zeta", "Zeta Ltd", "ZETA.NS")        # the ending alone matches nothing
    assert tracker.search_hit("zeta.ns", "Zeta Ltd", "ZETA.NS")
    assert names(build(market, q="tcs")["rest"]) == ["TCS.NS"] and names(build(market, q="tcs.ns")["rest"]) == ["TCS.NS"]


def test_page_is_private_and_extra_tags_and_notes_are_there(client, market):
    sign_in(client)
    r = client.get("/movers/tracker")
    html = r.get_data(as_text=True)
    assert r.headers["Cache-Control"] == "private, no-store" and 'id="tr-live"' in html and 'aria-live="polite"' in html
    assert "more themes" in html and "<span class=\"tr-cap\">Yours</span>" in html and "latest prices" in html


def test_first_visit_guide_matches_the_buttons_on_the_page(client, market, monkeypatch):
    sign_in(client)
    off = tracker_page(client)
    guide = off.split('id="tr-intro"')[1].split("</section>")[0]
    assert "How to read this page" in guide and "data-intro-close" in guide and "advice to buy or sell" in guide
    assert "tm-why" not in guide and "Why?</b>" not in guide and 'n n5">4<' in guide.replace(" ", "").replace('n5">4<', 'n5">4<') or 'class="n n5">4</em>' in guide
    assert 'data-intro-open' in off and "share" not in guide.lower()
    monkeypatch.setattr(config, "ANTHROPIC_API_KEY", "test-key-not-real")
    on = tracker_page(client).split('id="tr-intro"')[1].split("</section>")[0]
    assert "tm-why" in on and "<b>Why?</b>" in on and 'class="n n5">5</em>' in on
    js = (__import__("pathlib").Path(__file__).parent.parent / "buydips/static/tracker.js").read_text()
    assert "buydips.trackerGuide" in js and "localStorage" in js


# ---------------------------------------------------------------- 1D and Today

def test_one_day_ranks_every_stock_by_the_last_close_against_the_one_before(market):
    assert [p[0] for p in tracker.PERIODS][:3] == ["today", "1d", "1w"] and tracker.parse_period({"p": "1d"})["n"] == 1
    res = build(market, n=1)
    got = {r["symbol"]: r["ret"] for r in res["rest"]}
    assert set(got) == {"TCS.NS", "HDFCBANK.NS", "SUNPHARMA.NS", "AAPL", "NVDA"}                    # the risers: all of them, from stored closes
    c = [float(x) for x in market["TCS.NS"]["closes"]]
    assert got["TCS.NS"] == pytest.approx(tracker.change(c, 1))


def test_today_uses_live_prices_from_todays_session_and_leaves_out_the_rest(market):
    q = lambda price, prev, session="2026-12-04": {"price": price, "prev_close": prev, "session": session}        # noqa: E731
    quotes = {"TCS.NS": q(110.0, 100.0), "INFY.NS": q(95.0, 100.0), "HDFCBANK.NS": q(105.0, 100.0, "2026-12-03"), "AAPL": q(190.0, 200.0, "2026-12-03")}
    up = build(market, quotes=quotes, n=1)
    assert names(up["rest"]) == ["TCS.NS"] and up["rest"][0]["ret"] == pytest.approx(10.0)         # HDFC's price is from an older session, NVDA has none
    down = build(market, quotes=quotes, n=1, direction="down")
    assert names(down["rest"]) == ["INFY.NS", "AAPL"]                  # each market counts its own newest session: AAPL's 3 Dec is the latest US price we hold
    mine = build(market, quotes=quotes, n=1, watch={"TCS.NS"}, own_closes={"TCS.NS": [100.0] * 30})
    assert names(mine["yours"]) == ["TCS.NS"] and mine["rest"] == []


def test_the_today_page_says_what_it_covers_and_lists_followed_stocks(client, market):
    from buydips.data import Quote
    sign_in(client)
    uid = db.get_or_create_user("a@x.com")["id"]
    db.set_subscriptions(uid, {"TCS.NS": 3.0})
    today = "2026-12-04"
    db.save_quotes([Quote("TCS.NS", 110.0, 100.0, 10.0, today), Quote("HDFCBANK.NS", 104.0, 100.0, 4.0, today)])
    html = client.get("/movers/tracker?p=today").get_data(as_text=True)
    assert "Today shows stocks that have a live price" in html and "+10.0%" in html and "+4.0%" in html and "HDFC" in html
    assert 'aria-current="true">Today<' in html and ">1D<" in html
    assert "Today shows stocks that have a live price" not in client.get("/movers/tracker?p=1d").get_data(as_text=True)
