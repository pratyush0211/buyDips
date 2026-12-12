"""Algo picks: a ranked shortlist of growing companies whose shares have dipped, built only from numbers we already store. No AI, no guessing.

Two steps. First the TRUST GATES drop anything that looks risky or cannot be checked: tiny or thinly traded companies, penny prices, a price that has
run up like a pump or swings 15% in a day again and again, promoters holding almost everything, nobody (analysts or institutions) covering it, recent
losses, and too little history to judge growth. Then each survivor scores out of 100, with GROWTH weighed most:

    Growth    40   sales and profit against a year ago, a run of rising profit, and the share price over the past year
    Value     25   PE against its own sector, PE against its growth (PEG), price to book, and what analysts expect
    Dip       20   how far below the 52-week high (a sweet spot, not the deepest), RSI, and the 200-day average
    Strength  15   return on equity, profit margin and debt, and how many analysts follow it

It is a screen of past numbers, not advice. Yahoo gives us five quarters, so "growth" is the newest quarter against the same quarter a year ago."""
from datetime import date, datetime, timedelta
from statistics import median
from typing import Dict, List, Optional

from . import catalog, config, db, movers, results

TOP = 25
MIN_SCORE = 50
FACTS_MAX_AGE_DAYS = 30
SOON_DAYS = 7
MIN_FROM_HIGH, MAX_FROM_HIGH, KNIFE_D200 = 10.0, 65.0, -40.0
ROE_SUSPECT, JUMP_SUSPECT = 0.60, 300.0          # beyond these, a number is treated as odd, not as excellent
FINANCIALS = ("Financial Services",)             # banks and lenders carry debt as their business
MIN_SECTOR_PEERS = 6
UNDERVALUED, EXPENSIVE = 21.0, 12.0              # value points (of 25) for the verdict: about a third of the stocks that pass earn "undervalued"

# The trust gates, per market (price in the stock's own currency; market value and traded value likewise).
GATES = {"India": {"mcap": 1.5e10, "liq": 2e7, "price": 20.0}, "US": {"mcap": 1e9, "liq": 5e6, "price": 3.0}}
RUNUP_MAX = 250.0                                # a share that has gained more than this over a year looks like a pump
WILD_DAY, WILD_DAYS = 0.15, 3                    # three or more days of a 15% move within a year: erratic
MAX_INSIDERS = 0.85
MIN_ANALYSTS, MIN_INSTITUTIONS = 3, 0.03         # somebody serious must be watching it

REASONS = {
    "no_prices": "No recent price history", "thin": "Too thinly traded", "tiny": "Company too small", "penny": "Penny-stock price",
    "no_details": "Company details missing or old", "no_results": "Too little result history to judge growth", "old_results": "Latest results too old",
    "loss": "Loss-making", "bad_quarter": "Recent quarters include losses", "pump": "Price has run up like a pump",
    "erratic": "Wild daily price swings", "thin_float": "Insiders hold almost everything", "unvetted": "No analysts or institutions covering it",
    "not_dip": "Not a dip (within 10% of its 52-week high)", "collapse": "Fallen more than 65% from its high", "knife": "Still falling hard",
}


def _ramp(x: float, x0: float, x1: float, y0: float, y1: float) -> float:
    if x1 == x0:
        return y1
    return y0 + max(0.0, min(1.0, (x - x0) / (x1 - x0))) * (y1 - y0)


def one_year_change(closes) -> Optional[float]:
    """Percent change over about a year of stored closes, or None with under ten months of them."""
    return (float(closes[-1]) / float(closes[0]) - 1) * 100 if closes is not None and len(closes) >= 210 and closes[0] else None


def wild_days(closes) -> int:
    return sum(1 for a, b in zip(closes, closes[1:]) if a and abs(b / a - 1) >= WILD_DAY)


