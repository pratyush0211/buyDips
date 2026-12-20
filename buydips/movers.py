"""The weekly scan: every stock on the NSE, BSE and Nasdaq-100, looked at once a week with no AI at all.

Early movers are stocks that have risen week after week; early dips are stocks that have fallen hard. Both come from
plain arithmetic on weekly closes. AI is the last and rarest step, and each use of it has to earn its place:

  1. The scan itself is free: prices only.
  2. A free news check (Yahoo's headlines, matched against words like results, order, downgrade, SEBI) decides whether
     there is anything to explain. No material headline means no AI, and that answer is saved so nobody pays to ask again.
  3. Stocks people follow get their explanation automatically, every week. Everything else gets it for only the few
     biggest movers and the few biggest fallers, or when someone presses "Why?" (with a per-person daily limit).
  4. Every explanation is saved per stock per week and shared by everyone, so a stock is never researched twice.

The wording stays factual ("up 3 weeks in a row"). Nothing here is advice."""

import json
import logging
import re
import statistics
import time
from datetime import date, datetime, timedelta, timezone
from typing import Dict, Iterable, List, Optional, Set, Tuple

from . import briefs, catalog, config, db, emails, links, screener

log = logging.getLogger("buyDips.movers")

# ---------------------------------------------------------------- the rules (all in one place, easy to tune)

UP_WEEK = 1.0            # a week counts as "up" at +1% or more, as "down" at -1% or less
UP3_TOTAL = 6.0          # up three weeks running and at least this much in all
UP2_TOTAL = 5.0          # up two weeks running and at least this much in all
UP1_WEEK = 10.0          # one big week on its own
DOWN3_TOTAL = -12.0
DOWN2_TOTAL = -9.0
DOWN1_WEEK = -10.0
# Over months (21 trading days each): steady climbers and the furthest fallers.
MUP_MONTH = 3.0          # a month counts as "up" at +3% or more, as "down" at -3% or less
MUP3_TOTAL, MUP2_TOTAL, MUP1_MONTH = 15.0, 10.0, 20.0
MUP_MAX_DIP = -12.0      # a "steady" climb never gave back more than this from a peak on the way
MDOWN3_TOTAL, MDOWN2_TOTAL, MDOWN1_MONTH = -20.0, -15.0, -20.0
# Waking up: a stock that sat in a quiet range for months, then jumped on far more trading than usual. The weekly streak rules above cannot see
# this early (one 8% day is not a "streak"), so it has its own rule, built on volume. Size does not matter here: it is how the quiet ones get found.
WAKE_BASE_DAYS = 60       # the quiet spell: this many trading days before the jump...
WAKE_BASE_RANGE = 30.0    # ...with its high no more than this far above its low (percent)
WAKE_DAY_MOVE = 5.0       # the jump day closed at least this much up on the day before...
WAKE_VOLUME_X = 5.0       # ...on at least this many times the volume of the 20 days before it
WAKE_EARLY_MOVE, WAKE_EARLY_VOLUME_X = 2.0, 3.0   # the "early" level: a smaller rise on less volume, which catches the first stirring
WAKE_WINDOW = 10          # the jump was within this many trading days of the latest close
WAKE_MAX_RISE = 80.0      # already up more than this from the quiet spell: too late to call it "waking up"
REBOUND_BELOW = -20.0     # a rise that is still this far below the year's high is called a bounce back
SEVERE_3W = -20.0        # "severely fallen": this far down in three weeks...
SEVERE_52W = -40.0       # ...or this far below the 52-week high
EXTENDED_PCT = 30.0      # already this far above its 50-day average: still listed, but ranked lower and labelled
MIN_TURNOVER = {"India": 5_000_000.0, "US": 1_000_000.0}   # median daily value traded (rupees / dollars): thinly traded stocks are skipped
MIN_PRICE = {"India": 5.0, "US": 1.0}
MIN_DAYS = 60            # trading days of history needed
FRESH_DAYS = 6           # the last price must be this recent
MIN_COVERAGE = 0.85      # a scan that loaded fewer symbols than this is thrown away, not saved

NEWS_WORDS = re.compile(
    r"\b(results?|profit|loss|earnings|revenue|quarter\w*|q[1-4]|order|orders|contract|wins?|bags?|acqui\w+|merger|demerger|"
    r"stake|downgrad\w+|upgrad\w+|target price|brokerage|rating|sebi|ban|probe|fraud|default\w*|bankrupt\w*|insolvency|"
    r"policy|tariff|government|govt|approval|approves?|usfda|fda|dividend|buyback|split|bonus|guidance|recall|lawsuit|"
    r"raid|resigns?|ceo|block deal|promoter|ipo|rights issue|penalty|fine|plant|capacity|export|nclt)\b", re.I)


# ---------------------------------------------------------------- the arithmetic

