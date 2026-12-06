"""The website: sign in with an emailed link, pick what to watch, unsubscribe."""

import gzip
import json
import os
import logging
import re
import secrets
import threading
import zlib
from urllib.parse import quote
from typing import List, Optional
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone

from flask import Flask, Response, abort, g, jsonify, redirect, render_template, request, session, url_for

from . import fundstats, briefs, catalog, charts, config, db, live, markets, movers, performance, tech
from . import data
from .data import YahooProvider
from .mailer import send_email

log = logging.getLogger("buyDips.web")
EMAIL_RE = re.compile(r"^[^@\s]{1,64}@[^@\s]+\.[^@\s]{2,}$")

CSP = (
    "default-src 'self'; img-src 'self' data:; style-src 'self'; script-src 'self'; "
    "form-action 'self'; base-uri 'none'; frame-ancestors 'none'"
)


def _background(fn, *args) -> None:
    threading.Thread(target=fn, args=args, daemon=True).start()


def _announce_new_user(email: str) -> None:
    """Tell the site owner someone new has signed in. Never lets a failure affect the new user."""
    if not config.ADMIN_EMAIL:
        return
    try:
        send_email(
            config.ADMIN_EMAIL,
            "buyDips: a new user just joined",
            f"{email} just signed in to buyDips for the first time.\n\n"
            f"People with an account: {db.user_count()}\n\n"
            "See everyone: the users table in Supabase, or run admin_users.py on your Mac.",
        )
    except Exception as exc:  # noqa: BLE001
        log.error("Could not send new-user notice: %s", exc)


_price_pool = ThreadPoolExecutor(2)
_refresh_pool = ThreadPoolExecutor(1)       # refreshes followed stocks' prices behind the Movers page, one batch at a time
_refreshing: set = set()
_refreshing_lock = threading.Lock()


def _fetch_quotes(symbols: list) -> dict:
    """Live prices for newly added stocks in one provider call: {symbol: Quote}. Empty if the provider is slow or down
    (the next sync fills the prices in)."""
    try:
        return _price_pool.submit(YahooProvider().fetch, symbols).result(timeout=8)
    except Exception:  # noqa: BLE001
        return {}


from . import icons  # noqa: E402
from markupsafe import Markup


def _stock_link(symbol: str, name: str, cls: str = "", stretch: bool = False, blank: bool = False):
    """A stock's name as a link to its own page (the whole card when `stretch`), or plain text for anything without a page, like an index."""
    item = catalog.BY_SYMBOL.get(symbol)
    if not item or item["type"] not in catalog.TRADED:
        return Markup('<span class="%s">%s</span>') % (cls, name)
    extra = ' target="_blank" rel="noopener"' if blank else ""
    return Markup('<a class="%s sl%s" href="/stock/%s"%s>%s</a>') % (cls, " sl-card" if stretch else "", symbol, Markup(extra), name)



def _build_catalog_json() -> bytes:
    rows = []
    for i in catalog.ITEMS:
        if i["type"] not in catalog.TRADED:
            continue
        row = {"s": i["symbol"], "n": i["name"], "g": "I" if i["group"] == "India" else "U"}
        if catalog.ALIASES.get(i["symbol"]):
            row["a"] = catalog.ALIASES[i["symbol"]]
        if i["type"] == "etf":
            row["e"] = 1
        row["c"], row["i"] = icons.spec(i["symbol"])   # badge class suffix and letters
        rows.append(row)
    return json.dumps(rows, separators=(",", ":"), ensure_ascii=False).encode("utf-8")


_CATALOG_JSON = _build_catalog_json()
_CATALOG_GZ = gzip.compress(_CATALOG_JSON, 9, mtime=0)       # about a quarter of the size; what a phone downloads
# The Indian companies the watchlist page does not list up front (everything outside the Nifty 50), with their search text.
_FIND_MORE = [(catalog.search_text(i), i) for i in catalog.ITEMS
              if i["type"] in catalog.TRADED and catalog.offered(i) and not catalog.is_listed(i)]
FIND_MORE_LIMIT = 30
_POPULAR = ["RELIANCE.NS", "HDFCBANK.NS", "TCS.NS", "INFY.NS", "AAPL", "MSFT", "NVDA", "GOOGL"]