def trust_gate(market: str, price_row: dict, facts: Optional[dict], earn: Optional[dict], today: date) -> Optional[str]:
    """The reason a stock is dropped before scoring, or None when it passes."""
    g, nums, closes = GATES[market], price_row.get("nums") or {}, price_row.get("closes")
    if closes is None or len(closes) < 60 or nums.get("from_high") is None or (today - date.fromisoformat(price_row["as_of"])).days > movers.FRESH_DAYS:
        return "no_prices"
    if (price_row.get("liq") or 0) < g["liq"]:
        return "thin"
    if float(closes[-1]) < g["price"]:
        return "penny"
    if not facts:
        return "no_details"
    mcap, h, hold, an = (facts.get("valuation") or {}).get("market_cap"), facts.get("health") or {}, facts.get("holders") or {}, facts.get("analysts") or {}
    if mcap is None:
        return "no_details"
    if mcap < g["mcap"]:
        return "tiny"
    qs = (earn or {}).get("quarters") or []
    if len(qs) < 5:
        return "no_results"
    if (today - date.fromisoformat(qs[0]["q"])).days > results.LATEST_DAYS:
        return "old_results"
    profits = [q.get("profit") for q in qs[:5]]
    if profits[0] is None or profits[0] <= 0 or sum(1 for p in profits if p is not None and p > 0) < 4:
        return "bad_quarter"
    pe = (facts.get("valuation") or {}).get("pe")
    if pe is None or pe <= 0:
        return "loss"
    yr = one_year_change(closes)
    if yr is not None and yr > RUNUP_MAX:
        return "pump"
    if wild_days(closes) >= WILD_DAYS:
        return "erratic"
    if (hold.get("insiders") or 0) > MAX_INSIDERS:
        return "thin_float"
    if (an.get("n") or 0) < MIN_ANALYSTS and (hold.get("institutions") or 0) < MIN_INSTITUTIONS:
        return "unvetted"
    return None


def growth_points(line: dict, closes, qs: List[dict]) -> dict:
    """0 to 40: sales, profit, a run of rising profit, and the share price over a year."""
    rc, pc = line.get("rev_change"), line.get("profit_change")
    q, pts, reasons, cautions = line["quarter"], 0.0, [], []
    if rc is not None:
        if rc > JUMP_SUSPECT:
            pts += 5
            cautions.append(f"Sales up {rc:,.0f}% on a year ago: check for an acquisition or a very small base")
        else:
            pts += 13 if rc >= 20 else 10 if rc >= 10 else 6 if rc >= 5 else 2 if rc >= 0 else 0
            (reasons if rc >= 5 else cautions if rc < 0 else []).append(f"{q}: sales {'up' if rc >= 0 else 'down'} {abs(rc):.0f}% on a year ago")
    if pc is not None:
        if pc > JUMP_SUSPECT:
            pts += 5
            cautions.append(f"{q}: profit up {pc:,.0f}% on a year ago, a jump off a very small base that may not repeat")
        else:
            p = 13 if pc >= 25 else 10 if pc >= 12 else 6 if pc >= 5 else 2 if pc >= 0 else 0
            if pc > 25 and (rc is None or rc < 5):          # profit grew but sales did not: cost cuts or a one-off
                p = min(p, 6)
                cautions.append(f"Profit grew {pc:.0f}% but sales did not: it may come from cost cuts or a one-off")
            pts += p
            (reasons if pc >= 5 else cautions if pc < 0 else []).append(f"{q}: profit {'up' if pc >= 0 else 'down'} {abs(pc):.0f}% on a year ago")
    if "risen" in (line.get("trend") or ""):
        pts += 4
        reasons.append(line["trend"].rstrip("."))
    yr = one_year_change(closes)
    if yr is not None:
        if yr > 150:
            pts += 4
            cautions.append(f"Share price is up {yr:.0f}% in a year: much of the good news may be in the price")
        else:
            pts += 10 if yr >= 30 else 8 if yr >= 15 else 6 if yr >= 5 else 4 if yr >= 0 else 2 if yr >= -15 else 0
            if yr >= 5:
                reasons.append(f"Share price is up {yr:.0f}% over the past year, so this is a dip inside an uptrend")
            elif yr < -15:
                cautions.append(f"Share price is down {abs(yr):.0f}% over the past year")
    return {"points": min(pts, 40.0), "reasons": reasons, "cautions": cautions}


