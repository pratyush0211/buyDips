"""Mutual funds from AMFI: reading its files, the fund page, the search and the preview card."""
from datetime import date, timedelta

import pytest

from buydips import db, funds
from tests.test_web import client  # noqa: F401

NAVALL = """Scheme Code;ISIN Div Payout/ ISIN Growth;ISIN Div Reinvestment;Scheme Name;Plan;Option;Net Asset Value;Date

Open Ended Schemes(Equity Scheme - Large Cap Fund)

Axis Mutual Fund

100001;INF000A00001;-;Axis Bluechip Fund;Direct Plan;Growth Option;62.5000;03-Dec-2026
100002;INF000A00002;-;Axis Bluechip Fund;Direct Plan;IDCW Option;21.1000;03-Dec-2026
100003;INF000A00003;-;Axis Bluechip Fund;Regular Plan;Growth Option;55.2500;03-Dec-2026
100004;INF000A00004;-;Axis Old Fund;Direct Plan;Growth Option;10.0000;02-Jul-2018

Open Ended Schemes(Debt Scheme - Liquid Fund)

PPFAS Mutual Fund

100005;INF000B00001;-;Parag Parikh Liquid Fund;Direct Plan;Growth Option;1591.9551;03-Dec-2026
100006;INF000B00002;-;Bad Row Fund;Direct Plan;Growth Option;N.A.;03-Dec-2026
"""


def test_the_amfi_file_is_read_keeping_only_current_growth_schemes():
    rows = funds.parse_navall(NAVALL)
    assert [r["code"] for r in rows] == ["100001", "100003", "100005"]               # no IDCW, no matured scheme, no row without a NAV
    r = rows[0]
    assert (r["amc"], r["category"], r["plan"], r["nav"], r["nav_date"], r["isin"]) == ("Axis Mutual Fund", "Equity Scheme - Large Cap Fund", "Direct", 62.5, "2026-12-03", "INF000A00001")
    assert rows[2]["amc"] == "PPFAS Mutual Fund" and rows[2]["category"] == "Debt Scheme - Liquid Fund"


def test_history_is_read_for_wanted_codes_only_and_series_round_trip():
    lines = ["Scheme Code;NAV Name;Plan;Option;ISIN;ISIN;Net Asset Value;Date", "", "100001;x;Direct Plan;GROWTH;I;;60.00;01-Dec-2026", "100001;x;Direct Plan;GROWTH;I;;61.00;02-Dec-2026", "999;x;d;g;I;;5;01-Dec-2026"]
    got = funds.parse_history(lines, {"100001"})
    assert got == {"100001": {"2026-12-01": 60.0, "2026-12-02": 61.0}}
    assert funds.unpack(funds.pack(got["100001"])) == got["100001"] and funds.unpack("garbage") == {}


def test_moves_use_calendar_periods_and_skip_ones_the_history_does_not_reach():
    end = date(2026, 12, 3)
    series = {(end - timedelta(days=i)).isoformat(): 100 + (400 - i) * 0.1 for i in range(400)}
    m = {x["label"]: x for x in funds.moves(series)}
    assert set(m) == {"1D", "1W", "1M", "3M", "6M", "1Y"} and "3Y" not in m
    assert m["1Y"]["pct"] == pytest.approx((series["2026-12-03"] / series["2025-12-03"] - 1) * 100) and m["1W"]["tone"] == "up"
    assert funds.moves({}) == [] and funds.change_since({"2026-12-03": 5.0}, 30) is None


@pytest.fixture
def stored():
    db.init_db()
    end = date(2026, 12, 3)
    out = []
    for r in funds.parse_navall(NAVALL):
        ser = {(end - timedelta(days=i)).isoformat(): r["nav"] * (1 - i * 0.0005) for i in range(400)}
        out.append({**r, "series": funds.pack(ser)})
    db.funds_save(out)


def test_search_finds_funds_by_words_in_any_order_and_prefers_the_direct_plan(client, stored):
    assert [r["code"] for r in db.fund_search("axis bluechip")] == ["100001", "100003"]
    assert [r["code"] for r in db.fund_search("bluechip axis")] == ["100001", "100003"] and db.fund_search("zzz") == [] and db.fund_search("") == []
    api = client.get("/api/funds?q=parag")
    assert api.status_code == 200 and api.get_json()[0]["c"] == "100005" and client.get("/api/funds?q=a").get_json() == []
    page = client.get("/search?type=funds&q=axis").get_data(as_text=True)
    assert 'href="/fund/100001"' in page and "Axis Bluechip Fund" in page and "Find a mutual fund" in page and "Mutual funds</h2>" not in page
    both = client.get("/search?q=axis").get_data(as_text=True)                      # no type: stocks and funds in two groups
    assert "Stocks</h2>" in both and "Mutual funds</h2>" in both and 'href="/stock/AXISBANK.NS"' in both and 'href="/fund/100001"' in both
    only = client.get("/search?type=stocks&q=axis").get_data(as_text=True)
    assert 'href="/stock/AXISBANK.NS"' in only and "/fund/100001" not in only


def test_the_fund_page_shows_nav_moves_chart_source_and_preview_tags(client, stored):
    html = client.get("/fund/100001").get_data(as_text=True)
    assert "Axis Bluechip Fund" in html and "Axis Mutual Fund" in html and "62.50" in html and "NAV on 03 Dec 2026" in html and "Direct plan" in html
    assert "How it has moved" in html and "<span>1Y</span>" in html and "tx-line" in html and "Source: AMFI India" in html and "Equity Scheme - Large Cap Fund" in html
    assert 'og:image" content="' in html and "/fund/100001/link.png" in html and "data-share" in html
    assert client.get("/fund/999999").status_code == 404 and client.get("/fund/abc").status_code == 404


def test_the_fund_preview_card_is_a_png(client, stored):
    r = client.get("/fund/100001/link.png")
    assert r.status_code == 200 and r.data[:8] == b"\x89PNG\r\n\x1a\n" and client.get("/fund/999999/link.png").status_code == 404


def test_the_home_search_is_one_box_for_stocks_and_funds(client):
    html = client.get("/").get_data(as_text=True)
    assert "data-gsearch" in html and "data-gs-kind" not in html and "Find a stock or fund" in html
    js = (__import__("pathlib").Path(__file__).parent.parent / "buydips/static/gsearch.js").read_text()
    assert "/api/funds" in js and "/catalog.json" in js and "Mutual funds" in js


def _sign_in(client):
    from tests.test_web import sign_in
    sign_in(client)
    return db.get_or_create_user("a@x.com")["id"]


def test_following_a_fund_is_kept_apart_from_stocks_and_shows_on_the_watchlist(client, stored):
    from tests.test_web import csrf
    uid = _sign_in(client)
    page = client.get("/fund/100001").get_data(as_text=True)
    assert "Add to watchlist" in page and 'action="/fund/100001/watch"' in page
    tok = csrf(client, "/fund/100001")
    r = client.post("/fund/100001/watch", data={"csrf": tok, "on": "1"})
    assert r.status_code == 302 and "saved=watch" in r.headers["Location"]
    assert db.fund_subs_get(uid) == {"100001": 1.0} and db.get_subscriptions(uid) == {}          # equity fund: 1% alert; stock list untouched
    assert "On your watchlist" in client.get("/fund/100001?saved=watch").get_data(as_text=True)
    wl = client.get("/watchlist").get_data(as_text=True)
    assert "Axis Bluechip Fund" in wl and "62.50" in wl and 'href="/fund/100001"' in wl and "first-run" not in wl and "Let's set up your alerts" not in wl
    client.post("/watchlist", data={"csrf": csrf(client, "/watchlist"), "sym": ["TCS.NS"], "th_TCS.NS": "3"})      # saving the stock list leaves funds alone
    assert db.fund_subs_get(uid) == {"100001": 1.0}
    client.post("/fund/100001/watch", data={"csrf": tok, "on": "0"})
    assert db.fund_subs_get(uid) == {} and client.post("/fund/999999/watch", data={"csrf": tok, "on": "1"}).status_code == 404


def test_debt_funds_start_with_no_alert_and_the_limit_counts_funds_and_stocks(client, stored, monkeypatch):
    from buydips import config
    from tests.test_web import csrf
    assert funds.default_alert("Debt Scheme - Liquid Fund") is None and funds.default_alert("Hybrid Scheme - Aggressive") == 0.75 and funds.default_alert("Equity Scheme - Flexi Cap") == 1.0
    uid = _sign_in(client)
    tok = csrf(client, "/fund/100005")
    client.post("/fund/100005/watch", data={"csrf": tok, "on": "1"})
    assert db.fund_subs_get(uid) == {"100005": None}
    monkeypatch.setattr(config, "MAX_WATCHLIST_ITEMS", 1)
    assert client.post("/fund/100001/watch", data={"csrf": tok, "on": "1"}).status_code == 400


def test_deleting_an_account_removes_followed_funds(stored):
    uid = db.get_or_create_user("gone@x.com")["id"]
    db.fund_sub_set(uid, "100001", 1.0)
    db.delete_user(uid)
    assert db.fund_subs_get(uid) == {}


