"""The weekly scan (early movers and early dips over 1, 2 and 3 weeks), the free news check, AI only where it earns its place,
the Movers dashboard as the landing page, and the weekly and dip-alert emails."""
from pathlib import Path
import json
import re
from html import unescape
from datetime import date, datetime, timedelta, timezone

import pytest

from buydips import briefs, catalog, config, db, emails, movers, web
from buydips.checker import run_check
from tests.test_briefs import CITED, URLS, good
from tests.test_checker import FakeProvider, IN_OPEN, Outbox, q, user
from tests.test_web import client, csrf, sign_in  # noqa: F401  (client is a fixture)

FRIDAY = date(2026, 11, 27)
SATURDAY = date(2026, 11, 28)


@pytest.fixture(autouse=True)
def pinned_today(monkeypatch):
    """The sample prices end on a fixed Friday, so the page works out "today" as that weekend; otherwise they go stale as real time passes."""
    from buydips import movers as _movers
    real = _movers.live_results
    monkeypatch.setattr(_movers, "live_results", lambda perf, symbols, today=None: real(perf, symbols, today or SATURDAY))


def series(a1, a2, a3, base=100.0, vol=1_000_000.0, end=FRIDAY, days=300):
    """Daily rows ending on `end` (a Friday): flat at `base`, then weekly closes a3 (two weeks before the latest week), a2, a1."""
    c3 = base
    c2 = c3 * (1 + a3 / 100)
    c1 = c2 * (1 + a2 / 100)
    c0 = c1 * (1 + a1 / 100)
    rows = []
    d = end - timedelta(days=days)
    while d <= end:
        if d.weekday() < 5:
            weeks_back = (end - d).days // 7
            close = {0: c0, 1: c1, 2: c2}.get(weeks_back, c3)
            rows.append((d.isoformat(), close, vol))
        d += timedelta(days=1)
    return rows


def kind_tier(rows, market="India", today=SATURDAY):
    m = movers.classify(rows, market, today)
    return (m["kind"], m["tier"]) if m else None


# ---------------------------------------------------------------- the arithmetic: 1, 2 and 3 weeks

@pytest.mark.parametrize("a1,a2,a3,expected", [
    (3, 3, 3, ("up", 3)),            # three weeks in a row
    (4, 3, 0, ("up", 2)),            # two weeks in a row
    (12, 0, 0, ("up", 1)),           # one big week
    (0.5, 0.5, 0.5, None),           # too small to matter
    (3, 3, -4, ("up", 2)),           # the third week was down, so the run is two weeks
    (-5, -5, -4, ("down", 3)),
    (-6, -5, 0, ("down", 2)),
    (-12, 0, 0, ("down", 1)),
    (-0.5, 0, 0, None),
    (5, -5, 5, None),                # up, down, up: not a run
])
def test_movers_and_dips_are_found_over_one_two_and_three_weeks(a1, a2, a3, expected):
    assert kind_tier(series(a1, a2, a3)) == expected


def test_the_longest_run_wins_so_a_stock_appears_once():
    m = movers.classify(series(4, 4, 4), "India", SATURDAY)
    assert (m["kind"], m["tier"]) == ("up", 3) and m["move"] == pytest.approx(12.49, abs=0.05)
    assert m["w1"] == pytest.approx(4, abs=0.01) and m["w2"] == pytest.approx(4, abs=0.01) and m["w3"] == pytest.approx(4, abs=0.01)


def test_a_severe_fall_and_an_extended_run_are_marked_and_ranked():
    sev = movers.classify(series(-10, -8, -5), "India", SATURDAY)
    assert sev["kind"] == "down" and sev["severe"] and sev["dd52"] < -20
    plain = movers.classify(series(-5, -5, -4), "India", SATURDAY)
    assert not plain["severe"] and sev["score"] > plain["score"]
    ext = movers.classify(series(20, 15, 10), "India", SATURDAY)
    assert ext["extended"] and ext["kind"] == "up"
    calm = movers.classify(series(3, 3, 3), "India", SATURDAY)
    assert not calm["extended"]
    assert movers.describe(ext).startswith("Up 3 weeks running (+") and "above its recent average" in movers.describe(ext)
    assert "52-week high" in movers.describe(sev) and movers.describe(plain) == "Down 3 weeks running (-13.4%)"


def test_thin_stale_penny_and_short_histories_are_skipped():
    assert movers.classify(series(4, 4, 4, vol=100), "India", SATURDAY) is None             # barely traded
    assert movers.classify(series(4, 4, 4), "India", SATURDAY + timedelta(days=9)) is None    # last price too old
    assert movers.classify(series(4, 4, 4, base=2.0), "India", SATURDAY) is None             # a penny price
    assert movers.classify(series(4, 4, 4, days=30), "India", SATURDAY) is None              # too little history
    assert movers.classify(series(4, 4, 4, vol=None), "India", SATURDAY) is None             # no volume to judge liquidity by
    assert kind_tier(series(4, 4, 4, vol=5_000), "US") is None and kind_tier(series(4, 4, 4, vol=200_000), "US") == ("up", 3)


# ---------------------------------------------------------------- fetching everything

def test_a_throttled_batch_is_asked_for_again_smaller_and_a_thin_scan_is_never_saved():
    calls, sleeps = [], []
    def download(batch):
        calls.append(len(batch))
        return {s: series(4, 4, 4) for s in batch if not (len(batch) > 20 and s.endswith("0.NS"))}   # big batches lose some
    symbols = [f"S{i}.NS" for i in range(100)]
    got = movers.fetch_all(symbols, download, sleeps.append)
    assert len(got) == 100 and max(calls[:2]) == 50 and calls[2] == 10 and sleeps[0] == 5
    with pytest.raises(RuntimeError, match="not saving a partial scan"):
        movers.scan(["RELIANCE.NS", "TCS.NS", "INFY.NS"], SATURDAY, lambda b: {"TCS.NS": series(4, 4, 4)}, lambda s: None)


def test_a_scan_returns_only_flagged_stocks_with_counts():
    data = {"RELIANCE.NS": series(4, 4, 4), "TCS.NS": series(-5, -5, -4), "INFY.NS": series(0, 0, 0)}
    results, stats = movers.scan(list(data), SATURDAY, lambda b: {s: data[s] for s in b}, lambda s: None)
    assert {r["symbol"]: (r["kind"], r["tier"]) for r in results} == {"RELIANCE.NS": ("up", 3), "TCS.NS": ("down", 3)}
    assert stats == {"symbols": 3, "loaded": 3, "up": 1, "down": 1, "months_up": 0, "months_down": 0, "woke": 0}


# ---------------------------------------------------------------- the free news check and AI only when it is earned

class NewsProvider:
    def __init__(self, titles=()):
        self.titles, self.asked = list(titles), []

    def news(self, sym, days=7):
        self.asked.append(sym)
        return [(t, 0) for t in self.titles]


SMALL = {"kind": "up", "tier": 3, "w1": 3.0, "w2": 3.0, "w3": 3.0, "move": 9.3, "dd52": -1.0, "score": 9.3, "price": 100.0, "extended": False, "severe": False}


def test_the_news_check_looks_for_material_words_and_a_huge_move_passes_alone():
    assert movers.news_hits(["Reliance Q2 profit rises", "Stock market today", "SEBI orders probe into firm", None]) == \
        ["Reliance Q2 profit rises", "SEBI orders probe into firm"]
    ok, hits = movers.has_news(NewsProvider(["Reliance wins order worth 500 crore", "Weather today"]), "RELIANCE.NS", SMALL)
    assert ok and hits == ["Reliance wins order worth 500 crore"]
    assert movers.has_news(NewsProvider(["Weather today"]), "RELIANCE.NS", SMALL) == (False, [])
    assert movers.has_news(NewsProvider([]), "RELIANCE.NS", {**SMALL, "move": 31.0})[0]            # unexplained huge move
    assert movers.has_news(NewsProvider([]), "RELIANCE.NS", {**SMALL, "severe": True})[0]
    assert movers.has_news(object(), "RELIANCE.NS", SMALL) == (False, [])                          # a provider with no news support


@pytest.fixture
def ai(monkeypatch):
    monkeypatch.setattr(config, "ANTHROPIC_API_KEY", "test-key-not-real")
    calls = []
    def ask(facts, system=briefs.SYSTEM):
        calls.append((facts, system))
        return json.dumps(good(headline="Reliance posts quarterly profit of 18540 crore")), URLS, CITED
    monkeypatch.setattr(briefs, "ask", ask)
    return calls


def test_no_headline_means_no_ai_and_the_answer_is_saved_so_nobody_asks_again(ai):
    p = NewsProvider(["Weather today"])
    r = movers.explain(p, "RELIANCE.NS", SMALL, "2026-11-28")
    assert r["state"] == "nothing" and ai == [] and db.get_brief("RELIANCE.NS", "2026-11-28")["body"] == {"checked": "no_news"}
    movers.explain(p, "RELIANCE.NS", SMALL, "2026-11-28")
    assert len(p.asked) == 1                                                  # not even the free check ran twice


def test_a_material_headline_uses_ai_once_and_the_answer_is_shared(ai):
    p = NewsProvider(["Reliance Q2 profit rises"])
    r = movers.explain(p, "RELIANCE.NS", SMALL, "2026-11-28")
    assert r["state"] == "ready" and r["brief"]["headline"].startswith("Reliance posts") and len(ai) == 1
    assert "last 7 days" in ai[0][1] and "last 3 days" not in ai[0][1]        # the weekly prompt, not the daily one
    assert "Reliance Q2 profit rises" in ai[0][0] and "Up 3 weeks running" in ai[0][0] and "@" not in ai[0][0]
    again = movers.explain(p, "RELIANCE.NS", SMALL, "2026-11-28")
    assert again["state"] == "ready" and len(ai) == 1
    body = db.get_brief("RELIANCE.NS", "2026-11-28")["body"]
    assert body["points"] and body["signals"][0]["text"].startswith("Up 3 weeks")


def test_a_failed_request_saves_nothing_so_it_can_be_tried_again_and_a_weak_answer_is_not_shown(ai, monkeypatch):
    p = NewsProvider(["Reliance Q2 profit rises"])
    monkeypatch.setattr(briefs, "ask", lambda f, s=briefs.SYSTEM: None)
    assert movers.explain(p, "RELIANCE.NS", SMALL, "2026-11-28")["state"] == "failed"
    assert db.get_brief("RELIANCE.NS", "2026-11-28") is None
    monkeypatch.setattr(briefs, "ask", lambda f, s=briefs.SYSTEM: (json.dumps(good(material=2)), URLS, CITED))
    r = movers.explain(p, "RELIANCE.NS", SMALL, "2026-11-28")
    assert r["state"] == "nothing" and not db.get_brief("RELIANCE.NS", "2026-11-28")["worthy"]


def flagged_set(n_up_others=30, n_down_others=30):
    """Followed stocks plus many others, all with news so the only limit is the cap."""
    syms = [i["symbol"] for i in catalog.ITEMS if i["type"] == "stock" and i["group"] == "India"][:80]
    rows = []
    for k, s in enumerate(syms):
        kind = "up" if k % 2 == 0 else "down"
        rows.append({**SMALL, "symbol": s, "kind": kind, "move": 9.0 + k / 10, "score": 9.0 + k / 10})
    return rows


def test_followed_stocks_are_explained_automatically_and_others_only_up_to_the_weekly_cap(ai, monkeypatch):
    rows = flagged_set()
    followed = {rows[0]["symbol"], rows[1]["symbol"], rows[5]["symbol"]}
    monkeypatch.setattr(config, "MOVERS_AI_OTHERS_PER_KIND", 4)
    p = NewsProvider(["Company wins order"])
    out = movers.research_update(p, rows, followed, "2026-11-28")
    assert out["followed"] == 3 and out["others"] == 8 and out["asked"] == 11 and len(ai) == 11
    done = {r["symbol"] for r in rows if db.get_brief(r["symbol"], "2026-11-28")}
    assert followed <= done and len(done) == 11
    others_up = sorted((r for r in rows if r["kind"] == "up" and r["symbol"] not in followed), key=lambda r: -r["score"])[:4]
    assert {r["symbol"] for r in others_up} <= done                           # the biggest movers nobody follows, not random ones


def test_the_weekly_run_costs_nothing_when_there_is_no_news_and_stops_after_repeated_failures(ai, monkeypatch):
    rows = flagged_set()
    out = movers.research_update(NewsProvider(["Weather today"]), [{**r, "move": 9.0, "severe": False} for r in rows], {rows[0]["symbol"]}, "2026-11-28")
    assert ai == [] and out["asked"] > 0 and out["nothing"] == out["asked"]
    monkeypatch.setattr(briefs, "ask", lambda f, s=briefs.SYSTEM: None)
    out = movers.research_update(NewsProvider(["Company wins order"]), rows, {r["symbol"] for r in rows[:10]}, "2026-11-29")
    assert out["failed"] == config.BRIEF_MAX_FAILURES and out["ready"] == 0


