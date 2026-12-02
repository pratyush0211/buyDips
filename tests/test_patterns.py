"""The chart read: trend, MACD, RSI, 52-week position and chart patterns, found by plain arithmetic on closes."""
import math

from buydips import patterns


def path(knots):
    """Straight lines between (index, value) points, one value per day."""
    out = []
    for (i0, v0), (i1, v1) in zip(knots, knots[1:]):
        for i in range(i0, i1):
            out.append(v0 + (v1 - v0) * (i - i0) / (i1 - i0))
    out.append(knots[-1][1])
    return out


def kinds(r):
    return [p["k"] for p in r["patterns"]]


def test_too_little_history_gives_no_read():
    assert patterns.read([100.0] * 30) is None and patterns.read([]) is None


def test_moving_averages_macd_and_rsi_are_the_standard_arithmetic():
    assert patterns.sma_series([1, 2, 3, 4, 5], 3) == [None, None, 2.0, 3.0, 4.0]
    e = patterns.ema_series([1.0] * 30, 12)
    assert e[10] is None and abs(e[11] - 1.0) < 1e-12 and abs(e[-1] - 1.0) < 1e-12
    flat = patterns.macd_series([50.0] * 60)
    assert abs(flat[0][-1]) < 1e-9 and abs(flat[2][-1]) < 1e-9
    rising = patterns.macd_series([100 + i for i in range(80)])
    assert rising[0][-1] > 0 and rising[2][-1] is not None
    assert patterns.rsi_last([100 + i for i in range(40)]) == 100.0                                # nothing but gains
    assert patterns.rsi_last([100 - i for i in range(40)]) < 1                                      # nothing but losses
    assert patterns.rsi_last([1.0, 2.0]) is None
    saw = [100 + (2 if i % 2 else -2) for i in range(60)]
    assert 40 < patterns.rsi_last(saw) < 60


def test_trend_is_read_against_the_50_and_200_day_averages():
    up = patterns.read([100 + i * 0.5 for i in range(260)])
    assert up["trend"] == {"tone": "up", "label": "Above both averages"} and up["facts"][0]["text"].startswith("Above its 50-day average")
    down = patterns.read([300 - i * 0.5 for i in range(260)])
    assert down["trend"] == {"tone": "down", "label": "Below both averages"}
    mixed = patterns.read(path([(0, 100), (200, 160), (259, 152)]))                                 # a dip inside a long rise: under the 50-day, over the 200-day
    assert mixed["trend"]["tone"] == "mixed" and mixed["trend"]["label"] == "Between its averages"
    short = patterns.read([100 + i for i in range(100)])                                           # no 200-day average yet: says so by using only the 50-day
    assert short["trend"]["label"] == "Above its 50-day average" and not any("200-day" in f["text"] for f in short["facts"])


def test_macd_crossing_is_found_on_the_day_it_happens():
    c = path([(0, 100), (60, 100), (130, 80), (155, 95)])
    line, sig, hist = patterns.macd_series(c)
    i = next(i for i in range(70, len(c)) if hist[i - 1] is not None and hist[i - 1] <= 0 < hist[i])
    r = patterns.read(c[:i + 1])
    assert r["macd"]["cross"] == ("up", 0) and any(f["text"] == "MACD crossed above its signal line today" for f in r["facts"])
    r = patterns.read(c[:i + 3])
    assert r["macd"]["cross"] == ("up", 2) and any("2 days ago" in f["text"] for f in r["facts"])
    d = path([(0, 100), (60, 100), (130, 120), (155, 105)])
    line, sig, hist = patterns.macd_series(d)
    j = next(i for i in range(70, len(d)) if hist[i - 1] is not None and hist[i - 1] >= 0 > hist[i])
    assert patterns.read(d[:j + 1])["macd"]["cross"] == ("down", 0)


def test_52_week_position_and_the_price_formatter():
    r = patterns.read([100 + i for i in range(100)], fmt=lambda x: f"Rs{x:.0f}")
    assert r["range_pos"] == 100.0 and any("Rs" in f["text"] for f in r["facts"]) and any("100% of its 52-week range" in f["text"] for f in r["facts"])