def _stored_with_drop(code="100001", drop=0.02):
    end = date(2026, 12, 3)
    r = [x for x in funds.parse_navall(NAVALL) if x["code"] == code][0]
    ser = {(end - timedelta(days=i)).isoformat(): r["nav"] for i in range(1, 30)}
    ser[end.isoformat()] = r["nav"] * (1 - drop)
    db.init_db()
    db.funds_save([{**r, "nav": r["nav"] * (1 - drop), "series": funds.pack(ser)}])


def test_a_fund_alert_goes_out_once_when_the_nav_falls_past_the_level(stored):
    from buydips import fundalerts
    uid = db.get_or_create_user("a@x.com")["id"]
    _stored_with_drop(drop=0.02)
    db.fund_sub_set(uid, "100001", 1.0)
    db.fund_sub_set(uid, "100005", None)                                   # a fund with no alert level is never emailed
    sent = []
    send = lambda to, subject, body, unsubscribe_url=None, html=None: sent.append((to, subject, body, html)) or True
    out = fundalerts.run(send)
    assert out == {"people": 1, "emails": 1} and sent[0][0] == "a@x.com"
    assert "Axis Bluechip Fund" in sent[0][1] and "2.00%" in sent[0][1] and "/fund/100001" in sent[0][2] and "Fund alert" in sent[0][3]
    assert fundalerts.run(send)["emails"] == 0 and len(sent) == 1           # the same NAV is not alerted twice


def test_no_fund_alert_for_a_small_fall_a_stale_nav_or_a_failed_send(stored):
    from buydips import fundalerts
    uid = db.get_or_create_user("a@x.com")["id"]
    db.fund_sub_set(uid, "100001", 1.0)
    _stored_with_drop(drop=0.004)                                          # 0.4% is under the 1% level
    boom = []
    assert fundalerts.run(lambda *a, **k: boom.append(1) or True)["emails"] == 0 and boom == []
    _stored_with_drop(drop=0.03)
    assert fundalerts.run(lambda *a, **k: True, newest="2026-12-04")["emails"] == 0      # this fund did not publish on the newest date: skipped
    assert fundalerts.run(lambda *a, **k: False)["emails"] == 0                           # a failed send is not recorded, so it is retried
    assert fundalerts.run(lambda *a, **k: True)["emails"] == 1


def test_a_fund_in_a_bucket_counts_toward_its_average_and_shows_on_its_page(client, stored):
    from tests.test_web import csrf
    uid = _sign_in(client)
    bid = db.create_bucket(uid, "Mixed", limit=10)
    page = client.get("/fund/100001").get_data(as_text=True)
    assert "Add to a bucket" in page and 'action="/fund/100001/bucket"' in page and "Mixed" in page
    tok = csrf(client, "/fund/100001")
    r = client.post("/fund/100001/bucket", data={"csrf": tok, "bucket": str(bid)})
    assert r.status_code == 302 and "saved=bucket" in r.headers["Location"]
    assert [f["code"] for f in db.bucket_funds_for([bid])[bid]] == ["100001"] and db.bucket_items_for([bid])[bid] == []
    assert "Already in" in client.get("/fund/100001").get_data(as_text=True)
    assert client.post("/fund/100001/bucket", data={"csrf": tok, "bucket": str(bid)}).status_code == 302          # adding twice is harmless
    assert len(db.bucket_funds_for([bid])[bid]) == 1
    # a day later the NAV is 5% higher: the bucket shows +5.0% and the average includes it
    f = db.fund_get("100001")
    series = funds.unpack(f["series"]); series["2026-12-04"] = f["nav"] * 1.05
    db.funds_save([{**{k: f[k] for k in ("code", "name", "amc", "category", "plan", "isin", "nav_date")}, "nav": f["nav"] * 1.05, "series": funds.pack(series)}])
    html = client.get(f"/buckets/{bid}").get_data(as_text=True)
    assert "Mutual funds" in html and 'href="/fund/100001"' in html and "+5.0%" in html and "NAV when added" in html
    lst = client.get("/buckets").get_data(as_text=True)
    assert "Mixed" in lst and "+5.00%" in lst and "1 holding" in lst
    client.post(f"/buckets/{bid}/fund/100001/remove", data={"csrf": csrf(client, f"/buckets/{bid}")})
    assert db.bucket_funds_for([bid])[bid] == []


def test_deleting_a_bucket_or_account_removes_its_funds(stored):
    uid = db.get_or_create_user("gone@x.com")["id"]
    bid = db.create_bucket(uid, "B", limit=5)
    db.add_bucket_fund(bid, "100001")
    assert db.add_bucket_fund(bid, "100001") is False and db.add_bucket_fund(bid, "nope") is False
    db.delete_bucket(bid)
    assert db.bucket_funds_for([bid])[bid] == []
    bid2 = db.create_bucket(uid, "C", limit=5)
    db.add_bucket_fund(bid2, "100003")
    db.delete_user(uid)
    assert db.bucket_funds_for([bid2])[bid2] == []


def test_fund_alerts_show_in_the_alerts_tab_and_on_the_bell(client, stored):
    from buydips import fundalerts
    uid = _sign_in(client)
    _stored_with_drop(drop=0.02)
    db.fund_sub_set(uid, "100001", 1.0)
    assert db.get_user_with_badges(uid)["bell_n"] == 0
    fundalerts.run(lambda *a, **k: True)
    assert db.get_user_with_badges(uid)["bell_n"] == 1
    html = client.get("/alerts").get_data(as_text=True)
    assert "Axis Bluechip Fund" in html and 'href="/fund/100001"' in html and "2.00%" in html and "NAV" in html and "No alerts yet" not in html
    assert db.get_user_with_badges(uid)["bell_n"] == 0                                    # opening the tab marks them seen


def test_what_if_works_out_a_lump_sum_and_a_monthly_sip_from_the_nav_history():
    end = date(2026, 12, 3)
    series = {(end - timedelta(days=i)).isoformat(): 100.0 + (400 - i) * 0.25 for i in range(401)}      # a steady climb
    w = funds.what_if(series, 10000, 12)
    assert w["lump_value"] > 10000 and w["lump_pct"] > 0 and w["sip_in"] == 120000 and w["sip_value"] > 120000 and w["months"] == 12
    assert w["lump_pct"] > w["sip_pct"]                                                          # a steady climb rewards the earlier money
    assert funds.what_if(series, 10000, 36) is None and funds.what_if({}, 10000, 6) is None and funds.what_if(series, 0, 6) is None
    flat = {(end - timedelta(days=i)).isoformat(): 50.0 for i in range(400)}
    f = funds.what_if(flat, 5000, 6)
    assert round(f["lump_value"]) == 5000 and round(f["sip_pct"], 6) == 0


def test_the_fund_page_shows_the_what_if_only_for_periods_the_history_reaches(client, stored):
    html = client.get("/fund/100001").get_data(as_text=True)
    assert "If you had invested" in html and "All at once" in html and "Every month" in html and "Past results only" in html
    assert 'href="/fund/100001?p=6&amp;x=10000#fw"' in html and "3 years" not in html          # the stored history is about 13 months
    assert "If you had invested" in client.get("/fund/100001?p=6&x=25000").get_data(as_text=True)
    assert client.get("/fund/100001?x=junk").status_code == 200


def test_a_shared_bucket_lists_its_funds_and_counts_them_in_the_average_only_if_the_owner_chose(client, stored):
    uid = _sign_in(client)
    bid = db.create_bucket(uid, "Mixed", limit=10)
    db.add_bucket_fund(bid, "100001")
    token = "tok123abc"
    db.set_share(bid, token, False)
    anon = client.application.test_client()
    html = anon.get(f"/b/{token}").get_data(as_text=True)
    assert "Axis Bluechip Fund" in html and "1 holding" in html and "mkt-MF" in html and "Average since added" not in html
    assert anon.get(f"/b/{token}/story.png").status_code == 200 and anon.get(f"/b/{token}/link.png").status_code == 200
    db.set_share(bid, token, True)
    f = db.fund_get("100001")
    series = funds.unpack(f["series"]); series["2026-12-04"] = f["nav"] * 1.1
    db.funds_save([{**{k: f[k] for k in ("code", "name", "amc", "category", "plan", "isin", "nav_date")}, "nav": f["nav"] * 1.1, "series": funds.pack(series)}])
    assert "+10.00%" in anon.get(f"/b/{token}").get_data(as_text=True)