# ---------------------------------------------------------------- storage

def result(sym, kind="up", tier=3, score=9.0):
    return {**SMALL, "symbol": sym, "kind": kind, "tier": tier, "score": score}


def test_a_scan_replaces_its_own_day_and_old_scans_are_dropped():
    db.save_movers("2026-09-05", [result("TCS.NS")])
    db.save_movers("2026-11-28", [result("TCS.NS"), result("INFY.NS", "down")])
    db.save_movers("2026-11-28", [result("INFY.NS", "down"), result("RELIANCE.NS", score=12.0)])
    assert db.latest_movers_day() == "2026-11-28"
    assert [r["symbol"] for r in db.movers_on("2026-11-28")] == ["RELIANCE.NS", "INFY.NS"]          # best score first, TCS replaced
    assert db.movers_on("2026-09-05") == []
    assert set(db.movers_among(["INFY.NS", "TCS.NS"], "2026-11-28")) == {"INFY.NS"}
    assert db.mover_for("INFY.NS", "2026-11-28")["kind"] == "down" and db.mover_for("TCS.NS", "2026-11-28") is None


def test_the_two_daily_allowances_are_counted_separately():
    u = db.get_or_create_user("a@x.com")["id"]
    assert [db.claim_read(u, 1, 10, "photo"), db.claim_read(u, 1, 10, "photo")] == ["ok", "user"]
    assert db.claim_read(u, 1, 10, "why") == "ok" and db.claim_read(u, 1, 10, "why") == "user"
    db.refund_read(u, "why")
    assert db.claim_read(u, 1, 10, "why") == "ok"                                                  # a refund gives back a "why", not a photo
    assert db.claim_read(u, 5, 1, "photo") == "site"


def test_what_a_person_follows_includes_watchlist_and_buckets():
    a = user("a@x.com", {"TCS.NS": 3.0})
    bid = db.create_bucket(a["id"], "Banks")
    db.add_bucket_items(bid, [("INFY.NS", 100.0)])
    user("b@x.com", {"RELIANCE.NS": 3.0})
    assert db.followed_symbols(a["id"]) == {"TCS.NS", "INFY.NS"}
    assert db.followed_symbols() == {"TCS.NS", "INFY.NS", "RELIANCE.NS"}


def test_layout_puts_what_you_follow_first_in_full_and_caps_the_rest():
    rows = [result(f"S{i}.NS", tier=3, score=100 - i) for i in range(70)] + [result("MINE.NS", tier=2, score=1.0), result("DIP.NS", "down")]
    lay = movers.layout(rows, {"MINE.NS", "S60.NS"}, "up")
    assert [r["symbol"] for r in lay["mine"][3]] == ["S60.NS"] and [r["symbol"] for r in lay["mine"][2]] == ["MINE.NS"]    # followed ones are low scorers but listed
    shown, more, total = lay["others"][3]
    assert len(shown) == 15 and len(more) == 45 and total == 69 and shown[0]["symbol"] == "S0.NS"
    assert lay["n_mine"] == 2 and lay["n_others"] == 69 and movers.layout(rows, set(), "down")["n_others"] == 1


# ---------------------------------------------------------------- the dashboard

_RECENT = (__import__("datetime").date.today() - __import__("datetime").timedelta(days=1)).isoformat()      # a saved answer is only shown for a few days, so tests must not hard-code a date


def scan_saved(followed_symbol="TCS.NS"):
    db.save_movers("2026-11-28", [result(followed_symbol, score=5.0), result("INFY.NS", score=20.0),
                                  result("RELIANCE.NS", "down", 2, 11.0)])


def test_the_dashboard_needs_sign_in_and_explains_when_no_scan_has_run(client):
    assert client.get("/movers/streaks").status_code == 302
    sign_in(client)
    html = client.get("/movers/streaks").get_data(as_text=True)
    assert "first list of movers arrives soon" in html and "mv-bar" not in html and "scan" not in html.lower().replace("scanner", "")


def test_the_dashboard_lists_the_watchlist_before_everything_else_with_1_2_and_3_week_groups(client, monkeypatch):
    monkeypatch.setattr(config, "ANTHROPIC_API_KEY", "test-key-not-real")
    sign_in(client)
    uid = db.get_or_create_user("a@x.com")["id"]
    db.set_subscriptions(uid, {"TCS.NS": 3.0, "RELIANCE.NS": 3.0})
    scan_saved()
    up = client.get("/movers/streaks").get_data(as_text=True)
    lists = up.split('id="mine"')[1]                                                          # below the summary: the lists themselves
    assert lists.index("Tata Consultancy") < lists.index("Other stocks in the market") < lists.index("Infosys")
    assert "Went up 3 weeks in a row" in up and "Reliance Industries" not in lists                      # the dip is on the Falling side
    down = client.get("/movers/streaks?dir=down").get_data(as_text=True)
    cards = down.split('id="mine"')[1]
    assert "Reliance Industries" in cards.split("Other stocks in the market")[0] and "Went down 2 weeks in a row" in down and "Tata Consultancy" not in cards
    assert 'data-why="TCS.NS"' in up
    assert 'href="/movers/streaks?dir=down&amp;span=weeks"' in up and 'aria-current="true"' in up       # the switches are plain links


def test_a_saved_explanation_is_shown_and_a_checked_nothing_says_so(client, monkeypatch):
    sign_in(client)
    scan_saved()
    db.save_brief("INFY.NS", _RECENT, True, 8, "Infosys wins a large deal", {"points": [{"t": "Won a deal", "u": "https://economictimes.com/a", "d": "economictimes.com"}], "signals": []})
    db.save_brief("TCS.NS", _RECENT, False, 0, None, {"checked": "no_news"})
    html = client.get("/movers/streaks").get_data(as_text=True)
    assert "Infosys wins a large deal" in html and "Written by AI from the sources below" in html and 'data-why="INFY.NS"' not in html
    assert "found no important news behind this move" in html and 'data-why="TCS.NS"' not in html
    monkeypatch.setattr(config, "ANTHROPIC_API_KEY", "")
    assert "data-why" not in client.get("/movers/streaks").get_data(as_text=True)                    # no key: no buttons that cannot work


def post_why(client, sym, token=None):
    token = token or csrf(client, "/movers/streaks")
    return client.post("/movers/why", data={"csrf": token, "sym": sym})


def test_why_returns_a_saved_answer_without_asking_ai_or_using_the_allowance(client, ai):
    sign_in(client)
    scan_saved()
    db.save_brief("INFY.NS", _RECENT, True, 8, "Infosys wins a large deal", {"points": [], "signals": []})
    r = post_why(client, "INFY.NS")
    assert r.status_code == 200 and "Infosys wins a large deal" in r.get_json()["html"] and ai == []
    uid = db.get_or_create_user("a@x.com")["id"]
    assert db.claim_read(uid, 1, 10, "why") == "ok"                                              # nothing was used up


def test_why_runs_the_free_check_then_ai_only_for_material_news_and_saves_for_everyone(client, ai, monkeypatch):
    sign_in(client)
    scan_saved()
    monkeypatch.setattr(movers, "YahooProvider", lambda: NewsProvider(["Infosys wins order"]), raising=False)
    monkeypatch.setattr("buydips.web.YahooProvider", lambda: NewsProvider(["Infosys wins order"]))
    html = post_why(client, "INFY.NS").get_json()["html"]
    assert "Reliance posts quarterly profit" in html and len(ai) == 1
    sign_in(client, "b@x.com")
    assert "Reliance posts quarterly profit" in post_why(client, "INFY.NS").get_json()["html"] and len(ai) == 1   # shared: no second request


def test_why_with_no_headline_says_so_and_uses_no_ai(client, ai, monkeypatch):
    sign_in(client)
    scan_saved()
    monkeypatch.setattr("buydips.web.YahooProvider", lambda: NewsProvider(["Weather today"]))
    html = post_why(client, "INFY.NS").get_json()["html"]
    assert "no important news" in html and ai == []


def test_why_is_limited_per_person_refunds_failures_and_checks_everything(client, ai, monkeypatch):
    sign_in(client)
    scan_saved()
    monkeypatch.setattr(config, "WHY_PER_USER_DAILY", 2)
    monkeypatch.setattr("buydips.web.YahooProvider", lambda: NewsProvider(["Infosys wins order"]))
    db.save_movers("2026-11-28", [result(s) for s in ("INFY.NS", "TCS.NS", "RELIANCE.NS", "HDFCBANK.NS")])
    assert post_why(client, "TCS.NS").status_code == 200 and post_why(client, "INFY.NS").status_code == 200
    assert "used today's 2" in unescape(post_why(client, "RELIANCE.NS").get_json()["html"]) and len(ai) == 2
    assert post_why(client, "TCS.NS").status_code == 200                                         # already saved: still free
    assert post_why(client, "ZZZZ").status_code == 404 and post_why(client, "AAPL").status_code == 404   # not in this week's scan
    assert client.post("/movers/why", data={"sym": "INFY.NS"}).status_code in (400, 403)         # CSRF is required
    assert client.application.test_client().post("/movers/why", data={"sym": "INFY.NS"}).status_code == 401


def test_a_failed_why_gives_the_allowance_back_and_no_key_is_explained(client, monkeypatch):
    sign_in(client)
    scan_saved()
    monkeypatch.setattr(config, "ANTHROPIC_API_KEY", "")
    assert "aren't switched on" in unescape(post_why(client, "INFY.NS").get_json()["html"])
    monkeypatch.setattr(config, "ANTHROPIC_API_KEY", "test-key-not-real")
    monkeypatch.setattr(config, "WHY_PER_USER_DAILY", 1)
    monkeypatch.setattr(briefs, "ask", lambda f, s=briefs.SYSTEM: None)
    monkeypatch.setattr("buydips.web.YahooProvider", lambda: NewsProvider(["Infosys wins order"]))
    assert "couldn't reach the research service" in unescape(post_why(client, "INFY.NS").get_json()["html"])
    assert "couldn't reach the research service" in unescape(post_why(client, "INFY.NS").get_json()["html"])      # still allowed: the failure was refunded


# ---------------------------------------------------------------- landing page and navigation

def test_signed_in_people_land_on_movers_unless_they_follow_nothing(client):
    sign_in(client)
    assert client.get("/").headers["Location"].endswith("/watchlist")                 # nothing followed yet: choose first
    uid = db.get_or_create_user("a@x.com")["id"]
    db.set_subscriptions(uid, {"TCS.NS": 3.0})
    assert client.get("/").headers["Location"].endswith("/movers")
    sign_in(client, "b@x.com")
    assert client.get("/").headers["Location"].endswith("/watchlist")
    uid = db.get_or_create_user("b@x.com")["id"]
    bid = db.create_bucket(uid, "Banks")
    db.add_bucket_items(bid, [("INFY.NS", 100.0)])
    assert client.get("/").headers["Location"].endswith("/movers")                    # a bucket counts as following


def test_movers_is_the_first_tab_then_watchlist_then_buckets(client):
    sign_in(client)
    html = client.get("/movers/streaks").get_data(as_text=True)
    head = html.split("</header>")[0]
    assert head.index('href="/movers"') < head.index('href="/watchlist"') < head.index('href="/buckets"')
    bar = html.split('<nav class="tabbar"')[1].split("</nav>")[0]
    assert bar.index('href="/movers"') < bar.index('href="/watchlist"') < bar.index('href="/buckets"') and 'aria-current="page"' in bar.split('href="/watchlist"')[0]


# ---------------------------------------------------------------- emails: fewer, merged

def test_a_dip_alert_says_when_the_same_stock_was_also_flagged_this_week_in_the_same_email():
    user("a@x.com", {"RELIANCE.NS": 3.0, "TCS.NS": 3.0})
    db.save_movers(IN_OPEN.date().isoformat(), [result("RELIANCE.NS", "down", 3, 10.0)])
    out = Outbox()
    run_check(FakeProvider({"RELIANCE.NS": q("RELIANCE.NS", -4.0), "TCS.NS": q("TCS.NS", -4.0)}), out, IN_OPEN)
    assert len(out.sent) == 1                                                        # both dips are still one email
    assert "This week: Down 3 weeks running" in out.sent[0][2] and out.sent[0][2].count("This week:") == 1
    assert "Down 3 weeks running" in out.html


