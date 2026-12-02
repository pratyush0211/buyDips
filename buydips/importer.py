"""Turn a broker's holdings file (CSV or Excel) or pasted text into the catalog stocks it contains.

Only stock NAMES and symbols are used: quantities, prices and account details in the file are never read or kept.
Brokers lay their files out differently, so this finds the right columns itself, and anything it can't match is
reported back instead of silently dropped."""

import csv
import io
import re
import zipfile
from typing import Dict, List, Tuple, Optional
from xml.etree import ElementTree as ET

from . import catalog

MAX_BYTES = 1_000_000          # uploads larger than this are refused
MAX_ROWS = 5000
_MAX_XML = 20_000_000          # decompressed XML limit: protects against zip bombs
_STOP = {"ltd", "limited", "inc", "corp", "corporation", "co", "company", "the", "pvt", "private", "plc"}
_HEADER_WORDS = re.compile(r"symbol|scrip|ticker|instrument|stock|company|security|name", re.I)
_SKIP_ROWS = re.compile(r"^(grand\s+)?total\b|^net\b|^sub\s*total|^summary|^holdings?$|^equity$|^stocks?$|^mutual funds?$", re.I)
# A cell that is only one of these words is a label ("Total", a column heading), never a company, even though some
# are also NSE symbols (TOTAL, AVG). Checked before matching; a longer cell such as "Total Transport Systems" still matches.
_BARE_LABEL = re.compile(r"((grand\s+|sub\s*)?total|net|summary|holdings?|equity|stocks?|mutual\s+funds?|avg|average)[:.\s]*", re.I)
_SUFFIXES = re.compile(r"-(EQ|BE|BZ|SM|N1)$|\.(NS|BO|NSE|BSE)$", re.I)


class ImportError_(ValueError):
    """The file can't be read; the message is safe to show the user."""


def norm(text: str) -> str:
    t = re.sub(r"[^a-z0-9 ]", " ", text.lower().replace("&", " and "))
    return " ".join(w for w in t.split() if w not in _STOP)


_ACRONYM_SKIP = {"of", "and", "the", "&", "for", "in"}


def _acronyms(name: str):
    """What people abbreviate a company to: its initials, with and without the L of "Limited" (Chennai Petroleum
    Corporation Limited is CPCL)."""
    initials = "".join(w[0] for w in re.sub(r"[^A-Za-z0-9& ]", " ", name).split() if w.lower() not in _ACRONYM_SKIP).upper()
    return {initials, initials + "L"} if len(initials) >= 2 else set()


def _build_indexes():
    by_name, by_symbol, by_bse = {}, {}, {}
    first, words_of, acr = {}, {}, {}
    for item in catalog.ITEMS:
        if item["type"] not in catalog.TRADED or not catalog.offered(item):
            continue
        n = norm(item["name"])
        by_name.setdefault(n, item)
        base = item["symbol"].split(".")[0].upper()
        if item["symbol"].endswith(".BO"):
            by_bse[base] = None if base in by_bse else item
        else:
            by_symbol[base] = None if base in by_symbol else item      # None marks a symbol both markets use: ambiguous
        ws = n.split()
        if ws:
            first.setdefault(ws[0], []).append((ws, item))
            for w in set(ws):
                if len(w) >= 3:
                    words_of.setdefault(w, []).append(item)
        for a in _acronyms(item["name"]):
            acr.setdefault(a, []).append(item)
    for base, item in by_bse.items():       # a BSE ticker stands alone only where no NSE or US symbol uses the same letters
        by_symbol.setdefault(base, item)
    return by_name, by_symbol, by_bse, first, words_of, acr


_BY_NAME, _BY_SYMBOL, _BY_BSE, _FIRST, _BY_WORD, _ACRONYMS = _build_indexes()
_BSE_REF = re.compile(r"(?:BSE\s*[:\-]\s*)?([A-Z0-9&]{1,20})(?:\.(?:BO|BSE))?", re.I)


# ---------------- reading files ----------------

def _decode(data: bytes) -> str:
    for enc in ("utf-8-sig", "utf-16", "cp1252"):
        try:
            return data.decode(enc)
        except UnicodeError:
            continue
    return data.decode("latin-1")


def read_csv(data: bytes) -> List[List[str]]:
    text = _decode(data)
    lines = [l for l in text.splitlines() if l.strip()][:MAX_ROWS]
    if not lines:
        return []
    # the delimiter is whichever of , ; tab | appears most across the first lines
    sample = "\n".join(lines[:30])
    delim = max(",;\t|", key=sample.count)
    return [[c.strip() for c in row] for row in csv.reader(lines, delimiter=delim)]


def _col(ref: str) -> int:
    n = 0
    for ch in re.match(r"[A-Z]+", ref).group(0):
        n = n * 26 + ord(ch) - 64
    return n - 1


