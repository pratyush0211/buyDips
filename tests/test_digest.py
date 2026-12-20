"""The daily market email: what each section picks, who gets it, the preview page and the Settings switch."""
from array import array
from datetime import date

from buydips import catalog, db, digest, lessons, movers, tracker
from tests.test_movers import SATURDAY, quiet_then_jump
from tests.test_web import client, sign_in  # noqa: F401


def _closes(n=300, start=100.0, drift=0.0, tail=None):
    c = [start * (1 + drift) ** i for i in range(n)]
    if tail:
        c = c[:-len(tail)] + list(tail)
    return array("f", c)


def _cache():
    syms = [s for s, i in catalog.BY_SYMBOL.items() if i.get("type") == "stock" and s.endswith(".NS")][:8]
    flat = [100.0] * 295
    rows = {
        syms[0]: _closes(tail=[100, 101, 99, 100, 102, 104, 106, 110, 116, 119]),                     # a one-day rise
        syms[1]: array("f", [100.0 + (i % 3) * 0.5 for i in range(295)] + [100, 100, 101, 100, 112]),   # flat for months, then a strong week
        syms[2]: array("f", [100 + i * 0.3 for i in range(295)] + [189, 190, 189, 188, 176]),           # near its high a week ago, now falling
        syms[3]: array("f", flat + [100, 100, 100, 100, 100]),
    }
    return {s: {"market": "India", "liq": 1e9 - n * 1e6, "closes": c, "as_of": "2026-12-04", "nums": {"cross": 2 if n == 0 else None, "d50": 5, "d200": 5}} for n, (s, c) in enumerate(rows.items())}, list(rows)


def test_sections_pick_the_right_stocks():
    cache, syms = _cache()
    wake = digest._waking_and_dipping(cache)
    woke = {r["symbol"]: r for r in wake["wake"]}
    assert syms[1] in woke and "flat for about three months" in woke[syms[1]]["line"] and syms[3] not in woke and syms[2] not in woke
    assert [r["symbol"] for r in wake["dip"]] == [syms[2]] and "yearly high a week ago" in wake["dip"][0]["line"]
    mv = digest._movers(cache, "India", {})
    assert mv["up"][0]["symbol"] == syms[0] or mv["up"][0]["symbol"] == syms[1]
    assert digest._signals(cache) and digest._signals(cache)[0]["symbol"] == syms[0]


def test_lessons_rotate_and_every_one_has_a_link():
    a, b = lessons.lesson_for(date(2026, 12, 7)), lessons.lesson_for(date(2026, 12, 8))
    assert a != b and all(L["path"].startswith("/") and len(L["body"]) > 80 for L in lessons.TECHNICAL + lessons.FUNDAMENTAL)
    assert len(lessons.TECHNICAL) >= 10 and len(lessons.FUNDAMENTAL) >= 10


def test_the_email_has_a_watchlist_nudge_when_there_are_no_stocks_and_the_links_at_the_bottom(client):
    uid = db.get_or_create_user("a@x.com")["id"]
    cache, _ = _cache()
    shared = digest.build_shared(date(2026, 12, 7), cache, fund_rows=[])
    subject, text, html = digest.render(digest.build(uid, shared, cache))
    assert subject.startswith("Your market morning") and "Start your watchlist" in html and "START A WATCHLIST" in text
    for part in ("/watchlist", "/buckets", "/sip", "Unsubscribe", "not a recommendation to buy, sell or hold"):
        assert part in html and part in text
    assert "At a glance" in html and "Information only, not investment advice." in text
    assert "Learn today" in html and "Reading charts" in html and "Company numbers" in html
    assert "buy now" not in html.lower() and "will rise" not in html.lower()


def test_people_who_follow_stocks_get_them_first_and_everyone_active_is_sent_to_once_a_day(client):
    cache, syms = _cache()
    a = db.get_or_create_user("a@x.com")["id"]
    b = db.get_or_create_user("b@x.com")["id"]
    db.set_subscriptions(a, {syms[0]: 3.0})
    tracker._cache.update(sig="x", checked=10**12, rows=cache)
    sent = []
    send = lambda to, subject, body, unsubscribe_url=None, html=None: sent.append((to, subject, html)) or True      # noqa: E731
    out = digest.send_all(send, date(2026, 12, 7))
    assert out == {"people": 2, "sent": 2, "failed": 0}
    mine = next(h for to, s, h in sent if to == "a@x.com")
    assert "Your stocks" in mine and catalog.name_of(syms[0]) in mine and "Open your watchlist" in mine
    assert "Start your watchlist" in next(h for to, s, h in sent if to == "b@x.com")
    assert digest.send_all(send, date(2026, 12, 7)) == {"people": 0, "sent": 0, "failed": 0}                        # not twice in a day
    db.set_digest_email(b, False)
    assert [u["email"] for u in db.users_for_digest("2026-12-08")] == ["a@x.com"]
    assert digest.send_all(send, date(2026, 12, 8), only="a@x.com") == {"people": 1, "sent": 1, "failed": 0}         # a test send marks nothing


