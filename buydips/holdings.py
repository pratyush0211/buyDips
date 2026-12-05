"""What a mutual fund holds, from the monthly portfolio files the fund houses publish (SEBI makes them do it by about the 10th of each month).

Each house lays its Excel file out a little differently (extra code columns, the ISIN in a different place, percentages as 0.07 or 7), so rows are found by
their ISIN and read by what each cell looks like. A file we cannot read gives no rows and never a guess. Holdings belong to a scheme, not to a plan, so they are
stored under a scheme key (the name without "Direct Plan - Growth" and the like) and shared by every plan of that scheme."""
import re
from datetime import date
from typing import Dict, Iterable, List, Optional, Tuple

ISIN = re.compile(r"^IN[A-Z0-9]{10}$")
CODE = re.compile(r"^[A-Z]{2,6}\d{1,4}$")                 # a fund house's own short code for an instrument, such as HDFB03 or SIDB668
MONTHS = {m: i for i, m in enumerate(["jan", "feb", "mar", "apr", "may", "jun", "jul", "aug", "sep", "oct", "nov", "dec"], 1)}
_ASON = re.compile(r"as\s+(?:on|at)\s+([A-Za-z]+)\s+(\d{1,2})\s*,?\s*(\d{4})", re.I)                 # as on October 31, 2026
_ASON2 = re.compile(r"as\s+(?:on|at)\s+(\d{1,2})[\s-]+([A-Za-z]+)[\s,-]+(\d{4})", re.I)                   # as on 31-Oct-2026
_PLAN = re.compile(r"\b(direct|regular|retail|institutional)\b|\bplan\b|\boption\b|\bgrowth\b|\bidcw\b|\bdividend\b|\bpayout\b|\breinvestment\b", re.I)
KEPT_MONTHS = 2                                            # the newest month and the one before, so "added / removed since last month" can be shown


def scheme_key(name: str) -> str:
    """A scheme's name boiled down so its Direct and Regular plans, and a file's sheet title, all give the same key."""
    base = re.split(r"\s*\(", name or "", maxsplit=1)[0]
    return re.sub(r"[^a-z0-9]", "", _PLAN.sub(" ", base.replace("-", " ").lower()))


def parse_as_on(text: str) -> Optional[str]:
    for rx, order in ((_ASON, "mdy"), (_ASON2, "dmy")):
        m = rx.search(text or "")
        if not m:
            continue
        mon_s, day_s = (m.group(1), m.group(2)) if order == "mdy" else (m.group(2), m.group(1))
        mon = MONTHS.get(mon_s[:3].lower())
        if mon:
            try:
                return date(int(m.group(3)), mon, int(day_s)).isoformat()
            except ValueError:
                pass
    return None


def _clean_name(t: str) -> str:
    return re.sub(r"[\s*£~^#@+$%&]+$", "", t.strip()).strip()


def nice_date(iso: str) -> str:
    try:
        d = date.fromisoformat(iso)
    except (TypeError, ValueError):
        return iso or ""
    return f"{d.day} {d.strftime('%B %Y')}"


def _num(v) -> Optional[float]:
    return float(v) if isinstance(v, (int, float)) and not isinstance(v, bool) else None


