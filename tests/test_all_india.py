"""Every NSE-listed company can be followed; the Nifty 500 are listed up front and the rest are found by searching."""

import importlib.util
import json
import pathlib
import re
from types import SimpleNamespace

import pytest

from buydips import catalog, db, importer, web
from tests.test_web import client, csrf, sign_in  # noqa: F401  (client is a fixture)

INDIA = [i for i in catalog.ITEMS if i["type"] == "stock" and i["group"] == "India"]
CORE = [i for i in INDIA if i.get("core")]            # the Nifty 500: they start at a 3% alert
TOP = [i for i in INDIA if i.get("n50")]              # the Nifty 50: the only ones the page lists up front
EXTRA = [i for i in INDIA if not i.get("core")]       # outside the Nifty 500


def rows(html):
    return re.findall(r'<div class="item[ "]', html)


def test_the_catalog_has_every_nse_company_with_the_nifty_500_and_nifty_50_marked():
    assert len(INDIA) >= 2000 and len(CORE) >= 450 and len(EXTRA) >= 1500
    assert 45 <= len(TOP) <= 50 and all(i.get("core") for i in TOP)         # the Nifty 50 are part of the Nifty 500
    for must in ("RELIANCE.NS", "TCS.NS", "HDFCBANK.NS", "INFY.NS"):
        assert catalog.BY_SYMBOL[must].get("n50") and catalog.is_listed(catalog.BY_SYMBOL[must])
    assert all(i["symbol"].endswith(".NS") and i["name"].strip() for i in INDIA)
    midcap = next(i for i in CORE if not i.get("n50"))
    assert not catalog.is_listed(midcap) and catalog.offered(midcap)       # a Nifty 500 name outside the 50 is found by search
    small = EXTRA[0]
    assert not catalog.is_listed(small) and catalog.offered(small)


def test_us_stocks_funds_and_indexes_are_always_listed_up_front():
    for i in catalog.ITEMS:
        if i["type"] != "stock" or i["group"] == "US":
            assert catalog.is_listed(i), i["symbol"]


def test_the_page_lists_only_the_nifty_50_plus_your_picks_but_counts_everything():
    secs = {s["tab"]: s for s in catalog.grouped()}
    assert {i["symbol"] for i in secs["india"]["items"]} == {i["symbol"] for i in TOP} and secs["india"]["total"] == len(INDIA)
    pick = EXTRA[0]["symbol"]
    midcap = next(i["symbol"] for i in CORE if not i.get("n50"))
    kept = {s["tab"]: s for s in catalog.grouped(keep={pick, midcap})}
    assert len(kept["india"]["items"]) == len(TOP) + 2 and {pick, midcap} <= {i["symbol"] for i in kept["india"]["items"]}
    assert catalog.tab_totals()["india"] == len(INDIA)
    names = [i["name"].lower() for i in kept["india"]["items"]]
    assert names == sorted(names)                              # a followed small company slots into the alphabet


def test_companies_outside_the_nifty_500_start_at_a_wider_alert_level():
    assert catalog.default_threshold("RELIANCE.NS") == 3.0 and catalog.default_threshold("AAPL") == 3.0
    assert catalog.default_threshold(EXTRA[0]["symbol"]) == catalog.SMALL_COMPANY_THRESHOLD == 5.0
    assert catalog.default_threshold("nonsense") == 3.0 and catalog.default_threshold("GOLDBEES.NS") == 2.0


def test_the_watchlist_page_stays_light_however_long_the_catalog_is(client):
    sign_in(client)
    uid = db.get_or_create_user("a@x.com")["id"]
    pick = EXTRA[5]
    midcap = next(i for i in CORE if not i.get("n50"))
    db.set_subscriptions(uid, {pick["symbol"]: 5.0, midcap["symbol"]: 3.0})
    html = client.get("/watchlist").get_data(as_text=True)
    for it in (pick, midcap):
        assert it["name"] in html and f'value="{it["symbol"]}" checked' in html          # what you follow is always listed
    tot = catalog.tab_totals()
    assert len(rows(html)) == len(TOP) + 2 + tot["us"] + tot["indexes"] + tot["metals"]    # Nifty 50 + your two + the other tabs
    assert len(html) < 450_000
    other = next(i for i in CORE if not i.get("n50") and i is not midcap)
    assert f'value="{other["symbol"]}"' not in html               # another Nifty 500 name is not listed until searched
    assert f"{len(INDIA):,} companies listed on the NSE" in html and "Showing the Nifty 50 and anything you follow" in html


