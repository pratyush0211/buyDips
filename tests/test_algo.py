"""Algo picks: the trust gates, the scoring (growth first), the value verdict, the page and the button on Results."""
from datetime import date, timedelta

import pytest

from buydips import algo, catalog, db, tracker
from tests.test_web import client  # noqa: F401

TODAY = date(2026, 12, 11)


def _stock(n=0):
    return [s for s, i in catalog.BY_SYMBOL.items() if i.get("type") == "stock" and i.get("group") == "India"][n]


def _closes(first=100.0, last=100.0, n=252, wild=0):
    """A year of closes drifting from `first` to `last`, with `wild` days that move 20%."""
    c = [first + (last - first) * i / (n - 1) for i in range(n)]
    for k in range(wild):
        c[100 + 10 * k] *= 1.0                      # keep the path, then make the jump on the next day
        c[101 + 10 * k] = c[100 + 10 * k] * 1.2
        for j in range(102 + 10 * k, 110 + 10 * k):
            c[j] = c[101 + 10 * k]
    return c


def _price(from_high=30.0, rsi=35.0, d200=-12.0, liq=9e9, as_of="2026-12-11", closes=None):
    return {"market": "India", "liq": liq, "closes": closes if closes is not None else _closes(80.0, 100.0), "as_of": as_of,
            "nums": {"from_high": from_high, "rsi": rsi, "d200": d200, "d50": -5.0, "macd": 0, "signal": 0, "cross": None, "from_low": 20.0}}


def _facts(roe=0.22, margin=0.16, de=30.0, pe=18.0, pb=2.5, sector="Industrials", target=130.0, mcap=5e10, insiders=0.55, inst=0.20, n=12):
    return {"profile": {"sector": sector}, "valuation": {"pe": pe, "pb": pb, "market_cap": mcap}, "health": {"roe": roe, "profit_margin": margin, "debt_to_equity": de},
            "analysts": {"target": target, "n": n}, "holders": {"insiders": insiders, "institutions": inst}, "price_currency": "INR"}


def _quarters(profit_now=125.0, profit_then=100.0, rev_now=1250.0, rev_then=1000.0, profits=None, n=5, newest="2026-09-30"):
    dates = ["2026-09-30", "2026-06-30", "2026-03-31", "2025-12-31", "2025-09-30"]
    shift = date.fromisoformat(newest) - date.fromisoformat("2026-09-30")
    vals = profits or [profit_now, profit_now * .95, profit_now * .9, profit_now * .85, profit_then]
    revs = [rev_now, rev_now * .96, rev_now * .92, rev_now * .88, rev_then]
    return [{"q": (date.fromisoformat(d) + shift).isoformat(), "rev": revs[i], "profit": vals[i], "op": None, "ebitda": None, "gross": None, "pretax": None}
            for i, d in enumerate(dates)][:n]


def _earn(next_date=None, **kw):
    return {"symbol": "X", "market": "India", "next_date": next_date, "estimated": False, "currency": "INR", "quarters": _quarters(**kw)}


def test_a_growing_dipped_company_scores_high_with_reasons_a_value_verdict_and_no_cautions():
    r = algo.evaluate(_stock(), _price(), _facts(), _earn(), TODAY, sector_pe=30.0)
    assert r["score"] >= 85 and r["grade"] == "Strong" and r["verdict"] == "Looks undervalued"
    assert r["parts"]["growth"] >= 34 and r["parts"]["value"] >= 20 and r["parts"]["dip"] >= 18
    text = " | ".join(r["reasons"])
    assert "sales up 25%" in text and "profit up 25%" in text and "up 25% over the past year" in text and "below its sector" in text and "PEG" in text
    assert r["cautions"] == [] and round(r["one_year"]) == 25


@pytest.mark.parametrize("kind,price,facts,earn", [
    ("tiny", _price(), _facts(mcap=1e9), _earn()),
    ("thin", _price(liq=1e6), _facts(), _earn()),
    ("penny", _price(closes=_closes(8.0, 10.0)), _facts(), _earn()),
    ("pump", _price(closes=_closes(20.0, 100.0)), _facts(), _earn()),
    ("erratic", _price(closes=_closes(80.0, 100.0, wild=3)), _facts(), _earn()),
    ("thin_float", _price(), _facts(insiders=0.9), _earn()),
    ("unvetted", _price(), _facts(n=1, inst=0.01), _earn()),
    ("loss", _price(), _facts(pe=None), _earn()),
    ("bad_quarter", _price(), _facts(), _earn(profits=[120.0, -5.0, -9.0, 110.0, 100.0])),
    ("no_results", _price(), _facts(), _earn(n=3)),
    ("old_results", _price(), _facts(), _earn(newest="2026-05-31")),
    ("no_details", _price(), None, _earn()),
    ("no_prices", _price(as_of="2026-11-20"), _facts(), _earn()),
    ("not_dip", _price(from_high=5.0), _facts(), _earn()),
    ("collapse", _price(from_high=70.0), _facts(), _earn()),
    ("knife", _price(d200=-45.0), _facts(), _earn()),
])
def test_risky_or_uncheckable_stocks_are_dropped_before_any_scoring(kind, price, facts, earn):
    assert algo.evaluate(_stock(), price, facts, earn, TODAY) == {"out": kind}


