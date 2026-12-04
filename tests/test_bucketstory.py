from datetime import datetime

from buydips import bucketstory as bs


def series(start_price, steps, first="2026-11-02"):
    from datetime import date, timedelta
    d, out, p = date.fromisoformat(first), [], start_price
    for s in steps:
        while d.weekday() >= 5:
            d += timedelta(days=1)
        out.append((d.isoformat(), p))
        p *= 1 + s / 100
        d += timedelta(days=1)
    return out


def test_a_stock_is_measured_from_the_first_close_on_or_after_it_was_added():
    s = series(100, [0, 10, 0, 10, 0])
    p = bs.path_since(s, datetime(2026, 11, 3, 15, 0))                 # added on the second day, which closed at 100
    assert p[0] == ("2026-11-03", 0.0) and round(p[-1][1], 2) == 21.0 and len(p) == 4
    assert bs.path_since(s, datetime(2027, 1, 1)) == [] and bs.path_since([], datetime(2026, 11, 3)) == []


def test_the_average_counts_each_stock_from_its_own_start_and_ends_at_the_average_of_the_latest_moves():
    a = [("2026-11-02", 0.0), ("2026-11-03", 10.0), ("2026-11-04", 20.0)]
    b = [("2026-11-03", 0.0), ("2026-11-04", 10.0)]
    avg = bs.average({"A": a, "B": b})
    assert avg == [("2026-11-02", 0.0), ("2026-11-03", 5.0), ("2026-11-04", 15.0)]
    c = [("2026-11-03", 0.0)]                                          # a stock whose market was shut on the 4th keeps its last value
    assert bs.average({"A": a, "C": c})[-1] == ("2026-11-04", 10.0)


def test_the_window_path_runs_over_the_last_three_months_only():
    s = [(f"2026-{1 + i // 28:02d}-{1 + i % 28:02d}", 100 + i) for i in range(200)]
    p = bs.path_window(s)
    assert len(p) == bs.WINDOW + 1 and p[0][1] == 0.0 and p[-1][1] > 0


def test_the_chart_always_shows_zero_and_says_where_it_started_and_ended():
    pts = [(f"2026-11-{d:02d}", v) for d, v in zip(range(2, 22), [0, 1, 2, 3, 2, 1, 4, 5, 6, 7, 6, 8, 9, 8, 7, 9, 10, 11, 12, 12.5])]
    g = bs.chart(pts)
    assert g["tone"] == "up" and g["end_text"] == "+12.5%" and g["start"] == "02 Nov" and any(t["text"] == "0%" for t in g["ticks"])
    assert g["line"].startswith("M") and g["zero_y"] < g["h"]
    assert bs.chart(pts[:5]) is None
    down = bs.chart([(f"2026-11-{d:02d}", -d) for d in range(2, 20)])
    assert down["tone"] == "down" and down["end_text"].startswith("−")


def test_putting_in_an_amount_splits_it_equally_and_ignores_stocks_with_no_price():
    r = bs.invested(10000, [10.0, -20.0, None])
    assert r["n"] == 2 and round(r["value"]) == 9500 and round(r["gain"]) == -500 and round(r["pct"], 1) == -5.0
    assert bs.invested(10000, [None]) is None and bs.invested(0, [5.0]) is None


def test_the_age_reads_in_days_then_months():
    c = datetime(2026, 11, 12, 9)
    assert bs.age_text(c, datetime(2026, 12, 4)) == "Created 12 Nov 2026 · 22 days ago"
    assert bs.age_text(c, datetime(2026, 11, 12, 20)).endswith("today") and bs.age_text(c, datetime(2027, 3, 1)).endswith("3 months ago")


# ---------------- on the bucket page ----------------
import json
from datetime import timedelta

from buydips import db
from buydips.data import Quote
from tests.test_web import client, sign_in  # noqa: F401,E402


def _history(sym, start=100.0, step=0.5, n=80):
    today = datetime.utcnow().date()
    rows = [[(today - timedelta(days=n - 1 - i)).isoformat(), round(start + step * i, 2)] for i in range(n)]
    db.save_perf({sym: {"last_date": rows[-1][0], "last_price": rows[-1][1], "r1w": 1.0, "r1m": 2.0, "r3m": 3.0, "r1y": 10.0, "from_high": 0.0,
                        "series": json.dumps(rows), "signals": "[]"}})
    return rows


def _bucket(client, quotes=True):
    sign_in(client)
    uid = db.get_or_create_user("a@x.com")["id"]
    bid = db.create_bucket(uid, "Dips", limit=10)
    db.add_bucket_items(bid, [("TCS.NS", 110.0), ("INFY.NS", 130.0)], limit=25)
    from sqlalchemy import update
    with db.engine().begin() as c:
        c.execute(update(db.bucket_items).values(added_at=datetime.utcnow() - timedelta(days=40)))
        c.execute(update(db.buckets).values(created_at=datetime.utcnow() - timedelta(days=40)))
    _history("TCS.NS"), _history("INFY.NS", 120.0, 0.4)
    if quotes:
        db.save_quotes([Quote("TCS.NS", 143.0, 142.0, 0, "2026-12-03"), Quote("INFY.NS", 143.0, 142.0, 0, "2026-12-03")])
    return bid


def test_the_bucket_page_shows_when_it_was_created_a_chart_a_what_if_and_a_line_per_stock(client):
    bid = _bucket(client)
    html = client.get(f"/buckets/{bid}").get_data(as_text=True)
    assert "Created " in html and "40 days ago" in html
    assert 'class="bch"' in html and "How it has moved" in html and 'aria-current="true">Since added' in html
    assert "If you had put money in" in html and "&#8377;10,000 split equally across 2 stocks" in html
    assert html.count('class="bspark') == 2 and "Nothing notable this week" in html
    assert "Not advice" in html or "not advice" in html


def test_the_what_if_uses_the_amount_given_and_survives_nonsense(client):
    bid = _bucket(client)
    assert "&#8377;50,000 split equally" in client.get(f"/buckets/{bid}?x=50000").get_data(as_text=True)
    for bad in ("abc", "-5", "1e99", ""):
        assert client.get(f"/buckets/{bid}?x={bad}").status_code == 200
    assert client.get(f"/buckets/{bid}?view=3m").get_data(as_text=True).count('aria-current="true">Last 3 months') == 1


def test_a_bucket_with_no_stored_prices_still_opens_without_a_chart(client):
    sign_in(client)
    uid = db.get_or_create_user("a@x.com")["id"]
    bid = db.create_bucket(uid, "Dips", limit=10)
    db.add_bucket_items(bid, [("TCS.NS", 100.0)], limit=25)
    html = client.get(f"/buckets/{bid}").get_data(as_text=True)
    assert 'class="bch"' not in html and "If you had put money in" not in html and "Created " in html


def test_the_shared_bucket_page_never_shows_the_what_if_or_the_chart(client):
    from tests.test_web import csrf
    bid = _bucket(client)
    client.post(f"/buckets/{bid}/share", data={"csrf": csrf(client, f"/buckets/{bid}"), "action": "perf", "perf": "1"})
    token = db.get_bucket(db.get_or_create_user("a@x.com")["id"], bid)["share_token"]
    shared = client.application.test_client().get(f"/b/{token}")
    html = shared.get_data(as_text=True)
    assert shared.status_code == 200 and "If you had put money in" not in html and 'class="bch"' not in html and "Created " not in html