def _market_of_funds():
    """Eight Direct equity funds in one category (growing at different rates, one with a recent drop), each with a Regular twin growing a bit slower, plus a debt fund."""
    from buydips import fundstats
    fundstats.forget()
    db.init_db()
    end = date(2026, 12, 3)
    rows = []
    for i in range(8):
        for plan, slow in (("Direct", 0.0), ("Regular", 0.00012)):
            rate = 0.0006 + i * 0.0002 - slow
            ser = {(end - timedelta(days=k)).isoformat(): 100 * (1 + rate) ** (400 - k) for k in range(401)}
            if i == 0 and plan == "Direct":
                ser = {d: v * (0.9 if d >= "2026-11-20" else 1.0) for d, v in ser.items()}            # a 10% drop in the last two weeks
            nav = ser[end.isoformat()]
            rows.append({"code": f"2000{i}{plan[0]}".replace("D", "1").replace("R", "2"), "name": f"Test Equity Fund {i}", "amc": "Test Mutual Fund", "category": "Equity Scheme - Flexi Cap Fund",
                         "plan": plan, "isin": None, "nav": nav, "nav_date": end.isoformat(), "series": funds.pack(ser)})
    debt = {(end - timedelta(days=k)).isoformat(): 10 * (1.0002) ** (400 - k) for k in range(401)}
    rows.append({"code": "30001", "name": "Test Liquid Fund", "amc": "Test Mutual Fund", "category": "Debt Scheme - Liquid Fund", "plan": "Direct", "isin": None,
                 "nav": debt[end.isoformat()], "nav_date": end.isoformat(), "series": funds.pack(debt)})
    db.funds_save(rows)
    return rows


def test_the_rankings_compare_funds_within_their_own_kind_and_count_direct_plans_once():
    from buydips import fundstats
    _market_of_funds()
    rows = fundstats.load()
    assert len(rows) == 17
    up = fundstats.movers(rows, "1m", "equity", "up", 3)
    assert [r["plan"] for r in up] == ["Direct"] * 3 and up[0]["name"] == "Test Equity Fund 7" and fundstats.movers(rows, "1m", "debt", "up")[0]["name"] == "Test Liquid Fund"
    down = fundstats.movers(rows, "1m", "equity", "down", 1)
    assert down[0]["name"] == "Test Equity Fund 0" and down[0]["move"] < -5
    dips = fundstats.dips(rows, "equity")
    assert [r["name"] for r in dips] == ["Test Equity Fund 0"] and dips[0]["dd"] < -9
    lead = fundstats.leaders(rows, "equity", 3)
    assert lead["top"][0]["name"] == "Test Equity Fund 7" and lead["top"][0]["edge"] > 0 and lead["bottom"][0]["name"] == "Test Equity Fund 0" and lead["categories"] == 1
    gaps = fundstats.plan_gaps(rows)
    assert gaps["count"] == 8 and 2 < gaps["median"] < 10 and gaps["rows"][0]["gap"] > 0 and gaps["rows"][-1]["name"] == "Test Equity Fund 0"        # Direct beat Regular by a few points; the dipped one is last


def test_fund_ranking_pages_and_the_explore_tiles(client):
    _market_of_funds()
    for path, text in (("/funds/movers", "Test Equity Fund 7"), ("/funds/movers?g=debt&p=1w", "Test Liquid Fund"), ("/funds/movers?d=down&p=1m", "Test Equity Fund 0"),
                       ("/funds/dips", "Test Equity Fund 0"), ("/funds/leaders", "Furthest ahead"), ("/funds/plans", "Direct plan earned")):
        html = client.get(path).get_data(as_text=True)
        assert text in html and "Source: AMFI India" in html, path
    assert client.get("/funds/nonsense").status_code == 404
    uid = _sign_in(client)
    db.fund_sub_set(uid, "200001", 1.0)
    hub = client.get("/movers").get_data(as_text=True)
    assert "Funds on the move" in hub and "Funds in a dip" in hub and "Beating its category" in hub and "Direct vs Regular" in hub and "Your funds" in hub
    assert "Test Equity Fund 7 led equity funds this month" in hub and "1</span>" in hub and "fund on your watchlist" in hub


def test_the_fund_tiles_say_soon_before_any_funds_are_loaded(client):
    from buydips import fundstats
    fundstats.forget()
    _sign_in(client)
    hub = client.get("/movers").get_data(as_text=True)
    assert "Funds on the move" in hub and "Fund prices are being loaded" in hub
    assert "being loaded" in client.get("/funds/movers").get_data(as_text=True)


def test_the_weekly_email_has_a_funds_section_and_goes_to_people_who_follow_only_funds(stored):
    from buydips import movers
    uid = db.get_or_create_user("a@x.com")["id"]
    db.set_brief_email(uid, True)
    _stored_with_drop(drop=0.02)
    db.fund_sub_set(uid, "100001", 1.0)
    sent = []
    send = lambda to, subject, body, unsubscribe_url=None, html=None: sent.append((to, subject, body, html)) or True
    assert movers.send_weekly_emails(send, "2026-12-05") == 1
    to, subject, body, html = sent[0]
    assert to == "a@x.com" and "your funds" in subject.lower() and "YOUR FUNDS" in body and "Axis Bluechip Fund" in body and "-2.0%" in body and "Your funds" in html
    rows = movers._fund_week_rows(uid)
    assert rows and rows[0]["name"] == "Axis Bluechip Fund" and rows[0]["pct"] < 0 and rows[0]["url"].endswith("/fund/100001")


def test_the_comparison_date_is_the_one_most_funds_share_not_the_newest():
    assert funds.modal_date(["2026-12-03"] * 5 + ["2026-12-04"] + ["2026-12-06"]) == "2026-12-03" and funds.modal_date([]) is None


def _ter_row(name, d, r, on="2026-12-03", cat="Equity Schemes - Flexi Cap Fund"):
    return {"Scheme_Name": name, "D_TER": d, "R_TER": r, "TER_Date": f"{on}T00:00:00.000Z", "SchemeCat_Desc": cat}


def test_expense_ratios_are_matched_by_scheme_name_and_the_newest_day_wins():
    rows = [_ter_row("Axis Bluechip Fund", "0.50", "1.60", "2026-12-01"), _ter_row("Axis Bluechip Fund", "0.55", "1.70", "2026-12-03"),
            _ter_row("Junk Fund", "", ""), _ter_row("Clash Fund", "0.4", "1.0", cat="A"), _ter_row("Clash Fund", "0.9", "2.0", cat="B")]
    ter = funds.parse_ter(rows)
    assert ter[funds.norm_name("Axis Bluechip Fund")] == {"d": 0.55, "r": 1.7, "on": "2026-12-03", "cat": "Equity Schemes - Flexi Cap Fund"}
    assert funds.norm_name("Junk Fund") not in ter and funds.norm_name("Clash Fund") not in ter          # no figure / two schemes disagree: left out, not guessed
    got = funds.match_ter([{"code": "1", "name": "Axis  Bluechip Fund"}, {"code": "2", "name": "Unknown Fund"}], ter)
    assert got == [{"code": "1", "ter_direct": 0.55, "ter_regular": 1.7, "as_of": "2026-12-03"}]
    c = funds.fee_cost(0.55, 1.7)
    assert c["direct"] > c["regular"] and round(c["gap"]) == round(c["direct"] - c["regular"]) and 8 < c["gap_pct"] < 12


def test_the_fund_page_shows_the_fee_and_how_it_compares_with_its_category(client):
    from buydips import fundstats
    _market_of_funds()
    db.fund_fees_save([{"code": "200001", "ter_direct": 0.6, "ter_regular": 2.1, "as_of": "2026-12-03"}, {"code": "200002", "ter_direct": 0.6, "ter_regular": 2.1, "as_of": "2026-12-03"}])
    fundstats.load()                                                      # warm, as the first visitor would have done
    html = client.get("/fund/200001").get_data(as_text=True)
    assert "What it costs" in html and "0.60% a year" in html and "2.10% a year" in html and "illustration, not a forecast" in html and "Expense ratio: AMFI India" in html
    assert "Against its category" in html and "Flexi Cap Fund" in html and "pts" in html and "Rank among its category" in html and "periods." in html
    assert "What it costs" not in client.get("/fund/20000" + "3").get_data(as_text=True)                 # no stored fee for this one: no fee box, and the page still loads
    fundstats.forget()
    assert client.get("/fund/200001").status_code == 200                  # cold cache: the page does not wait, the context just is not there yet


def test_category_context_needs_enough_peers_in_the_same_plan():
    from buydips import fundstats
    _market_of_funds()
    rows = fundstats.load()
    c = fundstats.context(rows, "200001")
    assert c and c["peers"] == 8 and c["plan"] == "Direct" and c["rank"] and c["lines"][-1]["label"] == "1Y"
    assert fundstats.context(rows, "30001") is None and fundstats.context(rows, "nope") is None          # the debt fund is alone in its category


# ---------------- the SIP calculator ----------------