def test_an_old_scan_or_an_upward_one_is_not_mentioned_in_a_dip_alert():
    user("a@x.com", {"RELIANCE.NS": 3.0, "TCS.NS": 3.0})
    db.save_movers("2026-10-01", [result("RELIANCE.NS", "down", 3, 10.0)])              # seven weeks old
    out = Outbox()
    run_check(FakeProvider({"RELIANCE.NS": q("RELIANCE.NS", -4.0)}), out, IN_OPEN)
    assert "This week:" not in out.sent[0][2]
    db.save_movers(IN_OPEN.date().isoformat(), [result("TCS.NS", "up", 3, 10.0)])
    out = Outbox()
    run_check(FakeProvider({"TCS.NS": q("TCS.NS", -5.0, "2026-11-20")}), out, IN_OPEN + timedelta(hours=1))
    assert len(out.sent) == 1 and "This week:" not in out.sent[0][2]


def opted_in(email, subs):
    u = user(email, subs)
    db.set_brief_email(u["id"], True)
    return u


def test_one_weekly_email_per_opted_in_person_with_only_their_flagged_stocks_and_nothing_to_others():
    opted_in("a@x.com", {"TCS.NS": 3.0, "RELIANCE.NS": 3.0, "HDFCBANK.NS": 3.0})
    opted_in("b@x.com", {"HDFCBANK.NS": 3.0})                                          # follows nothing that was flagged
    user("c@x.com", {"TCS.NS": 3.0})                                                   # not opted in
    scan_saved()
    db.save_brief("TCS.NS", "2026-11-28", True, 8, "TCS wins a large deal", {"points": [{"t": "Won a deal", "u": "https://economictimes.com/a", "d": "economictimes.com"}], "signals": []})
    out = Outbox()
    assert movers.send_weekly_emails(out, "2026-11-28") == 1
    to, subject, body, unsub = out.sent[0]
    assert to == "a@x.com" and "moving up" in subject and "falling" in subject
    assert body.index("MOVING UP") < body.index("FALLING") and "Tata Consultancy" in body and "Reliance Industries" in body
    assert "Infosys" not in body and "TCS wins a large deal" in body and "Written by AI" not in body or "news is written by AI" in body
    assert "not investment advice" in body and "/movers" in body and unsub
    assert "Tata Consultancy" in out.html and "TCS wins a large deal" in out.html
    assert movers.send_weekly_emails(out, "2026-11-28") == 0 and len(out.sent) == 1     # never twice for the same week
    assert movers.send_weekly_emails(out, "2026-12-05") == 0                             # a week with nothing flagged for them sends nothing


def test_a_failed_weekly_email_is_retried_next_run():
    opted_in("a@x.com", {"TCS.NS": 3.0})
    scan_saved()
    bad = Outbox(ok=False)
    assert movers.send_weekly_emails(bad, "2026-11-28") == 0
    good_box = Outbox()
    assert movers.send_weekly_emails(good_box, "2026-11-28") == 1


def test_a_single_stock_week_has_a_plain_subject():
    s, body, html = emails.weekly([{"name": "Infosys", "symbol": "INFY.NS", "kind": "up", "line": "Up 3 weeks running (+9.3%)",
                                    "url": "https://x/movers", "headline": None, "points": []}], "28 Nov", "https://x/u")
    assert s == "buyDips week: Infosys is moving" and "Infosys" in html


# ---------------------------------------------------------------- the whole weekly run

def test_the_weekly_run_scans_saves_researches_followed_stocks_and_emails(ai):
    opted_in("a@x.com", {"TCS.NS": 3.0})
    data = {s["symbol"]: series(0, 0, 0) for s in catalog.ITEMS if s["type"] == "stock"}
    data["TCS.NS"] = series(4, 4, 4)
    data["INFY.NS"] = series(-5, -5, -4)
    out = Outbox()
    res = movers.run_update(NewsProvider(["TCS wins order"]), out, SATURDAY, lambda b: {s: data[s] for s in b if s in data}, lambda s: None, send_emails=True)
    assert res["day"] == "2026-11-28" and res["up"] == 1 and res["down"] == 1 and res["emails"] == 1
    assert res["research"]["followed"] == 1 and res["research"]["others"] == 1 and len(ai) == 2
    assert {r["symbol"] for r in db.movers_on("2026-11-28")} == {"TCS.NS", "INFY.NS"}
    assert out.sent[0][0] == "a@x.com"


def test_without_an_ai_key_the_scan_and_emails_still_work(monkeypatch):
    monkeypatch.setattr(config, "ANTHROPIC_API_KEY", "")
    opted_in("a@x.com", {"TCS.NS": 3.0})
    data = {"TCS.NS": series(4, 4, 4)}
    out = Outbox()
    res = movers.run_update(NewsProvider(), out, SATURDAY, lambda b: {s: data.get(s, series(0, 0, 0)) for s in b}, lambda s: None, send_emails=True)
    assert res["research"] == "no key" and res["emails"] == 1


def test_the_weekly_workflow_runs_on_saturday_with_the_secrets_it_needs():
    from pathlib import Path
    text = (Path(__file__).parent.parent / ".github/workflows/movers.yml").read_text()
    assert 'cron: "30 3 * * 6"' in text and 'cron: "30 22 * * 0-4"' in text and "python run_movers.py" in text and "ANTHROPIC_API_KEY" in text and "DATABASE_URL" in text
    assert "group: buydips" in text                                                       # never overlaps the price checks


# ---------------------------------------------------------------- where the free headlines come from

def rss(*items):
    from email.utils import format_datetime
    from datetime import datetime, timezone
    body = "".join(f"<item><title>{t}</title><pubDate>{format_datetime(datetime.fromtimestamp(w, timezone.utc))}</pubDate></item>" for t, w in items)
    return f'<?xml version="1.0"?><rss><channel>{body}</channel></rss>'.encode()


class Resp:
    def __init__(self, status=200, content=b""):
        self.status_code, self.content = status, content

    def raise_for_status(self):
        if self.status_code >= 400:
            raise RuntimeError(f"HTTP {self.status_code}")


@pytest.fixture
def web_news(monkeypatch):
    import time as _t
    from buydips.data import YahooProvider
    monkeypatch.setattr(YahooProvider, "NEWS_GAP", 0)
    monkeypatch.setattr("time.sleep", lambda s: None)
    return YahooProvider(), _t.time()


def test_headlines_come_from_google_news_filtered_to_this_company_and_this_week(web_news, monkeypatch):
    p, now = web_news
    feed = rss(("Reliance Industries posts record Q2 profit", now - 86400), ("Reliance, Adani Power among stocks with promoter changes", now - 2 * 86400),
               ("Some other company wins order", now - 86400), ("Reliance Industries old story", now - 20 * 86400))
    seen = []
    monkeypatch.setattr("requests.get", lambda url, **kw: seen.append(url) or Resp(200, feed))
    got = [t for t, _ in p.news("RELIANCE.NS")]
    assert got == ["Reliance Industries posts record Q2 profit", "Reliance, Adani Power among stocks with promoter changes"]
    assert "hl=en-IN" in seen[0] and "when%3A7d" in seen[0] and "Reliance%20Industries" in seen[0]
    p.news("AAPL")
    assert "hl=en-US" in seen[1]


def test_a_short_ticker_must_be_in_capitals_to_count(web_news, monkeypatch):
    p, now = web_news
    monkeypatch.setattr("requests.get", lambda url, **kw: Resp(200, rss(("TCS named India's most valuable brand", now - 3600), ("Ties between two firms tcs say", now - 3600))))
    assert [t for t, _ in p.news("TCS.NS")] == ["TCS named India's most valuable brand"]


def test_a_rate_limited_request_is_retried_once_and_a_failure_falls_back_to_yahoo(web_news, monkeypatch):
    p, now = web_news
    replies = [Resp(429), Resp(200, rss(("Infosys wins order from client", now - 3600)))]
    monkeypatch.setattr("requests.get", lambda url, **kw: replies.pop(0))
    assert [t for t, _ in p.news("INFY.NS")] == ["Infosys wins order from client"] and replies == []
    monkeypatch.setattr("requests.get", lambda url, **kw: Resp(429))
    monkeypatch.setattr(type(p), "_yahoo_news", lambda self, name, base, days: [("From Yahoo", 0)])
    assert p.news("INFY.NS") == [("From Yahoo", 0)]                                  # still 429 after the retry: use the fallback


# ---------------------------------------------------------------- months: steady climbers and the furthest fallers

def monthly(m1, m2, m3, base=100.0, vol=1_000_000.0, wiggle=0.0):
    """Daily rows (trading days only) ending 2026-11-27: flat at `base`, then month-end closes after m3, m2 and m1 percent moves, each month 21 days."""
    c3 = base
    c2 = c3 * (1 + m3 / 100)
    c1 = c2 * (1 + m2 / 100)
    c0 = c1 * (1 + m1 / 100)
    days = []
    d = FRIDAY - timedelta(days=500)
    while d <= FRIDAY:
        if d.weekday() < 5:
            days.append(d)
        d += timedelta(days=1)
    n = len(days)
    rows = []
    for i, d in enumerate(days):
        back = n - 1 - i                                # trading days before the last one
        close = c0 if back < 1 else c1 if back < 22 else c2 if back < 43 else c3
        if back == 5 and wiggle:                        # a sharp dip a week ago, to test the "steady" rule
            close *= (1 - wiggle / 100)
        rows.append((d.isoformat(), close, vol))
    return rows


def month_kind(rows, today=SATURDAY):
    m = movers.classify_months(rows, "India", today)
    return (m["kind"], m["tier"]) if m else None


@pytest.mark.parametrize("m1,m2,m3,expected", [
    (6, 6, 6, ("up", 3)),                 # three steady months
    (6, 6, -2, ("up", 2)),                # the third month broke the run
    (25, 0, 0, ("up", 1)),                # one big month
    (1, 1, 1, None),                      # too small
    (-8, -8, -8, ("down", 3)),            # three months down
    (-9, -8, 0, ("down", 2)),
    (-25, 0, 0, ("down", 1)),
    (-1, -1, -1, None),
    (8, -8, 8, None),                     # up, down, up: not steady
])
def test_steady_climbers_and_the_furthest_fallers_over_one_two_and_three_months(m1, m2, m3, expected):
    assert month_kind(monthly(m1, m2, m3)) == expected


def test_a_climb_that_gave_back_a_lot_on_the_way_is_not_called_steady():
    assert month_kind(monthly(6, 6, 6)) == ("up", 3)
    assert month_kind(monthly(6, 6, 6, wiggle=20)) != ("up", 3)                           # a 20% drop inside the last month spoils "steady"


def test_months_use_the_same_filters_for_thin_stale_and_short_histories():
    assert month_kind(monthly(6, 6, 6, vol=100)) is None
    assert month_kind(monthly(6, 6, 6), SATURDAY + timedelta(days=9)) is None
    assert movers.classify_months(monthly(6, 6, 6)[-40:], "India", SATURDAY) is None
    m = movers.classify_months(monthly(-15, -15, -15), "India", SATURDAY)
    assert m["severe"] and m["span"] == "months" and movers.title(m) == "Down 3 months running"
    assert movers.describe(m).endswith("a steep fall") and len(m["spark"]) == 14 and all(isinstance(x, float) for x in m["spark"])


def test_titles_are_plain_words():
    base = {"span": "weeks", "kind": "up", "tier": 3}
    assert movers.title(base) == "Up 3 weeks running" and movers.title({**base, "tier": 1}) == "Up sharply this week"
    assert movers.title({**base, "kind": "down", "span": "months", "tier": 2}) == "Down 2 months running"
    assert movers.title({**base, "span": "months", "tier": 1}) == "Up sharply this month"


def test_a_scan_keeps_a_stock_in_both_lists_and_stores_its_little_chart():
    rows = series(4, 4, 4)
    results, stats = movers.scan(["TCS.NS"], SATURDAY, lambda b: {"TCS.NS": rows}, lambda s: None)
    assert {(r["span"], r["tier"]) for r in results} >= {("weeks", 3)} and all(len(r["spark"]) == 14 for r in results)
    db.save_movers("2026-11-28", results)
    saved = db.mover_for("TCS.NS", "2026-11-28", "weeks")
    assert saved["spark"] == results[0]["spark"] and saved["span"] == "weeks"
    assert db.mover_for("TCS.NS", "2026-11-28", "months") is None or db.mover_for("TCS.NS", "2026-11-28", "months")["span"] == "months"


def test_the_weekly_ai_step_ignores_the_month_lists(ai):
    rows = [{**result("RELIANCE.NS"), "span": "weeks"}, {**result("TCS.NS"), "span": "months"}]
    out = movers.research_update(NewsProvider(["Company wins order"]), rows, {"RELIANCE.NS", "TCS.NS"}, "2026-11-28")
    assert out["followed"] == 1 and db.get_brief("TCS.NS", "2026-11-28") is None


