"""Every company listed on the NSE or BSE can be followed; the Nifty 500 are listed up front and the rest are found by searching."""

import importlib.util
import json
import pathlib
import re
from types import SimpleNamespace

import pytest

from buydips import catalog, db, importer, reader, web
from tests.test_web import client, csrf, new_bucket, sign_in  # noqa: F401  (client is a fixture)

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
    assert all(i["symbol"].endswith((".NS", ".BO")) and i["name"].strip() for i in INDIA)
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
    assert f"{len(INDIA):,} companies listed on the NSE and BSE" in html and "Showing the Nifty 50 and anything you follow" in html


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


# ---------------------------------------------------------------- names that are close but not exact

def matched(label):
    found, unknown = importer.find_holdings([[label]], loose=True)
    return [i["symbol"] for i in found], unknown


@pytest.mark.parametrize("label,symbol", [
    ("Milky Mist Dairy", "MILKYMIST.NS"),                  # the start of "Milky Mist Dairy Food"
    ("Jindal Poly Investment", "JPOLYINVST.NS"),           # the start of "Jindal Poly Investment and Finance"
    ("Multi Commodity Exchange", "MCX.NS"),                # the start of "Multi Commodity Exchange of India"
    ("Infosys Equity Shares", "INFY.NS"),                  # a company's name followed by extra words
    ("HDFC Bank Ltd Equity", "HDFCBANK.NS"),
    ("Tata Consultancy", "TCS.NS"),
])
def test_a_name_that_is_the_start_of_one_company_or_starts_with_one_company_is_matched(label, symbol):
    assert matched(label) == ([symbol], [])


@pytest.mark.parametrize("label", ["Jindal Poly", "Tata", "Bank", "Qqqq Wwww"])
def test_a_name_that_fits_several_companies_or_none_is_never_guessed(label):
    found, unknown = matched(label)
    assert found == [] and unknown == [label]


def test_an_ambiguous_start_is_not_matched_but_is_offered_as_suggestions():
    found, unknown = matched("Jindal Poly")
    assert found == [] and unknown == ["Jindal Poly"]
    options = {i["symbol"] for i in importer.suggest("Jindal Poly")}
    assert {"JINDALPOLY.NS"} <= options and len(options) <= 3


def test_an_abbreviation_is_suggested_by_its_initials_but_not_matched():
    assert matched("CPCL") == ([], ["CPCL"])
    assert [i["symbol"] for i in importer.suggest("CPCL")][:1] == ["CHENNPETRO.NS"]
    assert importer.suggest("") == [] and importer.suggest("zzzzqqqq xxxxyyyy") == []


def test_suggestions_skip_stocks_already_found_and_cap_how_many_names_are_checked():
    found = [catalog.BY_SYMBOL["CHENNPETRO.NS"]]
    sug, left = importer.suggestions_for(["CPCL"], found)
    assert sug == {} and left == ["CPCL"]                                  # the only candidate is already in the list
    many = [f"Qqqq Wwww Eeee {i}" for i in range(40)]
    sug, left = importer.suggestions_for(many, [])
    assert sug == {} and left == many
    names = ["CPCL"] + [f"Jindal Poly {i}" for i in range(20)]
    sug, _ = importer.suggestions_for(names, [], max_labels=5)
    assert len(sug) == 5


# ---------------------------------------------------------------- the BSE listings

BSE = [i for i in catalog.ITEMS if i["symbol"].endswith(".BO")]


def test_companies_listed_only_on_the_bse_are_in_the_catalog_and_priced_as_small_companies():
    assert len(BSE) >= 800 and all(i["group"] == "India" and i["type"] == "stock" and not i.get("core") for i in BSE)
    for sym, name in (("ZELIO.BO", "Zelio E Mobility"), ("META.BO", "String Metaverse"), ("ROBU.BO", "Macfos")):
        assert catalog.BY_SYMBOL[sym]["name"] == name and catalog.default_threshold(sym) == 5.0
    assert catalog.currency_symbol("ZELIO.BO") == "₹"
    from buydips import markets
    assert markets.market_of("ZELIO.BO") == "India"                                          # Indian hours and holidays apply
    ids = [i["symbol"] for i in catalog.ITEMS]
    assert len(ids) == len(set(ids))