def test_sip_arithmetic_matches_known_figures_and_reads_in_lakh_and_crore():
    from buydips import sip
    p = sip.project(10000, 15, 12)
    assert abs(p["final"] - 4_759_314) < 1 and p["invested"] == 1_800_000 and abs(p["gain"] - (p["final"] - 1_800_000)) < 1e-6 and len(p["by_year"]) == 16
    flat = sip.project(5000, 10, 0)
    assert abs(flat["final"] - 600_000) < 1e-6                                          # no growth: you just get your money back
    stepped = sip.project(10000, 10, 8, 10)
    assert stepped["invested"] > sip.project(10000, 10, 8)["invested"] and stepped["final"] > sip.project(10000, 10, 8)["final"]
    need = sip.needed_monthly(5_000_000, 15, 12)
    assert abs(sip.project(need, 15, 12)["final"] - 5_000_000) < 1
    assert abs(sip.future_cost(2_500_000, 15, 10) - 2_500_000 * 1.1 ** 15) < 1
    assert sip.inr(12345678.9) == "1,23,45,679" and sip.inr(999) == "999" and sip.inr(1000) == "1,000" and sip.inr(100000) == "1,00,000"
    assert sip.short(2_520_000) == "₹25.2 lakh" and sip.short(14_000_000) == "₹1.4 crore" and sip.short(8500) == "₹8,500" and sip.short(10_000_000) == "₹1 crore"
    assert sip.words(4500) == "four thousand five hundred" and sip.words(2_500_000) == "twenty-five lakh" and sip.words(10_000_000) == "one crore" and sip.words(0) == "zero"
    w = sip.waiting(10000, 15, 12, 0)
    assert [x["delay"] for x in w] == [1, 3, 5] and all(x["lost"] > 0 for x in w) and w[2]["lost"] > w[0]["lost"]
    assert [x["delay"] for x in sip.waiting(10000, 3, 12, 0)] == [1]                  # no delay as long as the whole plan
    assert sip.milestones(p["by_year"])[-1]["amount"] == 2_500_000          # 47.6 lakh has passed 25 lakh but not 50
    b = sip.band(10000, 15, 12, 0)
    assert b["low"] < p["final"] < b["high"]


def test_the_sip_page_works_without_scripts_for_a_goal_and_for_a_plain_amount(client):
    html = client.get("/sip").get_data(as_text=True)                                   # the default: just grow my money
    assert "SIP calculator" in html and "Just grow my money" in html and "could become about" in html and "assumption, not a promise" in html
    assert 'src="/static/sip.js' in html and "data-sip" in html and 'aria-pressed="true"' in html
    assert html.index("Just grow my money") < html.index("Child&#39;s education")                 # and it is the first choice
    goal = client.get("/sip?k=edu").get_data(as_text=True)
    assert "put in" in goal and "25 lakh costs today" in goal.replace("&#8377;", "\u20b9").replace("\u20b9", "")
    grow = client.get("/sip?k=grow&m=5000&y=10&r=10").get_data(as_text=True)
    assert "₹5,000 a month for 10 years could become about" in grow
    for bad in ("/sip?y=999&r=abc&c=-5&m=0&k=zzz", "/sip?k=car&y=0", "/sip?s=99&n=99"):
        assert client.get(bad).status_code == 200                                      # nonsense in the address is clamped, never an error
    assert "private, no-store" == client.get("/sip").headers["Cache-Control"]


def test_the_sip_page_can_replay_a_real_funds_history(client, stored):
    r = client.get("/api/fund/100001/series")
    j = r.get_json()
    assert r.status_code == 200 and j["name"] == "Axis Bluechip Fund" and len(j["series"]) > 300 and j["series"][0][0] < j["series"][-1][0]
    assert client.get("/api/fund/999/series").status_code == 404 and client.get("/api/fund/abc/series").status_code == 404
    assert 'data-fund="100001"' in client.get("/sip?fund=100001").get_data(as_text=True) and "data-fund=" not in client.get("/sip?fund=zzz").get_data(as_text=True)


def test_the_sip_planner_is_linked_from_the_footer_the_hub_and_each_fund_page(client, stored):
    assert 'href="/sip"' in client.get("/").get_data(as_text=True)
    assert 'href="/sip?k=grow&amp;m=10000&amp;fund=100001"' in client.get("/fund/100001").get_data(as_text=True)
    _sign_in(client)
    assert "SIP calculator" in client.get("/movers").get_data(as_text=True)


def test_the_landing_page_tells_new_people_about_funds_and_the_sip_planner(client):
    html = client.application.test_client().get("/").get_data(as_text=True)
    for must in ("stocks and mutual funds", "more than 3,000 mutual funds", "Mutual funds</b>", "More than alerts", "SIP calculator", 'href="/sip"', "Which mutual funds can I follow?",
                 "What is the SIP calculator?", "AMFI India", "not yet for mutual funds", "Know when your stocks and funds fall", "Parag Parikh Flexi Cap Fund"):
        assert must in html, must
    assert "price-fall alerts for stocks and mutual funds" in html and "mutual funds you follow" in client.get("/manifest.webmanifest").get_data(as_text=True)


def test_signed_in_people_keep_their_recent_sip_plans_and_can_remove_them(client):
    anon = client.application.test_client()
    assert "Sign in and we keep your last 10 plans" in anon.get("/sip").get_data(as_text=True)
    assert anon.post("/sip/plans", data={"qs": "k=grow"}).status_code == 401 and anon.get("/sip/plans").get_data(as_text=True).count("sip-plan-open") == 0
    uid = _sign_in(client)
    page = client.get("/sip").get_data(as_text=True)
    assert 'data-save="/sip/plans"' in page and "Plans you make here are kept automatically" in page and "data-csrf=" in page
    from tests.test_web import csrf
    tok = csrf(client, "/buckets")
    r = client.post("/sip/plans", data={"csrf": tok, "qs": "k=edu&y=15&r=12&s=8&c=2500000&n=10"})
    first = r.get_json()["id"]
    assert r.status_code == 200 and r.get_json()["ok"] and db.sip_plans_for(uid)[0]["title"] == "Child's education"
    assert "25 lakh today" in db.sip_plans_for(uid)[0]["summary"] and "a month" in db.sip_plans_for(uid)[0]["summary"]
    again = client.post("/sip/plans", data={"csrf": tok, "id": first, "qs": "k=edu&y=20&r=12&s=8&c=2500000&n=10"}).get_json()["id"]
    assert again == first and len(db.sip_plans_for(uid)) == 1 and "20 years" in db.sip_plans_for(uid)[0]["summary"]      # the same visit keeps updating one plan
    grow = client.post("/sip/plans", data={"csrf": tok, "qs": "k=grow&m=5000&y=10&r=10"}).get_json()["id"]
    assert grow != first and [p["title"] for p in db.sip_plans_for(uid)] == ["Just grow my money", "Child's education"]
    assert client.post("/sip/plans", data={"csrf": tok, "qs": "k=grow&m=5000&y=10&r=10"}).get_json()["id"] == grow          # an identical plan is not listed twice
    html = client.get("/sip").get_data(as_text=True)
    assert "Your recent plans" in html and 'href="/sip?k=edu&amp;y=20' in html and f'action="/sip/plans/{first}/remove"' in html
    assert client.post("/sip/plans", data={"qs": "k=grow"}).status_code == 400                       # needs the form token
    rm = client.post(f"/sip/plans/{first}/remove", data={"csrf": tok}, headers={"X-Requested-With": "fetch"})
    assert rm.status_code == 200 and "Child&#39;s education" not in rm.get_data(as_text=True) and [p["id"] for p in db.sip_plans_for(uid)] == [grow]
    other = client.application.test_client()
    uid2 = db.get_or_create_user("b@x.com")["id"]
    db.sip_plan_save(uid2, "k=grow", "Just grow my money", "x")
    assert client.post(f"/sip/plans/{db.sip_plans_for(uid2)[0]['id']}/remove", data={"csrf": tok}).status_code == 302 and len(db.sip_plans_for(uid2)) == 1      # never someone else's


def test_only_the_last_ten_sip_plans_are_kept_and_deleting_the_account_removes_them():
    uid = db.get_or_create_user("a@x.com")["id"]
    for i in range(14):
        db.sip_plan_save(uid, f"k=grow&m={1000 + i}", "Just grow my money", f"plan {i}")
    kept = db.sip_plans_for(uid)
    assert len(kept) == 10 and kept[0]["summary"] == "plan 13" and kept[-1]["summary"] == "plan 4"
    db.delete_user(uid)
    assert db.sip_plans_for(uid) == []


def test_the_sip_result_can_be_shared_as_a_picture_and_the_link_previews_it(client):
    page = client.get("/sip?k=grow&m=5000&y=10&r=10").get_data(as_text=True)
    assert "data-sip-share" in page and 'data-image="/sip/card.png?k=grow&amp;y=10&amp;r=10.0&amp;s=0.0&amp;m=5000"' in page.replace("r=10&amp;s=0&amp;", "r=10.0&amp;s=0.0&amp;") or "/sip/card.png?" in page
    assert 'property="og:image" content="' in page and "/sip/card.png?" in page and "summary_large_image" in page
    for url in ("/sip/card.png?k=grow&m=5000&y=10&r=10", "/sip/card.png?k=edu", "/sip/card.png?k=car&y=4&s=0", "/sip/card.png?y=999&r=zzz"):
        r = client.get(url)
        assert r.status_code == 200 and r.mimetype == "image/png" and r.data[:8] == b"\x89PNG\r\n\x1a\n" and len(r.data) > 8000, url
    assert 'getAttribute("data-image")' in client.get("/static/site.js").get_data(as_text=True) and "sources" in client.get("/static/site.js").get_data(as_text=True)
    js = client.get("/static/sip.js").get_data(as_text=True)
    assert "liveCommas" in js and "savePlan" in js and "data-sip-share" in js