# ---------------------------------------------------------------- the page: simple, plain words, sharing

def month_and_week_rows():
    spark = [100 + i for i in range(14)]
    return [{**result("TCS.NS", score=5.0), "spark": spark},
            {**result("INFY.NS", score=20.0), "spark": spark},
            {**result("RELIANCE.NS", "down", 2, 11.0), "spark": spark[::-1]},
            {**result("HDFCBANK.NS", "up", 3, 9.0), "span": "months", "spark": spark},
            {**result("WIPRO.NS", "down", 3, 9.0), "span": "months", "spark": spark[::-1]}]


def test_the_weeks_and_months_views_are_one_click_apart_and_keep_each_stocks_place(client):
    sign_in(client)
    db.save_movers("2026-11-28", month_and_week_rows())
    weeks_up = client.get("/movers/streaks").get_data(as_text=True)
    months_up = client.get("/movers/streaks?span=months").get_data(as_text=True)
    months_down = client.get("/movers/streaks?span=months&dir=down").get_data(as_text=True)
    assert "Infosys" in weeks_up and "HDFC Bank" not in weeks_up and "HDFC Bank" in months_up and "Infosys" not in months_up
    assert "Wipro" in months_down and "Went up 3 months in a row" in months_up and "Went down 3 months in a row" in months_down
    assert "climbed steadily for months" in months_up and "fallen furthest over the last few months" in months_down
    for html, span, other in ((weeks_up, "weeks", "up"), (months_up, "months", "up"), (months_down, "months", "down")):
        assert f'href="/movers/streaks?dir=up&amp;span={span}"' in html and f'href="/movers/streaks?dir=down&amp;span={span}"' in html     # rising / falling
        assert f'href="/movers/streaks?dir={other}&amp;span=weeks"' in html and f'href="/movers/streaks?dir={other}&amp;span=months"' in html   # weeks / months


def test_no_technical_words_on_the_page_or_in_the_email_wording(client):
    sign_in(client)
    db.save_movers("2026-11-28", month_and_week_rows())
    for path in ("/movers/streaks", "/movers/streaks?dir=down", "/movers/streaks?span=months", "/m/2026-11-28/weeks/INFY.NS"):
        text = re.sub(r"<(script|style|svg)[^>]*>.*?</\1>", " ", client.get(path).get_data(as_text=True), flags=re.S)
        text = re.sub(r"<[^>]+>", " ", text).lower()
        for word in ("scan", "tier", "arithmetic", "material", "thinly", "kind="):
            assert word not in text, (path, word)
    body = emails.weekly([{"name": "Infosys", "symbol": "INFY.NS", "kind": "up", "line": "Up 3 weeks running (+9.3%)", "url": "u", "headline": None, "points": []}], "28 Nov", "x")
    assert "scan" not in (body[1] + body[2]).lower()


def test_a_card_has_its_chart_its_weekly_figures_and_share_and_why_in_the_footer(client, monkeypatch):
    monkeypatch.setattr(config, "ANTHROPIC_API_KEY", "test-key-not-real")
    sign_in(client)
    db.save_movers("2026-11-28", month_and_week_rows())
    html = client.get("/movers/streaks").get_data(as_text=True)
    card = html.split('id="s-INFY-NS"')[1].split('class="mv-card')[0]
    assert 'class="mv-spark"' in card and "Last 3 months" in card and "+3.0%" in card
    foot = card.split('class="mv-foot"')[1]
    assert 'data-share' in foot and 'data-why="INFY.NS"' in foot and 'data-span="weeks"' in foot
    assert foot.index("data-share") < foot.index("data-why")                                  # share, then the explain button at the far right
    assert 'data-url="http' in foot and "/m/2026-11-28/weeks/INFY.NS" in foot


def test_a_rise_that_is_still_far_below_the_high_says_so_plainly(client):
    sign_in(client)
    db.save_movers("2026-11-28", [{**result("INFY.NS"), "dd52": -46.0, "spark": [1] * 14}, {**result("TCS.NS"), "dd52": -3.0, "spark": [1] * 14}])
    html = client.get("/movers/streaks").get_data(as_text=True)
    assert "Still 46% below its highest price of the past year" in html and "3% below its highest price of the past year" not in html


def test_the_summary_at_the_top_counts_your_stocks_and_links_to_each_side(client):
    sign_in(client)
    uid = db.get_or_create_user("a@x.com")["id"]
    db.set_subscriptions(uid, {"TCS.NS": 3.0, "RELIANCE.NS": 3.0, "HDFCBANK.NS": 3.0})
    db.save_movers("2026-11-28", month_and_week_rows())
    html = client.get("/movers/streaks").get_data(as_text=True)
    assert "2 of your 3 stocks moved a lot this week" in html and '<b>1</b> rising' in html and '<b>1</b> falling' in html
    db.set_subscriptions(uid, {"TCS.NS": 3.0, "RELIANCE.NS": 3.0})
    assert "All 2 of your stocks moved a lot this week" in client.get("/movers/streaks").get_data(as_text=True)
    db.set_subscriptions(uid, {"HDFCBANK.NS": 3.0})
    assert "A quiet week for your 1 stock" in client.get("/movers/streaks").get_data(as_text=True)
    db.set_subscriptions(uid, {})
    assert "Follow a few stocks" in client.get("/movers/streaks").get_data(as_text=True)


def test_news_on_your_stocks_shows_saved_news_for_what_you_follow_without_running_any_ai(client, ai):
    from datetime import datetime, timezone
    sign_in(client)
    uid = db.get_or_create_user("a@x.com")["id"]
    db.set_subscriptions(uid, {"TCS.NS": 3.0})
    today = datetime.now(timezone.utc).date().isoformat()
    db.save_movers("2026-11-28", month_and_week_rows())
    body = {"points": [{"t": "Won a deal", "u": "https://economictimes.com/a", "d": "economictimes.com"}], "signals": []}
    db.save_brief("TCS.NS", today, True, 9, "TCS wins a very large deal", body)
    db.save_brief("INFY.NS", today, True, 9, "Infosys wins a deal", body)                    # not followed: not in this person's news
    html = client.get("/movers/streaks").get_data(as_text=True)
    assert "News on your stocks" in html and "TCS wins a very large deal" in html and "Infosys wins a deal" not in html.split("News on your stocks")[1].split("mv-bar")[0]
    assert "economictimes.com" in html and ai == []
    db.set_subscriptions(uid, {"HDFCBANK.NS": 3.0})
    assert "No important news on your stocks in the last 7 days" in client.get("/movers/streaks").get_data(as_text=True)


# ---------------------------------------------------------------- sharing

def test_every_flagged_stock_has_a_public_page_and_share_images(client):
    db.save_movers("2026-11-28", month_and_week_rows())
    db.save_brief("INFY.NS", _RECENT, True, 8, "Infosys wins a large deal", {"points": [{"t": "Won a deal", "u": "https://economictimes.com/a", "d": "economictimes.com"}], "signals": []})
    page = client.get("/m/2026-11-28/weeks/INFY.NS")                                           # no sign-in needed to open a shared link
    html = page.get_data(as_text=True)
    assert page.status_code == 200 and "Infosys" in html and "Up 3 weeks running" in html and "Infosys wins a large deal" in html
    assert 'name="robots" content="noindex"' in html and "og:image" in html and "/m/2026-11-28/weeks/INFY.NS/link.png" in html
    assert "not investment advice" in html and "Try buyDips" in html
    assert client.get("/m/2026-11-28/months/HDFCBANK.NS").status_code == 200
    for kind in ("story", "link", "chart"):
        img = client.get(f"/m/2026-11-28/weeks/INFY.NS/{kind}.png")
        assert img.status_code == 200 and img.mimetype == "image/png" and img.data[:4] == b"\x89PNG", kind
    dl = client.get("/m/2026-11-28/weeks/INFY.NS/story.png?download=1")
    assert "attachment" in dl.headers["Content-Disposition"] and "infy" in dl.headers["Content-Disposition"]


def test_public_pages_reveal_nothing_about_people_and_refuse_anything_not_on_the_list(client):
    db.save_movers("2026-11-28", month_and_week_rows())
    user("secret@x.com", {"INFY.NS": 3.0})
    assert "secret@x.com" not in client.get("/m/2026-11-28/weeks/INFY.NS").get_data(as_text=True)
    assert "Yours" not in client.get("/m/2026-11-28/weeks/INFY.NS").get_data(as_text=True)
    for bad in ("/m/2026-11-28/weeks/ZZZZ", "/m/2026-11-28/weeks/AAPL", "/m/2026-11-28/years/INFY.NS", "/m/not-a-date/weeks/INFY.NS",
                "/m/2026-11-21/weeks/INFY.NS", "/m/2026-11-28/months/INFY.NS", "/m/2026-11-28/weeks/INFY.NS/gif.png"):
        assert client.get(bad).status_code == 404, bad


def test_the_share_button_on_a_list_shares_the_link_not_the_wrong_picture():
    from pathlib import Path
    js = (Path(__file__).parent.parent / "buydips/static/site.js").read_text()
    assert '[data-share][data-image]' in js and "ready(b)" in js and "pointerenter" in js


# ---------------------------------------------------------------- always fresh for the person's own stocks, and AI kept small

def seed_prices(symbol, *moves):
    """Store a year of closes for `symbol` ending on the latest trading day, as the price refresh would."""
    import json as _json
    from buydips import performance
    rows = series(*moves)
    db.save_perf({symbol: performance.snapshot([(d, c, v) for d, c, v in rows])})


def test_opening_the_page_works_out_the_persons_own_stocks_from_current_prices(client, monkeypatch):
    sign_in(client)
    uid = db.get_or_create_user("a@x.com")["id"]
    db.set_subscriptions(uid, {"TCS.NS": 3.0})
    seed_prices("TCS.NS", 4, 4, 4)
    db.save_movers("2026-11-21", [result("INFY.NS", score=20.0)])                         # an old daily list: nothing about TCS in it
    html = client.get("/movers/streaks").get_data(as_text=True)
    assert "Tata Consultancy" in html.split("Other stocks in the market")[0] and "Went up 3 weeks in a row" in html
    assert "Prices as of" in html and "1 rising" not in html and "<b>1</b> rising" in html
    assert db.mover_for("TCS.NS", "2026-11-21", "weeks") is None                          # their own stocks are never written into the shared list
    assert client.get("/m/2026-11-21/weeks/TCS.NS").status_code == 200                    # but their share link still works, from stored prices
    assert client.get("/m/2026-11-21/weeks/TCS.NS/story.png").status_code == 200
    assert client.get("/m/2026-11-14/weeks/TCS.NS").status_code == 404                    # an old day nobody listed it on is not a page


def test_stale_prices_are_refetched_when_the_page_opens_and_a_failure_does_not_break_it(client, monkeypatch):
    from buydips.data import YahooProvider
    calls = []
    def hist(self, symbols, *a, **k):
        calls.append(list(symbols))
        return {s: series(4, 4, 4) for s in symbols}
    monkeypatch.setattr(YahooProvider, "history", hist)
    sign_in(client)
    uid = db.get_or_create_user("a@x.com")["id"]
    db.set_subscriptions(uid, {"TCS.NS": 3.0})
    assert "Tata Consultancy" in client.get("/movers/streaks").get_data(as_text=True) and calls == [["TCS.NS"]]
    client.get("/movers/streaks")
    assert len(calls) == 1                                                                 # fresh enough: not fetched again
    monkeypatch.setattr(YahooProvider, "history", lambda self, s, *a, **k: (_ for _ in ()).throw(RuntimeError("yahoo down")))
    db.set_subscriptions(uid, {"TCS.NS": 3.0, "INFY.NS": 3.0})
    assert client.get("/movers/streaks").status_code == 200


def test_saving_a_first_watchlist_lands_on_movers_with_a_welcome(client):
    sign_in(client)
    token = csrf(client, "/watchlist")
    r = client.post("/watchlist", data={"csrf": token, "sym": ["TCS.NS"], "th_TCS.NS": "3"})
    assert r.status_code == 302 and "/movers?welcome=1" in r.headers["Location"]
    assert "You're all set" in client.get("/movers/streaks?welcome=1").get_data(as_text=True)
    token = csrf(client, "/watchlist")
    r = client.post("/watchlist", data={"csrf": token, "sym": ["TCS.NS", "INFY.NS"], "th_TCS.NS": "3", "th_INFY.NS": "3"})
    assert "/watchlist?saved=1" in r.headers["Location"]                                   # later edits stay on the watchlist