def read_xlsx(data: bytes) -> List[List[str]]:
    """A minimal reader for .xlsx (a zip of XML files): text and numbers only, which is all we need."""
    try:
        zf = zipfile.ZipFile(io.BytesIO(data))
    except zipfile.BadZipFile:
        raise ImportError_("That doesn't look like an Excel (.xlsx) file.")
    names = zf.namelist()
    sheets = sorted(n for n in names if re.match(r"xl/worksheets/sheet\d+\.xml$", n))
    if not sheets or sum(zf.getinfo(n).file_size for n in sheets + ["xl/sharedStrings.xml"] if n in names) > _MAX_XML:
        raise ImportError_("We couldn't read that Excel file.")

    def parse(name: str):
        raw = zf.read(name)
        if b"<!DOCTYPE" in raw or b"<!ENTITY" in raw:        # no entity tricks in a spreadsheet
            raise ImportError_("We couldn't read that Excel file.")
        return ET.fromstring(raw)

    strings: List[str] = []
    if "xl/sharedStrings.xml" in names:
        for si in parse("xl/sharedStrings.xml").iterfind(".//{*}si"):
            strings.append("".join(t.text or "" for t in si.iterfind(".//{*}t")))
    rows: List[List[str]] = []
    for sheet in sheets:
        for row in parse(sheet).iterfind(".//{*}row"):
            cells: Dict[int, str] = {}
            for c in row.findall("{*}c"):
                ref, kind = c.get("r") or "", c.get("t")
                if not ref:
                    continue
                if kind == "inlineStr":
                    val = "".join(t.text or "" for t in c.iterfind(".//{*}t"))
                else:
                    v = c.find("{*}v")
                    val = (v.text or "") if v is not None else ""
                    if kind == "s" and val.isdigit() and int(val) < len(strings):
                        val = strings[int(val)]
                cells[_col(ref)] = val.strip()
            if any(cells.values()):
                rows.append([cells.get(i, "") for i in range(max(cells) + 1)])
            if len(rows) >= MAX_ROWS:
                return rows
    return rows


def read_file(filename: str, data: bytes) -> List[List[str]]:
    if len(data) > MAX_BYTES:
        raise ImportError_("That file is too large. A holdings file is normally well under 1 MB.")
    if data[:2] == b"PK":                                     # .xlsx is a zip
        return read_xlsx(data)
    if data[:4] == b"%PDF":
        raise ImportError_("PDF files can't be read. Download the CSV or Excel version, or open the PDF, copy the stock names and paste them below.")
    if data[:8] == b"\xd0\xcf\x11\xe0\xa1\xb1\x1a\xe1":
        raise ImportError_("Old Excel (.xls) files aren't supported. Save it as .xlsx or CSV, or paste the stock names below.")
    return read_csv(data)


def read_text(text: str) -> List[List[str]]:
    rows = []
    for line in text.splitlines()[:MAX_ROWS]:
        cells = [c.strip() for c in re.split(r"[\t,;|]", line) if c.strip()]
        if cells:
            rows.append(cells)
    return rows


# ---------------- matching ----------------

def _match_cell(value: str):
    v = value.strip()
    if not v or re.fullmatch(r"[\d.,%\-+\s]+", v):
        return None
    if re.match(r"(?i)bse\s*[:\-]", v) or re.search(r"(?i)\.(bo|bse)$", v):       # said to be a BSE listing: look there first
        m = _BSE_REF.fullmatch(v)
        if m and _BY_BSE.get(m.group(1).upper()):
            return _BY_BSE[m.group(1).upper()]
    sym = _SUFFIXES.sub("", re.sub(r"^(NSE|BSE)\s*[:\-]\s*", "", v, flags=re.I)).strip().upper()
    if sym in _BY_SYMBOL and _BY_SYMBOL[sym] is not None and re.fullmatch(r"[A-Z0-9&\-]{1,20}", sym):
        return _BY_SYMBOL[sym]
    n = norm(v)
    return _BY_NAME.get(n) or _loose_name(n.split())


def _loose_name(words: List[str]):
    """A company named in fewer or more words than the catalog uses. Taken only when there is exactly one answer:
    the words are the start of one company's name ("Milky Mist Dairy" for Milky Mist Dairy Food), or one company's
    whole name starts the words ("Infosys Equity Shares"). Anything that fits several is left for the person to pick."""
    if not words or (len(words) == 1 and len(words[0]) < 7):
        return None
    inside = [item for ws, item in _FIRST.get(words[0], []) if ws[:len(words)] == words]
    if len(inside) == 1:
        return inside[0]
    around = [(len(ws), item) for ws, item in _FIRST.get(words[0], []) if len(ws) < len(words) and words[:len(ws)] == ws
              and (len(ws) >= 2 or len(ws[0]) >= 6)]
    if around:
        longest = max(n for n, _ in around)
        best = [item for n, item in around if n == longest]
        if len(best) == 1:
            return best[0]
    return None


def _load_unpriced() -> Dict[str, str]:
    import json
    from pathlib import Path
    try:
        return json.loads((Path(__file__).parent / "unpriced.json").read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}


