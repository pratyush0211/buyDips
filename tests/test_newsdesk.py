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


def _live(titles):
    """A fetch that answers each section with its own headline, stamped now."""
    def fetch(query, market, days=1, limit=8, cap=160):
        key = next(k for k, q in newsdesk.QUERIES[market].items() if q == query)
        return [{"title": titles[key], "url": f"https://x.test/{key}", "source": "Wire", "when": "today", "at": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M")}] if key in titles else []
    return fetch


def test_the_same_story_in_other_words_is_dropped_but_different_stories_stay():
    t = newsdesk.tokens
    assert newsdesk.same_story(t("RBI raises repo rate by 50 basis points to 6% to contain rising inflation"), t("RBI raises repo rate by 50 basis points to 6% amid rising inflation"))
    assert not newsdesk.same_story(t("RBI raises repo rate to 6%"), t("RBI governor says inflation risks remain elevated"))
    assert not newsdesk.same_story(t("Sensex closes higher"), t("Nifty closes higher"))
    kept = newsdesk.dedupe([{"t": "Adani Ports completes Rs 682 crore Karanja terminal acquisition"}, {"t": "Adani Ports completes Karanja terminal acquisition for Rs 682 crore"}, {"t": "Infosys wins a large European deal"}], [])
    assert [h["t"] for h in kept] == ["Adani Ports completes Rs 682 crore Karanja terminal acquisition", "Infosys wins a large European deal"]


def test_the_news_page_shows_one_kind_at_a_time_with_real_links_for_each_tab_and_the_explore_tile(client):
    newsdesk.refresh(fetch=_live({"policy": "RBI keeps rates unchanged", "deals": "Tata Sons acquires a stake in a chip maker", "opinions": "Opinion: what the budget leaves out"}), pause=0)
    html = client.get("/news?m=India").get_data(as_text=True)
    assert html.count('role="tab"') == 3 and html.count('role="tabpanel"') == 3 and html.count(" hidden>") == 2          # only the first kind with news is open
    assert "RBI keeps rates unchanged" in html and "Government and policy" in html and "news.js" in html and 'href="/news?m=India&amp;s=deals"' in html
    picked = client.get("/news?m=India&s=opinions").get_data(as_text=True)
    assert 'id="tab-opinions" aria-controls="nw-opinions" aria-selected="true"' in picked and "Views" in picked and "Nothing here" not in picked
    assert 'aria-selected="true"' in client.get("/news?m=India&s=nonsense").get_data(as_text=True)                    # an unknown tag falls back to the first
    assert client.get("/news?m=US").status_code == 200 and 'href="/news?m=US"' in html
    from tests.test_web import sign_in
    sign_in(client)
    hub = client.get("/movers").get_data(as_text=True)
    assert 'href="/news"' in hub and "headlines in ten sections" in hub


def test_the_news_page_says_so_when_there_is_nothing_yet(client):
    assert "No headlines have been collected" in client.get("/news?m=US").get_data(as_text=True)