def test_search_requires_sign_in(client):
    r = client.get("/watchlist/search?q=reliance")
    assert r.status_code == 401


def test_search_finds_a_small_company_and_returns_a_ready_row(client):
    sign_in(client)
    target = EXTRA[10]
    word = target["name"].split()[0].lower()
    data = json.loads(client.get(f"/watchlist/search?q={word}").get_data(as_text=True))
    assert target["symbol"] in data["html"] and "Alert at" in data["html"]
    assert f'name="th_{target["symbol"]}"' in data["html"] and 'value="5"' in data["html"]
    assert f'value="{target["symbol"]}" checked' not in data["html"]            # not followed yet, so not ticked


def test_search_marks_what_you_already_follow_and_honours_the_chosen_level(client):
    sign_in(client)
    uid = db.get_or_create_user("a@x.com")["id"]
    target = EXTRA[20]
    db.set_subscriptions(uid, {target["symbol"]: 7.5})
    q = target["symbol"].split(".")[0].lower()
    data = json.loads(client.get(f"/watchlist/search?q={q}").get_data(as_text=True))
    assert f'value="{target["symbol"]}" checked' in data["html"] and 'value="7.5"' in data["html"]
    fresh = EXTRA[30]
    q2 = fresh["symbol"].split(".")[0].lower()
    data = json.loads(client.get(f"/watchlist/search?q={q2}&lvl=3").get_data(as_text=True))
    assert f'name="th_{fresh["symbol"]}"' in data["html"] and 'value="3"' in data["html"]      # a start level beats the default
    data = json.loads(client.get(f"/watchlist/search?q={q2}&lvl=99").get_data(as_text=True))
    assert 'value="5"' in data["html"]                                                          # an odd level is ignored


def test_search_is_capped_ranked_by_name_and_says_how_many_more(client):
    sign_in(client)
    data = json.loads(client.get("/watchlist/search?q=in").get_data(as_text=True))
    assert len(rows(data["html"])) == web.FIND_MORE_LIMIT and data["more"] > 0
    names = re.findall(r'class="item-name">([^<]+)<', data["html"])
    assert all(n.lower().startswith("in") for n in names[:5])            # names that start with it come first
    one = json.loads(client.get("/watchlist/search?q=x").get_data(as_text=True))
    assert one == {"html": "", "more": 0}                                 # one letter matches half the market: not searched
    none = json.loads(client.get("/watchlist/search?q=zzzzqqqq").get_data(as_text=True))
    assert none["html"] == "" and none["more"] == 0
    assert client.get("/watchlist/search?q=in").headers["Cache-Control"] == "no-store"


def test_search_never_returns_the_nifty_50_which_the_page_already_lists(client):
    sign_in(client)
    data = json.loads(client.get("/watchlist/search?q=reliance").get_data(as_text=True))
    assert 'value="RELIANCE.NS"' not in data["html"] and data["html"]        # other Reliance companies are found, not this one


def test_search_finds_nifty_500_names_outside_the_nifty_50_at_the_usual_alert_level(client):
    sign_in(client)
    mid = next(i for i in CORE if not i.get("n50"))
    word = mid["name"].split()[0].lower()
    data = json.loads(client.get(f"/watchlist/search?q={word}").get_data(as_text=True))
    assert f'value="{mid["symbol"]}"' in data["html"]
    level = re.search(rf'name="th_{re.escape(mid["symbol"])}"[^>]*value="([^"]*)"', data["html"]).group(1)
    assert level == "3"                                                      # a Nifty 500 name keeps the 3% default


def test_following_a_small_company_from_search_saves_and_then_lists_it(client):
    sign_in(client)
    target = EXTRA[40]
    t = csrf(client, "/watchlist")
    r = client.post("/watchlist", data={"csrf": t, "sym": target["symbol"], f"th_{target['symbol']}": "6"})
    assert r.status_code == 302
    uid = db.get_or_create_user("a@x.com")["id"]
    assert db.get_subscriptions(uid) == {target["symbol"]: 6.0}
    assert target["name"] in client.get("/watchlist").get_data(as_text=True)


def test_the_importer_recognises_small_companies_by_symbol_and_by_name():
    unique_symbol = next(i for i in EXTRA if importer._BY_SYMBOL.get(i["symbol"].split(".")[0]) is i)
    found, _ = importer.find_holdings([[unique_symbol["symbol"].split(".")[0], "10"]], loose=True)
    assert [i["symbol"] for i in found] == [unique_symbol["symbol"]]
    unique_name = next(i for i in EXTRA if importer._BY_NAME.get(importer.norm(i["name"])) is i)
    found, unknown = importer.find_holdings([[unique_name["name"], "10"]], loose=True)
    assert [i["symbol"] for i in found] == [unique_name["symbol"]] and unknown == []


