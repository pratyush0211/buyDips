"""Company results: reading Yahoo's answers, choosing whom to refresh, the page, the tile and the daily email's "results due" line."""
from datetime import date, datetime, timedelta

import pandas as pd

from buydips import catalog, db, digest, results, tracker
from tests.test_web import client, sign_in  # noqa: F401

TODAY = date(2026, 12, 7)


def _stmt():
    cols = [pd.Timestamp(d) for d in ("2026-09-30", "2026-06-30", "2026-03-31", "2025-12-31", "2025-09-30")]
    return pd.DataFrame({cols[0]: [1.2e11, 1.5e10], cols[1]: [1.1e11, 1.4e10], cols[2]: [1.0e11, float("nan")], cols[3]: [9.5e10, 1.0e10], cols[4]: [1.0e11, 1.0e10]}, index=["Total Revenue", "Net Income"])


def _full_stmt():
    cols = [pd.Timestamp(d) for d in ("2026-09-30", "2026-06-30", "2026-03-31", "2025-12-31", "2025-09-30")]
    return pd.DataFrame({c: [100.0 + 10 * i, 12.0 + 3 * i, 25.0 + 2 * i, 30.0 + 3 * i, 60.0] for i, c in enumerate(reversed(cols))}, index=["Total Revenue", "Net Income", "Operating Income", "EBITDA", "Gross Profit"])


def test_quarters_come_out_newest_first_with_missing_figures_left_blank():
    q = results.quarters_from(_stmt())
    assert [x["q"] for x in q] == ["2026-09-30", "2026-06-30", "2026-03-31", "2025-12-31", "2025-09-30"] and q[2]["profit"] is None and q[0]["rev"] == 1.2e11
    assert results.quarters_from(None) == [] and results.quarters_from(pd.DataFrame()) == []


def test_next_date_is_the_first_one_not_in_the_past_and_a_window_means_estimated():
    assert results.next_date_from({"Earnings Date": [date(2026, 12, 20)]}, TODAY) == ("2026-12-20", False)
    assert results.next_date_from({"Earnings Date": [date(2026, 12, 20), date(2026, 12, 24)]}, TODAY) == ("2026-12-20", True)
    assert results.next_date_from({"Earnings Date": [date(2026, 11, 1)]}, TODAY) == (None, False) and results.next_date_from(None, TODAY) == (None, False)


def test_money_and_change_in_the_right_units():
    assert results.money(1.2e11, "INR") == "₹12,000 crore" and results.money(2.5e9, "USD") == "$2.50 billion" and results.money(-4e7, "INR") == "-₹4 crore" and results.money(None, "USD") == "not available" and results.money(5.1e9, "EUR") == "EUR 5.10 billion"
    assert round(results.change(120, 100), 6) == 20 and results.change(50, -10) is None and results.change(None, 5) is None


def test_the_refresh_picks_stocks_never_fetched_first_then_the_longest_ago():
    upd = {"B": datetime(2026, 12, 1), "C": datetime(2026, 12, 5)}
    assert results.pick_batch(["A", "B", "C", "D"], upd, 3) == ["A", "D", "B"]


def _stock(n=0):
    return [s for s, i in catalog.BY_SYMBOL.items() if i.get("type") == "stock" and i.get("group") == "India"][n]


def test_page_tile_search_and_the_daily_email_read_the_stored_rows(client):
    a, b = _stock(0), _stock(1)
    q = results.quarters_from(_stmt())
    soon = (date.today() + timedelta(days=3)).isoformat()
    db.earnings_save([{"symbol": a, "market": "India", "next_date": soon, "estimated": True, "quarters": q, "currency": "INR"},
                      {"symbol": b, "market": "India", "next_date": None, "estimated": False, "quarters": q[:2], "currency": "INR"}])
    cache = {a: {"market": "India", "liq": 9e9, "closes": [1.0] * 80, "as_of": "2026-12-04", "nums": {}}, b: {"market": "India", "liq": 8e9, "closes": [1.0] * 80, "as_of": "2026-12-04", "nums": {}}}
    v = results.view("India", cache, date.today())
    assert [i["symbol"] for i in v["soon"]] == [a] and v["soon"][0]["estimated"] and v["stored"] == 2 and v["with_date"] == 1
    assert v["latest"][0]["latest"]["profit"] == "₹1,500 crore" and v["latest"][0]["latest"]["profit_change"] == 50.0
    tracker._cache.update(sig="x", checked=10**12, rows=cache)
    html = client.get("/results").get_data(as_text=True)
    assert "Reporting in the next two weeks" in html and "expected, not confirmed" in html and catalog.name_of(a) in html and "Source: Yahoo Finance" in html
    found = client.get("/results?q=" + catalog.name_of(b)[:6]).get_data(as_text=True)
    assert "Quarter" in found and "Jun 2026 quarter" in found
    sign_in(client)
    assert 'href="/results"' in client.get("/movers").get_data(as_text=True)
    due = digest._results_due(cache, date.today())
    assert due["India"][0]["name"] == catalog.name_of(a) and "(expected)" in due["India"][0]["when"] and due["US"] == []


def test_the_results_page_says_so_when_nothing_is_stored_yet(client):
    assert "No results have been collected yet" in client.get("/results?m=US").get_data(as_text=True)


def test_extra_lines_margins_and_runs_come_from_the_same_quarters():
    q = results.quarters_from(_full_stmt())
    assert q[0]["q"] == "2026-09-30" and q[0]["rev"] == 140.0 and q[0]["op"] == 33.0 and q[0]["ebitda"] == 42.0 and q[0]["gross"] == 60.0
    assert results.quarters_from(_stmt())[0]["op"] is None                                              # a company (or bank) without the line: blank, not zero
    assert round(results.margin(33.0, 140.0), 2) == 23.57 and results.margin(None, 100) is None and results.margin(5, 0) is None
    assert results.trend_text(q) == "Profit has risen 4 quarters in a row." and results.trend_text(q, "op", "Operating profit") == "Operating profit has risen 4 quarters in a row."
    flat = [{"profit": 5}, {"profit": 9}, {"profit": 4}]
    assert results.trend_text(flat) == "" and results.pct(None) == "–" and results.pct(12.345) == "12.3%"
    row = {"symbol": "X", "currency": "INR", "quarters": q}
    h = results.history_rows(row)[0]
    assert h["op_margin"] == "23.6%" and h["net_margin"] == "17.1%" and h["gross"] != "–"
    line = results.latest_line(row)
    assert round(line["op_margin"], 1) == 23.6 and line["trend"].startswith("Profit has risen")


def test_rows_saved_before_the_extra_lines_are_fetched_again(client):
    a, b = _stock(0), _stock(1)
    old = [{"q": "2026-09-30", "rev": 1.0, "profit": 1.0}]
    new = results.quarters_from(_full_stmt())
    db.earnings_save([{"symbol": a, "market": "India", "quarters": old, "currency": "INR"}, {"symbol": b, "market": "India", "quarters": new, "currency": "INR"}])
    assert set(db.earnings_updated()) == {b}
