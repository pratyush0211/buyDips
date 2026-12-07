"""The News tile: today's headlines in ten sections, India and US, each from its own targeted Google News search (the section is the query that found the headline,
nothing is guessed), the last 24 hours only, no AI. A headline appears once, in the first section it matched, from most specific to most general.
Runs inside the two-hourly news job; pages and the daily email only read what it stored."""
import re
import time
from datetime import datetime, timezone
from typing import Dict, List, Optional

from . import db, sectors

TAG = {"India": "IN-d", "US": "US-d"}
PER_SECTION = 6

# (key, label, one line on what it is, kind). `kind` "view" means someone's opinion: it is labelled as theirs and is not held to the preview/opinion filter.
SECTIONS = [
    ("warnings", "Warnings and regulatory action", "Orders, bans, penalties, rating downgrades, defaults and probes, as reported.", "fact"),
    ("policy", "Government and policy", "What the government and the regulators announced or decided.", "fact"),
    ("data", "Latest figures", "Official numbers as they are released: inflation, growth, jobs, trade.", "fact"),
    ("events", "Events and results", "Company results, board decisions, rate decisions and listings, as they happen.", "fact"),
    ("deals", "Deals and M&A", "Mergers, takeovers, stake sales, fundraising and large contracts.", "fact"),
    ("leaders", "Leaders say", "What central bankers, ministers and company chiefs said.", "fact"),
    ("global", "Global cues", "What other markets, oil and the dollar did.", "fact"),
    ("coverage", "Market coverage", "What happened in the market today.", "fact"),
    ("commentary", "Commentary", "Analysts' and strategists' views on where markets stand. Their views, not ours.", "view"),
    ("opinions", "Opinions", "Columns and editorials. Written by their authors, not by us.", "view"),
]
QUERIES = {
    "India": {
        "warnings": "SEBI order OR ban OR penalty OR \"rating downgrade\" OR default OR probe OR fraud India company",
        "policy": "RBI OR SEBI OR \"finance ministry\" OR cabinet announces policy OR rules OR GST OR budget India",
        "data": "intitle:inflation OR intitle:GDP OR intitle:IIP OR intitle:PMI OR intitle:\"trade deficit\" OR intitle:\"GST collection\" India data",
        "events": "intitle:results OR intitle:Q2 OR intitle:\"board meeting\" OR intitle:IPO OR intitle:\"rate decision\" India company",
        "deals": "India acquisition OR merger OR \"stake sale\" OR \"block deal\" OR \"fund raise\" OR \"bags order\" company",
        "leaders": "RBI governor OR \"finance minister\" OR \"Sebi chairman\" OR \"CEO says\" OR \"chairman says\" India",
        "global": "Wall Street OR Asian markets OR crude oil OR dollar OR \"US yields\" overnight Sensex Nifty",
        "coverage": "Sensex Nifty close OR closing OR \"market today\" Indian stocks",
        "commentary": "analysts OR strategists say Nifty OR Sensex market view outlook",
        "opinions": "intitle:opinion OR intitle:editorial OR intitle:column India economy OR RBI OR Budget OR markets",
    },
    "US": {
        "warnings": "SEC charges OR investigation OR lawsuit OR downgrade OR bankruptcy OR recall OR probe US company",
        "policy": "Federal Reserve OR SEC OR Congress OR \"White House\" OR Treasury announces policy OR rules OR tariffs",
        "data": "intitle:CPI OR intitle:\"jobs report\" OR intitle:GDP OR intitle:PMI OR intitle:\"retail sales\" OR intitle:inflation US",
        "events": "earnings OR \"reports quarter\" OR guidance OR IPO OR \"rate decision\" Nasdaq OR NYSE company results",
        "deals": "acquisition OR merger OR takeover OR \"stake\" OR \"raises\" OR \"contract\" announced Nasdaq OR NYSE company",
        "leaders": "Fed chair OR Powell OR Yellen OR \"CEO says\" OR \"chairman says\" markets OR economy",
        "global": "Asian markets OR European markets OR crude oil OR dollar OR \"Treasury yields\" stocks",
        "coverage": "Wall Street stocks Nasdaq S&P 500 close OR closing OR \"market today\"",
        "commentary": "analysts OR strategists say S&P 500 OR Nasdaq market view outlook",
        "opinions": "intitle:opinion OR intitle:editorial OR intitle:column US economy OR markets OR Fed",
    },
}
# Previews, listicles and advice dressed as news. Not applied to the two "view" sections, where a question or an outlook is the point.
SOFT = re.compile(r"\boutlook for\b|what (should|to) (investors |you )?(watch|know)|things to know|here'?s (what|why|how)|\bnext week\b|make or break|\bwill .{0,30} rise further|"
                  r"\bpredictions?\b|\b\d+ (\w+ )?stocks\b|\bcould (bounce|surge|soar|jump|rally|double)\b|\bexplained\b|\brated (sell|buy|hold)\b|\bipo allotment status\b|\?$", re.I)


def keep(title: str, kind: str) -> bool:
    return kind == "view" or not SOFT.search(title)


def refresh(now: Optional[datetime] = None, fetch=sectors.fetch_headlines, pause: float = 0.7) -> dict:
    """Fetch and store both markets' sections for today. Returns {market: {section: count}}."""
    now = now or datetime.now(timezone.utc)
    day = now.strftime("%Y-%m-%d")
    done = {}
    for market in ("India", "US"):
        seen, out = set(), {}
        for key, _label, _blurb, kind in SECTIONS:
            got = fetch(QUERIES[market][key], market, days=1)                          # Google's own order: best match first, so a weak match does not jump the queue for being newer
            items = []
            for h in got:
                low = h["title"].lower()
                hrs = sectors.hours_ago(h.get("at", ""), now)
                if low in seen or hrs is None or hrs > sectors.FRESH_HOURS or hrs < -1 or not keep(h["title"], kind):
                    continue
                seen.add(low)
                items.append({"t": h["title"], "u": h["url"], "d": h["source"], "w": h.get("when", ""), "at": h.get("at", "")})
                if len(items) >= PER_SECTION:
                    break
            out[key] = items
            time.sleep(pause)
        if any(out.values()):
            db.sector_notes_save(TAG[market], day, out)
        done[market] = {k: len(v) for k, v in out.items()}
    return done


def view(market: str, now: Optional[datetime] = None) -> dict:
    """The stored sections for the page and the email: [{key, label, blurb, kind, items}] in display order, only the last 24 hours, plus when it was fetched."""
    stored = db.sector_notes_latest(TAG[market])
    out, newest = [], ""
    for key, label, blurb, kind in SECTIONS:
        items = sectors.fresh_items((stored.get(key) or {}).get("points", []), now)
        for h in items:
            h["ago"] = sectors.ago_text(h.get("at", ""), h.get("w", ""), now)
            newest = max(newest, h.get("at", ""))
        out.append({"key": key, "label": label, "blurb": blurb, "kind": kind, "rows": items})
    return {"market": market, "sections": out, "total": sum(len(s["rows"]) for s in out), "newest": newest}


def pick(market: str, plan: Dict[str, int]) -> List[dict]:
    """Headlines for the email: {section key: how many}, in plan order, each tagged with its section label."""
    v = {s["key"]: s for s in view(market)["sections"]}
    out = []
    for key, n in plan.items():
        sec = v.get(key)
        if sec:
            out += [{**h, "label": sec["label"], "kind": sec["kind"]} for h in sec["rows"][:n]]
    return out