def test_settings_switch_and_the_preview_page(client):
    sign_in(client)
    uid = db.get_or_create_user("a@x.com")["id"]
    page = client.get("/settings").get_data(as_text=True)
    assert "Daily market email, 7:45 AM IST" in page and 'id="digest-on"' in page and "/digest/preview" in page
    from tests.test_web import csrf
    client.post("/settings/digest", data={"csrf": csrf(client, "/settings")})
    assert db.get_user(uid)["digest_email"] is False
    client.post("/settings/digest", data={"csrf": csrf(client, "/settings"), "on": "1"})
    assert db.get_user(uid)["digest_email"] is True
    r = client.get("/digest/preview")
    assert r.status_code == 200 and "Your market morning" in r.get_data(as_text=True) and r.headers["Cache-Control"] == "private, no-store"
    assert client.application.test_client().get("/digest/preview").status_code == 302


def test_look_back_picks_a_little_followed_stock_that_climbed_and_says_it_is_history(client, monkeypatch):
    cache, syms = _cache()
    quiet = next(s for s, i in catalog.BY_SYMBOL.items() if i.get("type") == "stock" and s.endswith(".NS") and s not in syms)
    cache[quiet] = {"market": "India", "liq": 5e7, "closes": array("f", [50 + i * 0.4 for i in range(246)]), "as_of": "2026-12-04", "nums": {}}      # 50 to about 148 in a year
    monkeypatch.setattr(digest, "_liquid", lambda c, m, lo=0, hi=None: [(s, r) for s, r in c.items() if s == quiet])
    dark = digest._dark_horse(cache, date(2026, 12, 7))
    assert dark and dark["symbol"] == quiet and dark["ret"] > 150 and dark["worst"] == 0
    monkeypatch.undo()
    shared = digest.build_shared(date(2026, 12, 7), cache, fund_rows=[])
    shared["dark"] = dark
    html = digest.render(digest.build(db.get_or_create_user("a@x.com")["id"], shared, cache))[2]
    assert "Looking back: a little-followed stock that climbed" in html and "not a recommendation" in html and "hard to buy or sell" in html


def test_a_test_send_finds_the_person_even_when_nobody_has_been_sent_anything_yet(client):
    cache, _ = _cache()
    db.get_or_create_user("a@x.com")
    tracker._cache.update(sig="x", checked=10**12, rows=cache)
    sent = []
    send = lambda to, subject, body, unsubscribe_url=None, html=None: sent.append(to) or True      # noqa: E731
    assert digest.send_all(send, date(2026, 12, 7), only="A@X.com") == {"people": 1, "sent": 1, "failed": 0} and sent == ["a@x.com"]


def test_us_news_and_the_footer_are_in_the_email_and_preview_headlines_are_dropped(client):
    from buydips import sectors
    soft = [h for h in ("Nifty Outlook for December 7: What should investors watch", "Stock Market Next Week: Will Sensex rise?", "The pack that can make or break consumer giants", "These 2 Stocks Dropped in 2026. Here's Why They Could Bounce") if digest.SOFT_NEWS.search(h)]
    assert len(soft) == 4 and not digest.SOFT_NEWS.search("Infosys wins a large deal with a European bank")
    cache, _ = _cache()
    shared = digest.build_shared(date(2026, 12, 7), cache, fund_rows=[])
    shared["news"] = {"India": [], "US": [{"t": "Nvidia supplier warns on chip demand", "u": "https://x.test/a", "d": "Reuters", "ago": "2 hours ago", "sector": "Technology"}]}
    html = digest.render(digest.build(db.get_or_create_user("a@x.com")["id"], shared, cache))[2]
    assert "News that broke today, US" in html and "Nvidia supplier warns" in html and "News that broke today, India" not in html
    assert "Important: information only, not advice" in html and "not a SEBI-registered investment adviser" in html and "risk of losing money" in html


def test_the_email_says_which_close_the_prices_are_from():
    assert digest._day_text("2026-12-04") == "Fri 4 Dec" and digest._day_text("") == ""
    cache, _ = _cache()
    shared = digest.build_shared(date(2026, 12, 7), cache, fund_rows=[])
    assert shared["as_of"].get("India") == "Fri 4 Dec"
    html = digest.render(digest.build(1, shared, cache))[2]
    assert "Prices as of the last close: India Fri 4 Dec" in html


def test_a_quiet_stock_that_woke_on_heavy_volume_is_in_the_email_whatever_its_size_or_trading_rank(client):
    """The Bajaj Healthcare case: small, thinly traded (outside the most-traded pool), flat for months, then a heavy-volume jump."""
    sym = next(s for s, i in catalog.BY_SYMBOL.items() if i.get("type") == "stock" and s.endswith(".NS"))
    db.save_movers("2026-12-05", [{"symbol": sym, "span": "wake", "as_of": "2026-12-04", "kind": "up", "tier": 1, "w1": 7.8, "w2": 16.2, "w3": 2.0, "move": 9.9, "woke_on": "2026-12-04",
                                   "dd52": -16.0, "score": 31.0, "price": 355.0, "extended": False, "severe": False, "spark": [1, 2]}])
    rows = digest._volume_wakes()
    assert [r["symbol"] for r in rows] == [sym]
    assert "16x normal trading" in rows[0]["line"] and "on Fri 04 Dec" in rows[0]["line"]
    assert db.movers_latest("weeks", 0) == []                    # the new rows do not leak into the weekly-streak lists