def value_points(facts: dict, price: float, growth_pct: Optional[float], sector_pe: Optional[float]) -> dict:
    """0 to 25 with a plain verdict: PE against its sector, PE against its growth, price to book, and the analysts' average target."""
    v, h, an = facts.get("valuation") or {}, facts.get("health") or {}, facts.get("analysts") or {}
    pe, pb, target = v.get("pe"), v.get("pb"), an.get("target")
    pts, reasons, cautions = 0.0, [], []
    if sector_pe:
        gap = (pe / sector_pe - 1) * 100
        pts += 10 if gap <= -30 else 7 if gap <= -10 else 4 if gap <= 10 else 2 if gap <= 30 else 0
        if gap <= -10:
            reasons.append(f"PE {pe:.0f} is {abs(gap):.0f}% below its sector's typical {sector_pe:.0f}")
        elif gap > 30:
            cautions.append(f"PE {pe:.0f} is {gap:.0f}% above its sector's typical {sector_pe:.0f}")
    else:
        pts += 10 if pe < 15 else 7 if pe < 25 else 4 if pe < 40 else 2 if pe < 60 else 0
        if pe >= 50:
            cautions.append(f"Expensive for its profit (PE {pe:.0f})")
        elif pe < 25:
            reasons.append(f"Reasonably priced (PE {pe:.0f})")
    if growth_pct is not None and 0 < growth_pct <= JUMP_SUSPECT:
        peg = pe / growth_pct
        pts += 8 if peg < 1 else 6 if peg < 1.5 else 3 if peg < 2.5 else 0
        if peg < 1.5:
            reasons.append(f"Price is low for its growth (PEG {peg:.1f}; under 1.5 is good value)")
        elif peg >= 2.5:
            cautions.append(f"Price is high for its growth (PEG {peg:.1f})")
    elif pe > 30:
        cautions.append(f"PE {pe:.0f} with weak or unclear profit growth")
    if pb is not None:
        pts += 3 if pb < 3 else 1 if pb < 6 else 0
        if pb >= 10:
            cautions.append(f"Price is {pb:.0f} times its book value")
    upside = (target / price - 1) * 100 if target and price else None
    if upside is not None:
        pts += 4 if upside >= 20 else 2 if upside >= 5 else 0
        if upside >= 10:
            reasons.append(f"Analysts' average target is {upside:.0f}% above the price")
    pts = min(pts, 25.0)
    return {"points": pts, "reasons": reasons, "cautions": cautions, "upside": upside,
            "verdict": "Looks undervalued" if pts >= UNDERVALUED else "Fairly valued" if pts >= EXPENSIVE else "Looks expensive"}


def dip_points(from_high: float, rsi: Optional[float], d200: Optional[float]) -> dict:
    """0 to 20, or {"out": reason} when the stock is not a dip, has collapsed or is still falling hard."""
    if from_high < MIN_FROM_HIGH:
        return {"out": "not_dip"}
    if from_high > MAX_FROM_HIGH:
        return {"out": "collapse"}
    if d200 is not None and d200 < KNIFE_D200:
        return {"out": "knife"}
    reasons, cautions = [f"Down {from_high:.0f}% from its 52-week high"], []
    pts = _ramp(from_high, MIN_FROM_HIGH, 25, 0, 10) if from_high <= 25 else 10.0 if from_high <= 45 else _ramp(from_high, 45, MAX_FROM_HIGH, 10, 0)
    if from_high > 45:
        cautions.append(f"Down {from_high:.0f}% from its high: a drop this deep can keep going")
    if rsi is not None:
        pts += 5 if rsi <= 30 else 4 if rsi <= 40 else 2 if rsi <= 50 else 0
        if rsi <= 40:
            reasons.append(f"Sold hard lately (RSI {rsi:.0f}; under 40 is oversold)")
    if d200 is not None:
        if d200 >= -5:
            pts += 3
            reasons.append("Still near its 200-day average: a pullback, not a breakdown")
        elif d200 >= -30:
            pts += 5
        else:
            pts += 2
            cautions.append(f"{abs(d200):.0f}% under its 200-day average")
    return {"points": min(pts, 20.0), "reasons": reasons, "cautions": cautions}


def strength_points(facts: dict) -> dict:
    """0 to 15: return on equity, profit margin, debt, and whether analysts follow it."""
    p, h, an = facts.get("profile") or {}, facts.get("health") or {}, facts.get("analysts") or {}
    roe, margin, de, n = h.get("roe"), h.get("profit_margin"), h.get("debt_to_equity"), an.get("n") or 0
    pts, reasons, cautions = 0.0, [], []
    if roe is not None:
        if roe > ROE_SUSPECT:
            pts += 2
            cautions.append(f"ROE of {roe * 100:.0f}% is unusually high: check it is not a one-off or a tiny equity base")
        else:
            pts += 5 if roe >= 0.20 else 4 if roe >= 0.15 else 2 if roe >= 0.10 else 0
            if roe >= 0.15:
                reasons.append(f"Earns {roe * 100:.0f}% a year on shareholders' money (ROE)")
            elif roe < 0.10:
                cautions.append(f"Low return on equity ({roe * 100:.0f}%)")
    if margin is not None:
        pts += 3 if margin >= 0.15 else 2 if margin >= 0.08 else 1 if margin > 0 else 0
        if margin >= 0.15:
            reasons.append(f"Keeps {margin * 100:.0f}% of sales as profit")
    if p.get("sector") in FINANCIALS:
        pts += 3
    elif de is not None:
        pts += 5 if de < 50 else 4 if de < 100 else 2 if de < 200 else 0
        if de < 50:
            reasons.append("Very little debt")
        elif de >= 200:
            cautions.append(f"High debt (debt is {de / 100:.1f} times its equity)")
    pts += 2 if n >= 10 else 1 if n >= MIN_ANALYSTS else 0
    return {"points": min(pts, 15.0), "reasons": reasons, "cautions": cautions}