def parse_sheet(rows: Iterable[tuple]) -> Optional[dict]:
    """{"title", "as_of", "rows": [{"isin", "name", "sector", "pct", "kind"}]} from one scheme's sheet, or None when nothing readable is in it.
    kind: "equity" (a company's shares), "debt" (bonds, government securities, money market) or "units" (other funds). pct is percent of net assets."""
    title = as_of = None
    section = ""
    pct_at = 2                                            # the percent column sits two numbers after the quantity, unless the header says otherwise
    pct_col = isin_col = name_col = None                             # ... and, when the header lines up with the rows, the column it is in (checked against the ISIN's column)
    in_deriv = False                                      # futures and options carry the ISIN of their underlying share: they are not holdings
    out: List[dict] = []
    for i, row in enumerate(rows):
        cells = [c for c in row if c is not None and str(c).strip() != ""]
        if not cells:
            continue
        texts = [str(c).strip() for c in cells if isinstance(c, str)]
        if i < 14:
            as_of = as_of or parse_as_on(" ".join(texts))
        if i < 6:
            if title is None:
                for t in texts:
                    if len(t) > 12 and not re.match(r"(monthly\s+)?portfolio\s+statement", t, re.I) and not CODE.match(t) and re.search(r"fund|scheme|etf|plan|yojana|fof", t, re.I):
                        title = t
                        break
        low = [t.lower() for t in texts]
        if any("% to" in t for t in low):                  # the header: how many numbers sit between "Quantity" and the percent
            q = next((k for k, t in enumerate(low) if t.startswith("quantity")), None)
            p = next((k for k, t in enumerate(low) if "% to" in t), None)
            if q is not None and p is not None and p > q:
                pct_at = p - q
            pct_col = next((k for k, c in enumerate(row) if isinstance(c, str) and "% to" in c.lower()), None)
            name_col = next((k for k, c in enumerate(row) if isinstance(c, str) and c.strip().lower().startswith("name")), None)
            isin_col = next((k for k, c in enumerate(row) if isinstance(c, str) and c.strip().lower().startswith("isin")), None)
            continue
        nums = [n for n in (_num(c) for c in cells) if n is not None]
        isin = next((t for t in texts if ISIN.match(t)), None)
        if not isin:
            if len(cells) == 1 and texts:
                line = texts[0].lower()
                if re.search(r"derivative|future|option", line):
                    in_deriv = True
                elif not texts[0].startswith("("):                 # a section line, such as "Equity & Equity related" (not its "(a) Listed" subline)
                    section, in_deriv = line, False
            continue
        if in_deriv:
            continue
        aligned = (pct_col is not None and isin_col is not None and name_col is not None and max(isin_col, name_col, pct_col) < len(row) and row[isin_col] == isin
                   and isinstance(row[name_col], str) and not CODE.match(row[name_col].strip()) and not ISIN.match(row[name_col].strip()))
        if aligned:                                        # the header lines up with the rows: read that column (a coupon column in some rows shifts counting the numbers)
            pct = _num(row[pct_col])
            if pct is None or not (0 < pct <= 100):        # a mark such as "@" (too small to show) or a negative hedge: not worth listing
                continue
        elif len(nums) > pct_at and 0 < nums[pct_at] <= 100:
            pct = nums[pct_at]
        else:
            continue
        words = [t for t in texts if not ISIN.match(t) and not CODE.match(t) and re.search(r"[A-Za-z]{3}", t)]
        if not words:
            continue
        name = _clean_name(words[0])
        sector = _clean_name(words[1]) if len(words) > 1 else ""
        kind = "equity" if isin.startswith("INE") and "equity" in section else ("units" if isin.startswith("INF") else "debt")
        out.append({"isin": isin, "name": name, "sector": sector, "pct": pct, "kind": kind})
    if not out:
        return None
    if sum(abs(r["pct"]) for r in out) <= 1.5:             # shown as fractions (0.0749), not percents (7.49)
        for r in out:
            r["pct"] *= 100
    return {"title": title or "", "as_of": as_of, "rows": out}


def merge(rows: List[dict]) -> List[dict]:
    """One line per instrument (a company can appear once as shares and once as a derivative hedge), biggest first, percents rounded to 2 places."""
    by: Dict[str, dict] = {}
    for r in rows:
        cur = by.get(r["isin"])
        if cur:
            cur["pct"] += r["pct"]
        else:
            by[r["isin"]] = dict(r)
    done = [{**r, "pct": round(r["pct"], 2)} for r in by.values() if r["pct"] > 0]
    return sorted(done, key=lambda r: -r["pct"])