def test_growth_outweighs_a_cheaper_price():
    fast = algo.evaluate(_stock(), _price(), _facts(pe=30.0, pb=4.0, target=100.0), _earn(profit_now=135.0, rev_now=1300.0), TODAY)
    cheap = algo.evaluate(_stock(), _price(), _facts(pe=9.0, pb=1.0, target=150.0), _earn(profit_now=100.0, profit_then=100.0, rev_now=1000.0, profits=[100.0, 100.0, 100.0, 100.0, 100.0]), TODAY)
    assert cheap["parts"]["value"] > fast["parts"]["value"] and fast["parts"]["growth"] > cheap["parts"]["growth"] + 15
    assert fast["score"] > cheap["score"]


def test_expensive_indebted_and_shrinking_companies_are_marked_down_and_warned_about():
    good = algo.evaluate(_stock(), _price(), _facts(), _earn(), TODAY, sector_pe=30.0)
    bad = algo.evaluate(_stock(), _price(from_high=55.0, d200=-33.0), _facts(de=250.0, pe=70.0, pb=12.0, roe=0.08, target=95.0),
                        _earn(profit_now=104.0, profit_then=120.0, rev_now=950.0, rev_then=1000.0, profits=[104.0, 110.0, 112.0, 118.0, 120.0]), TODAY, sector_pe=30.0)
    assert bad["score"] < good["score"] - 40 and bad["verdict"] == "Looks expensive"
    text = " ".join(bad["cautions"])
    assert "High debt" in text and "above its sector" in text and "Low return on equity" in text and "sales down 5%" in text and "profit down 13%" in text and "12 times its book" in text


def test_a_leap_off_a_tiny_base_and_profit_without_sales_earn_less_and_are_warned():
    normal = algo.evaluate(_stock(), _price(), _facts(), _earn(), TODAY)
    leap = algo.evaluate(_stock(), _price(), _facts(roe=0.95), _earn(profit_now=2000.0, rev_now=12000.0), TODAY)
    assert leap["score"] < normal["score"]
    text = " ".join(leap["cautions"])
    assert "unusually high" in text and "very small base" in text and "acquisition" in text
    cost_cut = algo.evaluate(_stock(), _price(), _facts(), _earn(profit_now=140.0, rev_now=1000.0, rev_then=1000.0), TODAY)
    assert "cost cuts or a one-off" in " ".join(cost_cut["cautions"])


def test_a_share_price_up_over_150_percent_is_warned_about_but_not_rejected():
    r = algo.evaluate(_stock(), _price(closes=_closes(30.0, 100.0)), _facts(), _earn(), TODAY)
    assert "out" not in r and "much of the good news may be in the price" in " ".join(r["cautions"])


def test_banks_are_not_marked_down_for_debt_and_results_due_soon_are_flagged():
    bank = algo.evaluate(_stock(), _price(), _facts(de=900.0, sector="Financial Services"), _earn(next_date=(TODAY + timedelta(days=3)).isoformat()), TODAY)
    assert not any("debt" in c.lower() for c in bank["cautions"]) and any("Reports results" in c for c in bank["cautions"])


def test_the_typical_pe_of_a_sector_needs_enough_peers():
    f = {f"S{i}": {"profile": {"sector": "Tech"}, "valuation": {"pe": 10.0 + i}} for i in range(7)}
    f["L"] = {"profile": {"sector": "Lone"}, "valuation": {"pe": 20.0}}
    assert algo.sector_pes(f, list(f)) == {"Tech": 13.0}


def test_view_ranks_best_first_and_counts_why_stocks_were_left_out(monkeypatch):
    a, b, c = _stock(0), _stock(1), _stock(2)
    cache = {a: _price(), b: _price(liq=1e6), c: _price(from_high=4.0)}
    db.facts_save({a: _facts(), b: _facts(), c: _facts()})
    db.earnings_save([{"symbol": s, "market": "India", "next_date": None, "estimated": False, "quarters": _quarters(), "currency": "INR"} for s in (a, b, c)])
    monkeypatch.setattr("buydips.results.universe", lambda cache, followed=None: [a, b, c])
    v = algo.view("India", cache, TODAY)
    assert [p["symbol"] for p in v["picks"]] == [a] and v["universe"] == 3
    assert v["out"] == {"Too thinly traded": 1, "Not a dip (within 10% of its 52-week high)": 1}


def test_the_page_and_the_button_on_results(client, monkeypatch):  # noqa: F811
    a = _stock()
    cache = {a: _price(as_of=date.today().isoformat())}
    db.facts_save({a: _facts()})
    db.earnings_save([{"symbol": a, "market": "India", "next_date": None, "estimated": False, "quarters": _quarters(newest=(date.today() - timedelta(days=60)).isoformat()), "currency": "INR"}])
    tracker._cache.update(sig="x", checked=10**12, rows=cache)
    monkeypatch.setattr("buydips.results.universe", lambda cache, followed=None: [a])
    html = client.get("/algo").get_data(as_text=True)
    assert "Algo picks" in html and catalog.name_of(a) in html and "not advice" in html.lower() and "Growth " in html and "Screened out before scoring" in html
    assert 'href="/algo?m=India"' in client.get("/results").get_data(as_text=True)
    assert "No picks right now" in client.get("/algo?m=US").get_data(as_text=True)
