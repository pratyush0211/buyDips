"""Share cards: a portrait image for WhatsApp, Instagram and the phone's share sheet, and a landscape one for link
previews. Drawn with Pillow at double size and scaled down, so edges are smooth. Shows only what the owner chose
to share: the bucket's name and stocks, and (if switched on) its average since added. Never prices or emails."""

import io
import threading
from pathlib import Path
from typing import Dict

from PIL import Image, ImageDraw, ImageFont

FONTS = Path(__file__).parent / "card_fonts"
PAPER, INK, MUTED, LINE = "#f7f6f1", "#11201e", "#5c6764", "#e3e0d6"
TEAL, WHITE, SOFT = "#0f766e", "#ffffff", "#e1f1ed"
UP, DOWN = "#166534", "#c62828"
SIZES = {"story": (1080, 1350), "link": (1200, 630)}
S = 2  # draw at 2x, then scale down

_font_cache: Dict[tuple, ImageFont.FreeTypeFont] = {}


def font(name: str, size: int) -> ImageFont.FreeTypeFont:
    key = (name, size)
    if key not in _font_cache:
        _font_cache[key] = ImageFont.truetype(str(FONTS / name), size * S)
    return _font_cache[key]


_missing: Dict[str, bytes] = {}


def printable(text: str, name: str = "Geist-Bold.ttf") -> str:
    """Drop characters the card font has no glyph for (emoji, Devanagari...), which would draw as empty boxes.
    Falls back to "My bucket" if nothing is left."""
    f = font(name, 40)
    if name not in _missing:
        _missing[name] = bytes(f.getmask("\U0010fffe"))  # what a missing glyph looks like
    keep = "".join(c for c in text if c.isspace() or bytes(f.getmask(c)) != _missing[name])
    keep = " ".join(keep.split())
    return keep or "My bucket"


def _fit(draw, text: str, name: str, size: int, max_w: int, min_size: int):
    while size > min_size and draw.textlength(text, font=font(name, size)) > max_w * S:
        size -= 2
    return font(name, size)


def _ellipsis(draw, text: str, f, max_w: int) -> str:
    while len(text) > 1 and draw.textlength(text + "…", font=f) > max_w * S:
        text = text[:-1]
    return text + "…"


def _name_fit(draw, text: str, name: str, size: int, max_w: int, min_size: int):
    """A name that always fits: shrink first, then cut with an ellipsis."""
    f = _fit(draw, text, name, size, max_w, min_size)
    if draw.textlength(text, font=f) > max_w * S:
        text = _ellipsis(draw, text, f, max_w)
    return f, text


def _wrap(draw, text: str, name: str, size: int, max_w: int, lines: int = 2):
    """Break a title over up to `lines` lines, shrinking the type if it still doesn't fit."""
    for sz in range(size, 35, -4):
        f = font(name, sz)
        out, cur = [], ""
        for w in text.split():
            trial = (cur + " " + w).strip()
            if draw.textlength(trial, font=f) <= max_w * S or not cur:
                cur = trial
            else:
                out.append(cur)
                cur = w
        out.append(cur)
        if len(out) <= lines and all(draw.textlength(ln, font=f) <= max_w * S for ln in out):
            return f, out
    f = font(name, 48)
    return f, [_ellipsis(draw, text, f, max_w)]


def _title(draw, text: str, y0: int, max_w: int, max_size: int, bottom: int, x: int) -> int:
    """Draw a serif title from y0, shrinking it until its measured extent ends above `bottom`. Returns that end."""
    for size in range(max_size, 31, -4):
        f, lines = _wrap(draw, text, "Geist-Bold.ttf", size, max_w)
        sz = f.size / S
        first = y0 + sz * 0.8
        end = draw.textbbox((x * S, (first + (len(lines) - 1) * sz) * S), lines[-1], font=f, anchor="ls")[3] / S
        if end <= bottom:
            break
    base = first
    for ln in lines:
        _t(draw, (x, base), ln, f, INK, anchor="ls")
        base += sz
    return int(end)


def _t(draw, xy, text, f, fill, anchor="la", spacing=0):
    x, y = xy
    if spacing and text.isupper():   # labels were written in capitals; set them in plain sentence case, never letter-spaced
        text = text[:1] + text[1:].lower()
    draw.text((x * S, y * S), text, font=f, fill=fill, anchor=anchor)


def _box(draw, x0, y0, x1, y1, r, fill, outline=None):
    draw.rounded_rectangle([x0 * S, y0 * S, x1 * S, y1 * S], radius=r * S, fill=fill, outline=outline, width=S if outline else 0)


def _logo(draw, x, y, size):
    _box(draw, x, y, x + size, y + size, size * 0.26, TEAL)
    p = lambda a, b: ((x + a * size / 32) * S, (y + b * size / 32) * S)  # noqa: E731
    draw.line([p(8.5, 11.5), p(14, 21.5), p(18.3, 15.4), p(24, 9.5)], fill=WHITE, width=int(size * 0.09 * S), joint="curve")


def _wordmark(draw, x, y, size):
    f1, f2 = font("Geist-Bold.ttf", size), font("Geist-Bold.ttf", size)
    draw.text((x * S, y * S), "buy", font=f1, fill=INK, anchor="ls")
    draw.text(((x + draw.textlength("buy", font=f1) / S) * S, y * S), "Dips", font=f2, fill=TEAL, anchor="ls")


def _chip(draw, x, y, label):
    f = font("Geist-Bold.ttf", 24)
    w = draw.textlength(label, font=f) / S + 28
    india = label == "IN"
    _box(draw, x - w, y, x, y + 42, 21, SOFT if india else "#eceaf6")
    _t(draw, (x - w / 2, y + 21), label, f, TEAL if india else "#4b4a8a", anchor="mm")


def _kicker(model: dict) -> str:
    if model.get("kicker"):
        return model["kicker"]
    return f"A BUCKET OF {model['n']} {model.get('noun', 'stock' if model['n'] == 1 else 'stocks').upper()}"


def _avg_color(model: dict) -> str:
    return {"up": UP, "down": DOWN}.get(model.get("tone"), MUTED)