def test_a_stock_explained_this_week_is_not_sent_to_ai_again(ai):
    db.save_brief("TCS.NS", "2026-11-25", True, 8, "TCS wins a deal", {"points": [], "signals": []})
    out = movers.research_update(NewsProvider(["Company wins order"]), [result("TCS.NS")], {"TCS.NS"}, "2026-11-28")
    assert ai == []                                              # answered three days ago: reused
    out = movers.research_update(NewsProvider(["Company wins order"]), [result("TCS.NS")], {"TCS.NS"}, "2026-12-08")
    assert len(ai) == 1                                                                    # answered long ago: asked again


def test_the_ai_allowances_are_small():
    assert config.MOVERS_AI_FOLLOWED_MAX <= 15 and config.MOVERS_AI_OTHERS_PER_KIND <= 5
    assert config.WHY_PER_USER_DAILY <= 3 and config.BRIEF_MAX_PER_DAY <= 10


def test_every_card_explains_itself_in_plain_sentences():
    up = movers.story({"kind": "up", "span": "weeks", "tier": 3, "w1": 4.0, "w2": 4.0, "w3": 4.0, "move": 12.5, "price": 1500.0, "dd52": -35.0, "extended": False}, "₹")
    text = " ".join(up)
    assert "Rose 3 weeks in a row" in text and "12.5% in all" in text and "bounce back" in text and "still 35% below its highest price of the past year" in text
    down = " ".join(movers.story({"kind": "down", "span": "months", "tier": 1, "w1": -22.0, "w2": 0, "w3": 0, "move": -22.0, "price": 80.0, "dd52": -50.0, "extended": False}, "$"))
    assert "Fell 22.0% in just the last month" in down and "50% below its highest price" in down and "bounce" not in down


def test_the_summary_lists_your_moving_stocks_by_name_and_each_one_jumps_to_its_card(client):
    sign_in(client)
    uid = db.get_or_create_user("a@x.com")["id"]
    db.set_subscriptions(uid, {"TCS.NS": 3.0, "RELIANCE.NS": 3.0})
    scan_saved()
    html = client.get("/movers/streaks").get_data(as_text=True)
    hero = html.split('class="mv-names"')[1].split("</ul>")[0]
    assert "Tata Consultancy" in hero and "Reliance Industries" in hero
    assert 'href="/movers/streaks?dir=up&amp;span=weeks#s-TCS-NS"' in hero and 'href="/movers/streaks?dir=down&amp;span=weeks#s-RELIANCE-NS"' in hero
    assert 'href="/movers/streaks?dir=up&amp;span=weeks#mine"' in html and 'id="mine"' in html
    assert 'id="s-TCS-NS"' in client.get("/movers/streaks?dir=up&span=weeks").get_data(as_text=True)      # the jump target exists on the page the link opens


def test_the_share_picture_has_the_move_the_weekly_figures_the_story_and_the_news(client):
    from io import BytesIO
    from PIL import Image
    db.save_movers("2026-11-28", month_and_week_rows())
    db.save_brief("INFY.NS", _RECENT, True, 8, "Infosys wins a large deal", {"points": [], "signals": []})
    for kind, size in (("story", (1080, 1350)), ("link", (1200, 630))):
        r = client.get(f"/m/2026-11-28/weeks/INFY.NS/{kind}.png")
        assert r.status_code == 200 and Image.open(BytesIO(r.data)).size == size
    from buydips import card
    base = {"name": "Infosys", "market": "IN", "title": "Up 3 weeks running", "move_text": "+12.5%", "over": "over 3 weeks", "tone": "up",
            "parts": [("Before that", 4.0), ("The week before", 4.0), ("Last week", 4.0)], "story": "Rose 3 weeks in a row. Price now ₹1,500.00.",
            "series": [100 + i for i in range(14)], "chart_label": "Last 3 months", "as_of": "27 Nov"}
    a, b = card.render_mover(base), card.render_mover({**base, "news": "Infosys wins a large deal"})
    assert a != b and card.render_mover({**base, "parts": [("Last week", 11.0)], "title": "Up sharply this week"})   # a one-figure card draws too
    assert card.render_mover({**base, "story": "x " * 400, "news": "y " * 200}, "link")                            # very long text is cut, not a crash


# ---------------------------------------------------------------- the page never waits on Yahoo, and explains itself

def test_stored_prices_show_at_once_while_stale_ones_refresh_in_the_background(client, monkeypatch):
    import threading
    from buydips.data import YahooProvider
    gate, calls = threading.Event(), []
    def slow(self, symbols, *a, **k):
        calls.append(list(symbols))
        gate.wait(5)                                                                        # Yahoo is slow: the page must not wait for it
        return {s: series(4, 4, 4) for s in symbols}
    monkeypatch.setattr(YahooProvider, "history", slow)
    sign_in(client)
    uid = db.get_or_create_user("a@x.com")["id"]
    db.set_subscriptions(uid, {"TCS.NS": 3.0})
    seed_prices("TCS.NS", 4, 4, 4)
    from datetime import datetime, timedelta
    with db.engine().begin() as c:                                                           # make the stored prices a day old
        c.execute(db.perf_cache.update().values(updated_at=db._now() - timedelta(days=1)))
    import time
    t0 = time.time()
    html = client.get("/movers/streaks").get_data(as_text=True)
    assert time.time() - t0 < 3 and "Tata Consultancy" in html and "data-refreshing" in html and "Updating your prices" in html
    gate.set()
    for _ in range(50):                                                                      # the background fetch lands and is stored
        if not web._refreshing:
            break
        time.sleep(0.1)
    assert calls == [["TCS.NS"]] and "data-refreshing" not in client.get("/movers/streaks").get_data(as_text=True)


def test_the_page_explains_how_to_read_it_and_a_new_list_gets_a_how_it_works_box(client):
    sign_in(client)
    html = client.get("/movers/streaks").get_data(as_text=True)
    assert "New here? What this page shows" in html and "is a small piece of a company" in html and "not advice" in html.lower()
    first = client.get("/watchlist").get_data(as_text=True)
    assert "How buyDips works" in first and "never tells you to buy or sell" in first
    uid = db.get_or_create_user("a@x.com")["id"]
    db.set_subscriptions(uid, {"TCS.NS": 3.0})
    assert "How buyDips works" not in client.get("/watchlist").get_data(as_text=True)         # once they have a list, the box is gone


def test_one_persons_followed_stock_never_appears_in_another_persons_everything_else(client):
    sign_in(client)
    uid = db.get_or_create_user("a@x.com")["id"]
    db.set_subscriptions(uid, {"TCS.NS": 3.0})
    seed_prices("TCS.NS", 4, 4, 4)
    db.save_movers("2026-11-21", [result("INFY.NS", score=20.0)])
    client.get("/movers/streaks")                                                                   # opening the page must not publish TCS to the shared list
    assert {r["symbol"] for r in db.movers_on("2026-11-21")} == {"INFY.NS"}
    other = client.application.test_client()
    with other.session_transaction() as s:
        s["uid"] = db.get_or_create_user("b@x.com")["id"]
    page = other.get("/movers/streaks").get_data(as_text=True)
    assert "Infosys" in page and "Tata Consultancy" not in page.split('id="mine"')[1]


def test_old_lists_and_briefs_are_pruned_but_recent_ones_stay():
    db.save_movers("2026-12-01", [result("INFY.NS")])
    db.save_movers("2020-01-01", [result("INFY.NS")])                                        # saved after, so saving itself did not already drop it
    db.save_brief("INFY.NS", "2020-01-01", False, 0, None, {})
    db.save_brief("INFY.NS", "2026-12-01", False, 0, None, {})
    out = db.prune_old(60)
    assert out["movers"] >= 1 and out["briefs"] == 1 and db.get_brief("INFY.NS", "2026-12-01") is not None
    assert db.movers_on("2020-01-01") == [] and len(db.movers_on("2026-12-01")) == 1


def test_a_new_person_is_offered_the_weekly_email_once_and_can_say_yes_in_one_tap(client):
    sign_in(client)
    uid = db.get_or_create_user("a@x.com")["id"]
    db.set_subscriptions(uid, {"TCS.NS": 3.0})
    offer = client.get("/movers/streaks?welcome=1").get_data(as_text=True)
    assert "Want a weekly summary by email?" in offer and 'name="back" value="movers"' in offer
    assert "Want a weekly summary" not in client.get("/movers/streaks").get_data(as_text=True)         # only on their first visit
    r = client.post("/settings/brief", data={"csrf": csrf(client, "/movers/streaks?welcome=1"), "on": "1", "back": "movers"})
    assert "/movers" in r.headers["Location"] and db.get_user(uid)["brief_email"] is True
    assert "We'll email you a summary each Saturday" in client.get(r.headers["Location"], follow_redirects=True).get_data(as_text=True)
    assert "Want a weekly summary" not in client.get("/movers/streaks?welcome=1").get_data(as_text=True)    # already said yes


def test_simultaneous_ai_requests_cannot_overshoot_the_daily_limit():
    import threading
    if not db.engine().dialect.name == "postgresql":
        pytest.skip("the lock that makes this exact is a Postgres feature (production runs Postgres)")
    ids = [db.get_or_create_user(f"c{i}@x.com")["id"] for i in range(12)]
    results = []
    barrier = threading.Barrier(12)
    def go(uid):
        barrier.wait()
        results.append(db.claim_read(uid, 5, 4, "why"))
    ts = [threading.Thread(target=go, args=(i,)) for i in ids]
    [t.start() for t in ts]; [t.join() for t in ts]
    assert results.count("ok") == 4 and results.count("site") == 8                            # the site-wide limit of 4 held exactly


def test_a_tiny_or_missing_market_scan_says_the_list_is_not_built_instead_of_nothing_moved(client, monkeypatch):
    monkeypatch.setattr(config, "MOVERS_MIN_SCAN", 40)
    sign_in(client)
    uid = db.get_or_create_user("a@x.com")["id"]
    db.set_subscriptions(uid, {"TCS.NS": 3.0})
    scan_saved()                                                                               # a handful of stocks: far from a real market scan
    html = client.get("/movers/streaks").get_data(as_text=True)
    assert "hasn't been built yet" in html and "Nothing else" not in html and "was updated" not in html
    monkeypatch.setattr(config, "MOVERS_MIN_SCAN", 1)
    html = client.get("/movers/streaks").get_data(as_text=True)
    age = (datetime.now(timezone.utc).date() - date(2026, 11, 28)).days
    assert "hasn't been built yet" not in html and f"was updated {age} days ago" in html


def test_a_failed_lookup_pauses_that_stock_and_costs_nobody_a_lookup(client, ai, monkeypatch):
    sign_in(client)
    db.save_movers("2026-11-28", [result("INFY.NS", score=20.0)])
    calls = []
    monkeypatch.setattr(movers, "explain", lambda *a, **k: calls.append(1) or {"state": "failed", "brief": None})
    for _ in range(3):
        r = post_why(client, "INFY.NS").get_json()["html"]
    assert "few minutes" in r and len(calls) == 1                                              # taps two and three never reached the research service
    assert db.claim_read(db.get_or_create_user("a@x.com")["id"], 5, 4, "why") == "ok"         # and none of it used up the allowance


def test_a_request_that_cannot_get_the_stock_lock_is_told_to_wait_and_is_not_charged(client, ai, monkeypatch):
    sign_in(client)
    uid = db.get_or_create_user("a@x.com")["id"]
    db.save_movers("2026-11-28", [result("INFY.NS", score=20.0)])
    asked = []
    monkeypatch.setattr(movers, "explain", lambda *a, **k: asked.append(1) or {"state": "failed", "brief": None})
    real = db.stock_lock
    monkeypatch.setattr(db, "stock_lock", lambda sym, wait=15.0: real(sym, wait=0.05))
    with real("INFY.NS") as held:                                                              # another request is researching this stock
        assert held
        text = post_why(client, "INFY.NS").get_json()["html"]
    assert "Someone else is looking this one up" in text and asked == []
    assert db.claim_read(uid, 5, 4, "why") == "ok"                                              # the allowance was given back


def test_a_request_that_waited_finds_the_answer_the_first_one_saved_and_is_refunded(client, ai, monkeypatch):
    sign_in(client)
    uid = db.get_or_create_user("a@x.com")["id"]
    db.save_movers("2026-11-28", [result("INFY.NS", score=20.0)])
    asked = []
    monkeypatch.setattr(movers, "explain", lambda *a, **k: asked.append(1) or {"state": "failed", "brief": None})
    real = db.stock_lock
    def lock_then_saved(sym, wait=15.0):
        cm = real(sym, wait=wait)
        class Saves:
            def __enter__(self_inner):
                got = cm.__enter__()
                db.save_brief(sym, _RECENT, True, 8, "Infosys wins a large deal", {"points": [], "targets": [], "consensus": None, "signals": []})
                return got                                                                      # the earlier request saves its answer while this one waited
            def __exit__(self_inner, *exc):
                return cm.__exit__(*exc)
        return Saves()
    monkeypatch.setattr(db, "stock_lock", lock_then_saved)
    html = post_why(client, "INFY.NS").get_json()["html"]
    assert "Infosys wins a large deal" in html and asked == []                                  # shown from the saved answer, no new research
    assert db.claim_read(uid, 5, 4, "why") == "ok"


