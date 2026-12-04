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
    assert 'href="/fund/100001"' in page and "Axis Bluechip Fund" in page and "Find a mutual fund" in page


def test_the_fund_page_shows_nav_moves_chart_source_and_preview_tags(client, stored):
    html = client.get("/fund/100001").get_data(as_text=True)
    assert "Axis Bluechip Fund" in html and "Axis Mutual Fund" in html and "62.50" in html and "NAV on 03 Dec 2026" in html and "Direct plan" in html
    assert "How it has moved" in html and "<span>1Y</span>" in html and "tx-line" in html and "Source: AMFI India" in html and "Equity Scheme - Large Cap Fund" in html
    assert 'og:image" content="' in html and "/fund/100001/link.png" in html and "data-share" in html
    assert client.get("/fund/999999").status_code == 404 and client.get("/fund/abc").status_code == 404


def test_the_fund_preview_card_is_a_png(client, stored):
    r = client.get("/fund/100001/link.png")
    assert r.status_code == 200 and r.data[:8] == b"\x89PNG\r\n\x1a\n" and client.get("/fund/999999/link.png").status_code == 404


def test_the_home_search_has_a_stocks_or_mutual_funds_dropdown(client):
    html = client.get("/").get_data(as_text=True)
    assert 'data-gs-kind' in html and '<option value="funds"' in html and ">Mutual funds</option>" in html