# ---------------------------------------------------------------- what a fund holds

def _portfolio_book(fractions=True, title="Acme Flexi Cap Fund (An open-ended equity scheme)", with_codes=True):
    import openpyxl
    wb = openpyxl.Workbook()
    ws = wb.active
    ws.append([title])
    ws.append([])
    ws.append(["Monthly Portfolio Statement as on October 31, 2026"])
    ws.append(["Name of the Instrument", "ISIN", "Industry / Rating", "Quantity", "Market/Fair Value (Rs. in Lakhs)", "% to Net Assets", "YTM"])
    ws.append(["Equity & Equity related"])
    ws.append(["(a) Listed / awaiting listing on Stock Exchanges"])
    k = 1 if fractions else 100
    for i, (code, name, isin, sec, pct) in enumerate([("HDFB03", "HDFC Bank Limited", "INE040A01034", "Banks", 0.0749), ("ITCL02", "ITC Limited", "INE154A01025", "Diversified FMCG", 0.0549),
                                                      ("ICBK05", "ICICI Bank Limited", "INE090A01021", "Banks", 0.0300), ("TCSL01", "Tata Consultancy Services Limited", "INE467B01029", "IT - Software", 0.0200)]):
        ws.append(([code] if with_codes else []) + [name, isin, sec, 1000 + i, 5000.5, pct * k])
    ws.append(["Debt Instruments"])
    ws.append(["GOI7629", "INF000000001", "Some Other Fund", "Units", 100, 50.0, 0.0100 * k])
    ws.append(["Net Current Assets", None, None, None, None, 0.05 * k])
    import io
    buf = io.BytesIO()
    wb.save(buf)
    buf.seek(0)
    return buf


def test_a_portfolio_file_is_read_by_isin_whatever_the_layout():
    from buydips import holdings
    for kw in ({}, {"fractions": False}, {"with_codes": False}):
        sheets = list(holdings.read_workbook(_portfolio_book(**kw)))
        assert len(sheets) == 1, kw
        s = sheets[0]
        assert s["as_of"] == "2026-10-31" and s["title"].startswith("Acme Flexi Cap Fund"), kw
        rows = {r["isin"]: r for r in s["rows"]}
        assert abs(rows["INE040A01034"]["pct"] - 7.49) < 0.001 and rows["INE040A01034"]["sector"] == "Banks" and rows["INE040A01034"]["kind"] == "equity", kw
        assert rows["INF000000001"]["kind"] == "units" and len(rows) == 5, kw                          # shares, plus a fund held by the fund; "Net Current Assets" has no ISIN so it is not a holding
        assert "SIDB668" not in {r["name"] for r in s["rows"]} and not any(r["name"].startswith("HDFB") for r in s["rows"]), kw     # the fund house's own code is never taken for the name


def test_scheme_keys_match_every_plan_and_the_sheet_title():
    from buydips import holdings
    k = holdings.scheme_key("Parag Parikh Flexi Cap Fund (An open-ended dynamic equity scheme investing across large cap)")
    assert k == holdings.scheme_key("Parag Parikh Flexi Cap Fund - Direct Plan - Growth") == holdings.scheme_key("Parag Parikh Flexi Cap Fund - Regular Plan - Growth Option") == "paragparikhflexicapfund"
    assert holdings.scheme_key("Nippon India Small Cap Fund - Direct Growth Plan") == holdings.scheme_key("Nippon India Small Cap Fund (An open ended equity scheme)")
    assert holdings.parse_as_on("Portfolio Statement as on October 31,2026") == "2026-10-31" and holdings.parse_as_on("nothing") is None


def test_the_newest_months_file_links_are_found_on_a_fund_houses_page():
    from buydips import holdings
    page = ('<a href="/downloads/portfolio-disclosure/2026/PPFCF_PPFAS_Monthly_Portfolio_Report_October_31_2026.xlsx?09112026">a</a>'
            '<a href="/downloads/portfolio-disclosure/2026/PPLF_PPFAS_Monthly_Portfolio_Report_October_31_2026.xlsx?09112026">b</a>'
            '<a href="/downloads/portfolio-disclosure/2026/PPFCF_PPFAS_Monthly_Portfolio_Report_September_30_2026.xlsx?07102026">old</a>')
    got = holdings.newest_links(page, holdings.SOURCES[0])
    assert len(got) == 2 and all(w == "2026-10-31" and u.startswith("https://amc.ppfas.com/downloads/") for u, w in got)
    nip = holdings.newest_links('<a href="/InvestorServices/FactsheetsDocuments/NIMF-MONTHLY-PORTFOLIO-31-Oct-26.xls">x</a><a href="/InvestorServices/FactsheetsDocuments/NIMF-MONTHLY-PORTFOLIO-30-Sep-26.xls">y</a>', holdings.SOURCES[1])
    assert nip == [("https://mf.nipponindiaim.com/InvestorServices/FactsheetsDocuments/NIMF-MONTHLY-PORTFOLIO-31-Oct-26.xls", "2026-10-31")]
    assert holdings.newest_links("<p>nothing here</p>", holdings.SOURCES[0]) == []


def test_the_summary_has_concentration_sectors_and_what_changed():
    from buydips import holdings
    now = holdings.merge([{"isin": f"INE00000000{i}", "name": f"Co {i}", "sector": "Banks" if i < 6 else "IT", "pct": 10.0 - i * 0.5, "kind": "equity"} for i in range(12)])
    before = [{"isin": "INE000000001", "name": "Co 1", "sector": "Banks", "pct": 9.0, "kind": "equity"}, {"isin": "INEOLD000001", "name": "Old Co", "sector": "Metals", "pct": 3.0, "kind": "equity"}]
    s = holdings.summarise(now, before)
    assert s["count"] == 12 and len(s["top"]) == 10 and s["top"][0]["name"] == "Co 0" and s["split_is"] == "sector" and s["split"][0][0] == "Banks"
    assert [r["name"] for r in s["removed"]] == ["Old Co"] and "Co 0" in [r["name"] for r in s["added"]] and 0 <= s["other"] < 100


def test_a_fund_page_shows_what_it_holds_with_its_date_and_says_nothing_when_unknown(client):
    from buydips import holdings
    db.funds_save([{"code": "122639", "name": "Parag Parikh Flexi Cap Fund - Direct Plan - Growth", "amc": "PPFAS Mutual Fund", "category": "Equity Scheme - Flexi Cap Fund", "plan": "Direct",
                    "isin": None, "nav": 80.0, "nav_date": "2026-12-03", "series": funds.pack({"2026-12-03": 80.0})}])
    assert "What it holds" not in client.get("/fund/122639").get_data(as_text=True)
    rows = holdings.merge([{"isin": f"INE00000000{i}", "name": f"Company {i}", "sector": "Banks", "pct": 7.0 - i * 0.4, "kind": "equity"} for i in range(12)])
    db.holdings_save(holdings.scheme_key("Parag Parikh Flexi Cap Fund"), "2026-10-31", rows, "https://amc.ppfas.com/x.xlsx", "PPFAS")
    html = client.get("/fund/122639").get_data(as_text=True)
    assert "What it holds" in html and "as of 31 October 2026" in html and "Company 0" in html and "See all 12 holdings" in html and "Company 11" in html and "By sector" in html
    assert "style=" not in html.split('id="fh"')[1].split("</section>")[0] and "published by PPFAS once a month" in html
    for old in ("2026-08-31", "2026-09-30", "2026-11-30"):                      # only the newest two months stay stored
        db.holdings_save(holdings.scheme_key("Parag Parikh Flexi Cap Fund"), old, rows, "x", "PPFAS")
    assert [h["as_of"] for h in db.holdings_get(holdings.scheme_key("Parag Parikh Flexi Cap Fund"))] == ["2026-11-30", "2026-10-31"]


def test_a_page_that_names_files_by_month_gives_the_last_day_of_that_month():
    from buydips import holdings
    src = next(s for s in holdings.SOURCES if s["amc"] == "Mirae Asset")
    page = '<a href="/docs/default-source/portfolios/hybif_oct2026.xlsx">a</a><a href="/docs/default-source/portfolios/maldf_oct2026.xlsx">b</a><a href="/docs/default-source/portfolios/hybif_sep2026.xlsx">old</a>'
    got = holdings.newest_links(page, src)
    assert [w for _, w in got] == ["2026-10-31", "2026-10-31"] and got[0][0].startswith("https://www.miraeassetmf.co.in/docs/")