def test_breakout_and_breakdown_need_a_close_beyond_the_three_month_range():
    flat = [100 + (i % 3) * 0.3 for i in range(100)]
    assert patterns.read(flat)["patterns"] == []
    up = patterns.read(flat + [110.0])
    p = up["patterns"][0]
    assert p["k"] == "breakout" and p["tone"] == "up" and p["days_ago"] == 0 and "above its 3-month high" in p["text"] and p["text"].endswith("today")
    down = patterns.read(flat + [90.0, 90.5])
    p = down["patterns"][0]
    assert p["k"] == "breakdown" and p["days_ago"] == 1 and p["text"].endswith("yesterday")
    assert kinds(patterns.read(flat + [110.0, 109.0, 108.5, 108.0, 107.5])) == []                                   # the breakout was four days ago: too old to show


def test_double_top_is_shown_only_after_the_close_below_the_dip():
    full = path([(0, 100), (30, 120), (45, 108), (60, 120), (75, 104)])
    r = patterns.read(full)
    p = next(p for p in r["patterns"] if p["k"] == "double_top")
    assert p["tone"] == "down" and "two peaks near 120.00" in p["text"] and "(108.00)" in p["text"] and 0 <= p["days_ago"] <= 15
    assert "double_top" not in kinds(patterns.read(path([(0, 100), (30, 120), (45, 108), (60, 120), (66, 112)])))     # not yet through the dip: not shown
    assert "double_top" not in kinds(patterns.read(path([(0, 100), (30, 120), (45, 108), (60, 130), (75, 104)])))     # peaks 8% apart: not a double top
    assert "double_top" not in kinds(patterns.read(path([(0, 100), (30, 120), (45, 118), (60, 120), (75, 100)])))     # barely a dip: not a double top
    recovered = path([(0, 100), (30, 120), (45, 108), (60, 120), (70, 104), (80, 125)])
    assert "double_top" not in kinds(patterns.read(recovered))                                                       # price went back above the peaks: no longer valid


def test_double_bottom_mirrors_the_double_top():
    r = patterns.read(path([(0, 120), (30, 100), (45, 112), (60, 100), (75, 116)]))
    p = next(p for p in r["patterns"] if p["k"] == "double_bottom")
    assert p["tone"] == "up" and "two lows near 100.00" in p["text"] and "close above the rise between them (112.00)" in p["text"]


def test_head_and_shoulders_and_its_upside_down_twin():
    r = patterns.read(path([(0, 100), (20, 120), (30, 110), (40, 130), (50, 110), (60, 120), (75, 100)]))
    p = next(p for p in r["patterns"] if p["k"] == "head_shoulders")
    assert p["tone"] == "down" and "the middle one highest (130.00)" in p["text"] and "(110.00)" in p["text"] and p["levels"][0][1] == 110.0
    r = patterns.read(path([(0, 100), (20, 80), (30, 90), (40, 70), (50, 90), (60, 80), (75, 100)]))
    p = next(p for p in r["patterns"] if p["k"] == "inverse_head_shoulders")
    assert p["tone"] == "up" and "Upside-down head and shoulders" in p["text"]
    lopsided = path([(0, 100), (20, 120), (30, 110), (40, 122), (50, 110), (60, 120), (75, 100)])                       # the middle peak is barely higher: not a head
    assert "head_shoulders" not in kinds(patterns.read(lopsided))


def test_swing_trend_and_the_chart_data():
    r = patterns.read(path([(0, 100), (15, 110), (25, 104), (40, 118), (50, 111), (65, 126), (75, 120), (90, 134), (100, 128), (115, 140)]))
    assert r["swing"] == {"k": "swing_up", "tone": "up", "text": "Higher highs and higher lows lately"}
    r = patterns.read(path([(0, 140), (15, 128), (25, 134), (40, 118), (50, 124), (65, 108), (75, 114), (90, 98), (100, 104), (115, 90)]))
    assert r["swing"]["k"] == "swing_down"
    ch = patterns.read([100 + i * 0.5 for i in range(260)])["chart"]
    assert len(ch["closes"]) == len(ch["sma50"]) == len(ch["sma200"]) == len(ch["macd"]) == len(ch["hist"]) == 130
    assert all(x is not None for x in ch["sma200"][-61:]) and ch["sma200"][0] is None and ch["closes"][-1] == 229.5
    assert patterns.read([100 + i for i in range(80)])["chart"]["sma200"] == [None] * 80
    assert all(not math.isnan(x) for x in ch["closes"])