def test_the_stock_lock_is_released_so_the_next_request_can_take_it():
    with db.stock_lock("TCS.NS") as a:
        assert a is True
    with db.stock_lock("TCS.NS", wait=0.05) as b:
        assert b is True


def test_the_lists_can_be_ordered_best_first_by_biggest_move_or_a_to_z_and_the_choice_sticks(client):
    sign_in(client)
    db.save_movers("2026-11-28", [{**result("INFY.NS", score=20.0), "move": 9.0}, {**result("TCS.NS", score=5.0), "move": 14.0}, {**result("WIPRO.NS", score=12.0), "move": 11.0}])
    names = lambda html: [n for n in ("Infosys", "Tata Consultancy", "Wipro") if n in html]
    pos = lambda html: sorted(names(html), key=lambda n: re.search(rf'class="lname[^"]*"[^>]*>{n}', html).start())
    page = lambda q="": client.get("/movers/streaks" + q).get_data(as_text=True)
    assert pos(page()) == ["Infosys", "Wipro", "Tata Consultancy"]                             # best first: the existing order
    assert pos(page("?sort=move")) == ["Tata Consultancy", "Wipro", "Infosys"]                 # biggest move first
    assert pos(page("?sort=az")) == ["Infosys", "Tata Consultancy", "Wipro"]
    html = page("?sort=move")
    assert 'href="/movers/streaks?dir=down&amp;span=weeks&amp;sort=move"' in html and 'aria-current="true">Biggest move' in html     # switching direction keeps the order
    assert pos(page("?sort=nonsense")) == pos(page())                                           # an unknown order falls back to the default


def _flagged(sym, kind, closes, **kw):
    return {**result(sym, kind), "spark": closes, "price": closes[-1], **kw}


def test_periods_are_worked_out_from_the_stored_closes_with_nothing_looked_up():
    up = [100.0 + i for i in range(14)]                                                        # five trading days apart, latest last
    p = movers.periods({"spark": up})
    assert p == {"1w": round((113 / 112 - 1) * 100, 1), "1m": round((113 / 109 - 1) * 100, 1), "3m": round((113 / 100 - 1) * 100, 1)}
    assert movers.periods({"spark": up[-5:]}) == {"1w": p["1w"], "1m": p["1m"], "3m": None}      # too little history for three months
    assert movers.periods({}) == {"1w": None, "1m": None, "3m": None}


def test_the_market_list_ranks_risers_and_fallers_over_the_chosen_period_with_saved_news_and_no_new_ai(client, ai):
    syms = ["INFY.NS", "TCS.NS", "WIPRO.NS", "HCLTECH.NS", "RELIANCE.NS", "ITC.NS"]
    rows = [_flagged(s, "up", [100.0] * 13 + [100.0 + 4 * (i + 1)]) for i, s in enumerate(syms[:3])]        # 1 week +4, +8, +12 and the same over 1 and 3 months
    rows += [_flagged(s, "down", [200.0] + [100.0] * 12 + [100.0 - 3 * (i + 1)]) for i, s in enumerate(syms[3:])]
    db.save_movers("2026-11-28", rows)
    db.save_brief("WIPRO.NS", _RECENT, True, 8, "Wipro wins a large deal", {"points": []})
    before = len(ai)
    html = client.get("/l/2026-11-28?by=1w").get_data(as_text=True)
    assert "Market movers over 1 week" in html and "News: Wipro wins a large deal" in html
    ups = html.split("Falling")[0]
    assert ups.index("Wipro") < ups.index("Tata Consultancy") < ups.index("Infosys")                # biggest 1 week rise first
    downs = html.split("Falling <span>")[1]
    assert downs.index("ITC") < downs.index("Reliance") < downs.index("HCL")                         # biggest 1 week fall first
    assert "+12.0%" in html and "-9.0%" in html and 'class="by"' in html
    month = client.get("/l/2026-11-28?by=3m").get_data(as_text=True)
    assert "Market movers over 3 months" in month and "-51.5%" in month                              # the 3 month column tells a different story
    assert len(ai) == before                                                                          # reading the list never asks AI
    assert client.get("/l/2026-11-28?by=9y").status_code == 404 and client.get("/l/2020-01-01").status_code == 404
    for fmt in ("story", "link"):
        img = client.get(f"/l/2026-11-28/{fmt}.png?by=1m")
        assert img.status_code == 200 and img.data[:4] == b"\x89PNG"
    sign_in(client)
    assert 'data-image="/l/2026-11-28/story.png"' in client.get("/movers/streaks").get_data(as_text=True)


def test_a_tiny_scan_has_no_shareable_market_list(client, monkeypatch):
    monkeypatch.setattr(config, "MOVERS_MIN_SCAN", 40)
    db.save_movers("2026-11-28", [_flagged("INFY.NS", "up", [100.0 + i for i in range(14)])])
    assert client.get("/l/2026-11-28").status_code == 404



# ---------------- company size groups ----------------

def test_company_size_groups_follow_market_value_in_dollars_and_unknown_counts_as_small():
    b = lambda x: movers.size_of(x)
    assert (b(250e9), b(200e9), b(199e9), b(10e9), b(9.9e9), b(2e9), b(1.9e9), b(1e6), b(None)) == \
        ("mega", "mega", "large", "large", "mid", "mid", "small", "small", "small")
    rows = [{"symbol": "A"}, {"symbol": "B"}, {"symbol": "C"}]
    assert movers.sized_enough(rows, {"A": 1, "B": 1}) and not movers.sized_enough(rows, {"A": 1}) and not movers.sized_enough([], {})


def test_sizes_are_saved_refreshed_monthly_and_only_missing_ones_are_asked_for(monkeypatch):
    asked = []
    def fake(symbols, **k):
        asked.append(sorted(symbols))
        return {s: 5e9 for s in symbols if s != "NOPE.NS"}
    out = movers.refresh_sizes(["TCS.NS", "INFY.NS", "NOPE.NS"], fetch=fake)
    assert out == {"asked": 3, "got": 2} and db.all_caps() == {"TCS.NS": 5e9, "INFY.NS": 5e9}
    movers.refresh_sizes(["TCS.NS", "INFY.NS", "NOPE.NS", "ITC.NS"], fetch=fake)
    assert asked[1] == ["ITC.NS", "NOPE.NS"]                                                    # the two we know are not asked about again
    from sqlalchemy import update
    with db.engine().begin() as c:
        c.execute(update(db.caps).values(updated_at=db._now() - timedelta(days=45)))
    assert sorted(db.caps_missing(["TCS.NS", "INFY.NS"], 30)) == ["INFY.NS", "TCS.NS"]            # older than a month: asked again


def _sized_market():
    db.save_movers("2026-11-28", [result("INFY.NS", score=20.0), result("TCS.NS", score=15.0), result("WIPRO.NS", score=12.0),
                                  result("ITC.NS", score=9.0), result("HCLTECH.NS", score=8.0)])
    db.save_caps({"INFY.NS": 90e9, "TCS.NS": 300e9, "WIPRO.NS": 4e9, "ITC.NS": 0.5e9, "HCLTECH.NS": 60e9})


def test_the_market_list_shows_mega_large_and_mid_by_default_and_small_only_when_chosen(client):
    sign_in(client)
    _sized_market()
    page = lambda q="": client.get("/movers/streaks" + q).get_data(as_text=True)
    lists = lambda html: html.split("Other stocks in the market")[1]
    html = page()
    assert 'aria-label="Company size"' in html and "Small companies are left out unless you choose them" in html
    assert all(n in lists(html) for n in ("Infosys", "Tata Consultancy", "Wipro", "HCL")) and "ITC" not in lists(html)
    mega = lists(page("?size=mega"))
    assert "Tata Consultancy" in mega and "Infosys" not in mega and "Wipro" not in mega
    small = lists(page("?size=small"))
    assert "ITC" in small and "Infosys" not in small and "Small company: can swing a lot and be hard to sell" in small and "can swing a lot and may be hard to sell" in page("?size=small")
    assert all(n in lists(page("?size=all")) for n in ("Infosys", "ITC", "Wipro"))
    assert "Large company" in html and "Mega company" in html and "Mid company" in html
    assert 'href="/movers/streaks?dir=down&amp;span=weeks&amp;size=small"' in page("?size=small")        # switching direction keeps the size
    assert "Mega, large &amp; mid" in html and page("?size=junk") == html                          # an unknown size falls back to the default


def test_the_size_choice_applies_to_the_persons_own_stocks_too_and_says_when_they_follow_none(client):
    sign_in(client)
    uid = db.get_or_create_user("a@x.com")["id"]
    db.set_subscriptions(uid, {"ITC.NS": 3.0, "INFY.NS": 3.0})                                     # a small company and a large one
    _sized_market()
    mine = lambda html: html.split('id="mine"')[1].split("Other stocks in the market")[0]
    page = lambda q="": client.get("/movers/streaks" + q).get_data(as_text=True)
    default = mine(page())
    assert "Infosys" in default and "ITC" not in default                                           # mega, large and mid: the small one is not listed
    small = mine(page("?size=small"))
    assert "ITC" in small and "Infosys" not in small and "Small company: can swing a lot and be hard to sell" in small
    assert "ITC" in mine(page("?size=all")) and "Infosys" in mine(page("?size=all"))
    none = mine(page("?size=mega"))                                                                 # INFY is large (90 billion), ITC small: no mega at all
    assert "You don't follow any mega stocks" in none and 'href="/themes/bluechip"' in none and "Infosys" not in none
    assert "You don't follow any mid-size stocks" in mine(page("?size=mid"))
    hero = page("?size=mega").split('id="mine"')[0]
    assert "All 2 of your stocks moved a lot this week" in hero                                    # the summary still describes the whole list


def test_before_any_sizes_are_known_the_page_shows_everything_and_no_size_row(client):
    sign_in(client)
    db.save_movers("2026-11-28", [result("INFY.NS", score=20.0), result("ITC.NS", score=9.0)])
    html = client.get("/movers/streaks").get_data(as_text=True)
    assert "Infosys" in html and "ITC" in html and 'aria-label="Company size"' not in html and "company</span>" not in html


def test_the_shared_list_leaves_out_small_companies_unless_asked(client, monkeypatch):
    monkeypatch.setattr(config, "MOVERS_MIN_SCAN", 2)
    rows = [{**_flagged(s, "up", [100.0] * 13 + [100.0 + 3 * (i + 1)])} for i, s in enumerate(["INFY.NS", "TCS.NS", "WIPRO.NS", "ITC.NS"])]
    db.save_movers("2026-11-28", rows)
    db.save_caps({"INFY.NS": 90e9, "TCS.NS": 300e9, "WIPRO.NS": 4e9, "ITC.NS": 0.5e9})
    html = client.get("/l/2026-11-28?by=1w").get_data(as_text=True)
    assert "ITC" not in html and "Infosys" in html and "Small companies are left out" in html
    assert client.get("/l/2026-11-28/story.png?by=1w").status_code == 200 and "From 3 stocks" in html      # 3 of the 4: the small one is not counted
    assert "ITC" in client.get("/l/2026-11-28?by=1w&size=small").get_data(as_text=True) and "can swing a lot" in client.get("/l/2026-11-28?by=1w&size=all").get_data(as_text=True)
    assert "&amp;size=all" in client.get("/l/2026-11-28?by=1w&size=all").get_data(as_text=True)      # the picture and switch links keep the choice


def test_small_companies_are_not_researched_automatically(ai, monkeypatch):
    db.save_caps({"INFY.NS": 90e9, "ITC.NS": 0.5e9})
    asked = []
    monkeypatch.setattr(movers, "explain", lambda provider, sym, m, day, force=False: asked.append(sym) or {"state": "nothing", "brief": None})
    rows = [result("INFY.NS", score=20.0), result("ITC.NS", score=30.0)]
    for r in rows:
        r["span"] = "weeks"
    movers.research_update(NewsProvider([]), rows, set(), "2026-11-28")
    assert asked == ["INFY.NS"]