def grade(score: float) -> str:
    return "Strong" if score >= 75 else "Good" if score >= 62 else "Fair"


def evaluate(symbol: str, price_row: dict, facts: Optional[dict], earn: Optional[dict], today: date, sector_pe: Optional[float] = None) -> dict:
    """{"out": reason} or a pick with its score, verdict, parts, reasons and cautions."""
    market, nums = price_row["market"], price_row.get("nums") or {}
    why = trust_gate(market, price_row, facts, earn, today)
    if why:
        return {"out": why}
    dip = dip_points(nums["from_high"], nums.get("rsi"), nums.get("d200"))
    if "out" in dip:
        return dip
    line = results.latest_line(earn)
    closes, price = price_row["closes"], float(price_row["closes"][-1])
    gr = growth_points(line, closes, earn["quarters"])
    growth_pct = line.get("profit_change") if line.get("profit_change") is not None else line.get("rev_change")
    val = value_points(facts, price, growth_pct, sector_pe)
    st = strength_points(facts)
    score = gr["points"] + val["points"] + dip["points"] + st["points"]
    cautions = gr["cautions"] + val["cautions"] + dip["cautions"] + st["cautions"]
    nxt = earn.get("next_date")
    if nxt and today.isoformat() <= nxt <= (today + timedelta(days=SOON_DAYS)).isoformat():
        cautions.append(f"Reports results on {results.nice_date(nxt, today)}: the price can swing either way")
    return {"symbol": symbol, "name": catalog.name_of(symbol), "market": market, "url": f"{config.BASE_URL}/stock/{symbol}",
            "score": round(score), "grade": grade(score), "verdict": val["verdict"], "price": price, "as_of": price_row["as_of"],
            "from_high": nums["from_high"], "one_year": one_year_change(closes), "upside": val["upside"],
            "parts": {"growth": round(gr["points"]), "value": round(val["points"]), "dip": round(dip["points"]), "strength": round(st["points"])},
            "reasons": gr["reasons"] + val["reasons"] + dip["reasons"] + st["reasons"], "cautions": cautions,
            "sector": (facts.get("profile") or {}).get("sector"), "next_date": nxt,
            "currency": facts.get("price_currency") or ("INR" if market == "India" else "USD")}


def sector_pes(facts_all: Dict[str, dict], universe: List[str]) -> Dict[str, float]:
    """The typical (median) PE of each sector among the stocks we hold details for, when at least a handful share it."""
    by: Dict[str, list] = {}
    for s in universe:
        f = facts_all.get(s) or {}
        pe, sec = (f.get("valuation") or {}).get("pe"), (f.get("profile") or {}).get("sector")
        if sec and pe and 0 < pe < 200:
            by.setdefault(sec, []).append(pe)
    return {k: median(v) for k, v in by.items() if len(v) >= MIN_SECTOR_PEERS}


def view(market: str, cache: Dict[str, dict], today: Optional[date] = None) -> dict:
    """{picks, qualified, universe, out: {reason: count}, as_of}. Reads only what the other jobs already stored."""
    today = today or datetime.utcnow().date()
    universe = [s for s in results.universe(cache, db.followed_symbols()) if cache.get(s, {}).get("market") == market]
    facts_all = db.facts_full(universe)
    fresh_after = datetime.utcnow() - timedelta(days=FACTS_MAX_AGE_DAYS)
    facts_all = {s: f for s, f in facts_all.items() if f.get("_updated_at") and f["_updated_at"] >= fresh_after}
    pes = sector_pes(facts_all, universe)
    earn = {r["symbol"]: r for r in db.earnings_all(market)}
    picks, out = [], {}
    for s in universe:
        f = facts_all.get(s)
        r = evaluate(s, cache[s], f, earn.get(s), today, pes.get((f or {}).get("profile", {}).get("sector")))
        if "out" in r:
            out[r["out"]] = out.get(r["out"], 0) + 1
        elif r["score"] >= MIN_SCORE:
            picks.append(r)
        else:
            out["low"] = out.get("low", 0) + 1
    picks.sort(key=lambda r: (-r["score"], -r["parts"]["growth"]))
    return {"market": market, "picks": picks[:TOP], "qualified": len(picks), "universe": len(universe),
            "out": {REASONS.get(k, "Score too low"): n for k, n in sorted(out.items(), key=lambda t: -t[1])},
            "as_of": max((cache[s]["as_of"] for s in universe), default=""), "today": today}