def summarise(rows: List[dict], previous: Optional[List[dict]] = None) -> dict:
    """What the page shows: the top 10, how concentrated the fund is, its sectors (equity) or ratings (debt), cash and other, and what changed since last month."""
    rows = sorted(rows, key=lambda r: -r["pct"])
    top = rows[:10]
    listed = sum(r["pct"] for r in rows)
    eq = [r for r in rows if r["kind"] == "equity"]
    groups: Dict[str, float] = {}
    for r in (eq or rows):
        key = r["sector"] or "Other"
        groups[key] = groups.get(key, 0.0) + r["pct"]
    split = sorted(groups.items(), key=lambda kv: -kv[1])
    if len(split) > 7:
        split = split[:6] + [("Everything else", sum(v for _, v in split[6:]))]
    out = {"top": top, "count": len(rows), "top10": round(sum(r["pct"] for r in top), 1), "split": [(k, round(v, 1)) for k, v in split],
           "split_is": "sector" if eq else "rating", "other": round(max(0.0, 100 - listed), 1), "added": [], "removed": []}
    if previous:
        before = {r["isin"]: r for r in previous}
        now = {r["isin"]: r for r in rows}
        out["added"] = [r for r in rows if r["isin"] not in before and r["pct"] >= 0.5][:5]
        out["removed"] = [r for r in sorted(previous, key=lambda r: -r["pct"]) if r["isin"] not in now and r["pct"] >= 0.5][:5]
    return out


def read_workbook(path_or_file) -> Iterable[dict]:
    """Every readable scheme sheet in an Excel file."""
    import openpyxl
    wb = openpyxl.load_workbook(path_or_file, read_only=True, data_only=True)
    try:
        for ws in wb.worksheets:
            try:
                got = parse_sheet(ws.iter_rows(values_only=True))
            except Exception:  # noqa: BLE001  (one odd sheet must not lose the rest of the file)
                continue
            if got:
                yield got
    finally:
        wb.close()


# ---- where the files are: the fund houses whose page lists plain download links (others are added as their addresses are worked out)

SOURCES = [
    {"amc": "PPFAS", "match": "ppfas|parag parikh", "page": "https://amc.ppfas.com/downloads/portfolio-disclosure/", "base": "https://amc.ppfas.com",
     "link": re.compile(r'href="([^"]*Monthly_Portfolio_Report_([A-Za-z]+)_(\d{1,2})_(\d{4})\.xlsx?)[^"]*"', re.I), "order": "mdy"},
    {"amc": "Nippon India", "match": "nippon", "page": "https://mf.nipponindiaim.com/investor-service/downloads/factsheet-portfolio-and-other-disclosures",
     "base": "https://mf.nipponindiaim.com", "link": re.compile(r'href="([^"]*NIMF-MONTHLY-PORTFOLIO-(\d{1,2})-([A-Za-z]+)-(\d{2,4})\.xlsx?)[^"]*"', re.I), "order": "dmy"},
    # this one builds its list of files with scripts, so the page is opened in a real (headless) browser first
    {"amc": "Mirae Asset", "match": "mirae", "page": "https://www.miraeassetmf.co.in/downloads/portfolio", "base": "https://www.miraeassetmf.co.in", "render": True,
     "link": re.compile(r'href="(/docs/default-source/portfolios/[a-z0-9_-]+?_([a-z]{3})(\d{4})\.xlsx)"', re.I), "order": "my"},
]


def newest_links(html: str, src: dict) -> List[Tuple[str, str]]:
    """[(address, as-of date)] for the newest month's file or files on a fund house's page."""
    found = []
    for m in src["link"].finditer(html):
        if src["order"] == "mdy":
            mon, day, year = m.group(2), m.group(3), m.group(4)
        elif src["order"] == "my":                         # only a month and a year in the name: the file is for that month's last day
            mon, year = m.group(2), m.group(3)
            day = None
        else:
            day, mon, year = m.group(2), m.group(3), m.group(4)
        year = "20" + year if len(year) == 2 else year
        month = MONTHS.get(mon[:3].lower())
        if not month:
            continue
        try:
            if day is None:
                nxt = date(int(year) + (month == 12), month % 12 + 1, 1)
                when = (nxt - __import__("datetime").timedelta(days=1)).isoformat()
            else:
                when = date(int(year), month, int(day)).isoformat()
        except ValueError:
            continue
        url = m.group(1)
        found.append((url if url.startswith("http") else src["base"] + (url if url.startswith("/") else "/" + url), when))
    if not found:
        return []
    newest = max(w for _, w in found)
    return sorted({(u, w) for u, w in found if w == newest})