def _starting_prices(symbols: list) -> dict:
    """The price to measure each new bucket stock from: a recent synced price, else one live look for all the ones
    that lack it, else None (the next sync fills it in). One database read and at most one provider call."""
    cached = db.quotes_for(symbols)
    out, missing = {}, []
    for s in symbols:
        c = cached.get(s)
        if c and db._now() - c["updated_at"] < timedelta(hours=6):
            out[s] = c["price"]
        else:
            missing.append(s)
    if missing:
        got = _fetch_quotes(missing)
        if got:
            db.save_quotes(list(got.values()))
        for s in missing:
            out[s] = got[s].price if s in got else None
    return out


def _synced_text(quotes: dict) -> str:
    stamps = [q["updated_at"] for q in quotes.values()]
    if not stamps:
        return "Prices sync while markets are open"
    when = max(stamps).replace(tzinfo=timezone.utc).astimezone(markets.IST)
    return f"Prices synced {when.strftime('%a %d %b, ')}{markets._clock(when)} IST"


def _alert_groups(user_id: int) -> list:
    """The user's alert history (stocks and funds together) as [{day, rows}], newest first, with times in Indian Standard Time."""
    now = datetime.now(timezone.utc).astimezone(markets.IST)
    entries = []
    for r in db.alerts_for_user(user_id):
        cur = catalog.currency_symbol(r["symbol"])
        entries.append((r["sent_at"], {
            "name": catalog.name_of(r["symbol"]) + (" (fell further)" if r["session"].startswith("f") else ""), "symbol": r["symbol"], "fund": None,
            "drop": None if r["change_pct"] is None else f"\u2212{abs(r['change_pct']):.2f}%",
            "detail": None if r["price"] is None else f"{cur}{r['price']:,.2f} vs {cur}{r['prev_close']:,.2f} close",
            "level": None if r["threshold_pct"] is None else f"{r['threshold_pct']:g}%"}))
    for r in db.fund_alerts_for_user(user_id):
        entries.append((r["sent_at"], {
            "name": r["name"] or f"Fund {r['code']}", "symbol": None, "fund": r["code"],
            "drop": None if r["change_pct"] is None else f"\u2212{abs(r['change_pct']):.2f}%",
            "detail": None if r["nav"] is None else f"NAV \u20b9{r['nav']:,.2f} vs \u20b9{r['prev_nav']:,.2f} previous",
            "level": None if r["threshold_pct"] is None else f"{r['threshold_pct']:g}%"}))
    groups = []
    for sent_at, row in sorted(entries, key=lambda e: e[0], reverse=True)[:100]:
        when = sent_at.replace(tzinfo=timezone.utc).astimezone(markets.IST)
        gap = (now.date() - when.date()).days
        day = "Today" if gap == 0 else "Yesterday" if gap == 1 else when.strftime("%a %d %b")
        row["time"] = markets._clock(when) + " IST"
        if not groups or groups[-1]["day"] != day:
            groups.append({"day": day, "rows": []})
        groups[-1]["rows"].append(row)
    return groups