def test_the_waking_up_page_lists_small_stocks_the_size_filter_would_hide(client):
    sym = next(s for s, i in catalog.BY_SYMBOL.items() if i.get("type") == "stock" and s.endswith(".NS"))
    db.save_movers("2026-12-05", [{"symbol": sym, "span": "wake", "as_of": "2026-12-04", "kind": "up", "tier": 1, "w1": 7.8, "w2": 16.2, "w3": 2.0, "move": 9.9, "woke_on": "2026-12-04", "dd52": -16.0, "score": 31.0, "price": 355.0, "extended": False, "severe": False, "spark": [1, 2, 3, 4, 5, 6]}])
    sign_in(client, "wake@example.com")
    assert catalog.BY_SYMBOL[sym]["name"] not in client.get("/movers/waking").get_data(as_text=True)             # not today
    html = client.get("/movers/waking?when=3d").get_data(as_text=True)
    assert catalog.BY_SYMBOL[sym]["name"] in html and "16x" in html and "Fri 04 Dec" in html and "Small" in html
    assert "/movers/waking" in client.get("/movers").get_data(as_text=True)


def _wake_row(sym, woke_on, w3, tier=1, w1=7.8, w2=16.2):
    return {"symbol": sym, "span": "wake", "as_of": woke_on, "kind": "up", "tier": tier, "w1": w1, "w2": w2, "w3": float(w3), "move": 9.9, "woke_on": woke_on,
            "dd52": -16.0, "score": 31.0 - tier, "price": 355.0, "extended": False, "severe": False, "spark": [1, 2, 3, 4, 5, 6]}


def test_the_waking_up_page_filters_by_when_and_by_strength(client):
    a, b = [s for s, i in catalog.BY_SYMBOL.items() if i.get("type") == "stock" and s.endswith(".NS")][:2]
    db.save_movers("2026-12-05", [_wake_row(a, "2026-12-04", 0, tier=2, w1=2.4, w2=3.5), _wake_row(b, "2026-12-01", 3, tier=1)])
    sign_in(client, "w2@example.com")
    na, nb = catalog.BY_SYMBOL[a]["name"], catalog.BY_SYMBOL[b]["name"]
    today = client.get("/movers/waking").get_data(as_text=True)
    assert na in today and nb not in today and "Early sign" in today
    assert nb in client.get("/movers/waking?when=2w").get_data(as_text=True)
    strong = client.get("/movers/waking?when=2w&level=strong").get_data(as_text=True)
    assert nb in strong and na not in strong


def test_a_small_rise_on_triple_volume_is_an_early_sign_and_a_big_one_is_strong():
    early = movers.classify_wake(quiet_then_jump(jump=2.5, vol_x=3.5, from_top=True), "India", SATURDAY)
    assert early and early["tier"] == 2 and early["woke_on"] and early["w3"] == 3.0
    assert movers.classify_wake(quiet_then_jump(jump=2.5, vol_x=2.0), "India", SATURDAY) is None
    assert movers.classify_wake(quiet_then_jump(jump=1.0, vol_x=9.0), "India", SATURDAY) is None
    assert movers.classify_wake(quiet_then_jump(), "India", SATURDAY)["tier"] == 1


def test_the_waking_up_email_goes_once_a_day_to_people_who_opted_in_and_never_on_a_quiet_day(client):
    from buydips import movers as mv
    a = next(s for s, i in catalog.BY_SYMBOL.items() if i.get("type") == "stock" and s.endswith(".NS"))
    sign_in(client, "w3@example.com")
    uid = db.get_or_create_user("w3@example.com")["id"]
    sent = []
    send = lambda to, subject, body, unsubscribe_url=None, html=None: sent.append((to, subject, body)) or True
    db.save_movers("2026-12-05", [_wake_row(a, "2026-12-04", 0)])
    assert mv.send_wake_emails(send, "2026-12-05") == 0 and not sent                       # nobody opted in
    db.set_wake_email(uid, True)
    assert mv.send_wake_emails(send, "2026-12-05") == 1 and catalog.BY_SYMBOL[a]["name"] in sent[0][2] and "16x normal trading" in sent[0][2]
    assert mv.send_wake_emails(send, "2026-12-05") == 0 and len(sent) == 1                  # the next scan the same day: no second email
    db.save_movers("2026-12-06", [])
    assert mv.send_wake_emails(send, "2026-12-06") == 0                                     # nothing woke up: nothing sent
