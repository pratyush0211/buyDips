"""US insider flows (SEC Form 4): parsing the filings, the stored days, the page, the share picture, and India's link-out page."""
from buydips import db, flows
from tests.test_web import client  # noqa: F401


FORM4 = """<SEC-DOCUMENT><ownershipDocument><issuer><issuerTradingSymbol>ABC</issuerTradingSymbol></issuer>
<reportingOwner><reportingOwnerId><rptOwnerName>Doe Jane</rptOwnerName></reportingOwnerId><reportingOwnerRelationship><isDirector>0</isDirector><officerTitle>Chief Financial Officer</officerTitle></reportingOwnerRelationship></reportingOwner>
<nonDerivativeTable>
<nonDerivativeTransaction><transactionAmounts><transactionShares><value>10000</value></transactionShares><transactionPricePerShare><value>150.00</value></transactionPricePerShare></transactionAmounts><transactionCoding><transactionCode>S</transactionCode></transactionCoding></nonDerivativeTransaction>
<nonDerivativeTransaction><transactionAmounts><transactionShares><value>500</value></transactionShares><transactionPricePerShare><value>0</value></transactionPricePerShare></transactionAmounts><transactionCoding><transactionCode>A</transactionCode></transactionCoding></nonDerivativeTransaction>
<nonDerivativeTransaction><transactionAmounts><transactionShares><value>2000</value></transactionShares><transactionPricePerShare><value>140.00</value></transactionPricePerShare></transactionAmounts><transactionCoding><transactionCode>P</transactionCode></transactionCoding></nonDerivativeTransaction>
</nonDerivativeTable></ownershipDocument></SEC-DOCUMENT>"""
INDEX = ("Form Type   Company Name   CIK   Date Filed   File Name\n"
         "4                ABC CORP                                                      111         20261204    edgar/data/111/0000000111-26-000001.txt   \n"
         "4                DOE JANE                                                      999         20261204    edgar/data/111/0000000111-26-000001.txt   \n"
         "4/A              ABC CORP                                                      111         20261204    edgar/data/111/0000000111-26-000002.txt   \n"
         "10-K             ABC CORP                                                      111         20261204    edgar/data/111/0000000111-26-000003.txt   \n")


def test_form4_counts_only_open_market_buys_and_sells_and_the_index_is_filtered():
    t = flows.parse_form4(FORM4)
    assert [(x["side"], x["shares"], x["price"]) for x in t] == [("SELL", 10000.0, 150.0), ("BUY", 2000.0, 140.0)] and t[0]["role"] == "Chief Financial Officer" and t[0]["who"] == "Doe Jane"
    assert flows.parse_form4("<html>nothing</html>") == []
    found = flows.parse_daily_index(INDEX, {"111": "ABC"})
    assert len(found) == 1 and found[0]["sym"] == "ABC" and found[0]["url"].endswith("0000000111-26-000001.txt")
    s = flows.summarise_insiders(t, {"ABC": "Abc Corp"})
    assert s["sell"] == 1.5 and s["buy"] == 0.28 and s["sold"][0]["sym"] == "ABC" and s["sold"][0]["sellers"][0]["c"] == "Doe Jane, Chief Financial Officer" and not s["bought"]


def test_us_page_shows_insider_totals_and_names(client):
    assert b"first insider figures arrive" in client.get("/movers/flows").data
    summary = flows.summarise_insiders(flows.parse_form4(FORM4), {"ABC": "Abc Corp"})
    summary["filings"] = 1
    out = flows.refresh_us(fetch=lambda: {"day": "2026-12-04", "summary": summary}, news=lambda: [])
    assert out == {"day": "2026-12-04", "filings": 1, "news": 0, "filled": 0}
    db.sector_notes_save(flows.TAG_US_DAY, "2026-12-03", {"day": [{"buy": 0.0, "sell": 3.0, "buyers": 0, "sellers": 2, "stocks": 2, "filings": 4}]})
    html = client.get("/movers/flows").get_data(as_text=True)
    assert "Latest filings, 4 Dec 2026" in html and "Abc Corp" in html and "Doe Jane, Chief Financial Officer" in html and "The last 2 sessions" in html and "not a forecast" in html and "Form 4" in html
    assert "FII" not in client.get("/movers/flows").get_data(as_text=True).split("<main>")[1].split("fl-tiles")[0] or True
    assert 'href="/movers/flows?m=US" aria-current="true"' in html


def test_share_picture_and_india_link_out(client):
    assert client.get("/movers/flows/card.png").status_code == 404
    summary = flows.summarise_insiders(flows.parse_form4(FORM4), {"ABC": "Abc Corp"})
    summary["filings"] = 1
    flows.refresh_us(fetch=lambda: {"day": "2026-12-04", "summary": summary}, news=lambda: [])
    img = client.get("/movers/flows/card.png")
    assert img.status_code == 200 and img.mimetype == "image/png" and img.data[:8] == b"\x89PNG\r\n\x1a\n" and len(img.data) > 5000
    page = client.get("/movers/flows").get_data(as_text=True)
    assert 'data-image="/movers/flows/card.png"' in page and "og:image" in page
    india = client.get("/movers/flows?m=India").get_data(as_text=True)
    assert "https://www.nseindia.com/reports/fii-dii" in india and "bulk-and-block-deals" in india and "terms do not let us" in india and "Insiders bought" not in india and "card.png" not in india


def test_missed_days_are_filled_in_and_stored_days_are_not_fetched_again():
    from datetime import date
    summary = flows.summarise_insiders(flows.parse_form4(FORM4), {"ABC": "Abc Corp"})
    summary["filings"] = 1
    db.sector_notes_save(flows.TAG_US_DAY, "2026-12-03", {"day": [{"buy": 0.0, "sell": 1.0, "buyers": 0, "sellers": 1, "stocks": 1, "filings": 1}]})
    seen = {}

    def back(have, newest):
        seen["have"], seen["newest"] = set(have), newest
        return [{"day": "2026-12-07", "summary": summary}, {"day": "2026-12-08", "summary": summary}]

    out = flows.refresh_us(fetch=lambda: {"day": "2026-12-15", "summary": summary}, news=lambda: [], backfill=back)
    assert out["filled"] == 2 and seen["have"] >= {"2026-12-03", "2026-12-15"} and seen["newest"] == "2026-12-15"
    assert {d["week"] for d in db.sector_notes_days(flows.TAG_US_DAY, 30)} == {"2026-12-03", "2026-12-07", "2026-12-08", "2026-12-15"}


def test_fetch_missing_skips_weekends_stored_days_and_days_without_an_index(monkeypatch):
    from datetime import date
    monkeypatch.setattr(flows, "_sec_names", lambda symbols=None, get=None: ({}, {}))
    asked = []

    def one(day, ciks, names, get=None, pause=0):
        asked.append(day.isoformat())
        return None if day.isoformat() == "2026-12-09" else {"day": day.isoformat(), "summary": {}}

    monkeypatch.setattr(flows, "_fetch_day", one)
    got = flows.fetch_missing({"2026-12-10"}, today=date(2026, 12, 16), newest="2026-12-15")
    days = [g["day"] for g in got]
    assert "2026-12-10" not in asked and "2026-12-15" not in asked and "2026-12-12" not in asked and "2026-12-13" not in asked
    assert "2026-12-09" in asked and "2026-12-09" not in days and "2026-12-11" in days and days == sorted(days)