def test_a_bse_ticker_never_hides_a_us_or_nse_stock_with_the_same_letters():
    assert "META" in catalog.BY_SYMBOL and "META.BO" in catalog.BY_SYMBOL                 # Meta Platforms and String Metaverse
    assert matched("META") == (["META"], [])                                               # a bare ticker means the US company
    assert matched("META.BO") == (["META.BO"], []) and matched("BSE:META") == (["META.BO"], [])
    assert matched("BSE - ZELIO") == (["ZELIO.BO"], []) and matched("ZELIO.BSE") == (["ZELIO.BO"], [])
    assert matched("ZELIO") == (["ZELIO.BO"], [])                                          # a BSE ticker nobody else uses stands alone


def test_scan_finds_bse_tickers_written_with_their_exchange():
    found = reader.scan_text("Holdings: META.BO, BSE:ZELIO and ROBU.BSE plus RELIANCE.NS")
    assert {i["symbol"] for i in found} == {"META.BO", "ZELIO.BO", "ROBU.BO", "RELIANCE.NS"}


def test_the_search_finds_a_bse_company_and_labels_it(client):
    sign_in(client)
    data = json.loads(client.get("/watchlist/search?q=zelio").get_data(as_text=True))
    assert 'value="ZELIO.BO"' in data["html"] and "Zelio E Mobility" in data["html"]


def test_the_catalog_tool_reads_the_sme_board_and_keeps_only_real_bse_equities(monkeypatch):
    tool = _tool()
    sme = ("SYMBOL,NAME_OF_COMPANY,SERIES,DATE_OF_LISTING,PAID_UP_VALUE,ISIN_NUMBER,FACE_VALUE,\n"
           "WATRANA,Watrana Rentals Limited,ST,27-Nov-26,10,INE11NS01011,10,\n"
           "IEML-RE1,Indian Emulsifiers Limited-RE,ST,16-Nov-26,10,INE0RRU20024,10,\n"
           "SUNLITE,Sunlite Recycling Industries Limited,SM,01-Jan-26,10,INE000000010,10,\n"
           "GONE,Suspended Sme Ltd,SZ,01-Jan-26,10,INE000000011,10,\n")
    bhav = ("TradDt,BizDt,Sgmt,Src,FinInstrmTp,FinInstrmId,ISIN,TckrSymb,SctySrs,FinInstrmNm\n"
            "d,d,CM,BSE,STK,1,INE544Z01011,ZELIO,M,Zelio E Mobility Limited\n"
            "d,d,CM,BSE,STK,2,INE534Z01011,META,T,STRING METAVERSE LIMITED\n"
            "d,d,CM,BSE,STK,3,INE144J01027,DUAL,A,Dual Listed Ltd\n"                 # also on the NSE: skipped by ISIN
            "d,d,CM,BSE,STK,4,INE555Z07011,BOND1,F,SOME 7.5% NCD 2030\n"             # a bond
            "d,d,CM,BSE,STK,5,INE556Z01011,SUSP,Z,SUSPENDED LTD\n"                    # suspended
            "d,d,CM,BSE,STK,6,INE557Z20011,RIGHTS,R,SOMETHING RIGHTS ENTITLEMENT\n"
            "d,d,CM,BSE,STK,7,INE558Z01011,TRUST,IF,Some InvIT Fund\n"
            "d,d,CM,BSE,STK,8,INF558Z01011,ETFX,A,An Exchange Fund\n"                 # not an INE company
            "d,d,CM,BSE,STK,9,INE559Z01011,bad tick,A,Bad Ticker Ltd\n")
    pages = {tool.SME_URL: sme, tool.BSE_URL.format(day="20261201"): bhav}

    class Day:
        @staticmethod
        def today():
            import datetime
            return datetime.date(2026, 12, 2)
    import datetime
    monkeypatch.setattr(datetime, "date", type("D", (datetime.date,), {"today": staticmethod(lambda: datetime.date(2026, 12, 2))}))

    def get(url, headers=None, timeout=None):
        if url in pages:
            return SimpleNamespace(content=pages[url].encode(), raise_for_status=lambda: None)
        if "20261202" in url:                                                           # today: BSE answers 200 with a web page
            return SimpleNamespace(content=b"<!DOCTYPE html><html>not a price file</html>", raise_for_status=lambda: None)
        raise tool.requests.RequestException("no file that day")
    monkeypatch.setattr(tool.requests, "get", get)
    isins = {"INE144J01027"}
    assert tool.nse_sme(isins) == {"WATRANA.NS": "Watrana Rentals", "SUNLITE.NS": "Sunlite Recycling Industries"}
    assert {"INE11NS01011", "INE0RRU20024"} <= isins
    assert tool.bse_only(isins) == {"ZELIO.BO": "Zelio E Mobility", "META.BO": "String Metaverse"}