def test_a_header_that_lines_up_with_the_rows_is_used_and_marks_and_hedges_are_skipped():
    import io
    import openpyxl
    from buydips import holdings
    wb = openpyxl.Workbook()
    ws = wb.active
    ws.append(["Acme Hybrid Fund (An open ended hybrid scheme)"])
    ws.append(["Portfolio as on 31-Oct-2026"])
    ws.append([None, "ISIN", "Coupon (%)", "Name Of the Instrument", "Industry+ /Rating", "Quantity", "Market/ Fair Value (Rs. in Lacs.)", "% to NAV"])
    ws.append([None, "EQUITY & EQUITY RELATED"])
    ws.append(["|", "INE090A01021", "", "ICICI Bank Ltd.£", "Banks", 39244463, 548637.59, 5.41])
    ws.append([None, "DEBT INSTRUMENTS"])
    ws.append(["|", "IN0020220151", 7.26, "7.26% GOI MAT 060233", "Sovereign", 58900, 58.56, "@"])          # "@" = too small to show; the coupon must not be taken for a quantity
    ws.append(["|", "IN0020220152", 7.1, "7.1% GOI MAT 060234", "Sovereign", 1000, 90.0, 2.5])
    ws.append([None, "DERIVATIVES - Equity Futures"])
    ws.append(["|", "INE090A01021", "", "ICICI Bank Ltd. (Oct 2026 future)", "Banks", -39244463, -548637.59, -5.41])
    buf = io.BytesIO()
    wb.save(buf)
    buf.seek(0)
    s = next(iter(holdings.read_workbook(buf)))
    assert s["as_of"] == "2026-10-31"
    assert [(r["name"], r["pct"], r["kind"]) for r in s["rows"]] == [("ICICI Bank Ltd.", 5.41, "equity"), ("7.1% GOI MAT 060234", 2.5, "debt")]


def test_a_fund_added_to_a_full_bucket_can_go_to_the_next_one(client):
    from buydips import catalog, config
    _market_of_funds()
    uid = _sign_in(client)
    bid = db.create_bucket(uid, "Banks", limit=10)
    syms = [i["symbol"] for i in catalog.ITEMS if i["type"] == "stock" and i["group"] == "India"][:config.MAX_BUCKET_ITEMS]
    db.add_bucket_items(bid, [(s, 100.0) for s in syms], limit=config.MAX_BUCKET_ITEMS)
    from tests.test_web import csrf
    tok = csrf(client, "/buckets")
    full = client.post("/fund/200001/bucket", data={"csrf": tok, "bucket": bid})
    html = full.get_data(as_text=True)
    assert full.status_code == 400 and "is full" in html and "&ldquo;Banks 2&rdquo;" in html and 'name="fund" value="200001"' in html
    r = client.post(f"/buckets/{bid}/overflow", data={"csrf": tok, "fund": "200001", "back": "/fund/200001"})
    assert r.status_code == 302 and r.headers["Location"].endswith("/fund/200001?saved=bucket")
    two = next(b for b in db.list_buckets(uid) if b["name"] == "Banks 2")
    assert [f["code"] for f in db.bucket_funds_for([two["id"]])[two["id"]]] == ["200001"]


# ---------------------------------------------------------------- sector performance

@pytest.fixture(autouse=True)
def _no_nse_list(monkeypatch):
    """The India sector list is NSE's; these tests give sectors through stored details, so they switch it off (test_the_india_list_... turns it on)."""
    from buydips import sectors
    monkeypatch.setattr(sectors, "INDIA_MAP", {})
    monkeypatch.setattr(sectors, "US_MAP", {})


def _sector_market():
    from array import array
    from buydips import catalog, screener, sectors, tracker
    db.init_db()
    india = [i["symbol"] for i in catalog.ITEMS if i["type"] == "stock" and i["group"] == "India"][:14]
    plan = {"Technology": (india[:6], 0.3), "Financial Services": (india[6:12], -0.2)}            # six stocks each: tech climbing, financials sliding (daily %, from 100)
    rows, facts = [], {}
    for sector, (syms, drift) in plan.items():
        for k, sym in enumerate(syms):
            closes = [100.0 * (1 + drift / 100 * (1 + k / 10)) ** i for i in range(260)]
            rows.append({"symbol": sym, "market": "India", "as_of": "2026-12-04", "close": closes[-1], "liq": 1e9, "closes": screener.pack_closes(closes)})
            facts[sym] = {"profile": {"sector": sector, "industry": "x"}}
    odd = india[12]                                                                                 # one stock in a sector of one: never summarised
    rows.append({"symbol": odd, "market": "India", "as_of": "2026-12-04", "close": 150.0, "liq": 1e9, "closes": screener.pack_closes([100.0 + i * 0.2 for i in range(260)])})
    facts[odd] = {"profile": {"sector": "Utilities", "industry": "x"}}
    db.save_screen(rows)
    db.facts_save(facts)
    tracker.forget()
    return india


def test_sector_figures_are_medians_with_a_minimum_and_split_like_jumps_are_left_out():
    from array import array
    from buydips import catalog, sectors
    syms = [i["symbol"] for i in catalog.ITEMS if i["type"] == "stock" and i["group"] == "India"][:8]
    def hit(closes):
        return {"market": "India", "liq": 1e9, "as_of": "2026-12-04", "closes": array("f", closes)}
    flat = [100.0] * 260
    cache = {s: hit(flat[:-5] + [100 + 2 * (i + 1)] * 5) for i, s in enumerate(syms[:5])}                       # five stocks up 2..10% over a week
    cache[syms[5]] = hit(flat[:-5] + [900.0] * 5)                                                                 # a 9x jump in one day: a split, not trading: left out
    out = sectors.build(cache, {s: "Technology" for s in syms[:6]}, "India", "1w")
    row = out["rows"][0]
    assert len(out["rows"]) == 1 and row["name"] == "Technology" and abs(row["stats"]["1w"]["med"] - 6.0) < 0.01 and row["stats"]["1w"]["n"] == 5 and row["stats"]["1w"]["up"] == 100
    assert row["best"][0]["ret"] > row["worst"][0]["ret"] and out["covered"] == 6 and out["total"] == 6
    assert sectors.build(cache, {s: "Technology" for s in syms[:4]}, "India", "1w")["rows"] == []                  # four stocks are not a sector
    assert sectors.build(cache, {s: "Technology" for s in syms[:6]}, "US", "1w")["rows"] == []                     # wrong market


def test_the_sectors_page_ranks_sectors_by_period_and_is_public(client):
    _sector_market()
    html = client.get("/movers/sectors?p=3m").get_data(as_text=True)                 # signed out: public, like the fund lists
    body = html.split('class="sec-list"')[1]
    assert html.index("Technology") < html.index("Financials") and "Utilities" not in body and "Leading, 3 months" in html and "Lagging, 3 months" in html
    assert "tone-up" in html and "tone-down" in html and "of 6 stocks rose in 3 months" in html and "1 of 2</b> sectors rose" in html
    assert "Up over every period" in html and "Down over every period" in html                  # the steadiest outcomes are named
    assert html.count('class="sec-c ') >= 10 and 'lv1' in html or 'lv2' in html or 'lv3' in html
    for p, label in (("1w", "1 week"), ("1m", "1 month"), ("6m", "6 months"), ("1y", "1 year")):
        page = client.get(f"/movers/sectors?p={p}").get_data(as_text=True)
        assert f"Leading, {label}" in page and 'aria-current="true"' in page, p
    assert "Leading, 1 month" in client.get("/movers/sectors?p=bogus&m=nope").get_data(as_text=True)
    assert "Past moves, not a forecast" in html and "style=" not in body.split("</ul>")[0]
    assert 'data-share' in html and 'data-image="/movers/sectors/card.png?m=India&amp;p=3m"' in html and 'property="og:image"' in html and "In the news this week" not in html


def test_the_scoreboard_picture_is_drawn_for_every_period_and_market_and_404s_with_no_data(client):
    assert client.get("/movers/sectors/card.png").status_code == 404
    _sector_market()
    for q in ("", "?p=1w", "?p=1y&m=India", "?p=bogus"):
        r = client.get("/movers/sectors/card.png" + q)
        assert r.status_code == 200 and r.mimetype == "image/png" and r.data[:8] == b"\x89PNG\r\n\x1a\n" and len(r.data) > 8000, q
    assert client.get("/movers/sectors/card.png?m=US").status_code == 404                         # no US sectors known in the test data


def test_the_weekly_note_ties_each_point_to_our_own_headline_and_shows_on_the_leading_and_lagging_sectors(client, monkeypatch):
    from buydips import config, sectors
    heads = [{"title": f"Headline number {i}", "url": f"https://news.example.com/{i}", "source": "Example"} for i in range(1, 6)]
    good = sectors.parse_note('{"points": [{"t": "Banks were in the news for rate talk.", "i": 2}, {"t": "Bad index point is dropped here.", "i": 9}, {"t": "x", "i": 1}, {"t": "Third point is cut off by the limit.", "i": 3}, {"t": "Fourth point.", "i": 4}]}', heads)
    assert [p["u"] for p in good] == ["https://news.example.com/2", "https://news.example.com/3"] and good[0]["d"] == "Example"      # bad index and too-short text dropped, at most two kept
    assert sectors.parse_note("not json", heads) == [] and sectors.parse_note('{"points": "no"}', heads) == [] and sectors.parse_note('{"points": [{"t": "ok text here", "i": true}]}', heads) == []
    _sector_market()
    calls = []
    def fake_write(client, model, name, market, headlines):
        calls.append((name, market, len(headlines)))
        return [{"t": f"{name} was in the news for a policy change.", "u": "https://news.example.com/1", "d": "Example"}]
    from datetime import date
    out = sectors.weekly_notes(date(2026, 12, 5), fetch=lambda q, m: heads, write=fake_write, client=object(), pause=0)
    assert out["week"] == "2026-11-30" and out["notes"]["India"] == 2 and {c[0] for c in calls} == {"Technology", "Financials"} and all(c[2] == 5 for c in calls)
    assert sectors.weekly_notes(date(2026, 12, 6), fetch=lambda q, m: heads, write=fake_write, client=object(), pause=0)["notes"].get("India") is None     # once a day: India is not asked again the same week
    html = client.get("/movers/sectors").get_data(as_text=True)
    assert "In the news this week" in html and "Technology was in the news for a policy change." in html and "does not say what will happen" in html and "week of 2026-11-30" in html
    monkeypatch.setattr(config, "ANTHROPIC_API_KEY", "")
    assert sectors.weekly_notes(date(2026, 12, 12))["skipped"] == "no key"                       # no key: no AI, no cost