def test_hundreds_of_sizes_save_and_check_in_one_go():
    found = {f"S{i}.NS": 1e9 + i for i in range(1500)}
    db.save_caps(found)
    assert len(db.all_caps()) == 1500 and db.caps_missing(list(found), 30) == []
    db.save_caps({"S0.NS": 7e9})
    assert db.all_caps()["S0.NS"] == 7e9 and len(db.all_caps()) == 1500


# ---------------- stock details, risk, sector, results date, themes ----------------

def _facts_for(sym="INFY.NS", **over):
    d = {"profile": {"sector": "Technology", "industry": "IT Services", "summary": "Makes software for banks.", "employees": 300000},
         "valuation": {"pe": 24.5, "forward_pe": 21.0, "pb": 7.0, "eps": 60.0, "market_cap": 6.0e12},
         "risk": {"beta": 0.9, "avg_volume": 8_000_000.0, "high52": 1900.0, "low52": 1300.0},
         "health": {"profit_margin": 0.18, "roe": 0.3, "debt_to_equity": 8.0, "current_ratio": 2.3},
         "income": {"dividend_yield": 2.5, "payout": 0.6}, "analysts": {"target": 1800.0, "n": 40, "rating": "buy"},
         "holders": {"institutions": 0.55, "insiders": 0.15}, "earnings": {"next": (datetime.now(timezone.utc).date() + timedelta(days=3)).isoformat()},
         "currency": "INR", "price_currency": "INR",
         "statements": {"income": {"years": [2025, 2024], "rows": {"Total Revenue": [1.6e12, 1.5e12], "Net Income": [3e11, 2.8e11], "Basic EPS": [72.5, 66.0]}}}}
    d.update(over)
    return {sym: d}


def test_risk_label_comes_from_size_trading_volume_swings_and_beta_with_reasons():
    calm = movers.risk("large", 2.0, 50e6, 0.9)
    assert calm["level"] == "steady" and calm["label"] == "Steadier"
    wild = movers.risk("small", 12.0, 0.2e6, 1.8)
    assert wild["level"] == "risky" and len(wild["reasons"]) == 4 and any("thinly traded" in w for w in wild["reasons"])
    mid = movers.risk("mid", 5.0, 1e6, None)
    assert mid["level"] == "swingy"
    assert movers.risk(None, None, None, None)["level"] == "steady"                              # nothing known adds nothing
    assert movers.swing_pct([100, 110, 100, 110, 100, 110]) > 9 and movers.swing_pct([100, 101]) is None
    assert movers.traded_usd("RELIANCE.NS", 1400.0, 1_000_000) == 1400.0 * 1_000_000 / config.USD_INR and movers.traded_usd("AAPL", 200.0, None) is None


def test_results_date_wording_only_within_two_weeks():
    today = date(2026, 12, 2)
    t = lambda d: movers.results_text(d, today)
    assert (t("2026-12-02"), t("2026-12-03"), t("2026-12-07"), t("2026-12-16")) == ("Results today", "Results tomorrow", "Results in 5 days", "Results in 14 days")
    assert t("2026-12-17") is None and t("2026-11-30") is None and t(None) is None and t("soon") is None


def test_stored_details_are_saved_and_gathered_followed_stocks_first(monkeypatch):
    assert db.facts_todo(["TCS.NS", "INFY.NS"], 14, 10) == ["TCS.NS", "INFY.NS"]
    got = []
    def fake(symbols, **k):
        got.append(list(symbols))
        return _facts_for("INFY.NS")
    out = movers.refresh_facts({"TCS.NS"}, {"INFY.NS"}, fetch=fake)
    assert out == {"asked": 2, "got": 1} and got[0] == ["TCS.NS", "INFY.NS"]
    light = db.facts_light()
    assert light["INFY.NS"]["sector"] == "Technology" and light["INFY.NS"]["beta"] == 0.9 and light["INFY.NS"]["next_earnings"]
    assert db.facts_todo(["INFY.NS"], 14, 10) == []                                                 # fresh: nothing to do
    monkeypatch.setattr(config, "FACTS_PER_RUN", 1)
    assert len(db.facts_todo(["A.NS", "B.NS", "C.NS"], 14, config.FACTS_PER_RUN)) == 1


def test_cards_show_sector_risk_and_results_date(client):
    sign_in(client)
    _sized_market()
    db.facts_save(_facts_for("INFY.NS"))
    html = client.get("/movers/streaks").get_data(as_text=True)
    card = html.split('id="s-INFY-NS"')[1].split('<li class="mv-card')[0]
    assert "Technology" in card and "Results in 3 days" in card and "mv-risk-" in card and "/s/" not in html
    assert "Results in" not in html.split('id="s-TCS-NS"')[1].split('<li class="mv-card')[0]                       # TCS has no stored details: no chip, no guess






def test_theme_lists_are_real_catalog_stocks_and_can_be_added_to_a_watchlist_or_made_into_a_bucket(client):
    from buydips import themes, catalog
    assert len(themes.THEMES) >= 12 and all(len(t["symbols"]) >= 6 and all(s in catalog.BY_SYMBOL for s in t["symbols"]) for t in themes.THEMES)
    assert len(themes.BY_SLUG["bluechip"]["symbols"]) == 50
    assert client.get("/themes").status_code == 302
    sign_in(client)
    uid = db.get_or_create_user("a@x.com")["id"]
    assert "Defence" in client.get("/themes").get_data(as_text=True)
    page = client.get("/themes/defence").get_data(as_text=True)
    assert "Hindustan Aeronautics" in page and 'name="symbol"' in page and "not advice" in page
    assert client.get("/themes/nope").status_code == 404
    tok = csrf(client, "/themes/defence")
    r = client.post("/themes/defence/watch", data={"csrf": tok, "symbol": ["HAL.NS", "BEL.NS", "TCS.NS", "FAKE.NS"]})     # TCS is not in the theme: ignored
    assert r.status_code == 302 and set(db.get_subscriptions(uid)) == {"HAL.NS", "BEL.NS"}
    assert "Already on your watchlist" in client.get("/themes/defence").get_data(as_text=True)
    r = client.post("/themes/pharma/bucket", data={"csrf": tok, "symbol": ["SUNPHARMA.NS", "CIPLA.NS"]})
    bid = db.list_buckets(uid)[0]["id"]
    assert r.status_code == 302 and f"/buckets/{bid}" in r.headers["Location"]
    assert {i["symbol"] for i in db.bucket_items_for([bid])[bid]} == {"SUNPHARMA.NS", "CIPLA.NS"} and db.list_buckets(uid)[0]["name"] == "Pharma & healthcare"
    assert client.post("/themes/defence/watch", data={"csrf": tok}).status_code == 400            # nothing ticked
    assert client.post("/themes/defence/watch", data={"symbol": "HAL.NS"}).status_code in (400, 403)


def test_watchlist_and_buckets_offer_theme_ideas(client):
    sign_in(client)
    assert 'href="/themes"' in client.get("/watchlist").get_data(as_text=True)                       # the first-run page offers ideas too
    db.set_subscriptions(db.get_or_create_user("a@x.com")["id"], {"TCS.NS": 3.0})
    assert 'href="/themes/defence"' in client.get("/watchlist").get_data(as_text=True)
    assert 'href="/themes/bluechip"' in client.get("/buckets").get_data(as_text=True)















# ---------------- chart read on Movers ----------------

def _store_closes(symbol, closes):
    import json
    day = (datetime.now(timezone.utc).date()).isoformat()
    rows = [[(date(2026, 1, 1) + timedelta(days=i)).isoformat(), round(c, 2)] for i, c in enumerate(closes)]
    db.save_perf({symbol: {"last_date": day, "last_price": closes[-1], "r1w": 1.0, "r1m": 2.0, "r3m": 3.0, "r1y": 10.0, "from_high": 0.0,
                           "series": json.dumps(rows), "signals": "[]"}})


def test_chart_geometry_draws_the_price_and_both_averages_and_a_macd_panel():
    from buydips import charts, patterns
    r = patterns.read([100 + i * 0.5 for i in range(260)])
    g = charts.read_geometry(r["chart"])
    assert g["price"].startswith("M") and g["sma50"].startswith("M") and g["sma200"].startswith("M") and g["has50"] and g["has200"] and g["tone"] == "up"
    assert g["macd_panel"]["bars"] and g["macd_panel"]["macd"] and 0 < g["macd_panel"]["zero"] < g["mh"]
    short = charts.read_geometry(patterns.read([100 + i for i in range(80)])["chart"])
    assert short["has50"] and not short["has200"] and short["sma200"] == ""                          # the 200-day line is simply not drawn yet
    assert charts.read_geometry({"closes": [1.0] * 5}) is None


def test_technical_patterns_shows_plain_facts_for_followed_stocks_and_no_pattern_calls(client):
    sign_in(client)
    uid = db.get_or_create_user("a@x.com")["id"]
    assert "aren't following any stocks" in client.get("/movers/patterns").get_data(as_text=True)          # nothing followed: says so
    db.set_subscriptions(uid, {"TCS.NS": 3.0, "INFY.NS": 3.0, "WIPRO.NS": 3.0})
    _store_closes("TCS.NS", [100 + i * 0.5 for i in range(260)])                                   # a steady climb
    _store_closes("INFY.NS", [300 - i * 0.5 for i in range(260)])                                  # a steady fall
    _store_closes("WIPRO.NS", [100.0 + i for i in range(30)])                                      # too little history
    html = client.get("/movers/patterns").get_data(as_text=True)
    assert "did not predict the next month" in html and "Tata Consultancy" in html and "Infosys" in html
    assert "1 of your 3 stocks is too new to read" in html and "Uptrend" in html and "Downtrend" in html
    assert 'data-src="/movers/patterns/row?sym=TCS.NS"' in html and "<svg" in html                                    # the chart itself loads when a row is opened
    opened = client.get("/movers/patterns/row?sym=TCS.NS").get_data(as_text=True)
    assert "above its 200-day average" in opened.lower() and "MACD is below its signal line" in opened and "RSI is" in opened and "52-week range" in opened
    assert "<svg" in opened and "50-day" in opened and "200-day" in opened and "Now" in opened
    html += opened
    for banned in ("Double top", "Double bottom", "Head and shoulders", "bullish", "bearish", " buy ", " sell "):
        assert banned.lower() not in html.split("<footer")[0].lower().replace("not advice to buy or sell", ""), banned


def test_order_is_a_segmented_control_and_company_size_a_pull_down_menu_with_a_checkmark(client):
    sign_in(client)
    _sized_market()
    html = client.get("/movers/streaks?sort=move&size=mega").get_data(as_text=True)
    order = html.split('aria-label="Order the lists"')[1].split("</div>")[0]
    assert 'class="seg"' in html and 'aria-current="true">Biggest move</a>' in order and ">Best first</a>" in order and ">A to Z</a>" in order
    assert 'href="/movers/streaks?dir=up&amp;span=weeks&amp;size=mega"' in order or "size=mega" in order                    # switching the order keeps the size
    menu = html.split('<details class="ios-menu" data-menu>')[1].split("</details>")[0]
    assert "<b>Mega</b>" in menu and 'aria-checked="true" href="/movers/streaks?dir=up&amp;span=weeks&amp;sort=move&amp;size=mega">Mega</a>' in menu
    assert menu.count('role="menuitemradio"') == 6 and 'aria-checked="false"' in menu
    assert "Your own stocks always show" not in html                                                                  # no longer true: the size choice applies to them too


def test_ios_touches_search_cancel_tab_icon_and_round_ticks(client):
    sign_in(client)
    uid = db.get_or_create_user("a@x.com")["id"]
    db.set_subscriptions(uid, {"TCS.NS": 3.0})
    wl = client.get("/watchlist").get_data(as_text=True)
    assert 'id="search-cancel"' in wl and 'id="filter"' in wl and 'class="tabbar"' in wl and 'class="fp"' in wl
    js = client.get(re.search(r'/static/watchlist\.js\?v=\d+', wl).group(0)).get_data(as_text=True)
    assert "search-cancel" in js and 'dispatchEvent(new Event("input"' in js
    css = client.get(re.search(r'/static/style\.css\?v=\d+', wl).group(0)).get_data(as_text=True)
    assert '.th-pick input[type="checkbox"] { appearance: none' in css and ".tabbar a[aria-current=\"page\"] .fp" in css
    page = client.get("/themes/defence").get_data(as_text=True)
    assert 'class="th-pick"' in page and "Do your own research before you decide" in page and "stock's details" not in page


# ---------------- the Movers hub: four cards ----------------

def test_the_movers_tab_is_four_cards_that_open_the_detail_pages(client):
    assert client.get("/movers").status_code == 302                                              # signed out: sent to the front page
    sign_in(client)
    html = client.get("/movers").get_data(as_text=True)
    for title in ("Early tracker", "Your stocks", "Your buckets", "Technical patterns"):
        assert title in html
    assert html.count('class="hub-card') == 15 and "Choose stocks" in html and "Make a bucket" in html           # nothing yet: each card invites the first step
    assert 'href="/movers/tracker"' in html and 'href="/movers/patterns"' in html and 'href="/buckets"' in html
    assert "not advice" in html