def test_well_known_us_tickers_are_still_recognised_despite_the_larger_indian_list():
    found, _ = importer.find_holdings([["AAPL"], ["NVDA"], ["MSFT"]], loose=True)
    assert {i["symbol"] for i in found} == {"AAPL", "NVDA", "MSFT"}


def _tool():
    spec = importlib.util.spec_from_file_location("refresh_catalog", pathlib.Path(__file__).resolve().parent.parent / "tools" / "refresh_catalog.py")
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def test_the_catalog_tool_keeps_regular_and_trade_for_trade_shares_and_drops_the_rest(monkeypatch):
    tool = _tool()
    csv = ("SYMBOL,NAME OF COMPANY, SERIES, DATE OF LISTING, PAID UP VALUE, MARKET LOT, ISIN NUMBER, FACE VALUE\n"
           "20MICRONS,20 Microns Limited,EQ,06-OCT-2008,5,1,INE144J01027,5\n"
           "21STCENMGM,21st Century Management Services Limited,BE,03-MAY-1995,10,1,INE253B01015,10\n"
           "SUSPENDED,Suspended Co Ltd,BZ,03-MAY-1995,10,1,INE000000000,10\n"
           "DUMMYX,Dummy Co,EQ,03-MAY-1995,10,1,INE000000001,10\n"
           "M&M,Mahindra & Mahindra Limited,EQ,03-MAY-1995,10,1,INE101A01026,10\n"
           "BONLON-RE,Bonlon Rights,EQ,03-MAY-1995,10,1,INE000000002,10\n"
           "bad symbol,Bad Co,EQ,03-MAY-1995,10,1,INE000000003,10\n")
    monkeypatch.setattr(tool.requests, "get", lambda *a, **k: SimpleNamespace(content=csv.encode(), raise_for_status=lambda: None))
    got = tool.nse_all()
    assert got == {"20MICRONS.NS": "20 Microns", "21STCENMGM.NS": "21st Century Management Services",
                   "M&M.NS": "Mahindra & Mahindra", "BONLON-RE.NS": "Bonlon Rights"}


def test_the_tool_health_check_is_judged_on_the_main_names_not_the_small_ones(monkeypatch):
    tool = _tool()
    wanted = {f"BIG{i}.NS": f"Big {i}" for i in range(10)}
    wanted.update({f"TINY{i}.NS": f"Tiny {i}" for i in range(90)})
    core = {f"BIG{i}.NS" for i in range(10)}
    monkeypatch.setattr(tool, "has_prices", lambda syms: set(core))        # every main name prices; no small one does
    out = tool.build([], wanted, "India", core)
    assert len(out) == 10 and all(o.get("core") for o in out)
    monkeypatch.setattr(tool, "has_prices", lambda syms: set(list(core)[:5]) | {f"TINY{i}.NS" for i in range(90)})
    with pytest.raises(SystemExit):                                         # half the main names missing: Yahoo is unwell
        tool.build([], wanted, "India", core)


def test_a_totals_row_or_column_heading_is_never_read_as_a_company():
    assert "TOTAL.NS" in catalog.BY_SYMBOL and "AVG.NS" in catalog.BY_SYMBOL        # real NSE symbols that are also spreadsheet words
    rows_ = [["Stock Name", "Qty", "Avg cost", "Value"], ["Reliance Industries", "10", "2400", "29000"], ["Total", "", "", "29000"],
             ["Grand Total:", "", "", "29000"], ["Avg", "1", "1", "1"], ["Net", "1", "1", "1"]]
    found, unknown = importer.find_holdings(rows_)
    assert [i["symbol"] for i in found] == ["RELIANCE.NS"] and unknown == []
    pasted, unknown = importer.find_holdings(importer.read_text("Reliance Industries\nTotal\nAvg\nTCS"), loose=True)
    assert [i["symbol"] for i in pasted] == ["RELIANCE.NS", "TCS.NS"] and unknown == []


def test_a_company_whose_name_merely_starts_with_a_label_word_is_still_found():
    target = next(i for i in EXTRA if i["name"].lower().startswith("total "))
    found, _ = importer.find_holdings([[target["name"], "5"]], loose=True)
    assert [i["symbol"] for i in found] == [target["symbol"]]