def test_the_tool_asks_again_for_symbols_a_throttled_batch_missed(monkeypatch):
    tool = _tool()
    calls = []
    def priced(symbols, size):
        calls.append((len(symbols), size))
        return {s for s in symbols if s != "DEAD.NS"} if size == 20 else {s for s in symbols if s.startswith("A")}
    monkeypatch.setattr(tool, "_priced", priced)
    monkeypatch.setattr("time.sleep", lambda s: None)
    got = tool.has_prices(["A1.NS", "B1.NS", "DEAD.NS"])
    assert got == {"A1.NS", "B1.NS"} and calls[:2] == [(3, 50), (2, 20)] and calls[2] == (1, 5)    # DEAD gets a last slow try


# ---------------------------------------------------------------- the whole bucket flow with these

def test_suggestions_appear_unticked_in_the_preview_and_adding_one_works(client, monkeypatch):
    from tests.test_reader import body, rows_of, upload
    sign_in(client)
    bid = new_bucket(client)
    html = body(upload(client, bid, b"Stock,Qty\nCPCL,10\nMilky Mist Dairy,5\nMacfos Ltd,3\nQqqq Wwww Zzzz,1\n", "h.csv"))
    assert "We found <b>2</b> stocks we cover" in html                                           # Milky Mist (by its start) and Macfos
    assert sorted(rows_of(html)) == ["CHENNPETRO.NS", "MILKYMIST.NS", "ROBU.BO"]                   # CPCL is only a suggestion
    assert "Did you mean" in html and "You had “CPCL”" in html
    ticked = re.findall(r'id="(\w+)" name="symbol" value="([^"]+)" (checked)?', html)
    assert {v for _, v, c in ticked if c} == {"MILKYMIST.NS", "ROBU.BO"} and ("CHENNPETRO.NS" in {v for _, v, c in ticked if not c})
    assert "1 we read but don't cover" in html and "Qqqq Wwww Zzzz" in html
    token = re.search(r'name="csrf" value="([^"]+)"', html).group(1)
    assert client.post(f"/buckets/{bid}/add", data={"csrf": token, "symbol": ["MILKYMIST.NS", "CHENNPETRO.NS"]}).status_code == 302
    assert {i["symbol"] for i in db.bucket_items_for([bid])[bid]} == {"MILKYMIST.NS", "CHENNPETRO.NS"}


# ---------------------------------------------------------------- listed companies Yahoo has no prices for

def test_a_listed_company_without_prices_is_named_with_the_reason_not_lumped_in_with_unknowns():
    assert "SUNLITE.NS" not in catalog.BY_SYMBOL and importer._UNPRICED["SUNLITE.NS"] == "Sunlite Recycling Industries"
    for label in ("Sunlite Recycling", "SUNLITE", "Sunlite Recycling Industries Ltd", "NSE:SUNLITE"):
        assert importer.unpriced_match(label) == "Sunlite Recycling Industries", label
    assert importer.unpriced_match("Recycling") is None and importer.unpriced_match("Sunl") is None   # a loose word is not claimed
    assert importer.unpriced_match("Infosys") is None and importer.unpriced_match("TCS") is None   # priced ones never land here
    r = reader._result([], ["Sunlite Recycling", "SUNLITE", "Qqqq Wwww Zzzz"])
    assert r.unpriced == ["Sunlite Recycling Industries"] and r.unknown == ["Qqqq Wwww Zzzz"]   # named once, not twice


def test_the_preview_says_why_a_stock_cannot_be_followed(client):
    from tests.test_reader import body, upload
    sign_in(client)
    bid = new_bucket(client)
    html = body(upload(client, bid, b"Stock,Qty\nSunlite Recycling,10\nInfosys,5\n", "h.csv"))
    assert "can't follow it" in html and "Sunlite Recycling Industries" in html and "has no prices for it" in html
    assert "We found <b>1</b> stock" in html
    only = body(upload(client, bid, b"Stock,Qty\nSunlite Recycling,10\n", "h.csv"))
    assert "can't follow it" in only and "We couldn't find any stocks" not in only          # not the generic dead end
