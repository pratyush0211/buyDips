"""Find stocks: the nightly chart numbers, the fixed conditions, and the bucket page that lists matches to tick."""
from datetime import date, timedelta

import pytest

from buydips import catalog, config, db, movers, screener
from tests.test_web import client, sign_in  # noqa: F401  (client is a fixture)


def rows_from(closes, end=date(2026, 12, 2)):
    n = len(closes)
    return [((end - timedelta(days=n - 1 - i)).isoformat(), c, 1000.0) for i, c in enumerate(closes)]


def climb(n=260, start=100.0, step=0.3):
    return [start + step * i for i in range(n)]


def test_compute_gives_the_numbers_for_a_steady_climb():
    r = screener.compute("TCS.NS", "India", rows_from(climb()))
    assert r["symbol"] == "TCS.NS" and r["market"] == "India" and r["as_of"] == "2026-12-02"
    assert r["macd"] > r["signal"] or abs(r["macd"] - r["signal"]) < 1e-6      # steady climb: MACD on or above signal
    assert r["d200"] > 0 and r["d50"] > 0 and r["from_high"] == pytest.approx(0, abs=1e-9) and r["from_low"] > 50
    assert r["rsi"] > 90 and r["cross"] is None


def test_compute_needs_history_and_leaves_year_numbers_empty_when_short():
    assert screener.compute("X.NS", "India", rows_from(climb(40))) is None
    r = screener.compute("X.NS", "India", rows_from(climb(120)))
    assert r["d200"] is None and r["from_high"] is None and r["from_low"] is None and r["d50"] is not None


def test_compute_notices_a_recent_macd_cross_up_and_down_and_forgets_old_ones():
    fall = [300 - 0.005 * i * i for i in range(200)]                  # an accelerating fall, then a sharp turn up: MACD crosses on day 200
    turn_up = fall + [fall[-1] + 4 * i for i in range(1, 40)]
    assert screener.compute("A.NS", "India", rows_from(turn_up[:203]))["cross"] == 3        # crossed up three days ago
    assert screener.compute("A.NS", "India", rows_from(turn_up[:209]))["cross"] is None     # too long ago to count
    rise = [100 + 0.005 * i * i for i in range(200)]
    turn_down = rise + [rise[-1] - 4 * i for i in range(1, 40)]
    assert screener.compute("B.NS", "India", rows_from(turn_down[:203]))["cross"] == -3


def test_parse_keeps_known_conditions_clamps_numbers_and_caps_the_count():
    from werkzeug.datastructures import MultiDict
    f = MultiDict([("c", "rsi_under"), ("c", "rsi_under"), ("c", "bogus"), ("c", "off_high"), ("n_rsi_under", "500"), ("n_off_high", "abc")])
    assert screener.parse(f) == [("rsi_under", 95), ("off_high", 20)]
    many = MultiDict([("c", k) for k in screener.CRITERIA])
    assert len(screener.parse(many)) == screener.MAX_PICKED


def test_stale_stocks_are_dropped_from_the_night_screen():
    rows = [{"symbol": "A", "as_of": "2026-12-02"}, {"symbol": "B", "as_of": "2026-11-01"}]
    assert [r["symbol"] for r in screener.fresh_enough(rows)] == ["A"]


def put(symbol, **kw):
    base = dict(symbol=symbol, market="India", as_of="2026-12-02", close=100.0, macd=1.0, signal=0.5, cross=None, rsi=50.0,
                d50=2.0, d200=5.0, from_high=5.0, from_low=40.0)
    base.update(kw)
    return base