def create_app() -> Flask:
    if config.SENTRY_DSN:                                    # optional error reports; nothing is sent without a DSN, and no personal data is attached
        try:
            import sentry_sdk
            from sentry_sdk.integrations.logging import LoggingIntegration
            sentry_sdk.init(
                dsn=config.SENTRY_DSN,
                data_collection={                                # collect nothing personal: errors carry the stack trace and page path only
                    "user_info": False,                          # no user id, email or IP address
                    "cookies": {"mode": "off"},
                    "http_headers": {"request": {"mode": "off"}},
                    "http_bodies": [],                           # never form contents (sign-in emails and codes are posted to us)
                    "url_query_params": {"mode": "off"},         # sign-in links can carry tokens in the address
                    "database_query_data": False,
                    "stack_frame_variables": False,              # no local variable values
                },
                traces_sample_rate=0.0,                          # errors only: no performance traces, no profiling
                integrations=[LoggingIntegration(event_level=None)],   # log lines stay as context; only real crashes become issues
                environment="production" if config.BASE_URL.startswith("https://") else "development",
                release=os.getenv("RENDER_GIT_COMMIT") or None,  # Render sets this to the deployed commit
            )
        except Exception:  # noqa: BLE001
            log.warning("error reporting could not start")

    local = config.BASE_URL.startswith("http://127.0.0.1")

    if not local and (config.SECRET_KEY == "dev-only-change-me" or len(config.SECRET_KEY) < 32):
        raise RuntimeError(
            "SECRET_KEY is missing or too short. Set it to the same long random value (32+ characters) "
            "used by the GitHub SECRET_KEY secret."
        )


    app = Flask(__name__)

    app.secret_key = config.SECRET_KEY

    app.config.update(
        PERMANENT_SESSION_LIFETIME=timedelta(days=config.SESSION_DAYS),
        SESSION_COOKIE_HTTPONLY=True,
        SESSION_COOKIE_SAMESITE="Lax",
        SESSION_COOKIE_SECURE=config.BASE_URL.startswith("https://"),
        MAX_CONTENT_LENGTH=64 * 1024,
    )

    db.init_db()

    db.keep_warm()


    # ---------- helpers ----------

    def csrf_token() -> str:
        if "csrf" not in session:
            session["csrf"] = secrets.token_urlsafe(24)
        return session["csrf"]


    def check_csrf() -> None:
        if not secrets.compare_digest(request.form.get("csrf", ""), session.get("csrf", "x")):
            abort(400, "Your session expired. Go back, refresh the page and try again.")


    def current_user():
        uid = session.get("uid")
        if not uid:
            return None
        if "user" not in g:  # one lookup per request, shared by the page and the header badges
            g.user = db.get_user_with_badges(uid)
        return g.user


    def _load(*fns):
        """The signed-in person (with header badges) plus other database reads, all fetched at the same time: (user or None, [results]).
        A page that asked for them one after another would wait a network round trip for each."""
        uid = session.get("uid")
        if not uid:
            return None, []
        res = db.parallel(lambda: db.get_user_with_badges(uid), *fns)
        g.user = res[0]
        return res[0], res[1:]


    def _seen(kind: str) -> None:
        """They are looking at Alerts/Buckets now: clear that badge for this page and the next."""
        u = current_user()
        count = "bell_n" if kind == "alerts" else "flag_n"
        if u and u.get(count):  # nothing new means nothing to record: skip the write
            u[f"{kind}_seen_at"] = db.mark_seen(u["id"], kind)
            u[count] = 0


    @app.context_processor
    def header_badges():
        try:
            u = current_user()
            return {"bell_n": u.get("bell_n", 0), "bucket_n": u.get("flag_n", 0)} if u else {}
        except Exception:  # noqa: BLE001  (a badge must never take a page down)
            return {}


    def safe_user():
        try:
            return current_user()
        except Exception:  # noqa: BLE001  (error pages must render even if the database is down)
            return None


    @app.context_processor
    def _contact_flag():
        return {"contact_on": bool(config.ADMIN_EMAIL or config.CONTACT_EMAIL), "year": datetime.now(timezone.utc).year, "sentry_on": bool(config.SENTRY_DSN)}


    _static_v: dict = {}


    def static(path: str) -> str:
        """A static file's URL with its version on the end. A versioned file is cached by the browser (and Cloudflare) for a year, so a page
        no longer has to ask the server whether every style and script has changed; editing a file changes its version."""
        v = _static_v.get(path)
        if v is None:
            try:
                v = int(os.path.getmtime(os.path.join(app.static_folder, path)))
            except OSError:
                v = 0
            _static_v[path] = v
        return f"/static/{path}?v={v}"


    app.jinja_env.globals.update(
        static=static, csrf_token=csrf_token, contact_email=config.CONTACT_EMAIL,
        base_url=config.BASE_URL, icon=icons.badge, stock_link=_stock_link
    )


    _img_hits: list = []

    _img_ip: dict = {}

    _img_lock = threading.Lock()


    @app.before_request
    def _limit_share_images():
        """Share pictures are drawn on request and need a lot of CPU compared with a page, so one network may fetch 40 a minute and the
        whole site 400. Pictures already drawn are served again from memory and a browser or CDN cache, so real use stays well inside this."""
        p = request.path
        if not p.endswith(".png") or not p.startswith(("/m/", "/b/", "/p/", "/brief/", "/l/", "/stock/", "/fund/", "/sip/", "/movers/sectors/")):
            return None
        now = datetime.now(timezone.utc).timestamp()
        ip = _client_ip()
        with _img_lock:
            _img_hits[:] = [t for t in _img_hits if now - t < 60]
            mine = [t for t in _img_ip.get(ip, []) if now - t < 60]
            if len(mine) >= 40 or len(_img_hits) >= 400:
                return Response("Too many picture requests. Try again in a minute.", status=429, headers={"Retry-After": "60"})
            _img_ip[ip] = mine + [now]
            _img_hits.append(now)
            if len(_img_ip) > 2000:
                for k in [k for k, v in _img_ip.items() if not v or now - v[-1] > 60]:
                    del _img_ip[k]
        return None


    _gz_cache: dict = {}


    @app.after_request
    def compress(resp):
        """Send text (pages, scripts, styles, the stock list) gzipped to browsers that accept it: the stock list alone drops from 334 KB to about 60 KB."""
        if (resp.status_code != 200 or resp.headers.get("Content-Encoding") or "gzip" not in request.headers.get("Accept-Encoding", "")
                or not resp.mimetype.startswith(("text/", "application/json", "application/javascript", "application/manifest+json", "image/svg+xml"))):
            return resp
        resp.direct_passthrough = False
        data = resp.get_data()
        if len(data) < 1024:
            return resp
        key = (request.path, len(data), zlib.crc32(data))
        gz = _gz_cache.get(key)
        if gz is None:
            if len(_gz_cache) > 48:
                _gz_cache.clear()
            gz = _gz_cache[key] = gzip.compress(data, 5, mtime=0)
        resp.set_data(gz)
        resp.headers["Content-Encoding"] = "gzip"
        resp.headers["Content-Length"] = str(len(gz))
        resp.headers.add("Vary", "Accept-Encoding")
        return resp


    @app.after_request
    def cache_static(resp):
        if request.path.startswith("/static/") and resp.status_code == 200:
            resp.headers["Cache-Control"] = "public, max-age=31536000, immutable" if "v" in request.args else "public, max-age=86400"
        return resp


    @app.after_request
    def security_headers(resp):
        if config.BASE_URL.startswith("https://"):
            resp.headers["Strict-Transport-Security"] = "max-age=31536000"
        resp.headers["X-Content-Type-Options"] = "nosniff"
        resp.headers["X-Frame-Options"] = "DENY"
        resp.headers["Referrer-Policy"] = "same-origin"
        resp.headers["Permissions-Policy"] = "camera=(), microphone=(), geolocation=(), payment=(), usb=()"
        resp.headers["Content-Security-Policy"] = CSP
        return resp


    def page(title: str, message: str, status: int = 200, icon: str = None):
        bad = status >= 400
        return render_template(
            "message.html", title=title, message=message, bad=bad,
            icon=icon or ("!" if bad else "✓"), user=safe_user(),
        ), status


    def error_page(code: int, title: str, message: str):
        return render_template("error.html", code=code, title=title, message=message, user=safe_user()), code


    @app.errorhandler(400)
    def bad_request(e):
        return error_page(400, "Something went wrong", getattr(e, "description", "") or "Please go back and try again.")


    @app.errorhandler(404)
    def not_found(e):
        return error_page(404, "Page not found", "That page doesn't exist, or the link is out of date.")


    @app.errorhandler(413)
    def too_large(e):
        return error_page(413, "Request too large", "That request was bigger than we accept.")


    @app.errorhandler(500)
    def server_error(e):
        return error_page(500, "Something broke on our side", "Please try again in a moment.")


    # ---------- routes ----------

    def _home(user_id: int) -> str:
        """Where a signed-in person lands: the Movers dashboard, or the watchlist when they follow nothing yet and need to choose."""
        return url_for("movers_page") if db.followed_symbols(user_id) else url_for("watchlist")


    @app.route("/")
    def index():
        u = safe_user()
        if u:  # signed in: open straight on the app, like an iPhone app would
            return redirect(_home(u["id"]))
        examples = ["Nifty 50", "Nifty Bank", "Nasdaq-100", "Reliance", "TCS", "HDFC Bank", "Infosys", "Apple", "NVIDIA", "Microsoft", "Gold BeES", "Parag Parikh Flexi Cap Fund"]
        return render_template(
            "index.html", user=safe_user(), examples=examples,
        )


    def _client_ip() -> str:
        """The visitor's address as the host's own proxy saw it (a visitor cannot fake that entry). Only used to slow abuse down; the
        site-wide daily caps are the real limit."""
        parts = [p.strip() for p in request.headers.get("X-Forwarded-For", "").split(",") if p.strip()]
        hops = max(1, config.TRUSTED_PROXY_HOPS)
        # Entries a visitor adds themselves come first; each trusted proxy adds one at the end. Count back from the end.
        return (parts[-hops] if len(parts) >= hops else (parts[0] if parts else request.remote_addr or "?"))[:64]


    def _bucket_or_404(user, bucket_id: int) -> dict:
        b = db.get_bucket(user["id"], bucket_id)
        if not b:
            abort(404)
        return b


    def _next_bucket_name(name: str, taken: list) -> str:
        """"Banks" -> "Banks 2" (or the next free number: "Banks 3" if "Banks 2" exists; "Banks 2" -> "Banks 3")."""
        m = re.fullmatch(r"(.*?)\s+(\d{1,2})", name)
        base, n = (m.group(1), int(m.group(2)) + 1) if m else (name, 2)
        low = {t.lower() for t in taken}
        while f"{base} {n}".lower() in low:
            n += 1
        return f"{base[:40 - len(str(n)) - 1]} {n}"


    def _bucket_full(user, b: dict, symbols=(), funds=(), back: str = "", added: int = 0):
        """A bucket that cannot take more: offer one click to start the next one ("Name 2") and put what did not fit there."""
        mine = db.list_buckets(user["id"])
        if len(mine) >= config.MAX_BUCKETS:
            return page("Bucket is full", f"A bucket holds up to {config.MAX_BUCKET_ITEMS} stocks and funds, and you already have {config.MAX_BUCKETS} buckets. Remove something to add more.", 400)
        left = len(symbols) + len(funds)
        resp = app.make_response(render_template("bucket_full.html", user=user, tab="buckets", b=b, symbols=list(symbols), funds=list(funds), left=left, added=added,
                                                 next_name=_next_bucket_name(b["name"], [x["name"] for x in mine]), max_items=config.MAX_BUCKET_ITEMS, back=back))
        resp.status_code = 200 if added else 400                                 # 400: nothing was added; 200: some were, and the rest need the next bucket
        return resp


    def _level(raw) -> float:
        try:
            v = float(raw)
        except (TypeError, ValueError):
            return 3.0
        return v if v in config.START_LEVELS else 3.0


    _why_failed: dict = {}                          # stock -> when it may be tried again after a failed lookup (per server process)

    _why_slot = threading.BoundedSemaphore(1)       # one new piece of research at a time per server process


    def _mover_view(r: dict, day: str, saved: dict, followed: set, sizes: Optional[dict] = None, facts: Optional[dict] = None) -> dict:
        """Everything a Movers card, a share page or a share image needs about one flagged stock."""
        item = catalog.BY_SYMBOL[r["symbol"]]
        b = saved.get(r["symbol"])
        up = r["kind"] == "up"
        u = movers.unit(r)
        parts = [(f"Last {u}", r["w1"])] + ([(f"2 {u}s ago", r["w2"])] if r["tier"] >= 2 else []) + ([(f"3 {u}s ago", r["w3"])] if r["tier"] >= 3 else [])
        path = f"/m/{day}/{r['span']}/{quote(r['symbol'], safe='')}"
        bounce = up and r["dd52"] <= movers.REBOUND_BELOW
        chips = [f"{label} {v:+.1f}%" for label, v in parts]
        if bounce:
            chips.append("Bouncing back after a big fall")
        as_of = datetime.fromisoformat(r["as_of"]).strftime("%d %b") if r.get("as_of") else None
        f = (facts or {}).get(r["symbol"]) or {}
        size = (sizes or {}).get(r["symbol"])
        traded = movers.traded_usd(r["symbol"], r.get("price"), f.get("avg_volume"))
        rk = movers.risk(size, movers.swing_pct(r.get("spark")), traded, f.get("beta")) if (size or traded or f.get("beta")) else None   # no label without a size or a volume
        return {**r, "risk": rk, "sector": f.get("sector"), "earn_text": movers.results_text(f.get("next_earnings")),
                "name": item["name"], "market": "BSE" if r["symbol"].endswith(".BO") else "India" if item["group"] == "India" else "US",
                "title": movers.title(r), "over": f"over {r['tier']} {u}{'' if r['tier'] == 1 else 's'}", "tone": "up" if up else "down",
                "move_text": f"{r['move']:+.1f}%", "parts": parts, "chips": chips, "mine": r["symbol"] in followed, "bounce": bounce,
                "story": movers.story(r, catalog.currency_symbol(r["symbol"])), "as_of_text": as_of,
                "chart": charts.geometry(r.get("spark") or [], 300, 64, 5), "chart_big": charts.geometry(r.get("spark") or [], 320, 130, 8),
                "path": path, "url": f"{config.BASE_URL}{path}",
                "share_title": f"{item['name']}: {movers.title(r).lower()} ({r['move']:+.1f}%)",
                "state": "none" if not b else "ready" if b["worthy"] else "nothing", "brief": b if b and b["worthy"] else None,
                "stretched": bool(r.get("extended")), "severe": bool(r.get("severe")),
                "size": (sizes or {}).get(r["symbol"]), "size_label": movers.SIZE_LABELS.get((sizes or {}).get(r["symbol"]), "")}


    def _refresh_prices(stale: list) -> None:
        """Fetch price history for `stale` stocks and store it. Runs on a background thread so a page never waits on Yahoo."""
        try:
            got = YahooProvider().history(stale)
            db.save_perf({s: performance.snapshot(got[s]) for s in stale if s in got})
        except Exception as exc:  # noqa: BLE001  (Yahoo being unreachable must not matter: pages use what is stored)
            log.warning("movers: could not refresh %d followed stocks: %s", len(stale), exc)
        finally:
            with _refreshing_lock:
                _refreshing.difference_update(stale)


    def _fresh_for(symbols: set, perf: dict) -> tuple:
        """(results, how many have no prices yet, latest price date, symbols covered, refreshing) for the stocks a person follows.
        Whatever is stored is used at once. Stocks whose prices are more than a few hours old are re-fetched in the background (the
        page offers to reload when that is done); only when nothing at all is stored yet (a brand-new list) does the page wait,
        briefly, so a first visit is not empty."""
        syms = sorted(s for s in symbols if s in catalog.BY_SYMBOL)
        if not syms:
            return [], 0, None, set(), False
        stale = db.perf_stale_in(perf, syms, config.MOVERS_FRESH_HOURS)[:config.MOVERS_LIVE_MAX]
        with _refreshing_lock:
            todo = [s for s in stale if s not in _refreshing]
            _refreshing.update(todo)
        future = _refresh_pool.submit(_refresh_prices, todo) if todo else None
        if future is not None and not any((perf.get(s) or {}).get("series") for s in syms):
            try:
                future.result(timeout=config.MOVERS_FIRST_WAIT_SECONDS)
                perf = db.perf_for(syms)
            except Exception:  # noqa: BLE001  (still loading: the page says so and reloads)
                pass
        results, as_of = movers.live_results(perf, syms)
        with _refreshing_lock:
            busy = bool(stale) and any(s in _refreshing for s in stale)
        return results, len([s for s in syms if s not in as_of]), (max(as_of.values()) if as_of else None), set(as_of), busy


    def _news_cards(symbols: set, brief_rows: list) -> List[dict]:
        """The notable news saved for the stocks a person follows in the last week: shown without any AI being run now."""
        since = (datetime.now(timezone.utc).date() - timedelta(days=7)).isoformat()
        found = {}
        for b in brief_rows:                                          # oldest first, so a later day replaces an earlier one
            if b["worthy"] and b["day"] >= since and b["symbol"] in symbols:
                found[b["symbol"]] = b
        cards = []
        for sym, b in found.items():
            if sym not in catalog.BY_SYMBOL:
                continue
            body = b.get("body") or {}
            cards.append({"symbol": sym, "name": catalog.BY_SYMBOL[sym]["name"], "headline": b["headline"], "material": b.get("material", 0),
                          "points": body.get("points", [])[:2], "day": b["day"], "when": datetime.fromisoformat(b["day"]).strftime("%a %d %b"),
                          "path": f"/brief/{b['day']}/{quote(sym, safe='')}", "url": briefs.url(sym, b["day"])})
        return sorted(cards, key=lambda c: (-c["material"], -int(c["day"].replace("-", ""))))[:6]


    def _fund_tiles(mine: dict) -> dict:
        """The headline numbers for the mutual fund tiles on Explore, from the cached rankings (one quick read after the first)."""
        rows = fundstats.load()
        if not rows:
            return {"built": False, "mine": len(mine)}
        top = fundstats.movers(rows, "1m", "equity", "up", 1)
        dipped = fundstats.dips(rows, "equity", n=10**6, floor=-5.0)
        lead = fundstats.leaders(rows, "equity", 1)["top"]
        gaps = fundstats.plan_gaps(rows, 1)
        by_code = {r["code"]: r for r in rows}
        mine_rows = [by_code[c] for c in mine if c in by_code]
        return {"built": True, "top": top[0] if top else None, "dips": len(dipped), "lead": lead[0] if lead else None, "gap": gaps["median"], "gap_n": gaps["count"],
                "mine": len(mine), "mine_down": sum(1 for r in mine_rows if (r["r1d"] or 0) < 0), "mine_up": sum(1 for r in mine_rows if (r["r1d"] or 0) > 0),
                "newest": datetime.fromisoformat(rows[0]["nav_date"]).strftime("%d %b")}


    def _tech_open_view(r: dict, as_of: str, latest: Optional[float] = None) -> dict:
        """What the opened part of a technical row (and a stock page) needs: the clear chart, the plain-word states and the details."""
        word, why = tech.TREND_WORDS[r["trend"]]
        return {**{k: v for k, v in r.items() if k != "closes"}, "d": tech.detail(r, as_of, latest), "word": word, "why": why, "tone": r["trend"],
                "macd_state": "rising" if "rising" in r["macd"] else "falling" if "falling" in r["macd"] else None,
                "rsi_word": {"high": "Stretched up", "low": "Stretched down", "calm": "Calm", None: ""}[r["rsi"]]}

    # ---------- the pages, one module per area (each registers its own routes) ----------
    from types import SimpleNamespace
    from . import routes_account, routes_buckets, routes_discover, routes_funds, routes_movers, routes_sectors, routes_stocks
    c = SimpleNamespace(**{k: v for k, v in locals().items() if not k.startswith("__") and k != "c"})
    for module in (routes_account, routes_buckets, routes_discover, routes_funds, routes_stocks, routes_movers, routes_sectors):
        c.__dict__.update(module.register(app, c) or {})


    @app.route("/favicon.ico")
    def favicon():  # browsers ask for this path blindly, whatever the page's <link> says
        resp = app.send_static_file("icons/icon-192.png")
        resp.headers["Cache-Control"] = "public, max-age=604800"
        return resp


    @app.route("/apple-touch-icon.png")
    @app.route("/apple-touch-icon-precomposed.png")
    def touch_icon():
        resp = app.send_static_file("icons/apple-touch-icon.png")
        resp.headers["Cache-Control"] = "public, max-age=604800"
        return resp


    @app.route("/robots.txt")
    def robots():
        return Response("User-agent: *\nAllow: /$\nAllow: /privacy\nDisallow: /\n", mimetype="text/plain")


    @app.route("/catalog.json")
    def catalog_json():
        """Every stock and ETF a bucket can hold, for instant search in the browser. Public catalog data only, no user
        information, so the browser can cache it for a day and search without asking the server again."""
        packed = "gzip" in request.headers.get("Accept-Encoding", "").lower()
        resp = Response(_CATALOG_GZ if packed else _CATALOG_JSON, mimetype="application/json")
        if packed:
            resp.headers["Content-Encoding"] = "gzip"
        resp.headers["Vary"] = "Accept-Encoding"
        resp.headers["Cache-Control"] = "public, max-age=86400"
        resp.add_etag()
        return resp.make_conditional(request)


    @app.route("/api/quotes")
    def api_quotes():
        """Saved prices for up to a few dozen stocks, for the pages' live-price script. Answers from the shared table; an open market's stale price is
        refreshed in the background for the next call, so no visitor ever waits on Yahoo and the load on Yahoo does not grow with visitors."""
        syms = [x for x in request.args.get("s", "").split(",") if x][:config.LIVE_MAX_SYMBOLS]
        got = live.get(syms)
        out = {sym: {"p": round(v["price"], 2), "c": round(v["chg"], 2), "t": v["t"], "o": int(v["open"]), "a": int(v["age"]), "d": v["session"], "cur": catalog.currency_symbol(sym)}
               for sym, v in got.items()}
        resp = jsonify(out)
        resp.headers["Cache-Control"] = "private, max-age=15"
        return resp


    @app.route("/readyz")
    def readyz():
        """Like /healthz, but also asks the database a question. For an uptime monitor that should notice when the database is unreachable."""
        try:
            ok = db.ping()
        except Exception:  # noqa: BLE001
            ok = False
        r = Response("ok" if ok else "database unavailable", status=200 if ok else 503, mimetype="text/plain")
        r.headers["Cache-Control"] = "no-store"
        return r


    @app.route("/terms")
    def terms():
        return render_template("terms.html", user=current_user(), tab=None)


    @app.route("/healthz")
    def healthz():
        return "ok"

    return app