def _spark(closes: List[float]) -> List[float]:
    """Up to 14 closes, five trading days apart, oldest first, ending on the latest: the little chart on a card."""
    n = len(closes)
    return [round(closes[-1 - 5 * k], 4) for k in range(min(13, (n - 1) // 5), -1, -1)]


# Company size groups, biggest first. `size_of` takes market value in US dollars; a stock whose size we could not find counts as small, because
# an unknown company is a riskier one to point people at.
SIZE_LABELS = {"mega": "Mega", "large": "Large", "mid": "Mid", "small": "Small"}
SIZE_VIEWS = {"bigger": ("mega", "large", "mid"), "mega": ("mega",), "large": ("large",), "mid": ("mid",), "small": ("small",),
              "all": ("mega", "large", "mid", "small")}


def size_of(cap_usd: Optional[float]) -> str:
    if cap_usd is not None and cap_usd >= config.CAP_MEGA_USD:
        return "mega"
    if cap_usd is not None and cap_usd >= config.CAP_LARGE_USD:
        return "large"
    if cap_usd is not None and cap_usd >= config.CAP_MID_USD:
        return "mid"
    return "small"


def sizes_of(rows, cap_by_symbol: dict) -> dict:
    """{symbol: size group} for the symbols in `rows`."""
    return {r["symbol"]: size_of(cap_by_symbol.get(r["symbol"])) for r in rows}


def sized_enough(rows, cap_by_symbol: dict) -> bool:
    """True when we know the size of at least half the stocks on a list: before the first size run, the page shows everything instead of
    pretending every company is small."""
    return bool(rows) and sum(r["symbol"] in cap_by_symbol for r in rows) * 2 >= len(rows)


# How risky a stock looks, in three plain levels, from facts that are cheap to hold: its size group, how much money trades in it a day, how far
# it swings week to week (from the stored closes), and its beta. Each reason counts for a point or two; the reasons are shown to the person.
RISK_LABELS = {"steady": "Steadier", "swingy": "Swings a fair bit", "risky": "High risk"}


def swing_pct(spark) -> Optional[float]:
    """The typical size of a week's move over the stored closes (five trading days apart), as a percentage, or None if too short."""
    sp = [x for x in (spark or []) if x]
    if len(sp) < 5:
        return None
    moves = [abs(sp[i] / sp[i - 1] - 1.0) * 100.0 for i in range(1, len(sp))]
    return sum(moves) / len(moves)


def traded_usd(symbol: str, price: Optional[float], avg_volume: Optional[float]) -> Optional[float]:
    """Roughly how many US dollars of the stock change hands on an average day, or None if we lack the price or the volume."""
    if not price or not avg_volume:
        return None
    return price * avg_volume / (config.USD_INR if symbol.endswith((".NS", ".BO")) else 1.0)


def risk(size: Optional[str], swing: Optional[float], traded: Optional[float], beta: Optional[float]) -> dict:
    """{"level": "steady"|"swingy"|"risky", "label": ..., "reasons": [plain sentences]}. Unknown facts add nothing."""
    pts, why = 0, []
    if size == "small":
        pts += 2
        why.append("It is a small company, and those can swing a lot.")
    elif size == "mid":
        pts += 1
    if traded is not None and traded < 0.5e6:
        pts += 2
        why.append(f"It is thinly traded (about ${traded / 1e6:.1f} million a day), so it can be hard to sell quickly.")
    elif traded is not None and traded < 2e6:
        pts += 1
        why.append("It is not traded very much, so it may take a while to sell.")
    if swing is not None and swing >= 8:
        pts += 2
        why.append(f"Its price has been moving about {swing:.0f}% a week.")
    elif swing is not None and swing >= 4:
        pts += 1
        why.append(f"Its price has been moving about {swing:.0f}% a week.")
    if beta is not None and beta >= 1.5:
        pts += 1
        why.append(f"It tends to move more than the market (beta {beta:.1f}).")
    level = "steady" if pts <= 1 else "swingy" if pts <= 3 else "risky"
    if not why:
        why.append("Nothing in the numbers we hold suggests unusual swings or trouble selling." if level == "steady" else "")
    return {"level": level, "label": RISK_LABELS[level], "reasons": [w for w in why if w]}


def results_text(next_date: Optional[str], today: Optional[date] = None) -> Optional[str]:
    """"Results today" / "Results tomorrow" / "Results in 5 days" when the next results date is within two weeks, else None."""
    if not next_date:
        return None
    try:
        days = (date.fromisoformat(next_date[:10]) - (today or datetime.now(timezone.utc).date())).days
    except ValueError:
        return None
    if days < 0 or days > 14:
        return None
    return "Results today" if days == 0 else "Results tomorrow" if days == 1 else f"Results in {days} days"


PERIODS = (("1w", "1 week", 1), ("1m", "1 month", 4), ("3m", "3 months", 13))     # key, words, steps of five trading days back


def periods(r: dict) -> dict:
    """The move over 1 week, 1 month and 3 months, worked out from the stored closes (five trading days apart, latest last), with
    no price lookup. A period the stored history is too short for is None."""
    sp = r.get("spark") or []
    out = {}
    for key, _words, steps in PERIODS:
        out[key] = round((sp[-1] / sp[-1 - steps] - 1.0) * 100.0, 1) if len(sp) > steps and sp[-1 - steps] else None
    return out


def _pct(a: float, b: float) -> float:
    return (a / b - 1.0) * 100.0


def classify(rows: List[Tuple[str, float, Optional[float]]], market: str, today: date, check_liquidity: bool = True) -> Optional[dict]:
    """The result for one stock over the last 1, 2 and 3 weeks (five trading days each, counted back from the latest
    close), or None if it is not an early mover or early dip (or not usable). `rows` is [(YYYY-MM-DD, adjusted close,
    volume or None)], oldest first. Stocks people follow skip the liquidity check: they asked to see them."""
    if len(rows) < MIN_DAYS or (today - date.fromisoformat(rows[-1][0])).days > FRESH_DAYS:
        return None
    price = rows[-1][1]
    if price < MIN_PRICE.get(market, 1.0) and check_liquidity:
        return None
    if check_liquidity:
        recent = [(c * v) for _, c, v in rows[-20:] if v]
        if len(recent) < 10 or statistics.median(recent) < MIN_TURNOVER.get(market, 1_000_000.0):
            return None                                # too thinly traded for a weekly move to mean much
    closes = [x[1] for x in rows]
    c = [closes[-1], closes[-6], closes[-11], closes[-16]]       # now, one, two and three weeks ago
    if min(c) <= 0:
        return None
    w = [_pct(c[i], c[i + 1]) for i in range(3)]       # w[0] latest week's move, w[1] the week before, w[2] before that
    high52 = max(closes[-252:])
    dd52 = _pct(price, high52)
    avg50 = sum(closes[-50:]) / len(closes[-50:])
    over50 = _pct(price, avg50)

    def streak(test) -> int:
        n = 0
        for x in w:
            if not test(x):
                break
            n += 1
        return n

    up, down = streak(lambda x: x >= UP_WEEK), streak(lambda x: x <= -UP_WEEK)
    kind = tier = None
    span = lambda n: _pct(c[0], c[n])                  # the move over the latest n weeks
    if up >= 3 and span(3) >= UP3_TOTAL:
        kind, tier = "up", 3
    elif up == 2 and span(2) >= UP2_TOTAL:
        kind, tier = "up", 2
    elif w[0] >= UP1_WEEK:
        kind, tier = "up", 1
    elif down >= 3 and span(3) <= DOWN3_TOTAL:
        kind, tier = "down", 3
    elif down == 2 and span(2) <= DOWN2_TOTAL:
        kind, tier = "down", 2
    elif w[0] <= DOWN1_WEEK:
        kind, tier = "down", 1
    if kind is None:
        return None
    move = span(tier)
    extended = kind == "up" and over50 >= EXTENDED_PCT
    severe = kind == "down" and (span(3) <= SEVERE_3W or dd52 <= SEVERE_52W)
    score = abs(move) * (1 + 0.25 * (tier - 1)) * (0.7 if extended else 1.0) * (1.25 if severe else 1.0)
    return {"span": "weeks", "kind": kind, "tier": tier, "w1": round(w[0], 2), "w2": round(w[1], 2), "w3": round(w[2], 2),
            "move": round(move, 2), "dd52": round(dd52, 2), "extended": extended, "severe": severe,
            "score": round(score, 2), "price": round(price, 4), "spark": _spark(closes)}


def classify_wake(rows: List[Tuple[str, float, Optional[float]]], market: str, today: date, check_liquidity: bool = True) -> Optional[dict]:
    """A quiet stock that has just woken up, or None. Two levels, both after WAKE_BASE_DAYS of trading inside a narrow range:
    tier 1 "strong": a day that closed up WAKE_DAY_MOVE% or more on WAKE_VOLUME_X times its usual volume;
    tier 2 "early":  a day up WAKE_EARLY_MOVE% or more on WAKE_EARLY_VOLUME_X times its usual volume (the first stirring, often a few days before a big move).
    Looks at the last WAKE_WINDOW trading days. A strong day wins over an early one; otherwise the first early day. `w3` is how many trading days
    ago the day was (0 = the latest close) and `woke_on` its date."""
    n = len(rows)
    if n < WAKE_BASE_DAYS + 25 or (today - date.fromisoformat(rows[-1][0])).days > FRESH_DAYS:
        return None
    if check_liquidity and not _usable(rows, market, today, WAKE_BASE_DAYS + 25):
        return None
    closes = [x[1] for x in rows]
    best = None
    for i in range(n - WAKE_WINDOW, n):
        prev, here, vol = closes[i - 1], closes[i], rows[i][2]
        if prev <= 0 or not vol or _pct(here, prev) >= 35.0:                  # 35%+ in a day is more often a split than trading
            continue
        day_move = _pct(here, prev)
        usual = [v for _, _, v in rows[i - 20:i] if v]
        if len(usual) < 12 or day_move < WAKE_EARLY_MOVE:
            continue
        times = vol / (sum(usual) / len(usual))
        tier = 1 if day_move >= WAKE_DAY_MOVE and times >= WAKE_VOLUME_X else 2 if times >= WAKE_EARLY_VOLUME_X else None
        if tier is None:
            continue
        base = closes[i - WAKE_BASE_DAYS:i]
        lo, hi = min(base), max(base)
        if lo <= 0 or _pct(hi, lo) > WAKE_BASE_RANGE or here <= statistics.median(base):
            continue
        if best is None or tier < best[0]:
            best = (tier, i, day_move, times, statistics.median(base))
        if tier == 1:
            break
    if best is None:
        return None
    tier, i, day_move, times, mid = best
    rise = _pct(closes[-1], mid)
    if rise > WAKE_MAX_RISE or closes[-1] < 0.9 * closes[i]:                   # run away already, or the jump has been given back
        return None
    return {"span": "wake", "kind": "up", "tier": tier, "w1": round(day_move, 2), "w2": round(times, 1), "w3": float(n - 1 - i), "woke_on": rows[i][0],
            "move": round(rise, 2), "dd52": round(_pct(closes[-1], max(closes[-252:])), 2), "extended": False, "severe": False,
            "score": round(day_move * min(times, 50.0) ** 0.5 * (1.0 if tier == 1 else 0.6), 2), "price": round(closes[-1], 4), "spark": _spark(closes)}


def _usable(rows, market: str, today: date, need: int) -> bool:
    if len(rows) < need or (today - date.fromisoformat(rows[-1][0])).days > FRESH_DAYS or rows[-1][1] < MIN_PRICE.get(market, 1.0):
        return False
    recent = [(c * v) for _, c, v in rows[-20:] if v]
    return len(recent) >= 10 and statistics.median(recent) >= MIN_TURNOVER.get(market, 1_000_000.0)


def _worst_dip(values: List[float]) -> float:
    """The deepest fall from a running peak, in percent (zero or negative)."""
    peak, worst = values[0], 0.0
    for v in values:
        peak = max(peak, v)
        worst = min(worst, _pct(v, peak))
    return worst


def classify_months(rows: List[Tuple[str, float, Optional[float]]], market: str, today: date, check_liquidity: bool = True) -> Optional[dict]:
    """Steady climbers and the furthest fallers over 1 to 3 months, or None. A climb only counts as steady when every
    month rose and it never gave back much on the way."""
    if check_liquidity and not _usable(rows, market, today, 70):
        return None
    if len(rows) < 70 or (today - date.fromisoformat(rows[-1][0])).days > FRESH_DAYS:
        return None
    closes = [x[1] for x in rows]
    c = [closes[-1], closes[-22], closes[-43], closes[-64]]
    if min(c) <= 0:
        return None
    m = [_pct(c[i], c[i + 1]) for i in range(3)]           # latest month first
    dip = [_worst_dip(closes[-22:]), _worst_dip(closes[-43:]), _worst_dip(closes[-64:])]
    up = next((n for n, x in enumerate(m) if x < MUP_MONTH), 3)
    down = next((n for n, x in enumerate(m) if x > -MUP_MONTH), 3)
    span = lambda n: _pct(c[0], c[n])
    kind = tier = None
    if up >= 3 and span(3) >= MUP3_TOTAL and dip[2] >= MUP_MAX_DIP:
        kind, tier = "up", 3
    elif up == 2 and span(2) >= MUP2_TOTAL and dip[1] >= MUP_MAX_DIP:
        kind, tier = "up", 2
    elif m[0] >= MUP1_MONTH:
        kind, tier = "up", 1
    elif down >= 3 and span(3) <= MDOWN3_TOTAL:
        kind, tier = "down", 3
    elif down == 2 and span(2) <= MDOWN2_TOTAL:
        kind, tier = "down", 2
    elif m[0] <= MDOWN1_MONTH:
        kind, tier = "down", 1
    if kind is None:
        return None
    move = span(tier)
    severe = kind == "down" and span(3) <= -35.0
    score = abs(move) * (1 + 0.25 * (tier - 1)) * (1.25 if severe else 1.0)
    return {"span": "months", "kind": kind, "tier": tier, "w1": round(m[0], 2), "w2": round(m[1], 2), "w3": round(m[2], 2),
            "move": round(move, 2), "dd52": round(_pct(closes[-1], max(closes[-252:])), 2), "extended": False, "severe": severe,
            "score": round(score, 2), "price": round(closes[-1], 4), "spark": _spark(closes)}


def unit(m: dict) -> str:
    return "month" if m.get("span") == "months" else "week"


def title(m: dict) -> str:
    """The plain-words heading for a result: "Up 3 weeks running", "Down sharply this week"."""
    u = unit(m)
    word = "Up" if m["kind"] == "up" else "Down"
    if m.get("label"):                                           # a move over a chosen period (the Early tracker), not a weekly streak
        return f"{word} over {m['label']}"
    if m["tier"] == 1:
        return f"{word} sharply this {u}"
    return f"{word} {m['tier']} {u}s running"


def describe(m: dict) -> str:
    """One factual line for a result."""
    line = f"{title(m)} ({m['move']:+.1f}%)"
    if m.get("severe"):
        line += f", {abs(m['dd52']):.0f}% below its 52-week high" if m.get("span") != "months" else ", a steep fall"
    if m.get("extended"):
        line += ", already well above its recent average"
    return line


# ---------------------------------------------------------------- fetching

def _download(symbols: List[str]) -> Dict[str, list]:
    import yfinance as yf

    df = yf.download(symbols, period="1y", interval="1d", group_by="ticker", threads=True, progress=False, auto_adjust=True)
    out = {}
    for s in symbols:
        try:
            frame = df[s] if s in df.columns.get_level_values(0) else df          # one symbol on its own can come back with or without the ticker level
            close, vol = frame["Close"], frame["Volume"]
            rows = [(i.date().isoformat(), float(c), float(v) if v == v and v > 0 else None)
                    for i, c, v in zip(close.index, close.values, vol.values) if c == c]
            if rows:
                out[s] = rows
        except Exception:  # noqa: BLE001
            pass
    return out


def fetch_all(symbols: List[str], download=_download, sleep=time.sleep) -> Dict[str, list]:
    """Daily history for every symbol. What a throttled batch missed is asked for again, smaller and slower."""
    got: Dict[str, list] = {}
    for size, pause in ((50, 0), (20, 5), (5, 15)):
        todo = [s for s in symbols if s not in got]
        if not todo:
            break
        if pause:
            sleep(pause)
        for k in range(0, len(todo), size):
            got.update(download(todo[k:k + size]))
    return got


def scan(symbols: Optional[List[str]] = None, today: Optional[date] = None, download=_download, sleep=time.sleep,
         screen_out: Optional[list] = None) -> Tuple[List[dict], dict]:
    """(results, stats) for the whole catalog. Raises if too few symbols loaded, so a Yahoo outage never replaces
    last week's good scan with a partial one."""
    today = today or datetime.now(timezone.utc).date()
    symbols = symbols or [i["symbol"] for i in catalog.ITEMS if i["type"] == "stock"]
    history = fetch_all(symbols, download, sleep)
    if len(history) < MIN_COVERAGE * len(symbols):
        raise RuntimeError(f"only {len(history)} of {len(symbols)} symbols loaded; not saving a partial scan")
    results = []
    for s, rows in history.items():
        market = catalog.BY_SYMBOL[s]["group"]
        if screen_out is not None:
            row = screener.compute(s, market, rows)
            if row:
                screen_out.append(row)
        for m in (classify(rows, market, today), classify_months(rows, market, today), classify_wake(rows, market, today)):
            if m:
                results.append({"symbol": s, "as_of": rows[-1][0], **m})
    weeks = [r for r in results if r["span"] == "weeks"]
    months = [r for r in results if r["span"] == "months"]
    stats = {"symbols": len(symbols), "loaded": len(history), "up": sum(r["kind"] == "up" for r in weeks),
             "down": sum(r["kind"] == "down" for r in weeks), "months_up": sum(r["kind"] == "up" for r in months),
             "months_down": sum(r["kind"] == "down" for r in months), "woke": sum(r["span"] == "wake" for r in results)}
    return results, stats


# ---------------------------------------------------------------- the free news check

def news_hits(titles: Iterable[str]) -> List[str]:
    return [t for t in titles if t and NEWS_WORDS.search(t)]


def has_news(provider, sym: str, m: dict) -> Tuple[bool, List[str]]:
    """(is there anything for AI to explain, the headlines that matched). A huge unexplained move passes on its own."""
    titles = []
    try:
        titles = [t for t, _ in provider.news(sym, days=7)] if hasattr(provider, "news") else []
    except Exception as exc:  # noqa: BLE001
        log.info("news check failed for %s: %s", sym, exc)
    hits = news_hits(titles)
    if hits:
        return True, hits[:4]
    return (m.get("severe") or abs(m["move"]) >= config.MOVERS_BIG_MOVE_PCT), []


def facts(sym: str, m: dict, headlines: List[str]) -> str:
    item = catalog.BY_SYMBOL[sym]
    lines = [f"{item['name']} ({sym})", ("This week: " if not m.get("label") else f"Over {m['label']}: ") + describe(m),
             f"Weekly moves, latest first: {m['w1']:+.1f}%, {m['w2']:+.1f}%, {m['w3']:+.1f}%; {m['dd52']:+.1f}% vs 52-week high",
             "Explain, with sources, what was reported about this company in the last 7 days."]
    if headlines:
        lines.append("Headlines seen: " + " | ".join(h[:110] for h in headlines))
    return "\n".join(lines)


WEEKLY_SYSTEM = briefs.SYSTEM.replace("nothing new in the last 3 days", "nothing new in the last 7 days")


# ---------------------------------------------------------------- explaining a move (the only place AI runs)

def since(day: str) -> str:
    """The oldest day whose saved answer still counts as current: an answer is reused for a few days, so one stock is
    researched about once a week however often the list is refreshed."""
    return (date.fromisoformat(day) - timedelta(days=config.MOVERS_ANSWER_DAYS)).isoformat()


def explain(provider, sym: str, m: dict, day: str, force: bool = False) -> dict:
    """Make sure `sym` has this week's saved answer, and return it: {"state": "ready"|"nothing"|"failed", "brief": ...}.
    Free when the answer is already saved or the news check finds nothing."""
    saved = db.recent_brief(sym, since(day))
    if saved and not force:
        return {"state": "ready" if saved["worthy"] else "nothing", "brief": saved}
    passed, headlines = has_news(provider, sym, m)
    if not passed:
        db.save_brief(sym, day, False, 0, None, {"checked": "no_news"})
        return {"state": "nothing", "brief": db.get_brief(sym, day)}
    f = facts(sym, m, headlines)
    got = briefs.ask(f, WEEKLY_SYSTEM)
    if got is None:
        return {"state": "failed", "brief": None}            # nothing saved: the next try is allowed
    raw = briefs.parse(got[0])
    brief = briefs.validate(raw, got[1], got[2], f, None, catalog.BY_SYMBOL[sym]["name"]) if raw else None
    worthy = bool(brief and brief["material"] >= config.BRIEF_MIN_MATERIAL)
    body = {"points": brief["points"], "targets": brief["targets"], "consensus": None, "signals": [{"s": 2, "text": describe(m)}]} if worthy else {"checked": "ai"}
    db.save_brief(sym, day, worthy, brief["material"] if brief else 0, brief["headline"] if worthy else None, body)
    return {"state": "ready" if worthy else "nothing", "brief": db.get_brief(sym, day)}


def research_update(provider, results: List[dict], followed: Set[str], day: str, budget_seconds: Optional[int] = None) -> dict:
    """The automatic AI step after each daily update: flagged stocks somebody follows (a few), plus the very biggest movers
    and fallers nobody does. A stock explained in the last few days is not asked about again, and nothing is asked unless
    the free headline check finds something. Stops at the time budget or after repeated failures."""
    budget_seconds = budget_seconds or config.MOVERS_TIME_BUDGET_SECONDS
    results = [r for r in results if r.get("span", "weeks") == "weeks"]
    mine = sorted((r for r in results if r["symbol"] in followed), key=lambda r: -r["score"])[:config.MOVERS_AI_FOLLOWED_MAX]
    sizes = db.all_caps()
    others = [r for r in results if r["symbol"] not in followed and (not sizes or size_of(sizes.get(r["symbol"])) != "small")]   # small companies are not auto-researched
    top = [r for kind in ("up", "down") for r in sorted((o for o in others if o["kind"] == kind), key=lambda r: -r["score"])[:config.MOVERS_AI_OTHERS_PER_KIND]]
    out = {"asked": 0, "ready": 0, "nothing": 0, "failed": 0, "followed": len(mine), "others": len(top)}
    briefs.USAGE.update(tokens_in=0, tokens_out=0, searches=0)
    started, failures = time.monotonic(), 0
    for r in mine + top:
        if time.monotonic() - started > budget_seconds:
            log.info("weekly research paused at its time budget")
            break
        before = db.recent_brief(r["symbol"], since(day))
        res = explain(provider, r["symbol"], r, day)
        if res["state"] == "failed":
            out["failed"] += 1
            failures += 1
            if failures >= config.BRIEF_MAX_FAILURES:
                log.warning("stopping the weekly research after %d failed requests in a row", failures)
                break
            continue
        failures = 0
        if not before:
            out["asked"] += 1
        out[res["state"]] += 1
    out.update(briefs.USAGE)
    return out


# ---------------------------------------------------------------- the weekly email and the whole weekly run

def url(sym: str, day: str) -> str:
    """Where a person lands for one stock: its saved explanation if there is one, otherwise the dashboard."""
    saved = db.get_brief(sym, day)
    return briefs.url(sym, day) if saved and saved["worthy"] else f"{config.BASE_URL}/movers"


def _fund_week_rows(user_id: int, limit: int = 12) -> list:
    """One line per followed fund for the weekly email: its NAV change over the past seven days (funds with too little history are left out)."""
    from . import funds
    out = []
    for r in db.fund_subs_view(user_id):
        pct = funds.change_since(funds.unpack(r["series"]), 7)
        if pct is None:
            continue
        out.append({"name": r["name"], "text": f"{pct:+.1f}%", "up": pct >= 0, "pct": pct, "nav": f"\u20b9{r['nav']:,.2f}",
                    "nav_on": datetime.fromisoformat(r["nav_date"]).strftime("%d %b"), "url": f"{config.BASE_URL}/fund/{r['code']}"})
    return sorted(out, key=lambda x: -abs(x["pct"]))[:limit]


def send_weekly_emails(send, day: str) -> int:
    """One email per opted-in person who follows at least one flagged stock. Their own stocks only, movers and dips
    together, with the saved explanation where there is one. Nothing is sent to anyone with nothing to report."""
    people = db.users_for_movers_email(day)
    if not people:
        return 0
    flagged = {m["symbol"]: m for m in db.movers_on(day, "weeks")}
    sent = 0
    for u in people:
        mine = [flagged[s] for s in db.followed_symbols(u["user_id"]) if s in flagged]
        fund_rows = _fund_week_rows(u["user_id"])
        if not mine and not fund_rows:
            continue
        saved = {s: db.get_brief(s, day) for s in (m["symbol"] for m in mine)}
        rows = []
        for m in sorted(mine, key=lambda m: (m["kind"] != "up", -m["score"])):
            b = saved[m["symbol"]]
            good = b if b and b["worthy"] else None
            rows.append({"name": catalog.name_of(m["symbol"]), "symbol": m["symbol"], "kind": m["kind"], "line": describe(m),
                         "url": url(m["symbol"], day), "headline": good["headline"] if good else None,
                         "points": (good["body"] or {}).get("points", []) if good else []})
        unsub = links.unsubscribe_url(u["user_id"])
        subject, body, html = emails.weekly(rows, datetime.fromisoformat(day).strftime("%d %b"), unsub, fund_rows)
        if send(u["email"], subject, body, unsubscribe_url=unsub, html=html):
            db.mark_movers_sent(u["user_id"], day)
            sent += 1
        else:
            log.error("Weekly email to user %s failed", u["user_id"])
    return sent


WAKE_EMAIL_MAX = 8        # stocks in one waking-up email (the person's own always come first and always count)


def send_wake_emails(send, day: str) -> int:
    """One email, once per trading day, to each person who opted in: the Indian stocks that started moving on the latest trading day, best first, the
    person's own at the top. Nothing is sent when nothing woke up. Safe to run after every scan: `wake_sent_on` stops a second email for the same day."""
    from datetime import datetime as _dt
    rows = [m for m in db.movers_on(day, "wake") if m.get("woke_on") and catalog.BY_SYMBOL.get(m["symbol"], {}).get("group") == "India"]
    if not rows:
        return 0
    newest = max(m["woke_on"] for m in rows)
    fresh = sorted((m for m in rows if m["woke_on"] == newest), key=lambda m: (m["tier"], -m["score"]))
    people = db.users_for_wake(newest)
    if not fresh or not people:
        return 0
    sent = 0
    for u in people:
        own = db.followed_symbols(u["user_id"])
        pick = [m for m in fresh if m["symbol"] in own] + [m for m in fresh if m["symbol"] not in own][:WAKE_EMAIL_MAX]
        items = [{"name": catalog.name_of(m["symbol"]), "mine": m["symbol"] in own, "strong": m["tier"] == 1, "url": f"{config.BASE_URL}/stock/{m['symbol']}",
                  "line": f"flat for about three months, then up {m['w1']:.1f}% on {m['w2']:.0f}x normal trading ({'strong' if m['tier'] == 1 else 'early'} sign); price {m['price']:,.2f}"}
                 for m in pick]
        unsub = links.unsubscribe_url(u["user_id"])
        subject, body, html = emails.waking(items, _dt.fromisoformat(newest).strftime("%a %d %b"), unsub)
        if send(u["email"], subject, body, unsubscribe_url=unsub, html=html):
            db.mark_wake_sent(u["user_id"], newest)
            sent += 1
        else:
            log.error("Waking-up email to user %s failed", u["user_id"])
    return sent


def refresh_sizes(symbols, fetch=None, also=()) -> dict:
    """Look up how big each of `symbols` is when we have no figure (or an old one), within a time budget, and save what comes back. `also` are
    stocks that matter less (the rest of the market, for Find stocks): they use whatever room is left, in a different random order each night so
    ones Yahoo can't answer for never starve the rest."""
    import random
    from . import data
    fetch = fetch or data.market_caps
    need = db.caps_missing(symbols, config.CAPS_MAX_AGE_DAYS)
    rest = db.caps_missing(set(also) - set(symbols), config.CAPS_MAX_AGE_DAYS)
    random.shuffle(rest)
    need = (need + rest)[:config.CAPS_PER_RUN]
    got = fetch(need, budget_seconds=config.CAPS_TIME_BUDGET_SECONDS) if need else {}
    db.save_caps(got)
    return {"asked": len(need), "got": len(got)}


def refresh_facts(followed, flagged, fetch=None, also=()) -> dict:
    """Gather the stored details (sector, trading volume, beta, results date) for a share of the stocks that matter: ones people follow first, then
    the flagged ones, then `also` (the rest of the market list, most traded first, so the Sectors page fills in), within a per-run limit and a time budget.
    Pages never wait on this."""
    from . import data
    fetch = fetch or data.stock_facts
    order = sorted(followed) + sorted(flagged) + list(also)
    todo = db.facts_todo(order, config.FACTS_MAX_AGE_DAYS, config.FACTS_PER_RUN)
    got = fetch(todo, budget_seconds=config.FACTS_TIME_BUDGET_SECONDS) if todo else {}
    db.facts_save(got)
    return {"asked": len(todo), "got": len(got)}


def run_update(provider, send, today: Optional[date] = None, download=_download, sleep=time.sleep, send_emails: bool = False) -> dict:
    """The daily update: look at every stock, save the result, explain what earns an explanation, and (on the weekly
    day) send the weekly emails."""
    today = today or datetime.now(timezone.utc).date()
    day = today.isoformat()
    screen_rows: list = []
    results, stats = scan(today=today, download=download, sleep=sleep, screen_out=screen_rows)
    db.save_movers(day, results)
    out = dict(stats, day=day, pruned=db.prune_old())
    try:
        out["screen"] = db.save_screen(screener.fresh_enough(screen_rows))
    except Exception as exc_:  # noqa: BLE001  (the Find-stocks numbers are an extra: yesterday's stay and the update goes on)
        log.warning("chart numbers could not be saved: %s", exc_)
        out["screen"] = "failed"
    followed = db.followed_symbols()
    try:
        out["sizes"] = refresh_sizes({r["symbol"] for r in results} | followed, also={r["symbol"] for r in screen_rows})
    except Exception as exc_:  # noqa: BLE001  (sizes are an extra: the update goes on without them)
        log.warning("company sizes could not be refreshed: %s", exc_)
        out["sizes"] = "failed"
    try:
        out["facts"] = refresh_facts(followed, {r["symbol"] for r in results} - followed,
                                     also=[r["symbol"] for r in sorted(screen_rows, key=lambda r: -(r.get("liq") or 0))])
    except Exception as exc_:  # noqa: BLE001  (details are an extra: the update goes on without them)
        log.warning("stock details could not be refreshed: %s", exc_)
        out["facts"] = "failed"
    try:                                     # every night: how crude oil, gold, copper, the rupee and US interest rates moved (for the Sectors page; the headlines are refreshed every two hours by run_news.py)
        from . import sectors as _sectors
        out["drivers"] = len(_sectors.refresh_drivers(today))
    except Exception as exc_:  # noqa: BLE001  (extras: the update goes on without them)
        log.warning("sector extras failed: %s", exc_)
        out["drivers"] = "failed"
    if send_emails:                          # the weekly day: also the sector notes (once a week, headlines in, two lines out per sector)
        try:
            from . import sectors
            out["sector_notes"] = sectors.weekly_notes(today)
        except Exception as exc_:  # noqa: BLE001  (an extra: the update goes on without it)
            log.warning("sector notes failed: %s", exc_)
            out["sector_notes"] = "failed"
    if config.ANTHROPIC_API_KEY:
        out["research"] = research_update(provider, results, followed, day)
    else:
        out["research"] = "no key"
    out["emails"] = send_weekly_emails(send, day) if send_emails else "not today"
    try:                                     # every run: the quiet stocks that started moving (once a day per person)
        out["wake_emails"] = send_wake_emails(send, day)
    except Exception as exc_:  # noqa: BLE001  (an extra: the update has already been saved)
        log.warning("waking-up emails failed: %s", exc_)
        out["wake_emails"] = "failed"
    return out


# ---------------------------------------------------------------- the person's own stocks, always up to date

def rows_from_series(series_json: Optional[str]) -> List[Tuple[str, float, Optional[float]]]:
    try:
        return [(p[0], float(p[1]), None) for p in json.loads(series_json or "[]") if p and p[1] and p[1] > 0]
    except (ValueError, TypeError, IndexError):
        return []


def live_results(perf: Dict[str, dict], symbols: Iterable[str], today: Optional[date] = None) -> Tuple[List[dict], Dict[str, str]]:
    """(results, {symbol: date of its latest price}) for stocks a person follows, worked out from their stored price
    history right now: nothing waits for the daily update, and nothing is dropped for being rarely traded."""
    today = today or datetime.now(timezone.utc).date()
    results, as_of = [], {}
    for s in symbols:
        item = catalog.BY_SYMBOL.get(s)
        rows = rows_from_series((perf.get(s) or {}).get("series"))
        if not item or not rows:
            continue
        as_of[s] = rows[-1][0]
        for m in (classify(rows, item["group"], today, False), classify_months(rows, item["group"], today, False)):
            if m:
                results.append({"symbol": s, "as_of": rows[-1][0], **m})
    return results, as_of


def story(m: dict, currency: str) -> List[str]:
    """Two or three plain sentences about a result, for someone who does not follow markets daily."""
    unit_ = unit(m)
    up = m["kind"] == "up"
    sentences = []
    if m["tier"] == 1:
        sentences.append(f"{'Rose' if up else 'Fell'} {abs(m['w1']):.1f}% in just the last {unit_}.")
    else:
        parts = [m["w3"], m["w2"], m["w1"]][3 - m["tier"]:]
        run = ", ".join(f"{p:+.1f}%" for p in parts)
        sentences.append(f"{'Rose' if up else 'Fell'} {m['tier']} {unit_}s in a row ({run}), {abs(m['move']):.1f}% in all.")
    sentences.append(f"Price now {currency}{m['price']:,.2f}." if m["price"] >= 100 else f"Price now {currency}{m['price']:,.2f}.")
    far = abs(m["dd52"])
    if m["dd52"] <= REBOUND_BELOW and up:
        sentences.append(f"This is a bounce back: it is still {far:.0f}% below its highest price of the past year, so the rise starts from a low level.")
    elif m["dd52"] <= REBOUND_BELOW:
        sentences.append(f"It is now {far:.0f}% below its highest price of the past year.")
    if m.get("extended"):
        sentences.append("It was already well above its usual recent price before this rise.")
    return sentences


# ---------------------------------------------------------------- laying results out for the dashboard

TIERS = (3, 2, 1)


SORTS = {"best": lambda r: -r["score"], "move": lambda r: -abs(r["move"]), "az": lambda r: r.get("name") or r["symbol"]}


def layout(rows: List[dict], followed: Set[str], kind: str, span: str = "weeks", shown: int = 15, more: int = 45, sort: str = "best") -> dict:
    """{"mine": {tier: [rows]}, "others": {tier: (first rows, further rows, total)}} for one direction ("up" or "down") over
    weeks or months. Everything the person follows is listed in full, ahead of everything else; the rest is capped per group."""
    pick = [r for r in rows if r["kind"] == kind and r.get("span", "weeks") == span]
    key = SORTS.get(sort, SORTS["best"])
    mine = {t: sorted((r for r in pick if r["tier"] == t and r["symbol"] in followed), key=key) for t in TIERS}
    others = {}
    for t in TIERS:
        rest = sorted((r for r in pick if r["tier"] == t and r["symbol"] not in followed), key=key)
        others[t] = (rest[:shown], rest[shown:shown + more], len(rest))
    return {"mine": mine, "others": others, "n_mine": sum(len(v) for v in mine.values()), "n_others": sum(v[2] for v in others.values())}