def test_find_applies_every_condition_market_and_size_and_lists_biggest_first():
    db.init_db()
    db.save_screen([put("TCS.NS", rsi=25, from_high=30), put("INFY.NS", rsi=28, from_high=35), put("WIPRO.NS", rsi=60),
                    put("AAPL", market="US", rsi=20, from_high=40)])
    db.save_caps({"TCS.NS": 150e9, "INFY.NS": 80e9, "AAPL": 3000e9})
    both = [("rsi_under", 30), ("off_high", 20)]
    r = db.screen_find(screener.conditions(both, db.screen), None, None)
    assert [x["symbol"] for x in r["rows"]] == ["AAPL", "TCS.NS", "INFY.NS"] and r["total"] == 3 and r["as_of"] == "2026-12-02"
    assert [x["symbol"] for x in db.screen_find(screener.conditions(both, db.screen), "India", None)["rows"]] == ["TCS.NS", "INFY.NS"]
    large = db.screen_find(screener.conditions(both, db.screen), None, (config.CAP_LARGE_USD, config.CAP_MEGA_USD))
    assert [x["symbol"] for x in large["rows"]] == ["TCS.NS", "INFY.NS"]
    assert db.screen_find(screener.conditions([("rsi_under", 30)], db.screen), None, (None, config.CAP_MID_USD))["total"] == 0   # unknown size never matches a size
    assert db.screen_counts() == (4, 3)


def test_save_screen_replaces_the_whole_table():
    db.init_db()
    db.save_screen([put("A.NS"), put("B.NS")])
    db.save_screen([put("C.NS")])
    assert db.screen_counts()[0] == 1


def test_bucket_find_page_lists_matches_and_adds_through_the_normal_route(client):
    sign_in(client)
    uid = db.get_or_create_user("a@x.com")["id"]
    bid = db.create_bucket(uid, "Dips", limit=10)
    page = client.get(f"/buckets/{bid}/find").get_data(as_text=True)
    assert "first run hasn't finished" in page                                               # nothing computed yet
    sym = next(i["symbol"] for i in catalog.ITEMS if i["type"] == "stock" and i["group"] == "India")
    name = catalog.BY_SYMBOL[sym]["name"]
    db.save_screen([put(sym, rsi=22, from_high=33)])
    db.save_caps({sym: 50e9})
    page = client.get(f"/buckets/{bid}/find").get_data(as_text=True)
    assert "Tick at least one condition" in page and "not buy or sell signals" in page
    page = client.get(f"/buckets/{bid}/find?c=rsi_under&n_rsi_under=30&c=off_high&n_off_high=20&size=large").get_data(as_text=True)
    assert "1 match" in page and name in page and f'value="{sym}"' in page and "RSI 22" in page and "33% below 52-week high" in page
    assert f'action="/buckets/{bid}/add"' in page and 'name="csrf"' in page
    none = client.get(f"/buckets/{bid}/find?c=rsi_under&n_rsi_under=10").get_data(as_text=True)
    assert "Nothing matches" in none
    assert f'href="/buckets/{bid}/find"' in client.get(f"/buckets/{bid}").get_data(as_text=True)
    other = client.application.test_client()
    assert other.get(f"/buckets/{bid}/find").status_code in (302, 401)                       # not signed in: not shown


def test_another_persons_bucket_is_a_404(client):
    sign_in(client)
    other = db.get_or_create_user("someone@else.com")["id"]
    bid = db.create_bucket(other, "Theirs", limit=10)
    assert client.get(f"/buckets/{bid}/find").status_code == 404


def test_the_nightly_run_saves_the_screen_and_sizes_cover_the_rest_of_the_market(monkeypatch):
    rows = rows_from(climb())
    asked = {}
    monkeypatch.setattr(movers, "refresh_sizes", lambda syms, fetch=None, also=(): asked.update(also=set(also)) or {"asked": 0, "got": 0})
    monkeypatch.setattr(movers, "refresh_facts", lambda *a, **k: {})
    out = movers.run_update(None, lambda *a, **k: None, today=date(2026, 12, 2), download=lambda b: {s: rows for s in b}, sleep=lambda s: None)
    assert out["screen"] == db.screen_counts()[0] > 4000 and len(asked["also"]) == out["screen"]


def test_sizes_for_the_rest_of_the_market_use_leftover_room_in_a_changing_order(monkeypatch):
    monkeypatch.setattr(config, "CAPS_PER_RUN", 5)
    seen = []
    movers.refresh_sizes(["TCS.NS"], fetch=lambda need, budget_seconds=0: seen.append(list(need)) or {}, also=[f"S{i}.NS" for i in range(50)])
    assert seen[0][0] == "TCS.NS" and len(seen[0]) == 5                                       # the ones that matter first, then a few of the rest
