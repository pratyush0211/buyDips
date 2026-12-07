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


def _row(sym, rev, profit, op, cur="INR", n=5, step=10.0):
    """A stored row whose five quarters grow by `step` percent a quarter in revenue (newest first)."""
    qs = [{"q": q, "rev": rev / (1 + step / 100) ** i, "profit": profit / (1 + step / 100) ** i, "op": op / (1 + step / 100) ** i if op is not None else None, "ebitda": None, "gross": None, "pretax": None}
          for i, q in enumerate(("2026-09-30", "2026-06-30", "2026-03-31", "2025-12-31", "2025-09-30")[:n])]
    return {"symbol": sym, "market": "India", "next_date": None, "estimated": False, "quarters": qs, "currency": cur}


def test_the_summary_reads_the_numbers_in_plain_words_and_never_gives_advice():
    grow = results.summary(_row("A", 1.2e11, 1.5e10, 3e10))
    assert grow["tone"] == "up" and grow["label"] == "Revenue and profit both up" and grow["lines"][0].startswith("Sep 2026 quarter: revenue ₹12,000 crore, up 46% on a year ago")
    assert any(l.startswith("Operating margin 25.0%") for l in grow["lines"]) and any("Profit has risen 4 quarters in a row" in l for l in grow["lines"])
    shrink = results.summary(_row("B", 1.0e11, 1.0e10, None, step=-10.0))
    assert shrink["tone"] == "down" and shrink["label"] == "Revenue and profit both down"
    loss = results.summary(_row("C", 1.0e11, -5.0e9, None))
    assert loss["tone"] == "down" and loss["label"] == "Made a loss" and "a loss of ₹500 crore" in loss["lines"][0]
    short = results.summary(_row("D", 1.0e10, 1.0e9, None, n=2))
    assert short["label"] == "Latest quarter" and any("only 2 recent quarters" in l for l in short["lines"]) and any("nothing to compare" in l for l in short["lines"])
    every = " ".join(" ".join(x["lines"]) for x in (grow, shrink, loss, short)).lower()
    assert "buy" not in every and "sell" not in every and "should" not in every and results.summary({"quarters": []}) == {}


def test_compare_lines_companies_up_and_marks_the_best_in_each_row(client):
    a, b, c = _stock(0), _stock(1), _stock(2)
    fast, slow = _row(a, 1.2e11, 1.5e10, 3e10, step=10.0), _row(b, 5.0e10, 2.0e9, 4.0e9, step=3.0)
    db.earnings_save([{**fast, "symbol": a}, {**slow, "symbol": b}])
    d = results.compare([a, b, c], "India")
    assert [x["symbol"] for x in d["cols"]] == [a, b] and d["missing"] == [c]
    growth = next(r for r in d["rows"] if r["label"] == "Revenue vs a year ago")
    assert [x["best"] for x in growth["cells"]] == [True, False] and growth["cells"][0]["text"].startswith("+")
    assert next(r for r in d["rows"] if r["label"] == "Operating margin")["cells"][0]["text"] == "25.0%"
    assert all(r["label"] != "Gross margin" for r in d["rows"])                                           # nobody reports it: no empty row


def test_the_compare_page_builds_its_own_next_address_and_shows_the_summaries(client):
    a, b = _stock(0), _stock(1)
    db.earnings_save([{**_row(a, 1.2e11, 1.5e10, 3e10), "symbol": a}, {**_row(b, 5.0e10, 2.0e9, 4.0e9, step=3.0), "symbol": b}])
    one = client.get(f"/results/compare?m=India&s={a}").get_data(as_text=True)
    assert "Add one more company" in one and f'aria-label="Remove {catalog.name_of(a)}"' in one
    both = client.get(f"/results/compare?m=India&s={a}&add={b}").get_data(as_text=True)
    assert "How they compare" in both and "best" in both and both.count('class="rs-card') >= 4 and "not advice" in both and "<svg class=\"rs-bar" in both
    q = client.get(f"/results/compare?m=India&s={a}&q={catalog.name_of(b)[:5]}").get_data(as_text=True)
    assert f"add={b}" in q or f"s={b}" in q
    assert "Search for a company above" in client.get("/results/compare").get_data(as_text=True)
    assert client.get("/results/compare?s=NOPE&s=%3Cscript%3E").status_code == 200
    page = client.get("/results?q=" + catalog.name_of(a)[:5]).get_data(as_text=True)
    assert f"/results/compare?m=India&amp;s={a}" in page and "Revenue and profit both up" in page


def test_the_list_covers_every_followed_stock_even_when_it_is_not_among_the_most_traded(client):
    quiet = _stock(5)
    cache = {_stock(0): {"market": "India", "liq": 9e9}, quiet: {"market": "India", "liq": 1.0}}
    assert results.universe(cache, {quiet})[0] == quiet and set(results.universe(cache, {quiet})) == {quiet, _stock(0)}
    assert results.universe(cache, {"NOT-A-STOCK"}) == [_stock(0), quiet] and results.UNIVERSE["India"] >= 1000


def test_every_stored_quarter_is_in_the_table_oldest_to_newest_with_margins_and_changes(client):
    row = _row(_stock(0), 1.2e11, 1.5e10, 3e10, step=10.0)
    t = results.quarter_table(row)
    assert t["unit"] == "₹ crore" and t["quarters"] == ["Sep 2026", "Jun 2026", "Mar 2026", "Dec 2025", "Sep 2025"]
    by = {(r["group"], r["label"]): r for r in t["rows"]}
    rev = by[("Results", "Revenue")]
    assert rev["cells"][0]["text"] == "12,000" and rev["cells"][-1]["text"] != "–" and len(rev["cells"]) == 5
    assert by[("Margins (share of revenue)", "Operating margin")]["cells"][0]["text"] == "25.0%"
    chg = by[("Change on the quarter before", "Revenue")]["cells"]
    assert chg[-1]["text"] == "–" and chg[0]["text"] == "+10%" and chg[0]["tone"] == "up"
    assert ("Results", "Gross profit") not in by                                                       # nobody reported it: no empty row
    usd = results.quarter_table({**row, "currency": "USD"})
    assert usd["unit"] == "$ million"


def test_the_compare_page_shows_the_tables_first_and_the_comparison_at_the_bottom(client):
    a, b = _stock(0), _stock(1)
    db.earnings_save([{**_row(a, 1.2e11, 1.5e10, 3e10), "symbol": a}, {**_row(b, 5.0e10, 2.0e9, 4.0e9, step=3.0), "symbol": b}])
    page = client.get(f"/results/compare?m=India&s={a}&s={b}").get_data(as_text=True)
    assert page.count('class="rs-qt"') == 2 and page.count("Sep 2026") >= 2 and "Quarter by quarter" in page
    assert page.index("Quarter by quarter") < page.index("How they compare") < page.index("In plain words")
    single = client.get(f"/results/compare?m=India&s={a}").get_data(as_text=True)
    assert 'class="rs-qt"' in single and "Add one more company" in single and "How they compare" not in single