def test_the_sectors_page_says_so_when_sectors_are_not_known_yet(client):
    from buydips import tracker
    _sector_market()
    db.facts_save({})
    assert "still being gathered" not in client.get("/movers/sectors").get_data(as_text=True)               # sectors known: a list
    with db.engine().begin() as conn:
        conn.execute(db.facts.delete())
    db.forget_facts()
    tracker.forget()
    assert "still being gathered" in client.get("/movers/sectors").get_data(as_text=True)


def test_the_nightly_details_job_also_works_through_the_market_list_most_traded_first():
    from buydips import movers
    asked = []
    movers.refresh_facts({"TCS.NS"}, {"INFY.NS"}, fetch=lambda todo, budget_seconds=0: asked.extend(todo) or {}, also=["WIPRO.NS", "HCLTECH.NS", "TCS.NS"])
    assert asked[:2] == ["TCS.NS", "INFY.NS"] and asked[2:] == ["WIPRO.NS", "HCLTECH.NS"]


def test_the_sectors_page_has_a_bar_chart_a_pulse_of_blocks_and_a_trend_line_per_sector(client):
    from array import array
    from buydips import sectors
    _sector_market()
    html = client.get("/movers/sectors?p=1m").get_data(as_text=True)
    chart = html.split('id="sec-chart-h"')[1].split("</section>")[0]
    pulse = html.split('id="sec-pulse-h"')[1].split("</section>")[0]
    assert chart.count("<svg") == 2 and "sec-bar tone-up" in chart and "sec-bar tone-down" in chart and 'href="#s-technology"' in chart            # one bar per sector, up one way and down the other
    assert pulse.count('class="sec-block ') == 2 and "lv" in pulse and 'href="#s-financial-services"' in pulse
    assert 'id="s-technology"' in html and html.count('class="sec-spark') == 2 and 'aria-label="Technology, trend over 1 month"' in html
    assert "style=" not in chart + pulse
    rising = [array("f", [100.0 + i for i in range(30)]) for _ in range(6)]
    t = sectors.trend(rising, "1m")
    assert t and t["up"] is True and t["path"].startswith("M0.0 32") and t["end"][0] == 120.0 and t["end"][1] < 8                     # starts at the bottom, ends near the top
    assert sectors.trend(rising[:3], "1m") is None and sectors.trend([array("f", [1.0, 2.0])] * 6, "1m") is None                      # too few stocks or too little history: no line
    falling = sectors.trend([array("f", [200.0 - i for i in range(30)]) for _ in range(6)], "1m")
    assert falling["up"] is False and falling["zero"] is not None


def test_the_india_list_is_nses_industry_list_and_us_is_topped_up_from_stored_details(monkeypatch):
    from buydips import sectors
    real_india, real_us = sectors._load_india(), sectors._load_us()
    assert len(real_india) >= 400 and real_india["TCS.NS"] == "Information Technology" and len(real_us) >= 90 and real_us["AAPL"] == "Technology"      # the committed lists are real and big enough
    assert {sectors.NAMES[v][0] for v in set(real_india.values()) if v in sectors.NAMES} and all(v in sectors.NAMES for v in set(real_india.values()))      # every NSE industry has a plain-English name
    monkeypatch.setattr(sectors, "INDIA_MAP", {"TCS.NS": "Information Technology"})
    assert sectors.sector_map("India", {"INFY.NS": "Technology"}) == {"TCS.NS": "Information Technology"}                    # one list for India, never two naming schemes
    monkeypatch.setattr(sectors, "US_MAP", {"AAPL": "Technology"})
    assert sectors.sector_map("US", {"AAPL": "Wrong", "XYZ": "Energy"}) == {"AAPL": "Technology", "XYZ": "Energy"}
    monkeypatch.setattr(sectors, "INDIA_MAP", {})
    assert sectors.sector_map("India", {"INFY.NS": "Technology"}) == {"INFY.NS": "Technology"}                                 # no list: fall back to stored details


def test_the_sectors_page_fills_without_any_background_job_from_the_committed_lists(client, monkeypatch):
    from array import array
    from buydips import screener, sectors, tracker
    monkeypatch.setattr(sectors, "INDIA_MAP", sectors._load_india())
    db.init_db()
    rows = []
    for sym in list(sectors.INDIA_MAP)[:200]:
        closes = [100.0 + i * 0.1 for i in range(260)]
        rows.append({"symbol": sym, "market": "India", "as_of": "2026-12-04", "close": closes[-1], "liq": 1e9, "closes": screener.pack_closes(closes)})
    db.save_screen(rows)
    tracker.forget()
    html = client.get("/movers/sectors").get_data(as_text=True)
    assert "still being gathered" not in html and 'class="sec-row"' in html and "NSE's industry list" in html


def test_whats_coming_lists_dated_events_and_who_reports_results_without_predicting(client, monkeypatch):
    from datetime import date
    from buydips import sectors
    today = date(2026, 12, 6)
    got = sectors.upcoming(today, "US", {"A": "Technology", "B": "Technology", "C": "Energy", "D": "Energy"},
                           {"A": "2026-12-10", "B": "2026-12-21", "C": "2026-12-06", "D": None})
    texts = [e["text"] for e in got["events"]]
    assert texts[0] == "9 December 2026" and got["events"][0]["when"] == "in 3 days" and "27 January 2027" in texts and all(e["market"] == "US" for e in got["events"])      # US only, soonest first, inside 75 days
    assert "Around 8 January 2027" in texts and "Around 1 January 2027" not in texts and any(e.get("expected") for e in got["events"])      # the jobs report slides off the New Year holiday; patterns are marked expected
    ind = sectors.upcoming(date(2026, 12, 6), "India", {}, {})["events"]
    assert len(ind) >= 8 and [e["day"] for e in ind] == sorted(e["day"] for e in ind) and not any(e["date"] == "2027-01-26" and "expiry" in e["title"] for e in ind)
    assert got["due"] == {"Technology": 1, "Energy": 1}                                                                                   # B reports in 15 days: not yet; D unknown
    assert {"Union Budget (usually presented on 1 February)", "RBI interest-rate decision"} <= {e["title"] for e in sectors.upcoming(date(2027, 1, 20), "India", {}, {})["events"]}
    assert all(e.get("source", "https://").startswith("https://") and e["market"] in ("India", "US") and e.get("sectors") for e in sectors.EVENTS)
    _sector_market()
    html = client.get("/movers/sectors").get_data(as_text=True)
    assert "will rise" not in html.lower() and "will fall" not in html.lower()


def _stamp(hours_old):
    from datetime import datetime, timedelta, timezone
    return (datetime.now(timezone.utc) - timedelta(hours=hours_old)).strftime("%Y-%m-%dT%H:%M")