def _rows(d, stocks, x0, x1, y, row_h, count, name_w, size, min_size, name_x):
    """Draw `count` stock rows between hairlines; returns the y below them."""
    for i, st in enumerate(stocks[:count]):
        f, nm = _name_fit(d, st["name"], "Geist-Medium.ttf", size, name_w, min_size)
        _t(d, (name_x, y + row_h / 2), nm, f, INK, anchor="lm")
        _chip(d, x1, y + (row_h - 42) / 2, st["market"])
        if i < min(count, len(stocks)) - 1:
            d.line([(x0 * S, (y + row_h) * S), (x1 * S, (y + row_h) * S)], fill=LINE, width=S)
        y += row_h
    return y


def _story(model: dict) -> Image.Image:
    W, H = SIZES["story"]
    img = Image.new("RGB", (W * S, H * S), PAPER)
    d = ImageDraw.Draw(img)
    _logo(d, 72, 70, 64)
    _wordmark(d, 152, 120, 62)
    _t(d, (72, 236), _kicker(model), font("Geist-Bold.ttf", 28), TEAL, spacing=5)
    perf = bool(model.get("avg_text"))
    y = _title(d, model["name"], 268, W - 144, 112 if perf else 128, 590, 72) + 18
    if perf:
        _t(d, (72, y + 112), model["avg_text"], font("Geist-Bold.ttf", 132), _avg_color(model), anchor="ls")
        _t(d, (72, y + 158), model.get("avg_label", "average since added"), font("Geist-Medium.ttf", 32), MUTED)
        y += 200
    y += 14
    stocks = model["stocks"]
    row_h, floor = 68, H - 165
    room = floor - y - 34
    fit = max(1, int(room // row_h))
    if len(stocks) > fit:  # leave space for the "+ N more" line
        fit = max(1, int((room - 56) // row_h))
    extra = len(stocks) - min(fit, len(stocks))
    panel_h = 24 + row_h * min(fit, len(stocks)) + (56 if extra > 0 else 0) + 10
    _box(d, 56, y, W - 56, y + panel_h, 34, WHITE, LINE)
    ry = _rows(d, stocks, 96, W - 96, y + 24, row_h, fit, W - 330, 38, 28, 96)
    if extra > 0:
        _t(d, (96, ry + 28), f"+ {extra} more", font("Geist-Medium.ttf", 30), MUTED, anchor="lm")
    _t(d, (72, H - 112), model.get("cta", "Make your own bucket at buydips.in"), font("Geist-Bold.ttf", 34), INK)
    _t(d, (72, H - 64), "Not investment advice. For information only.", font("Geist-Regular.ttf", 26), MUTED)
    return img.resize((W, H), Image.LANCZOS)


def _link(model: dict) -> Image.Image:
    W, H = SIZES["link"]
    img = Image.new("RGB", (W * S, H * S), PAPER)
    d = ImageDraw.Draw(img)
    _logo(d, 64, 56, 56)
    _wordmark(d, 134, 102, 54)
    _t(d, (64, 186), _kicker(model), font("Geist-Bold.ttf", 24), TEAL, spacing=4)
    perf = bool(model.get("avg_text"))
    _title(d, model["name"], 214, 640, 100, H - 190 if perf else H - 110, 64)
    if perf:
        _t(d, (64, H - 96), model["avg_text"], font("Geist-Bold.ttf", 76), _avg_color(model), anchor="ls")
        _t(d, (64, H - 52), model.get("avg_label", "average since added"), font("Geist-Medium.ttf", 26), MUTED)
    else:
        _t(d, (64, H - 60), model.get("link_note", "India + US stocks, tracked on buyDips"), font("Geist-Medium.ttf", 26), MUTED)
    _box(d, 760, 56, W - 56, H - 56, 30, WHITE, LINE)
    stocks = model["stocks"]
    fit = 6 if len(stocks) <= 6 else 5  # five rows plus a "+ N more" line when there are more
    ry = _rows(d, stocks, 796, W - 92, 80, 74, fit, 250, 30, 22, 796)
    if len(stocks) > fit:
        _t(d, (796, ry + 30), f"+ {len(stocks) - fit} more", font("Geist-Medium.ttf", 26), MUTED, anchor="lm")
    return img.resize((W, H), Image.LANCZOS)


def _series_chart(d, box, values, tone, width=6):
    """A line chart with a soft fill inside box = (x0, y0, x1, y1), in card pixels."""
    x0, y0, x1, y1 = box
    lo, hi = min(values), max(values)
    span = (hi - lo) or 1.0
    n = len(values)
    pts = [(x0 + (x1 - x0) * i / (n - 1), y1 - (y1 - y0) * (v - lo) / span) for i, v in enumerate(values)]
    color = UP if tone == "up" else DOWN
    fill = "#dcefe3" if tone == "up" else "#f6dcdc"
    d.polygon([(x * S, y * S) for x, y in pts] + [(x1 * S, (y1 + 14) * S), (x0 * S, (y1 + 14) * S)], fill=fill)
    d.line([(x * S, y * S) for x, y in pts], fill=color, width=width * S, joint="curve")
    lx, ly = pts[-1]
    r = 11
    d.ellipse([(lx - r) * S, (ly - r) * S, (lx + r) * S, (ly + r) * S], fill=WHITE, outline=color, width=5 * S)


def _signal_line(model: dict) -> str:
    return "  ·  ".join(model.get("signals", [])[:2])


def _brief_story(m: dict) -> Image.Image:
    W, H = SIZES["story"]
    img = Image.new("RGB", (W * S, H * S), PAPER)
    d = ImageDraw.Draw(img)
    _logo(d, 72, 70, 64)
    _wordmark(d, 152, 120, 62)
    _t(d, (72, 236), "NOTABLE TODAY", font("Geist-Bold.ttf", 28), TEAL, spacing=5)
    f, nm = _name_fit(d, m["name"], "Geist-Bold.ttf", 40, W - 330, 28)
    _t(d, (72, 296), nm, f, INK, anchor="lm")
    _chip(d, W - 72, 275, m["market"])
    end = _title(d, m["headline"], 330, W - 144, 92, 760, 72)
    top = end + 36
    _box(d, 56, top, W - 56, top + 400, 34, WHITE, LINE)
    _t(d, (96, top + 40), "PAST YEAR", font("Geist-Bold.ttf", 24), MUTED, spacing=4)
    if m.get("move"):
        _t(d, (W - 96, top + 52), m["move"], font("Geist-Bold.ttf", 40), UP if m["tone"] == "up" else DOWN, anchor="rm")
    _series_chart(d, (110, top + 110, W - 110, top + 360), m["series"], m["tone"])
    if m.get("signals"):
        f2, sg = _name_fit(d, _signal_line(m), "Geist-Medium.ttf", 30, W - 144, 22)
        _t(d, (72, top + 446), sg, f2, MUTED)
    _t(d, (72, H - 112), "Sources and more at buydips.in", font("Geist-Bold.ttf", 34), INK)
    _t(d, (72, H - 64), "AI-assisted from linked sources. Not investment advice.", font("Geist-Regular.ttf", 26), MUTED)
    return img.resize((W, H), Image.LANCZOS)


def _brief_link(m: dict) -> Image.Image:
    W, H = SIZES["link"]
    img = Image.new("RGB", (W * S, H * S), PAPER)
    d = ImageDraw.Draw(img)
    _logo(d, 64, 56, 56)
    _wordmark(d, 134, 102, 54)
    _t(d, (64, 186), "NOTABLE TODAY", font("Geist-Bold.ttf", 24), TEAL, spacing=4)
    f, nm = _name_fit(d, m["name"], "Geist-Bold.ttf", 34, 600, 24)
    _t(d, (64, 236), nm, f, INK, anchor="lm")
    _title(d, m["headline"], 262, 640, 64, H - 70, 64)
    _box(d, 760, 56, W - 56, H - 56, 30, WHITE, LINE)
    _t(d, (800, 106), "PAST YEAR", font("Geist-Bold.ttf", 22), MUTED, spacing=4)
    if m.get("move"):
        _t(d, (W - 96, 118), m["move"], font("Geist-Bold.ttf", 38), UP if m["tone"] == "up" else DOWN, anchor="rm")
    _series_chart(d, (800, 190, W - 100, H - 130), m["series"], m["tone"], width=5)
    _t(d, (800, H - 92), "Not investment advice", font("Geist-Medium.ttf", 24), MUTED)
    return img.resize((W, H), Image.LANCZOS)


def _chart_png(m: dict, w: int = 1000, h: int = 300) -> Image.Image:
    img = Image.new("RGB", (w * S, h * S), WHITE)
    d = ImageDraw.Draw(img)
    _series_chart(d, (30, 34, w - 40, h - 50), m["series"], m["tone"], width=5)
    return img.resize((w, h), Image.LANCZOS)


_cache: Dict[str, bytes] = {}
_lock = threading.Lock()


def render(model: dict, kind: str = "story") -> bytes:
    """PNG bytes. `model`: name, n, stocks [{name, market}], optionally avg_text and tone."""
    model = {**model, "name": printable(model["name"])}
    key = repr((kind, model["name"], model["n"], tuple((s["name"], s["market"]) for s in model["stocks"]),
                model.get("avg_text"), model.get("tone"), model.get("kicker"), model.get("avg_label"), model.get("cta")))
    with _lock:
        if key in _cache:
            return _cache[key]
    img = _story(model) if kind == "story" else _link(model)
    buf = io.BytesIO()
    img.save(buf, "PNG", optimize=True)
    data = buf.getvalue()
    with _lock:
        if len(_cache) > 256:
            _cache.clear()
        _cache[key] = data
    return data


def _para(d, text: str, name: str, size: int, x: int, y: int, max_w: int, lines: int, fill, lh: float = 1.35) -> int:
    """Wrap sans-serif text into at most `lines` lines (the last one ends in … if cut). Returns the y below the text."""
    f = font(name, size)
    words, rows, cur = text.split(), [], ""
    for w in words:
        trial = (cur + " " + w).strip()
        if d.textlength(trial, font=f) <= max_w * S or not cur:
            cur = trial
        else:
            rows.append(cur)
            cur = w
    rows.append(cur)
    if len(rows) > lines:
        rows = rows[:lines]
        rows[-1] = _ellipsis(d, rows[-1] + " …", f, max_w)
    for i, row in enumerate(rows):
        _t(d, (x, y + i * size * lh), row, f, fill)
    return int(y + len(rows) * size * lh)


def _figures(d, parts, x0: int, x1: int, y: int, h: int, label_size: int, value_size: int) -> None:
    """A row of little boxes, one per period: its label and its percentage."""
    n = max(1, len(parts))
    gap = 18
    w = (x1 - x0 - gap * (n - 1)) / n
    for i, (label, v) in enumerate(parts):
        bx = x0 + i * (w + gap)
        _box(d, bx, y, bx + w, y + h, 22, WHITE, LINE)
        _t(d, (bx + 24, y + 20), label.upper(), font("Geist-Bold.ttf", label_size), MUTED, spacing=2)
        _t(d, (bx + 24, y + h - 20), f"{v:+.1f}%", font("Geist-Bold.ttf", value_size), UP if v >= 0 else DOWN, anchor="ls")


def _mover_story(m: dict) -> Image.Image:
    W, H = SIZES["story"]
    img = Image.new("RGB", (W * S, H * S), PAPER)
    d = ImageDraw.Draw(img)
    tone = UP if m["tone"] == "up" else DOWN
    _logo(d, 72, 60, 60)
    _wordmark(d, 148, 108, 58)
    _t(d, (72, 178), "RISING" if m["tone"] == "up" else "FALLING", font("Geist-Bold.ttf", 26), tone, spacing=5)
    f, nm = _name_fit(d, m["name"], "Geist-Bold.ttf", 40, W - 330, 28)
    _t(d, (72, 246), nm, f, INK, anchor="lm")
    _chip(d, W - 72, 225, m["market"])
    end = _title(d, m["title"], 276, W - 144, 84, 400, 72)
    _t(d, (72, end + 90), m["move_text"], font("Geist-Bold.ttf", 118), tone, anchor="ls")
    _t(d, (72 + d.textlength(m["move_text"], font=font("Geist-Bold.ttf", 118)) / S + 24, end + 90), m["over"], font("Geist-Medium.ttf", 34), MUTED, anchor="ls")
    top = end + 130
    _box(d, 56, top, W - 56, top + 330, 34, WHITE, LINE)
    _t(d, (96, top + 34), m["chart_label"].upper(), font("Geist-Bold.ttf", 22), MUTED, spacing=4)
    _series_chart(d, (110, top + 90, W - 110, top + 290), m["series"], m["tone"])
    fy = top + 352
    _figures(d, m["parts"], 56, W - 56, fy, 104, 20, 44)
    y = fy + 104 + 34
    if m.get("news"):
        y = _para(d, "NEWS: " + m["news"], "Geist-Bold.ttf", 30, 72, y, W - 144, 2, TEAL) + 6
    _para(d, m["story"], "Geist-Regular.ttf", 29, 72, y, W - 144, 4 if not m.get("news") else 3, INK)
    _t(d, (72, H - 100), "More at buydips.in" + (f"  ·  prices as of {m['as_of']}" if m.get("as_of") else ""), font("Geist-Bold.ttf", 30), INK)
    _t(d, (72, H - 54), "For information only, not investment advice.", font("Geist-Regular.ttf", 26), MUTED)
    return img.resize((W, H), Image.LANCZOS)


def _mover_link(m: dict) -> Image.Image:
    W, H = SIZES["link"]
    img = Image.new("RGB", (W * S, H * S), PAPER)
    d = ImageDraw.Draw(img)
    tone = UP if m["tone"] == "up" else DOWN
    _logo(d, 60, 48, 52)
    _wordmark(d, 124, 90, 50)
    _t(d, (60, 156), "RISING" if m["tone"] == "up" else "FALLING", font("Geist-Bold.ttf", 22), tone, spacing=4)
    f, nm = _name_fit(d, m["name"], "Geist-Bold.ttf", 34, 600, 24)
    _t(d, (60, 218), nm, f, INK, anchor="lm")
    end = _title(d, m["title"], 244, 640, 60, 340, 60)
    _t(d, (60, end + 78), m["move_text"], font("Geist-Bold.ttf", 92), tone, anchor="ls")
    _t(d, (60, end + 118), m["over"], font("Geist-Medium.ttf", 28), MUTED)
    _para(d, m.get("news") or m["story"], "Geist-Regular.ttf", 25, 60, H - 150, 640, 3, INK, 1.3)
    _box(d, 740, 48, W - 48, H - 48, 30, WHITE, LINE)
    _t(d, (780, 96), m["chart_label"].upper(), font("Geist-Bold.ttf", 20), MUTED, spacing=3)
    _series_chart(d, (780, 150, W - 90, H - 170), m["series"], m["tone"], width=5)
    _t(d, (780, H - 128), "  ·  ".join(f"{v:+.1f}%" for _, v in m["parts"]), font("Geist-Bold.ttf", 30), tone)
    _t(d, (780, H - 80), "Not investment advice", font("Geist-Medium.ttf", 22), MUTED)
    return img.resize((W, H), Image.LANCZOS)


def render_mover(model: dict, kind: str = "story") -> bytes:
    """PNG for a Movers stock. `model`: name, market, title, move_text, over, tone, parts [(label, pct)], story, news (optional
    headline), series (closes), chart_label, as_of. kind: story, link, chart."""
    key = repr(("mover", kind, model["name"], model["title"], model["move_text"], model["tone"], tuple(model["parts"]), model.get("news"),
                model["story"], round(model["series"][-1], 2), len(model["series"]), model.get("as_of")))
    with _lock:
        if key in _cache:
            return _cache[key]
    clean = lambda t: printable(t.replace("\u20b9", "Rs "), "Geist-Regular.ttf") if t else t   # noqa: E731  (the fonts have no rupee sign: write Rs)
    model = {**model, "name": printable(model["name"], "Geist-Bold.ttf"), "title": printable(model["title"]), "story": clean(model["story"]),
             "news": clean(model.get("news")), "parts": [(clean(a), b) for a, b in model["parts"]]}
    img = {"story": _mover_story, "link": _mover_link, "chart": _chart_png}[kind](model)
    buf = io.BytesIO()
    img.save(buf, "PNG", optimize=True)
    data = buf.getvalue()
    with _lock:
        if len(_cache) > 256:
            _cache.clear()
        _cache[key] = data
    return data


def _pct_text(v) -> str:
    return "n/a" if v is None else "0.0%" if abs(v) < 0.05 else f"{v:+.1f}%"


def _pct_color(v) -> str:
    return MUTED if v is None or abs(v) < 0.05 else UP if v > 0 else DOWN


def _table(d, label, tone, rows, x0, x1, y, row_h, size, by, head, cols):
    """One block of a movers picture: a heading line with the period names, then a row per stock (rank, name, the moves)."""
    words = {"1w": "1 WEEK", "1m": "1 MONTH", "3m": "3 MONTHS"}
    _t(d, (x0, y + head / 2), label, font("Geist-Bold.ttf", 22), UP if tone == "up" else DOWN, anchor="lm", spacing=4)
    for key, cx in cols:
        _t(d, (cx, y + head / 2), words[key], font("Geist-Bold.ttf", 17), INK if key == by else MUTED, anchor="rm")
    y += head
    left = min(cx for _, cx in cols)
    vf = font("Geist-Bold.ttf", size)
    for i, st in enumerate(rows):
        mid = y + row_h / 2
        _t(d, (x0, mid), str(i + 1), font("Geist-Bold.ttf", size - 6), MUTED, anchor="lm")
        for key, cx in cols:
            v = st["p"][key]
            _t(d, (cx, mid), _pct_text(v), vf, _pct_color(v), anchor="rm")
        width = int(left - x0 - 58 - 90 - d.textlength(_pct_text(-88.8), font=vf) / S)
        f, nm = _name_fit(d, st["name"], "Geist-Medium.ttf", size, max(120, width), size - 10)
        _t(d, (x0 + 46, mid), nm, f, INK, anchor="lm")
        if i < len(rows) - 1:
            d.line([(x0 * S, (y + row_h) * S), (x1 * S, (y + row_h) * S)], fill=LINE, width=S)
        y += row_h
    return y


def _list_story(m: dict) -> Image.Image:
    W, H = SIZES["story"]
    img = Image.new("RGB", (W * S, H * S), PAPER)
    d = ImageDraw.Draw(img)
    _logo(d, 72, 60, 60)
    _wordmark(d, 148, 108, 58)
    end = _title(d, m["title"], 170, W - 144, 74, 290, 72)
    _t(d, (72, end + 28), m["sub"], font("Geist-Medium.ttf", 28), MUTED)
    top = end + 66
    _box(d, 56, top, W - 56, H - 150, 30, WHITE, LINE)
    x0, x1 = 96, W - 96
    cols = [("1w", x1 - 300), ("1m", x1 - 150), ("3m", x1)]
    ups, downs = m["ups"][:5], m["downs"][:5]
    row_h = min(76, (H - 150 - top - 70 - 40 - 24) / max(1, len(ups) + len(downs)))
    y = _table(d, "RISING", "up", ups, x0, x1, top + 24, row_h, 30, m["by"], 40, cols) + 22
    _table(d, "FALLING", "down", downs, x0, x1, y, row_h, 30, m["by"], 40, cols)
    _t(d, (72, H - 104), "Full list at buydips.in" + (f"  ·  prices as of {m['as_of']}" if m.get("as_of") else ""), font("Geist-Bold.ttf", 30), INK)
    _t(d, (72, H - 58), "For information only, not investment advice.", font("Geist-Regular.ttf", 26), MUTED)
    return img.resize((W, H), Image.LANCZOS)


def _list_link(m: dict) -> Image.Image:
    W, H = SIZES["link"]
    img = Image.new("RGB", (W * S, H * S), PAPER)
    d = ImageDraw.Draw(img)
    _logo(d, 60, 44, 48)
    _wordmark(d, 118, 84, 46)
    _title(d, m["title"], 150, 430, 54, 440, 60)
    _t(d, (60, H - 96), m["sub"], font("Geist-Medium.ttf", 22), MUTED)
    _t(d, (60, H - 56), "Not investment advice", font("Geist-Medium.ttf", 22), MUTED)
    _box(d, 520, 30, W - 30, H - 30, 28, WHITE, LINE)
    x0, x1 = 556, W - 64
    cols = [(m["by"], x1)]
    y = _table(d, "RISING", "up", m["ups"][:3], x0, x1, 48, 56, 28, m["by"], 38, cols) + 14
    _table(d, "FALLING", "down", m["downs"][:3], x0, x1, y, 56, 28, m["by"], 38, cols)
    return img.resize((W, H), Image.LANCZOS)


def render_list(model: dict, kind: str = "story") -> bytes:
    """PNG of the biggest risers and fallers. `model`: title, sub, by ("1w"/"1m"/"3m"), as_of (optional), ups and downs
    [{name, p: {"1w": pct, "1m": pct, "3m": pct}}]."""
    key = repr(("list", kind, model["title"], model["sub"], model["by"], model.get("as_of"),
                tuple((r["name"], tuple(r["p"].items())) for r in model["ups"] + model["downs"])))
    with _lock:
        if key in _cache:
            return _cache[key]
    clean = lambda rows: [{**r, "name": printable(r["name"], "Geist-Medium.ttf")} for r in rows]   # noqa: E731
    model = {**model, "title": printable(model["title"]), "ups": clean(model["ups"]), "downs": clean(model["downs"])}
    img = {"story": _list_story, "link": _list_link}[kind](model)
    buf = io.BytesIO()
    img.save(buf, "PNG", optimize=True)
    data = buf.getvalue()
    with _lock:
        if len(_cache) > 256:
            _cache.clear()
        _cache[key] = data
    return data


def render_brief(model: dict, kind: str = "story") -> bytes:
    """PNG for a daily brief. `model`: name, market, headline, series (closes), tone, move, signals. kind: story, link, chart."""
    key = repr(("brief", kind, model["name"], model["headline"], model.get("move"), model["tone"], len(model["series"]),
                round(model["series"][-1], 2), tuple(model.get("signals", [])[:2])))
    with _lock:
        if key in _cache:
            return _cache[key]
    model = {**model, "name": printable(model["name"], "Geist-Bold.ttf"), "headline": printable(model["headline"])}
    img = {"story": _brief_story, "link": _brief_link, "chart": _chart_png}[kind](model)
    buf = io.BytesIO()
    img.save(buf, "PNG", optimize=True)
    data = buf.getvalue()
    with _lock:
        if len(_cache) > 256:
            _cache.clear()
        _cache[key] = data
    return data


def _stock_link(m: dict) -> Image.Image:
    """The preview a shared stock link shows: name, price, the year's chart, the moves, and a reason to open the app."""
    W, H = SIZES["link"]
    img = Image.new("RGB", (W * S, H * S), PAPER)
    d = ImageDraw.Draw(img)
    _logo(d, 60, 44, 48)
    _wordmark(d, 120, 84, 46)
    _chip(d, W - 60, 46, m["market"])
    f = _fit(d, m["name"], "Geist-Bold.ttf", 54, 640, 44)
    if d.textlength(m["name"], font=f) <= 640 * S:                                  # one line
        _t(d, (60, 190), m["name"], f, INK, anchor="lm")
        y_sub, y_price, y_day = 236, 316, 362
    else:                                                                           # a long name: two calm lines, the rest moves down a little
        f2, lines = _wrap(d, m["name"], "Geist-Bold.ttf", 44, 640)
        for i, ln in enumerate(lines[:2]):
            _t(d, (60, 168 + i * 46), ln, f2, INK, anchor="lm")
        y_sub, y_price, y_day = 264, 328, 370
    _t(d, (60, y_sub), m["symbol"] + ("  \u00b7  " + m["size"] if m.get("size") else ""), font("Geist-Medium.ttf", 26), MUTED, anchor="lm")
    day = m.get("day")
    tone = UP if (day is None or day >= 0) else DOWN
    _t(d, (60, y_price), m["price"] or "", font("Geist-Bold.ttf", 56), INK, anchor="ls")
    if day is not None:
        _t(d, (60, y_day), f"{day:+.2f}% today" if m.get("live") else f"{day:+.2f}% on the day", font("Geist-Medium.ttf", 30), tone, anchor="ls")
    x = 60
    for label, pct in m["moves"][:4]:                                               # the 1W / 1M / 3M / 1Y chips
        _box(d, x, 398, x + 140, 466, 18, WHITE, LINE)
        _t(d, (x + 70, 420), label, font("Geist-Medium.ttf", 22), MUTED, anchor="mm")
        _t(d, (x + 70, 448), f"{pct:+.1f}%", font("Geist-Bold.ttf", 28), UP if pct >= 0 else DOWN, anchor="mm")
        x += 154
    news = m.get("news") or []
    if news:
        _t(d, (60, 492), m.get("extra_label") or "Latest news", font("Geist-Bold.ttf", 22), MUTED)
        hf = font("Geist-Medium.ttf", 25)
        for i, h in enumerate(news[:2]):
            line = h if d.textlength(h, font=hf) <= 640 * S else _ellipsis(d, h, hf, 640)
            _t(d, (60, 540 + i * 32), "\u2022  " + line, hf, INK, anchor="lm")
    _box(d, 740, 120, W - 48, H - 120, 30, WHITE, LINE)
    _t(d, (780, 168), "The past year" + ("  \u00b7  " + m["read"] if m.get("read") else ""), font("Geist-Bold.ttf", 22), MUTED)
    if len(m["series"]) >= 10:
        _series_chart(d, (780, 210, W - 90, H - 230), m["series"], "up" if m["series"][-1] >= m["series"][0] else "down", width=5)
    _t(d, (780, H - 172), ("Its NAV, day by day" if m.get("market") == "MF" else "Its chart in plain words"), font("Geist-Bold.ttf", 24), TEAL)
    _t(d, (60, H - 14), "buydips.in  \u00b7  Information only, not advice", font("Geist-Medium.ttf", 20), MUTED, anchor="lm")
    return img.resize((W, H), Image.LANCZOS)


def render_stock(model: dict) -> bytes:
    """PNG link preview for a stock page. `model`: name, symbol, market (IN/US), price (text), day (percent or None), live, moves [(label, pct)],
    series (closes), size, read (one plain-word line). Drawn once per distinct content, then served from memory."""
    key = repr(("stock", model["name"], model["symbol"], model["price"], model.get("day"), tuple(model["moves"]), len(model["series"]), model.get("read"), model.get("size"), tuple(model.get("news") or ()), model.get("extra_label")))
    with _lock:
        if key in _cache:
            return _cache[key]
    clean = lambda t: printable(t.replace("\u20b9", "Rs "), "Geist-Medium.ttf") if t else t   # noqa: E731
    model = {**model, "name": printable(model["name"], "Geist-Bold.ttf"), "price": clean(model["price"]), "read": clean(model.get("read")), "size": clean(model.get("size")),
             "news": [clean(h) for h in (model.get("news") or [])[:2]]}
    buf = io.BytesIO()
    _stock_link(model).save(buf, "PNG", optimize=True)
    data = buf.getvalue()
    with _lock:
        if len(_cache) > 256:
            _cache.clear()
        _cache[key] = data
    return data


# ---------------- the SIP calculator's result card (the dark panel, as a picture to share) ----------------
DARK, DARK_PANEL, DARK_LINE, DARK_INK, DARK_MUTED = "#0f2321", "#16302d", "#27443f", "#f4f7f5", "#a9bbb6"
SIP_IN, SIP_GAIN = "#5b6f6b", "#3fbf8f"


def _sip_card(m: dict) -> Image.Image:
    W, H = SIZES["link"]
    img = Image.new("RGB", (W * S, H * S), DARK)
    d = ImageDraw.Draw(img)
    _logo(d, 60, 44, 48)
    fw = font("Geist-Bold.ttf", 44)
    d.text((120 * S, 84 * S), "buy", font=fw, fill=DARK_INK, anchor="ls")
    d.text(((120 + d.textlength("buy", font=fw) / S) * S, 84 * S), "Dips", font=fw, fill=SIP_GAIN, anchor="ls")
    lab = "SIP calculator"
    fc = font("Geist-Bold.ttf", 22)
    cw = d.textlength(lab, font=fc) / S + 30
    _box(d, W - 60 - cw, 48, W - 60, 90, 21, DARK_PANEL, DARK_LINE)
    _t(d, (W - 60 - cw / 2, 69), lab, fc, DARK_INK, anchor="mm")
    f, lines = _wrap(d, m["lead"], "Geist-Medium.ttf", 30, 640)
    for i, ln in enumerate(lines[:2]):
        _t(d, (60, 178 + i * 38), ln, f, DARK_MUTED, anchor="lm")
    top = 178 + 38 * min(len(lines), 2) + 64
    fb = _fit(d, m["big"], "Geist-Bold.ttf", 92, 640, 56)
    _t(d, (60, top + 36), m["big"], fb, DARK_INK, anchor="ls")
    fs, sub = _wrap(d, m["sub"], "Geist-Medium.ttf", 28, 640)
    for i, ln in enumerate(sub[:2]):
        _t(d, (60, top + 88 + i * 36), ln, fs, DARK_MUTED, anchor="lm")
    by = 470                                                          # the split bar: your money against growth, drawn square then rounded
    bar = Image.new("RGB", (640 * S, 20 * S), SIP_GAIN)
    ImageDraw.Draw(bar).rectangle([0, 0, int(640 * S * m["inv_pct"] / 100), 20 * S], fill=SIP_IN)
    mask = Image.new("L", bar.size, 0)
    ImageDraw.Draw(mask).rounded_rectangle([0, 0, bar.size[0] - 1, bar.size[1] - 1], radius=10 * S, fill=255)
    img.paste(bar, (60 * S, by * S), mask)
    lf = font("Geist-Medium.ttf", 22)
    for i, (col, txt) in enumerate(((SIP_IN, f"Your money {m['inv_pct']:.0f}%"), (SIP_GAIN, f"Growth {100 - m['inv_pct']:.0f}%"))):
        x = 60 + i * 230
        d.ellipse([x * S, (by + 44) * S, (x + 16) * S, (by + 60) * S], fill=col)
        _t(d, (x + 26, by + 52), txt, lf, DARK_MUTED, anchor="lm")
    _box(d, 740, 120, W - 48, H - 120, 30, DARK_PANEL, DARK_LINE)
    _t(d, (780, 168), "Year by year", font("Geist-Bold.ttf", 22), DARK_MUTED)
    rows = m["rows"]
    if len(rows) >= 2:
        x0, y0, x1, y1 = 780, 206, W - 90, H - 214
        top_v = max(r[2] for r in rows) or 1.0
        xs = [x0 + (x1 - x0) * i / (len(rows) - 1) for i in range(len(rows))]
        for idx, col in ((2, SIP_GAIN), (1, SIP_IN)):
            pts = [(x, y1 - (y1 - y0) * r[idx] / top_v) for x, r in zip(xs, rows)]
            d.polygon([(x * S, y * S) for x, y in pts] + [(x1 * S, y1 * S), (x0 * S, y1 * S)], fill=col)
        d.line([(x0 * S, y1 * S), (x1 * S, y1 * S)], fill=DARK_LINE, width=2 * S)
        _t(d, (x0, y1 + 28), "Now", lf, DARK_MUTED, anchor="lm")
        _t(d, (x1, y1 + 28), f"{rows[-1][0]} years", lf, DARK_MUTED, anchor="rm")
    _t(d, (780, H - 160), m["note"], font("Geist-Bold.ttf", 24), SIP_GAIN)
    _t(d, (60, H - 18), "buydips.in/sip  \u00b7  An illustration, not a forecast or advice", font("Geist-Medium.ttf", 20), DARK_MUTED, anchor="lm")
    return img.resize((W, H), Image.LANCZOS)


def render_sip(model: dict) -> bytes:
    """PNG of a SIP calculator result. `model`: lead, big, sub (text), inv_pct (share of the pot that is your own money), rows [(year, invested, value)], note."""
    key = repr(("sip", model["lead"], model["big"], model["sub"], round(model["inv_pct"], 1), tuple((r[0], round(r[1]), round(r[2])) for r in model["rows"]), model["note"]))
    with _lock:
        if key in _cache:
            return _cache[key]
    clean = lambda t: printable(t.replace("\u20b9", "Rs "), "Geist-Medium.ttf")   # noqa: E731  (the card fonts have no rupee sign)
    model = {**model, "lead": clean(model["lead"]), "big": clean(model["big"]), "sub": clean(model["sub"]), "note": clean(model["note"])}
    buf = io.BytesIO()
    _sip_card(model).save(buf, "PNG", optimize=True)
    data = buf.getvalue()
    with _lock:
        if len(_cache) > 256:
            _cache.clear()
        _cache[key] = data
    return data


# ---------------------------------------------------------------- the sector scoreboard (every sector's move over a period, as a picture to share)

def _sectors_card(m: dict) -> Image.Image:
    W, H = SIZES["link"]
    img = Image.new("RGB", (W * S, H * S), PAPER)
    d = ImageDraw.Draw(img)
    _logo(d, 60, 40, 48)
    _wordmark(d, 120, 80, 44)
    _t(d, (W - 60, 62), m["market_line"], font("Geist-Medium.ttf", 26), MUTED, anchor="rm")
    _t(d, (60, 150), "Sector scoreboard", font("Geist-Bold.ttf", 46), INK, anchor="lm")
    _t(d, (60, 196), m["sub"], font("Geist-Medium.ttf", 26), MUTED, anchor="lm")
    rows = m["rows"][:11]
    top = 236
    step = min(34, int((H - 40 - top - 40) / max(len(rows), 1)))
    big = max((abs(v) for _, v in rows), default=1.0) or 1.0
    nf, vf = font("Geist-Medium.ttf", 22), font("Geist-Bold.ttf", 22)
    cx, half = 700, 300                                           # the zero line and the longest bar's reach each way
    d.line([(cx * S, (top - 6) * S), (cx * S, (top + step * len(rows)) * S)], fill=LINE, width=2 * S)
    for i, (name, v) in enumerate(rows):
        y = top + i * step + step / 2
        _t(d, (60, y), name if len(name) <= 30 else name[:29] + "…", nf, INK, anchor="lm")
        w = max(11, abs(v) / big * half)
        col = UP if v >= 0 else DOWN
        x0, x1 = (cx, cx + w) if v >= 0 else (cx - w, cx)
        _box(d, x0, y - 9, x1, y + 9, 9, col)
        label = f"{v:+.1f}%"
        if v >= 0:
            _t(d, (x1 + 12, y), label, vf, col, anchor="lm")
        else:
            _t(d, (x0 - 12, y), label, vf, col, anchor="rm")
    _t(d, (60, H - 22), "buydips.in/movers/sectors  ·  Middle move of each sector's stocks. Past moves, not a forecast", font("Geist-Medium.ttf", 19), MUTED, anchor="lm")
    return img.resize((W, H), Image.LANCZOS)


def _mix(a: str, b: str, t: float) -> str:
    """Colour a blended toward colour b by t (0 to 1), as a hex string."""
    ca, cb = [int(a[i:i + 2], 16) for i in (1, 3, 5)], [int(b[i:i + 2], 16) for i in (1, 3, 5)]
    return "#" + "".join(f"{round(x + (y - x) * t):02x}" for x, y in zip(ca, cb))


def _wrap2(text: str, limit: int) -> list:
    """Split a name into at most two lines of about `limit` characters, at spaces."""
    words, lines, cur = text.split(), [], ""
    for w in words:
        if cur and len(cur) + 1 + len(w) > limit and len(lines) < 1:
            lines.append(cur)
            cur = w
        else:
            cur = f"{cur} {w}".strip()
    lines.append(cur if len(cur) <= limit + 4 else cur[:limit + 3] + "…")
    return lines[:2]


def _today_card(m: dict) -> Image.Image:
    W, H = SIZES["link"]
    img = Image.new("RGB", (W * S, H * S), PAPER)
    d = ImageDraw.Draw(img)
    _logo(d, 60, 40, 48)
    _wordmark(d, 120, 80, 44)
    _t(d, (W - 60, 62), m["market_line"], font("Geist-Medium.ttf", 26), MUTED, anchor="rm")
    _t(d, (60, 150), "What's happening today", font("Geist-Bold.ttf", 46), INK, anchor="lm")
    _t(d, (60, 196), m["sub"], font("Geist-Medium.ttf", 26), MUTED, anchor="lm")
    rows = m["rows"][:20]
    cols = 5
    gap, left, top, bottom = 12, 60, 232, H - 56
    n_rows = max(1, -(-len(rows) // cols))
    tw = (W - 2 * left - gap * (cols - 1)) / cols
    th = (bottom - top - gap * (n_rows - 1)) / n_rows
    big = max((abs(v) for _, v, _ in rows), default=1.0) or 1.0
    nf, vf, bf = font("Geist-Medium.ttf", 18), font("Geist-Bold.ttf", 26), font("Geist-Medium.ttf", 16)
    for i, (name, v, news) in enumerate(rows):
        x0, y0 = left + (i % cols) * (tw + gap), top + (i // cols) * (th + gap)
        base = UP if v >= 0 else DOWN
        _box(d, x0, y0, x0 + tw, y0 + th, 14, _mix("#ffffff", base, 0.10 + 0.42 * min(1.0, abs(v) / big)))
        for j, line in enumerate(_wrap2(name, 19)):
            _t(d, (x0 + 14, y0 + 17 + j * 20), line, nf, INK, anchor="lm")
        _t(d, (x0 + 14, y0 + th - 17), f"{v:+.1f}%", vf, base, anchor="lm")
        if news:
            _t(d, (x0 + tw - 14, y0 + th - 17), f"{news} news", bf, INK, anchor="rm")
    _t(d, (60, H - 22), "buydips.in/movers/sectors  ·  Middle move of each sector's stocks at the last close. Past moves, not a forecast", font("Geist-Medium.ttf", 19), MUTED, anchor="lm")
    return img.resize((W, H), Image.LANCZOS)


def render_today(model: dict) -> bytes:
    """PNG of today's sector heat map. `model`: market_line, sub, rows [(sector name, median move percent, headlines)] best first."""
    key = repr(("today", model["market_line"], model["sub"], tuple((n, round(v, 1), c) for n, v, c in model["rows"])))
    with _lock:
        if key in _cache:
            return _cache[key]
    buf = io.BytesIO()
    _today_card(model).save(buf, "PNG", optimize=True)
    data = buf.getvalue()
    with _lock:
        if len(_cache) > 256:
            _cache.clear()
        _cache[key] = data
    return data


def _flows_card(m: dict) -> Image.Image:
    """Two tiles (who bought or sold, how much) with each one's recent daily bars, for the Flows page."""
    W, H = SIZES["link"]
    img = Image.new("RGB", (W * S, H * S), PAPER)
    d = ImageDraw.Draw(img)
    _logo(d, 60, 40, 48)
    _wordmark(d, 120, 80, 44)
    _t(d, (W - 60, 62), m["market_line"], font("Geist-Medium.ttf", 26), MUTED, anchor="rm")
    _t(d, (60, 150), m["title"], font("Geist-Bold.ttf", 46), INK, anchor="lm")
    _t(d, (60, 196), m["sub"], font("Geist-Medium.ttf", 26), MUTED, anchor="lm")
    tiles = m["tiles"][:2]
    tw, gap, top, th = 540, 20, 236, 300
    for i, t in enumerate(tiles):
        x0 = 60 + i * (tw + gap)
        col = UP if t["tone"] == "up" else DOWN
        _box(d, x0, top, x0 + tw, top + th, 22, "#ffffff", outline=LINE)
        _t(d, (x0 + 28, top + 38), t["label"], font("Geist-Medium.ttf", 26), MUTED, anchor="lm")
        _t(d, (x0 + 28, top + 108), t["big"], font("Geist-Bold.ttf", 66), col, anchor="lm")
        _t(d, (x0 + 28, top + 164), t["note"], font("Geist-Bold.ttf", 28), col, anchor="lm")
        _t(d, (x0 + 28, top + 198), t["small"], font("Geist-Medium.ttf", 22), MUTED, anchor="lm")
        vals = t.get("series") or []
        if len(vals) > 1:
            bx0, bx1, by0, by1 = x0 + 28, x0 + tw - 28, top + 222, top + th - 16
            mid, big = (by0 + by1) / 2, max((abs(v) for v in vals), default=1.0) or 1.0
            d.line([(bx0 * S, mid * S), (bx1 * S, mid * S)], fill=LINE, width=S)
            w = (bx1 - bx0) / len(vals)
            for k, v in enumerate(vals):
                h = max(1.5, abs(v) / big * (by1 - by0) / 2)
                xa = bx0 + k * w + w * 0.15
                ya, yb = (mid - h, mid) if v >= 0 else (mid, mid + h)
                d.rectangle([xa * S, ya * S, (xa + w * 0.7) * S, yb * S], fill=UP if v >= 0 else DOWN)
    _t(d, (60, H - 22), m["foot"], font("Geist-Medium.ttf", 19), MUTED, anchor="lm")
    return img.resize((W, H), Image.LANCZOS)


def render_flows(model: dict) -> bytes:
    """PNG of the Flows page. `model`: market_line, title, sub, foot, tiles [{label, big, note, small, tone, series}]."""
    key = repr(("flows", model["market_line"], model["title"], model["sub"], tuple((t["label"], t["big"], t["note"], t["small"], tuple(round(v) for v in t.get("series") or [])) for t in model["tiles"])))
    with _lock:
        if key in _cache:
            return _cache[key]
    buf = io.BytesIO()
    _flows_card(model).save(buf, "PNG", optimize=True)
    data = buf.getvalue()
    with _lock:
        if len(_cache) > 256:
            _cache.clear()
        _cache[key] = data
    return data


def render_sectors(model: dict) -> bytes:
    """PNG of the sector scoreboard. `model`: market_line, sub, rows [(sector name, median move percent)] best first."""
    key = repr(("sectors", model["market_line"], model["sub"], tuple((n, round(v, 1)) for n, v in model["rows"])))
    with _lock:
        if key in _cache:
            return _cache[key]
    buf = io.BytesIO()
    _sectors_card(model).save(buf, "PNG", optimize=True)
    data = buf.getvalue()
    with _lock:
        if len(_cache) > 256:
            _cache.clear()
        _cache[key] = data
    return data
