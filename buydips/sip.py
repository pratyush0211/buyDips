"""SIP arithmetic, written once here and mirrored line for line in static/sip.js (the page renders the first answer on the server, the script then
updates it as people move the sliders). Money goes in at the start of each month; the yearly rate is converted to its monthly equivalent, so 12% a year
really is 12% after twelve months. Optional: the monthly amount rises by `step` percent at the start of every plan year, and results can be shown
in today's money by discounting with an inflation rate. Nothing here knows about fees, taxes or exit loads."""
from typing import Dict, List, Optional

INFLATION = 6.0
BAND = 3.0
MILESTONES = [100_000, 500_000, 1_000_000, 2_500_000, 5_000_000, 10_000_000, 25_000_000, 50_000_000, 100_000_000, 500_000_000]
ONES = ["", "one", "two", "three", "four", "five", "six", "seven", "eight", "nine", "ten", "eleven", "twelve", "thirteen", "fourteen", "fifteen", "sixteen",
        "seventeen", "eighteen", "nineteen"]
TENS = ["", "", "twenty", "thirty", "forty", "fifty", "sixty", "seventy", "eighty", "ninety"]


def project(monthly: float, years: int, annual_pct: float, step_pct: float = 0.0) -> Dict[str, object]:
    """{"final", "invested", "gain", "by_year": [{"year", "invested", "value"}...]} (year 0 first, so a chart starts at nothing)."""
    i = (1 + annual_pct / 100.0) ** (1 / 12.0) - 1
    value = invested = 0.0
    rows = [{"year": 0, "invested": 0.0, "value": 0.0}]
    for m in range(int(years) * 12):
        dep = monthly * (1 + step_pct / 100.0) ** (m // 12)
        value = (value + dep) * (1 + i)
        invested += dep
        if (m + 1) % 12 == 0:
            rows.append({"year": (m + 1) // 12, "invested": invested, "value": value})
    return {"final": value, "invested": invested, "gain": value - invested, "by_year": rows}


def todays_money(amount: float, years: int, inflation_pct: float = INFLATION) -> float:
    return amount / (1 + inflation_pct / 100.0) ** years


def needed_monthly(target: float, years: int, annual_pct: float, step_pct: float = 0.0) -> float:
    """The first month's SIP that reaches `target` (the result is linear in the amount, so one unit run settles it)."""
    unit = project(1.0, years, annual_pct, step_pct)["final"]
    return target / unit if unit else 0.0


def milestones(by_year: List[dict], limit: int = 4) -> List[dict]:
    """The first year-end at which the pot passes each round figure (the last `limit` of them, so a long plan shows its biggest steps)."""
    out = []
    for m in MILESTONES:
        hit = next((r["year"] for r in by_year if r["value"] >= m), None)
        if hit is not None:
            out.append({"amount": m, "year": hit})
    return out[-limit:]


def waiting(monthly: float, years: int, annual_pct: float, step_pct: float, delays=(1, 3, 5)) -> List[dict]:
    """What starting later costs when the finish line stays put: the pot after `years - d` years, and how much smaller that is."""
    full = project(monthly, years, annual_pct, step_pct)["final"]
    out = []
    for d in delays:
        if d < years:
            v = project(monthly, years - d, annual_pct, step_pct)["final"]
            out.append({"delay": d, "final": v, "lost": full - v, "lost_pct": (1 - v / full) * 100 if full else 0.0})
    return out


def waiting_goal(target: float, years: int, annual_pct: float, step_pct: float, delays=(1, 3, 5)) -> List[dict]:
    """The monthly amount a goal needs if you start `d` years late (finish line unchanged)."""
    out = []
    for d in delays:
        if d < years:
            out.append({"delay": d, "monthly": needed_monthly(target, years - d, annual_pct, step_pct)})
    return out


def band(monthly: float, years: int, annual_pct: float, step_pct: float, width: float = BAND) -> Dict[str, float]:
    """The pot if growth turns out `width` points lower and higher than assumed (never below zero growth)."""
    return {"low": project(monthly, years, max(annual_pct - width, 0.0), step_pct)["final"], "high": project(monthly, years, annual_pct + width, step_pct)["final"]}


def inr(x: float) -> str:
    """12345678.9 -> '1,23,45,679' (Indian digit grouping)."""
    n = int(round(x))
    s = str(abs(n))
    if len(s) > 3:
        head, tail = s[:-3], s[-3:]
        parts = []
        while len(head) > 2:
            parts.insert(0, head[-2:])
            head = head[:-2]
        if head:
            parts.insert(0, head)
        s = ",".join(parts) + "," + tail
    return ("-" if n < 0 else "") + s


def short(x: float) -> str:
    """'₹25.2 lakh', '₹1.4 crore', '₹8,500': the way people say it (two significant decimals, trailing zeros dropped)."""
    a = abs(x)
    if a >= 1e7:
        v, unit = a / 1e7, "crore"
    elif a >= 1e5:
        v, unit = a / 1e5, "lakh"
    else:
        return "₹" + inr(x)
    txt = f"{v:.2f}".rstrip("0").rstrip(".")
    return f"₹{txt} {unit}"


def _below_hundred(n: int) -> str:
    if n < 20:
        return ONES[n]
    return TENS[n // 10] + ("-" + ONES[n % 10] if n % 10 else "")


def _below_thousand(n: int) -> str:
    if n < 100:
        return _below_hundred(n)
    return ONES[n // 100] + " hundred" + (" " + _below_hundred(n % 100) if n % 100 else "")


def words(n: int) -> str:
    """4,500 -> 'four thousand five hundred' (Indian units: thousand, lakh, crore)."""
    n = int(n)
    if n <= 0:
        return "zero"
    parts = []
    for size, name in ((10_000_000, "crore"), (100_000, "lakh"), (1000, "thousand")):
        if n >= size:
            parts.append(_below_hundred(n // size) + " " + name)
            n %= size
    if n:
        parts.append(_below_thousand(n))
    return " ".join(parts)


def clean(value: Optional[str], lo: float, hi: float, default: float) -> float:
    try:
        x = float(str(value).replace(",", ""))
    except (TypeError, ValueError):
        return default
    return min(max(x, lo), hi)


CHART_W, CHART_H, CHART_L, CHART_R, CHART_T, CHART_B = 360, 190, 6, 6, 24, 28


def chart(by_year: List[dict]) -> Dict[str, object]:
    """Paths for the picture: the pot (outer area) with the money put in (inner area), one point per year. Mirrored in sip.js."""
    n = len(by_year)
    top = max((r["value"] for r in by_year), default=0.0) or 1.0
    base = CHART_H - CHART_B
    xs = [CHART_L + (CHART_W - CHART_L - CHART_R) * i / max(n - 1, 1) for i in range(n)]
    y = lambda v: CHART_T + (base - CHART_T) * (1 - v / top)  # noqa: E731

    def area(key):
        line = " L".join(f"{x:.1f} {y(r[key]):.1f}" for x, r in zip(xs, by_year))
        return f"M{xs[0]:.1f} {base} L{line} L{xs[-1]:.1f} {base} Z"
    return {"val": area("value"), "inv": area("invested"), "max": top, "base": base, "right": CHART_W - CHART_R, "years": by_year[-1]["year"] if by_year else 0}


# The goals people actually save for, with what each usually costs today, how long they usually take, how fast that kind of cost rises, and a growth
# assumption that suits the time frame (short goals lean on steadier, debt-like funds; long ones on equity). Starting points only: every number can be changed.
GOALS = [
    {"key": "edu", "name": "Child's education", "line": "College and beyond. Fees rise about 10% a year.", "cost": 2_500_000, "years": 15, "infl": 10.0, "rate": 12.0, "step": 8.0},
    {"key": "wed", "name": "Child's marriage", "line": "Weddings get dearer every year.", "cost": 2_000_000, "years": 20, "infl": 7.0, "rate": 12.0, "step": 8.0},
    {"key": "car", "name": "Buy a car", "line": "A shorter goal, so keep growth steadier.", "cost": 1_000_000, "years": 4, "infl": 5.0, "rate": 8.0, "step": 0.0},
    {"key": "home", "name": "Home down payment", "line": "The first big step to your own place.", "cost": 3_000_000, "years": 7, "infl": 7.0, "rate": 10.0, "step": 8.0},
    {"key": "ret", "name": "Retirement", "line": "A pot that keeps your lifestyle going. Enter it in today's money.", "cost": 20_000_000, "years": 25, "infl": 6.0, "rate": 11.0, "step": 8.0},
    {"key": "trip", "name": "A big trip or festival", "line": "Holiday, gadget or a family function.", "cost": 500_000, "years": 3, "infl": 6.0, "rate": 7.0, "step": 0.0},
]
BY_KEY = {g["key"]: g for g in GOALS}
GROW = {"key": "grow", "name": "Just grow my money", "line": "See what a monthly amount becomes.", "monthly": 10_000, "years": 15, "rate": 12.0, "step": 0.0}


def future_cost(cost_today: float, years: int, infl_pct: float) -> float:
    """What something that costs `cost_today` now will cost after `years` of price rises."""
    return cost_today * (1 + infl_pct / 100.0) ** years