def test_government_announcements_headlines_and_drivers_are_stored_shown_and_never_ranked(client, monkeypatch):
    from datetime import date, datetime, timezone
    from buydips import db, sectors
    _sector_market()
    heads = [{"title": f"Story {i} about Technology firms", "url": f"https://news.example.com/{i}", "source": "Example", "when": "2026-12-03", "at": _stamp(2 + i)} for i in range(1, 7)]
    seen = []
    def fake_fetch(q, m, **kw):
        seen.append((q, kw.get("days")))
        if q.startswith("site:pib.gov.in"):
            return [{"title": "Digital India push - pib.gov.in", "url": "https://pib.gov.in/1", "source": "pib.gov.in", "when": "2026-12-04", "at": ""},
                    {"title": "Prime Minister greets the nation", "url": "https://pib.gov.in/2", "source": "pib.gov.in", "when": "2026-12-04", "at": ""}]
        return heads
    official = lambda market: [{"title": "RBI publishes a notice", "url": "https://rbi.org.in/x", "source": "Reserve Bank of India", "when": "2026-12-04"}]
    monkeypatch.setattr(sectors, "INDIA_MAP", {})
    got = sectors.refresh_feeds(datetime(2026, 12, 5, 9, 0, tzinfo=timezone.utc), fetch=fake_fetch, official=official, pause=0)
    assert got["day"] == "2026-12-05" and got["feeds"]["India"]["news"] >= 1 and got["feeds"]["India"]["world"] == len(sectors.WORLD["India"]) and got["feeds"]["India"]["gov"] >= 0
    assert ("Sensex Nifty market today", 1) in seen and any(d == 1 for q, d in seen)                                                         # the wider search asks for the last day
    again = sectors.refresh_feeds(datetime(2026, 12, 5, 11, 0, tzinfo=timezone.utc), fetch=fake_fetch, official=official, with_gov=False, pause=0)
    assert again["feeds"]["India"]["gov"] == 0 and db.sector_notes_latest("IN-g")                                                            # every run replaces the day's news; government items are kept between their daily runs
    assert [g["title"] for g in sectors.fetch_gov("India", "Information Technology", fake_fetch, official)] == ["Digital India push"]     # off-topic release dropped, site tail removed
    assert sectors.fetch_gov("India", "Financial Services", fake_fetch, official)[0]["source"] == "Reserve Bank of India" and sectors.fetch_gov("US", "Energy", fake_fetch, official) == []
    assert db.sector_notes_latest("IN-n")["technology"]["points"][0]["u"].startswith("https://news.example.com/") and len(db.sector_notes_latest("IN-n")["technology"]["points"]) == sectors.NEWS_PER_SECTOR
    assert sectors._rss_date("04 Dec, 2026 +0530") == "2026-12-04" and sectors._rss_date("Fri, 4 Dec 2026 21:30:00 GMT") == "2026-12-04" and sectors._rss_date("x") == ""
    assert sectors._rss_time("Fri, 4 Dec 2026 21:30:00 GMT") == "2026-12-04T21:30" and sectors._rss_time("Fri, 4 Dec 2026 21:30:00 +0530") == "2026-12-04T16:00" and sectors._rss_time("x") == ""
    assert sectors._JUNK.search("5 Stocks to buy now") and not sectors._JUNK.search("Infosys wins a large deal")
    assert sectors._JUNK.search("Laser Power (NSEI:LASERPOWER) - Stock Analysis") and sectors._JUNK.search("Official exchange rates on selected date") and "simply wall st".startswith(sectors._JUNK_SOURCES)

    series = [100.0 + i for i in range(260)]
    moves = sectors.driver_moves(series)
    assert set(moves) == {"1w", "1m", "3m", "6m", "1y"} and moves["1w"] > 0 and sectors.driver_moves(series[:30]).keys() == {"1w", "1m"}
    import pandas as pd
    frame = pd.DataFrame({d["ticker"]: series for d in sectors.DRIVERS})
    stored = sectors.refresh_drivers(date(2026, 12, 5), download=lambda tickers: frame)
    assert set(stored) == {d["key"] for d in sectors.DRIVERS} and stored["us10y"]["1w"] == 5.0                                      # a rate is a change in points
    assert sectors.refresh_drivers(date(2026, 12, 6), download=lambda t: (_ for _ in ()).throw(RuntimeError("blocked"))) == {}       # Yahoo failing stores nothing

    db.sector_notes_save("IN-g", "2026-12-07", {"technology": [{"t": "Digital India push", "u": "https://pib.gov.in/1", "d": "Press Information Bureau", "w": "2026-12-04", "at": ""}]})
    stale = [{"t": "Old technology story", "u": "https://news.example.com/old", "d": "Example", "w": "2026-12-01", "at": _stamp(80)}, {"t": "Fresh technology story", "u": "https://news.example.com/new", "d": "Example", "w": "2026-12-07", "at": _stamp(3)}]
    db.sector_notes_save("IN-n", "2026-12-07", {"technology": stale})
    html = client.get("/movers/sectors?m=India&p=1m").get_data(as_text=True)
    today = html.split('id="sec-today-h"')[1].split('id="sec-over-h"')[0]
    assert "Fresh technology story" in today and "3 hours ago" in today and "Old technology story" not in today                                 # today's section holds only the last 24 hours
    assert "Old technology story" in html and "3 days ago" in html                                                                              # the sector's card still lists older ones, each with how long ago
    assert "In India and around the world today" in today and "Indian markets" in today
    assert "What sectors are often watched alongside" in html and "Crude oil" in html and "Digital India push" in html
    assert "Watched alongside" in html and "Headlines, newest first" in html and "From the government and regulators" in html and "not what caused what" in " ".join(html.split())
    assert "will rise" not in html.lower() and "stocks to buy" not in html.lower()
    assert "refreshed every two hours" in html and "Today's headlines by sector" in html
    assert [h["t"] for h in sectors.top_news([{"key": "a", "name": "A", "news": [{"t": "Old", "at": _stamp(70)}, {"t": "New", "at": _stamp(1)}, {"t": "Mid", "at": _stamp(5)}, {"t": "Undated", "at": ""}]}])] == ["New", "Mid"]
    assert sectors.fresh_count(stale) == 1 and sectors.ago_text(_stamp(0.2)) == "just now" and sectors.ago_text(_stamp(30)) == "yesterday" and sectors.ago_text("") == ""
    ordered = sectors.refresh_feeds(datetime(2026, 12, 5, 12, 0, tzinfo=timezone.utc), fetch=lambda q, m, **kw: [{"title": "A", "url": "https://x.com/a", "source": "S", "when": "", "at": "2026-12-05T01:00"}, {"title": "B", "url": "https://x.com/b", "source": "S", "when": "", "at": "2026-12-05T09:00"}], official=official, with_gov=False, pause=0)
    assert [p["t"] for p in db.sector_notes_latest("IN-w")["markets"]["points"]] == ["B", "A"]                                              # newest first


def test_todays_heat_map_shows_each_sectors_last_session_move_with_a_news_badge_and_can_be_shared(client):
    from buydips import card, db, sectors
    _sector_market()
    db.sector_notes_save("IN-n", "2026-12-05", {"technology": [{"t": "Tech headline", "u": "https://news.example.com/1", "d": "Example", "w": "2026-12-05", "at": _stamp(2)}] * 3 + [{"t": "Old", "u": "https://news.example.com/2", "d": "Example", "w": "2026-12-01", "at": _stamp(100)}]})
    html = client.get("/movers/sectors").get_data(as_text=True)
    today = html.split('id="sec-today-h"')[1].split("</section>")[0]
    assert "What's happening today" in html and today.count('class="sec-block ') == 2 and 'href="#s-technology"' in today and "3 news today" in today and today.count("sec-badge") == 1
    assert html.index('id="sec-today-h"') < html.index('id="sec-over-h"') < html.index('id="sec-chart-h"')            # today first (heat map and its news), then the longer view
    assert 'data-image="/movers/sectors/card.png?m=India&amp;p=today"' in today and "style=" not in today and "one day is a small sample" in today.lower()
    assert 'aria-label="Period"' in html and html.index('aria-label="Period"') > html.index('id="sec-over-h"')
    r = client.get("/movers/sectors/card.png?m=India&p=today")
    assert r.status_code == 200 and r.data[:4] == b"\x89PNG"
    assert client.get("/movers/sectors/card.png?m=India&p=1d").status_code == 200                                                                   # a stray p=1d falls back to the one-month board
    assert card.render_today({"market_line": "India", "sub": "x", "rows": [("Consumer: everyday goods and more", 1.2, 2), ("Real estate", -3.4, 0)]})[:4] == b"\x89PNG"
    assert "1d" in sectors.BY_KEY and "1d" not in [k for k, *_ in sectors.PERIODS]


def test_the_speed_ups_never_serve_stale_or_shared_data(client):
    from buydips import card, sectors, tracker
    _sector_market()
    first = sectors.build_cached(tracker.load(), sectors.sector_map("India", {k: f["sector"] for k, f in db.facts_light().items() if f.get("sector")}), "India", "1m")
    first["rows"][0]["name"] = "Tampered"                                                                         # a page adds to its copy: the next one must not see it
    again = sectors.build_cached(tracker.load(), sectors.sector_map("India", {k: f["sector"] for k, f in db.facts_light().items() if f.get("sector")}), "India", "1m")
    assert again["rows"][0]["name"] != "Tampered" and again["rows"]
    gen = tracker.generation()
    tracker.forget()
    assert tracker.generation() == gen + 1                                                                         # new prices: new answer
    seen = db.facts_light()
    seen.clear()
    assert db.facts_light()                                                                                        # a caller's changes never reach the remembered copy
    db.facts_save({"TCS.NS": {"profile": {"sector": "Technology", "industry": "x"}}})
    assert "TCS.NS" in db.facts_light()                                                                            # saving details starts it afresh
    assert client.get("/healthz").headers["Permissions-Policy"].startswith("camera=()")


def test_the_picture_cache_is_kept_to_a_size_budget(monkeypatch):
    from buydips import card
    monkeypatch.setattr(card, "MAX_CACHED_BYTES", 1000)
    card._cache.clear()
    card._remember("a", b"x" * 600)
    card._remember("b", b"x" * 600)                                                                                # would go over 1,000 bytes: the old one goes
    assert list(card._cache) == ["b"]