_UNPRICED = _load_unpriced()                                   # {SYMBOL.NS/.BO: name}: listed, but Yahoo has no prices
_UNPRICED_NAMES: Dict[str, str] = {}
_UNPRICED_FIRST: Dict[str, list] = {}
for _s, _n in _UNPRICED.items():
    _UNPRICED_NAMES.setdefault(norm(_n), _n)
    _w = norm(_n).split()
    if _w:
        _UNPRICED_FIRST.setdefault(_w[0], []).append((_w, _n))


def unpriced_match(label: str) -> Optional[str]:
    """The name of a real NSE/BSE company, matching what was read, that we can't follow because Yahoo has no prices
    for it. Same strictness as the main matcher: an exact name or ticker, or one company's name starting with it."""
    v = label.strip()
    sym = _SUFFIXES.sub("", re.sub(r"^(NSE|BSE)\s*[:\-]\s*", "", v, flags=re.I)).strip().upper()
    for suffix in (".NS", ".BO"):
        if sym + suffix in _UNPRICED and sym not in _BY_SYMBOL and re.fullmatch(r"[A-Z0-9&]{3,20}", sym):
            return _UNPRICED[sym + suffix]
    n = norm(v)
    if n in _UNPRICED_NAMES:
        return _UNPRICED_NAMES[n]
    words = n.split()
    if len(words) >= 2:
        hits = [name for ws, name in _UNPRICED_FIRST.get(words[0], []) if ws[:len(words)] == words]
        if len(set(hits)) == 1:
            return hits[0]
    return None


def suggest(label: str, limit: int = 3) -> List[dict]:
    """Companies that a name we could not match might mean, best first: a shared acronym (CPCL), several shared words
    ("Jindal Poly"), or a near spelling. Never matched on their own: they are offered for the person to confirm."""
    import difflib

    n = norm(label)
    words = n.split()
    scored: Dict[str, Tuple[float, dict]] = {}
    token = re.sub(r"[^A-Za-z]", "", label)
    if 3 <= len(token) <= 6 and token.isupper():
        for item in _ACRONYMS.get(token, []):
            scored[item["symbol"]] = (2.0, item)
    mine = {w for w in words if len(w) >= 4}
    if mine:
        hits: Dict[str, int] = {}
        for w in mine:
            for item in _BY_WORD.get(w, []):
                hits[item["symbol"]] = hits.get(item["symbol"], 0) + 1
        for sym, k in hits.items():
            item = catalog.BY_SYMBOL[sym]
            share = k / max(len(mine), len(norm(item["name"]).split()))
            if k >= 2 or share >= 0.5:
                scored.setdefault(sym, (1.0 + share, item))
    if n:
        for name in difflib.get_close_matches(n, list(_BY_NAME), n=3, cutoff=0.82):
            item = _BY_NAME[name]
            scored.setdefault(item["symbol"], (1.0 + difflib.SequenceMatcher(None, n, name).ratio() / 2, item))
    ranked = sorted(scored.values(), key=lambda p: (-p[0], p[1]["name"].lower()))
    return [item for _, item in ranked[:limit]]


def suggestions_for(unknown: List[str], found: List[dict], max_labels: int = 15) -> Tuple[Dict[str, List[dict]], List[str]]:
    """({label: possible companies} for the names we could not match, the labels with nothing to suggest)."""
    have = {i["symbol"] for i in found}
    out: Dict[str, List[dict]] = {}
    left: List[str] = []
    for label in unknown:
        options = [i for i in suggest(label) if i["symbol"] not in have] if len(out) < max_labels else []
        if options:
            out[label] = options
        else:
            left.append(label)
    return out, left


def find_holdings(rows: List[List[str]], loose: bool = False) -> Tuple[List[dict], List[str]]:
    """(catalog items found, in file order and without repeats; names that were not recognised)."""
    header, name_cols = -1, None
    if not loose:
        for i, row in enumerate(rows[:40]):
            if sum(1 for c in row if c) >= 3 and any(_HEADER_WORDS.search(c) and not re.search(r"isin", c, re.I) for c in row):
                header = i
                name_cols = [j for j, c in enumerate(row) if _HEADER_WORDS.search(c) and not re.search(r"isin", c, re.I)]
                break
    body = rows[header + 1:] if header >= 0 else rows
    found: Dict[str, dict] = {}
    unknown: List[str] = []
    for row in body:
        cols = name_cols if name_cols else (range(len(row)) if loose else range(min(3, len(row))))
        cells = [(j, row[j]) for j in cols if j < len(row) and row[j].strip()]
        if not cells:
            continue
        first = next((v.strip() for _, v in cells if not re.fullmatch(r"[\d.,%\-+\s]+", v)), "")
        if _BARE_LABEL.fullmatch(first):
            continue
        hit = next((m for _, v in cells if (m := _match_cell(v))), None)
        if hit:
            found.setdefault(hit["symbol"], hit)
            continue
        label = next((v for _, v in cells if not re.fullmatch(r"[\d.,%\-+\s]+", v)), "")
        if label and not _SKIP_ROWS.match(label.strip()) and len(label) <= 80 and label not in unknown:
            unknown.append(label)
    return list(found.values()), unknown[:60]
