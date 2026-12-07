"""The News tile: ten sections from targeted searches, today only, each headline once, and the page and tile that show them."""
from datetime import datetime, timezone

from buydips import db, newsdesk
from tests.test_web import client  # noqa: F401

NOW = datetime(2026, 12, 7, 6, 0, tzinfo=timezone.utc)


def _fake(query, market, days=1, limit=8, cap=160):
    n = {"warnings": "SEBI bans", "policy": "RBI keeps", "data": "India inflation", "events": "Infosys results", "deals": "Tata acquires", "leaders": "RBI governor says",
         "global": "Wall Street ends", "coverage": "Sensex closes", "commentary": "Analysts say Nifty", "opinions": "Opinion: the rupee"}
    key = next(k for k, q in newsdesk.QUERIES[market].items() if q == query)
    base = [{"title": f"{n[key]} item one", "url": f"https://x.test/{key}1", "source": "Wire", "when": "7 Dec", "at": "2026-12-07T04:00"},
            {"title": "Stock Market Next Week: Will Sensex rise?", "url": f"https://x.test/{key}2", "source": "Wire", "when": "7 Dec", "at": "2026-12-07T03:00"},
            {"title": "Old story", "url": f"https://x.test/{key}3", "source": "Wire", "when": "5 Dec", "at": "2026-12-05T03:00"}]
    return base if key != "opinions" else base[:1] + [{"title": "Will the rupee hold?", "url": "https://x.test/o2", "source": "Mint", "when": "7 Dec", "at": "2026-12-07T02:00"}]


def test_each_section_has_its_own_search_and_there_are_ten_per_market():
    keys = [s[0] for s in newsdesk.SECTIONS]
    assert len(keys) == 10 and all(set(newsdesk.QUERIES[m]) == set(keys) for m in ("India", "US"))


def test_refresh_keeps_todays_headlines_drops_previews_and_old_ones_but_lets_views_ask_questions(client):
    out = newsdesk.refresh(NOW, fetch=_fake, pause=0)
    assert out["India"]["policy"] == 1 and out["India"]["opinions"] == 2 and out["US"]["data"] == 1          # the preview ("Will Sensex rise?") and the 2-day-old story are gone
    v = newsdesk.view("India", NOW)
    assert v["total"] == 12 and [s["key"] for s in v["sections"]][:3] == ["warnings", "policy", "data"]
    op = next(s for s in v["sections"] if s["key"] == "opinions")
    assert [h["t"] for h in op["rows"]] == ["Opinion: the rupee item one", "Will the rupee hold?"] and op["kind"] == "view"


def test_a_headline_appears_only_once_across_sections(client):
    same = lambda q, m, days=1, limit=8, cap=160: [{"title": "RBI cuts rates", "url": "https://x.test/a", "source": "Wire", "when": "7 Dec", "at": "2026-12-07T04:00"}]      # noqa: E731
    out = newsdesk.refresh(NOW, fetch=same, pause=0)
    assert sum(out["India"].values()) == 1 and out["India"]["warnings"] == 1


def test_the_news_page_and_the_explore_tile(client):
    newsdesk.refresh(fetch=lambda q, m, days=1, limit=8, cap=160: [{"title": "RBI keeps rates unchanged", "url": "https://x.test/a", "source": "Wire", "when": "today",
                      "at": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M")}], pause=0)
    html = client.get("/news?m=India").get_data(as_text=True)
    assert "Government and policy" in html or "Warnings and regulatory action" in html
    assert "RBI keeps rates unchanged" in html and "Views" in html and "Nothing here is advice to buy or sell" in html and "Opinions" in html
    assert 'href="/news?m=US"' in html and client.get("/news").status_code == 200
    from tests.test_web import sign_in
    sign_in(client)
    hub = client.get("/movers").get_data(as_text=True)
    assert 'href="/news"' in hub and "headlines in ten sections" in hub