def test_the_cards_show_live_headlines_from_stored_results(client):
    sign_in(client)
    uid = db.get_or_create_user("a@x.com")["id"]
    db.set_subscriptions(uid, {"TCS.NS": 3.0, "INFY.NS": 3.0})
    bid = db.create_bucket(uid, "Dips", limit=10)
    db.add_bucket_items(bid, [("TCS.NS", 100.0), ("WIPRO.NS", 50.0)], limit=25)
    _store_closes("TCS.NS", [100 + i * 0.5 for i in range(260)])
    from buydips import screener, tracker
    today = datetime.now(timezone.utc).date().isoformat()
    def stored(sym, ret):
        return {"symbol": sym, "market": "India", "as_of": today, "close": 100.0 + ret, "liq": 1e9,
                "closes": screener.pack_closes([100.0] * 255 + [100.0 + ret * i / 5 for i in range(1, 6)])}
    db.save_screen([stored("RELIANCE.NS", 6.0), stored("ITC.NS", -9.0), stored("SBIN.NS", -12.0)])
    tracker.forget()
    html = client.get("/movers").get_data(as_text=True)
    assert re.search(r'hub-big">3</span>\s*<span class="hub-line">stocks rose or fell this week', html)       # the same three the tracker list holds
    assert "1 rising" in html and "2 falling" in html
    assert "1</span>\n      <span class=\"hub-line\">bucket, 2 stocks" in html or "bucket, 2 stocks" in html
    assert 'href="/movers/tracker?only=1"' in html and "of 3</small>" in html                                    # two watched plus one more from the bucket
    assert "of your stock has something new on its chart" in html and "2 too new to read" in html     # only TCS has a year of prices; the other two are named as too new


def test_welcome_and_email_notes_are_forwarded_from_the_hub_to_the_tracker(client):
    sign_in(client)
    uid = db.get_or_create_user("a@x.com")["id"]
    db.set_subscriptions(uid, {"TCS.NS": 3.0})
    r = client.get("/movers?welcome=1")
    assert r.status_code == 302 and "/movers/streaks" in r.headers["Location"] and "scope=mine" in r.headers["Location"] and "welcome=1" in r.headers["Location"]
    assert "You're all set" in client.get("/movers?welcome=1", follow_redirects=True).get_data(as_text=True)


def test_the_patterns_page_explains_when_empty_and_the_streaks_page_does_not_carry_it(client):
    sign_in(client)
    uid = db.get_or_create_user("a@x.com")["id"]
    empty = client.get("/movers/patterns").get_data(as_text=True)
    assert "Technical patterns" in empty and "aren't following any stocks" in empty and "Find stocks by chart signals" in empty
    db.set_subscriptions(uid, {"TCS.NS": 3.0})
    _store_closes("TCS.NS", [100 + i * 0.5 for i in range(260)])
    assert 'id="tr-yours-h"' in client.get("/movers/patterns").get_data(as_text=True)
    streaks = client.get("/movers/streaks").get_data(as_text=True)
    assert 'id="tr-yours-h"' not in streaks and 'href="/movers/tracker"' in streaks and "Steady movers" in streaks
    assert client.application.test_client().get("/movers/patterns").status_code == 302


def test_the_flows_tile_sits_in_the_stocks_section_and_the_bar_has_no_flows_tab(client):
    from buydips import db, flows
    sign_in(client)
    html = client.get("/movers").get_data(as_text=True)
    stocks = html.split('<h2 class="hub-sec">Stocks</h2>')[1].split('<h2 class="hub-sec">Mutual funds</h2>')[0]
    assert 'href="/movers/flows"' in stocks and "Insider flows" in stocks and "What company insiders in US stocks bought and sold" in stocks and 'href="/movers/flows"' not in html.split('<nav class="tabbar"')[1]
    db.sector_notes_save(flows.TAG_US_DAY, "2026-12-04", {"day": [{"buy": 6.36, "sell": 283.9, "buyers": 2, "sellers": 9, "stocks": 11, "filings": 28}]})
    assert "US insiders sold $283.9m and bought $6.36m, 4 Dec 2026" in client.get("/movers").get_data(as_text=True)


def test_each_card_has_decorative_artwork_that_is_hidden_from_screen_readers_and_loads_nothing(client):
    sign_in(client)
    html = client.get("/movers").get_data(as_text=True)
    hub = html.split('<ul class="hub">')[1].split("</ul>")[0]
    assert hub.count('class="hub-art"') == 8 and hub.count('aria-hidden="true" focusable="false"') == 8
    assert "http" not in hub.replace("http://www.w3.org", "") and "<img" not in hub and "url(" not in hub        # inline drawings: no requests
    funds = html.split('<h2 class="hub-sec">Mutual funds</h2>')[1].split("</ul>")[0]
    assert funds.count('class="hub-art"') == 6 and funds.count('aria-hidden="true" focusable="false"') == 6 and "http" not in funds.replace("http://www.w3.org", "") and "url(" not in funds     # every fund tile has its own drawing too


def test_the_cards_open_their_own_pages_not_a_scroll_position(client):
    sign_in(client)
    html = client.get("/movers").get_data(as_text=True)
    hub = html.split('<ul class="hub">')[1].split("</ul>")[0]
    assert "#" not in "".join(re.findall(r'<a class="hub-card[^>]*href="([^"]+)"', hub))                 # no anchors: nothing scrolls
    assert re.search(r"\.hub-card:hover[^{]*\{ color: #fff", (Path(__file__).parent.parent / "buydips/static/style.css").read_text())   # taps do not turn the text green


def test_the_scoped_pages_show_only_the_market_or_only_your_stocks(client):
    sign_in(client)
    uid = db.get_or_create_user("a@x.com")["id"]
    db.set_subscriptions(uid, {"TCS.NS": 3.0})
    scan_saved()
    market = client.get("/movers/streaks?scope=market").get_data(as_text=True)
    assert "<h1>Steady movers</h1>" in market and 'id="others"' in market and 'id="mine"' not in market and "How your stocks did this week" not in market
    mine = client.get("/movers/streaks?scope=mine").get_data(as_text=True)
    assert "<h1>Your streaks</h1>" in mine and 'id="mine"' in mine and 'id="others"' not in mine and "How your stocks did this week" in mine
    both = client.get("/movers/streaks").get_data(as_text=True)
    assert 'id="mine"' in both and 'id="others"' in both
    assert "scope=market" in market.split('class="mv-bar"')[1].split("</nav>")[0]                       # the switches keep the page you are on
    assert "scope=mine" in mine.split('class="mv-bar"')[1].split("</nav>")[0]


def test_pages_slide_like_ios_into_and_out_of_a_page_but_tabs_do_not(client):
    root = Path(__file__).parent.parent / "buydips"
    css, js = (root / "static/style.css").read_text(), (root / "static/nav.js").read_text()
    for name in ("ios-push-in", "ios-push-out", "ios-pop-in", "ios-pop-out"):
        assert f"@keyframes {name}" in css
    assert "@view-transition { navigation: auto; }" in css and "prefers-reduced-motion: no-preference" in css and "active-view-transition-type(push)" in css
    assert '"pageswap"' in js and '"pagereveal"' in js and "skipTransition" in js
    assert 'src="/static/nav.js' in client.get("/").get_data(as_text=True)


def test_settings_links_to_the_terms_and_the_hub_names_match_where_cards_go(client):
    sign_in(client)
    assert 'href="/terms"' in client.get("/settings").get_data(as_text=True)
    hub = client.get("/movers").get_data(as_text=True)
    assert "Your stocks" in hub and "See the charts" in hub and "chart read" not in hub


def test_stock_cards_lead_to_the_stock_page_and_indexes_stay_plain_text(client):
    sign_in(client)
    uid = db.get_or_create_user("a@x.com")["id"]
    db.set_subscriptions(uid, {"TCS.NS": 3.0, "^NSEI": 3.0})
    bid = db.create_bucket(uid, "Dips", limit=10)
    db.add_bucket_items(bid, [("TCS.NS", 100.0)], limit=25)
    _store_closes("TCS.NS", [100 + i * 0.5 for i in range(260)])
    db.save_movers("2026-11-28", [result("INFY.NS", "up", 2, 6.0)])
    for path in ("/movers/streaks", "/movers/tracker", "/movers/patterns", f"/buckets/{bid}", "/watchlist"):
        html = client.get(path).get_data(as_text=True)
        assert 'href="/stock/TCS.NS"' in html or 'href="/stock/INFY.NS"' in html, path
    assert 'href="/stock/^NSEI"' not in client.get("/watchlist").get_data(as_text=True)
    from buydips.web import _stock_link
    assert 'href="/stock/AAPL"' in str(_stock_link("AAPL", "Apple", "x", stretch=True)) and "sl-card" in str(_stock_link("AAPL", "Apple", "x", stretch=True))
    assert "href" not in str(_stock_link("^NSEI", "Nifty 50", "x"))


# ---------------------------------------------------------------- waking up: a quiet stock that jumps on heavy volume (the Bajaj Healthcare case)

def quiet_then_jump(jump_ago=3, jump=8.0, vol_x=16.0, extra_after=0.0, days=200, from_top=False):
    """Daily rows: months of drifting in a narrow range on steady volume, then one day up `jump`% on `vol_x` times the usual volume `jump_ago` sessions back."""
    rows, d, price = [], FRIDAY - timedelta(days=days), 100.0
    n = 0
    while d <= FRIDAY:
        if d.weekday() < 5:
            rows.append([d.isoformat(), 100.0 + (n % 5) * 1.5, 100_000.0])
            n += 1
        d += timedelta(days=1)
    i = len(rows) - 1 - jump_ago
    if from_top:
        rows[i - 1][1] = 106.0
    rows[i][1] = rows[i - 1][1] * (1 + jump / 100)
    rows[i][2] = 100_000.0 * vol_x
    for k in range(i + 1, len(rows)):
        rows[k][1] = rows[i][1] * (1 + extra_after / 100)
    return [tuple(r) for r in rows]


def test_a_quiet_stock_that_jumps_on_heavy_volume_is_flagged_even_though_no_weekly_streak_exists():
    rows = quiet_then_jump()
    assert movers.classify(rows, "India", SATURDAY) is None                      # the weekly rules see nothing: one 8% day is no streak
    m = movers.classify_wake(rows, "India", SATURDAY)
    assert m and m["span"] == "wake" and m["kind"] == "up" and m["w1"] == pytest.approx(8.0, abs=0.1) and m["w2"] >= 15 and m["w3"] == 3.0


def test_waking_up_needs_the_volume_the_quiet_spell_and_a_recent_jump():
    assert movers.classify_wake(quiet_then_jump(vol_x=2.0), "India", SATURDAY) is None          # no heavy trading behind it
    assert movers.classify_wake(quiet_then_jump(jump=3.0), "India", SATURDAY) is None           # too small a move
    assert movers.classify_wake(quiet_then_jump(jump_ago=15), "India", SATURDAY) is None        # too long ago
    assert movers.classify_wake(quiet_then_jump(jump=40.0), "India", SATURDAY) is None          # 40% in a day is more often a split
    assert movers.classify_wake(quiet_then_jump(extra_after=150.0), "India", SATURDAY) is None  # it has already run away
    assert movers.classify_wake(quiet_then_jump(extra_after=-12.0), "India", SATURDAY) is None  # the jump was given straight back
    noisy = [(d, c * (1.5 if i % 2 else 1.0), v) for i, (d, c, v) in enumerate(quiet_then_jump())]
    assert movers.classify_wake(noisy, "India", SATURDAY) is None                                # it was never quiet to begin with


def test_waking_up_ignores_company_size_but_not_thin_trading():
    rows = quiet_then_jump()
    assert movers.classify_wake(rows, "India", SATURDAY)
    thin = [(d, c, v / 1000) for d, c, v in rows]
    assert movers.classify_wake(thin, "India", SATURDAY) is None
    assert movers.classify_wake(thin, "India", SATURDAY, check_liquidity=False)


def test_a_scan_counts_stocks_that_woke_up():
    data = {"RELIANCE.NS": quiet_then_jump(), "TCS.NS": series(0, 0, 0)}
    results, stats = movers.scan(list(data), SATURDAY, lambda b: {s: data[s] for s in b}, lambda s: None)
    assert [r["symbol"] for r in results if r["span"] == "wake"] == ["RELIANCE.NS"] and stats["woke"] == 1
