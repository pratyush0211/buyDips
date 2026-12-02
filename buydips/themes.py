"""Starter lists a person can add from instead of searching one stock at a time: "Blue-chip", "Defence", "Pharma" and so on. Each is a plain
list of symbols that exist in the catalog. They are a place to start looking, not a recommendation, and the page says so."""

from typing import Dict, List

from . import catalog


def _ns(names: str) -> List[str]:
    return [f"{n}.NS" for n in names.split()]


_RAW = [
    ("bluechip", "Blue-chip India", "India's 50 biggest, best-known companies (the Nifty 50). Steadier than most.", None),
    ("bluechip-us", "US blue-chips", "Large, household-name American companies.", "AAPL MSFT AMZN GOOGL NVDA META WMT COST PEP NFLX TSLA"),
    ("ai", "AI & chips", "Companies that make the chips and software behind artificial intelligence (US).", "NVDA MSFT GOOGL META AMD AVGO PLTR ARM MRVL MU SNPS CDNS AMAT LRCX KLAC ASML"),
    ("it", "IT services (India)", "Indian software and tech-services companies.", _ns("TCS INFY WIPRO HCLTECH TECHM PERSISTENT COFORGE MPHASIS TATAELXSI KPITTECH OFSS CYIENT")),
    ("defence", "Defence", "Makers of defence equipment, ships and electronics. Several are smaller companies.", _ns("HAL BEL BDL MAZDOCK COCHINSHIP GRSE BEML DATAPATTNS SOLARINDS ASTRAMICRO PARAS MTARTECH ZENTEC BHARATFORG IDEAFORGE APOLLO")),
    ("pharma", "Pharma & healthcare", "Medicine makers and healthcare companies.", _ns("SUNPHARMA CIPLA DRREDDY DIVISLAB LUPIN TORNTPHARM ZYDUSLIFE AUROPHARMA ALKEM MANKIND GLENMARK BIOCON LAURUSLABS ABBOTINDIA")),
    ("banks", "Banks", "Large private and government banks.", _ns("HDFCBANK ICICIBANK SBIN KOTAKBANK AXISBANK INDUSINDBK BANKBARODA PNB CANBK FEDERALBNK IDFCFIRSTB AUBANK")),
    ("finance", "Finance & insurance", "Lenders, insurers and investment firms that are not banks.", _ns("BAJFINANCE BAJAJFINSV SBILIFE HDFCLIFE ICICIGI LICI CHOLAFIN SHRIRAMFIN MUTHOOTFIN HDFCAMC JIOFIN PFC RECLTD")),
    ("auto-ev", "Cars, bikes & EVs", "Vehicle makers and the companies that supply them, including electric-vehicle names.", _ns("MARUTI M&M BAJAJ-AUTO EICHERMOT HEROMOTOCO TVSMOTOR ASHOKLEY OLAELEC ATHERENERG EXIDEIND UNOMINDA SONACOMS BOSCHLTD")),
    ("green", "Green energy & power", "Power producers and renewable-energy companies.", _ns("ADANIGREEN TATAPOWER NTPC SUZLON WAAREEENER INOXWIND IREDA JSWENERGY NHPC SJVN ADANIENSOL PREMIERENE POWERGRID")),
    ("fmcg", "Everyday goods (FMCG)", "Makers of food, soap and other things people buy every week.", _ns("HINDUNILVR ITC NESTLEIND BRITANNIA TATACONSUM DABUR MARICO GODREJCP COLPAL VBL UBL")),
    ("railways", "Railways", "Companies that build for, supply or run services around Indian Railways.", _ns("IRCTC RVNL IRFC RAILTEL TITAGARH JWL IRCON RITES")),
    ("consumer", "Brands & retail", "Well-known shops, brands and online businesses.", _ns("TITAN TRENT DMART ETERNAL NYKAA PAYTM JUBLFOOD KALYANKJIL SENCO PAGEIND")),
    ("realty", "Real estate", "Property developers.", _ns("DLF GODREJPROP OBEROIRLTY PRESTIGE LODHA BRIGADE PHOENIXLTD SOBHA")),
    ("metals", "Metals & mining", "Steel, copper, aluminium and coal producers.", _ns("TATASTEEL JSWSTEEL HINDALCO VEDL SAIL JINDALSTEL NMDC COALINDIA HINDCOPPER NATIONALUM")),
]


def _build() -> List[dict]:
    out = []
    for slug, title, blurb, syms in _RAW:
        if syms is None:
            syms = [i["symbol"] for i in catalog.ITEMS if i.get("n50")]
        elif isinstance(syms, str):
            syms = syms.split()
        out.append({"slug": slug, "title": title, "blurb": blurb, "symbols": [s for s in syms if s in catalog.BY_SYMBOL]})
    return out


THEMES: List[dict] = _build()
BY_SLUG: Dict[str, dict] = {t["slug"]: t for t in THEMES}
