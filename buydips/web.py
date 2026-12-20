"""The website: sign in with an emailed link, pick what to watch, unsubscribe."""

import gzip
import json
import os
import logging
import re
import secrets
import threading
import time
import zlib
from urllib.parse import urlencode, quote
from typing import List, Optional
from concurrent.futures import ThreadPoolExecutor
from urllib.parse import parse_qsl
from werkzeug.datastructures import MultiDict
from datetime import datetime, timedelta, timezone

from flask import Flask, Response, abort, g, jsonify, redirect, render_template, request, send_from_directory, session, url_for

from . import algo as algomod, digest, flows, fundstats, newsdesk, results as resultsmod, sectors as sectormod, holdings as holdings_mod, sip as sipmod, funds as funds_mod, briefs, bucketstory, buckets as bucketmath, card, catalog, charts, config, db, emails, importer, links, live, markets, movers, performance, reader, themes, patterns, screener, stockpage, tech, tracker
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
from markupsafe import Markup, escape  # noqa: E402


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
        if not p.endswith(".png") or not p.startswith(("/m/", "/b/", "/p/", "/brief/", "/l/", "/stock/", "/fund/", "/sip/", "/movers/sectors/", "/movers/flows/")):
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

    _msg_hits: dict = {}
    _msg_lock = threading.Lock()

    def _too_many_messages(ip: str) -> bool:
        """At most 5 messages an hour from one network, and 60 a day for the whole site, so the form can't flood the inbox."""
        now = datetime.now(timezone.utc).timestamp()
        with _msg_lock:
            mine = [t for t in _msg_hits.get(ip, []) if now - t < 3600]
            everyone = [t for v in _msg_hits.values() for t in v if now - t < 86400]
            if len(mine) >= 5 or len(everyone) >= 60:
                return True
            _msg_hits[ip] = mine + [now]
            if len(_msg_hits) > 2000:
                for k in [k for k, v in _msg_hits.items() if not v or now - v[-1] > 86400]:
                    del _msg_hits[k]
        return False

    @app.route("/contact", methods=["GET", "POST"])
    def contact():
        """Write to the owner. The visitor's address becomes the reply address, so the owner's own address is never shown."""
        owner = config.ADMIN_EMAIL or config.CONTACT_EMAIL
        if not owner:
            abort(404)
        user = safe_user()
        email = (user or {}).get("email", "")
        if request.method == "GET":
            return render_template("contact.html", user=user, email=email, message="", error=None)
        check_csrf()
        email = db.normalize_email(request.form.get("email", ""))
        text = request.form.get("message", "").strip()
        if request.form.get("website"):                                   # a hidden box only a robot fills in: pretend it worked
            return page("Thank you", "Your message is on its way. We'll reply by email.")
        error = None
        if not EMAIL_RE.match(email) or len(email) > 254:
            error = "Please enter an email address we can reply to."
        elif len(text) < 10:
            error = "Please write a little more, so we can help."
        elif len(text) > 2000:
            error = "That's a bit long. Please keep it under 2,000 characters."
        if error:
            return render_template("contact.html", user=user, email=email, message=text, error=error), 400
        if _too_many_messages(_client_ip()):
            return page("Too many messages", "Several messages have been sent from your network. Please try again later.", 429)
        ok = send_email(owner, f"buyDips message from {email}",
                        f"From: {email}\nSigned in: {'yes' if user else 'no'}\n\n{text}\n\n(Reply to this email to answer them.)", reply_to=email)
        if not ok:
            return render_template("contact.html", user=user, email=email, message=text,
                                   error="We couldn't send that just now. Please try again in a few minutes."), 503
        return page("Thank you", "Your message is on its way. We'll reply by email.")

    @app.route("/privacy")
    def privacy():
        return render_template("privacy.html", user=safe_user())

    _login_hits: dict = {}
    _login_lock = threading.Lock()

    def _client_ip() -> str:
        """The visitor's address as the host's own proxy saw it (a visitor cannot fake that entry). Only used to slow abuse down; the
        site-wide daily caps are the real limit."""
        parts = [p.strip() for p in request.headers.get("X-Forwarded-For", "").split(",") if p.strip()]
        hops = max(1, config.TRUSTED_PROXY_HOPS)
        # Entries a visitor adds themselves come first; each trusted proxy adds one at the end. Count back from the end.
        return (parts[-hops] if len(parts) >= hops else (parts[0] if parts else request.remote_addr or "?"))[:64]

    def _login_rate_limited(ip: str) -> bool:
        """True when `ip` has already asked for LOGIN_PER_IP_HOURLY sign-in emails in the last hour; otherwise counts this one."""
        now = datetime.now(timezone.utc).timestamp()
        with _login_lock:
            hits = [t for t in _login_hits.get(ip, []) if now - t < 3600]
            if len(hits) >= config.LOGIN_PER_IP_HOURLY:
                _login_hits[ip] = hits
                return True
            _login_hits[ip] = hits + [now]
            if len(_login_hits) > 5000:                       # keep the table small: drop addresses with nothing recent
                for k in [k for k, v in _login_hits.items() if not v or now - v[-1] > 3600]:
                    del _login_hits[k]
        return False

    @app.route("/login", methods=["POST"])
    def login():
        check_csrf()
        email = db.normalize_email(request.form.get("email", ""))
        if not EMAIL_RE.match(email) or len(email) > 254:
            return page("Check your email address", "That doesn't look like a valid email address.", 400)

        # Same response whether or not the address is known, and at most one link per minute.
        wait = db.seconds_since_login_link(email)
        if wait is None or wait >= config.LOGIN_LINK_COOLDOWN_SECONDS:
            # Two guards so the sign-in box can't be used to burn the email allowance or to mail strangers: one network can ask
            # for only so many emails an hour, and only so many never-seen addresses are emailed per day for the whole site.
            if _login_rate_limited(_client_ip()):
                return page("Too many tries", "Several sign-in emails have been requested from your network. Please try again in an hour.", 429)
            if not db.is_returning_user(email) and db.new_login_emails_since(24) >= config.LOGIN_NEW_DAILY:
                return page("We're very busy", "A lot of people are signing up today. Please try again in a few hours. People who already have "
                            "an account can still sign in.", 429)
            db.get_or_create_user(email)
            code = db.create_login_code(email, config.LOGIN_LINK_MINUTES)
            pin = db.create_login_pin(email, config.LOGIN_LINK_MINUTES)
            subject, text, html = emails.signin(links.login_url(code), config.LOGIN_LINK_MINUTES, pin)
            sent = send_email(email, subject, text, html=html)
            if not sent:
                return page("Couldn't send the email",
                            "Something went wrong on our side while sending your sign-in link. "
                            "Please try again in a few minutes.", 503)
            db.mark_login_link_sent(email)
        return render_template("checkinbox.html", email=email, minutes=config.LOGIN_LINK_MINUTES, error=False, user=safe_user())

    @app.route("/login/code", methods=["POST"])
    def login_with_code():
        """Sign in with the 6-digit code from the email (for when the link is opened on a different device)."""
        check_csrf()
        email = db.normalize_email(request.form.get("email", ""))
        pin = re.sub(r"[^0-9]", "", request.form.get("pin", "")[:40])      # spaces, hyphens and odd copied characters are fine
        if not EMAIL_RE.match(email) or len(email) > 254:
            return page("Check your email address", "That doesn't look like a valid email address.", 400)
        result = db.pin_result(email, pin, config.LOGIN_PIN_TRIES) if len(pin) == 6 else "malformed"
        if result != "ok":
            log.info("sign-in code not accepted: %s", result)      # the reason only, never the code or the address
            # one message for every failure: wrong, expired, used up, or an address that has no code
            return render_template("checkinbox.html", email=email, minutes=config.LOGIN_LINK_MINUTES, error=True, user=safe_user()), 400
        return _finish_signin(email)

    def _finish_signin(email: str):
        db.clear_login_credentials(email)
        user = db.get_or_create_user(email)
        if db.mark_first_signin(user["id"]):
            _background(_announce_new_user, email)
        session.clear()
        session.permanent = True                    # stay signed in (config.SESSION_DAYS) instead of ending when the browser closes
        session["uid"] = user["id"]
        return redirect(_home(user["id"]))

    @app.route("/signin/<code>", methods=["GET", "POST"])
    @app.route("/go/<code>", methods=["GET", "POST"])  # earlier short-link format; kept so links already emailed still work
    def signin(code):
        """Opening the link only shows a Continue button; tapping it signs in and uses the link up. That way an email
        program that pre-opens links to scan them cannot use up the link before the person taps it."""
        if request.method == "GET":
            if not db.email_for_login_code(code):
                return page("Link expired", "That sign-in link is invalid or has expired. Request a new one.", 400)
            return render_template("continue.html", code=code, user=safe_user())
        check_csrf()
        email = db.consume_login_code(code)
        if not email:
            return page("Link expired", "That sign-in link is invalid, already used or has expired. Request a new one.", 400)
        return _finish_signin(email)

    @app.route("/auth/<token>")
    def legacy_auth(token):  # long-format links from before 22 Nov 2026; they expire in 15 minutes anyway
        return page("Link expired", "That sign-in link is out of date. Request a new one.", 400)

    @app.route("/watchlist", methods=["GET", "POST"])
    def watchlist():
        if request.method == "GET":
            uid = session.get("uid")
            user, rest = _load(lambda: db.get_subscriptions(uid), lambda: db.fund_subs_view(uid)) if uid else (None, [])
            preloaded_subs = rest[0] if rest else None
            fund_rows = [{**r, "day": funds_mod.day_change(funds_mod.unpack(r["series"])), "nav_on": datetime.fromisoformat(r["nav_date"]).strftime("%d %b")} for r in (rest[1] if rest else [])]
        else:
            user, preloaded_subs, fund_rows = current_user(), None, []
        if not user:
            return redirect(url_for("index"))

        if request.method == "POST":
            check_csrf()
            chosen, errors = {}, []
            following = db.get_subscriptions(user["id"])
            for symbol in request.form.getlist("sym"):
                item = catalog.BY_SYMBOL.get(symbol)
                if not item or (not catalog.offered(item) and symbol not in following):
                    continue   # unknown, or no longer offered to new followers
                raw = request.form.get(f"th_{symbol}", "")
                try:
                    pct = float(raw)
                except ValueError:
                    pct = catalog.default_threshold(symbol)
                if not catalog.MIN_THRESHOLD <= pct <= catalog.MAX_THRESHOLD:
                    errors.append(f"{catalog.name_of(symbol)}: choose between {catalog.MIN_THRESHOLD:g}% and "
                                  f"{catalog.MAX_THRESHOLD:g}%.")
                    continue
                chosen[symbol] = round(pct, 2)
            if len(chosen) > config.MAX_WATCHLIST_ITEMS:
                errors.append(f"You can watch up to {config.MAX_WATCHLIST_ITEMS} items.")
            if errors:
                return page("Couldn't save", " ".join(errors), 400)
            db.set_subscriptions(user["id"], chosen)
            if chosen and not following:                      # their first list: show them straight away how those stocks are doing
                return redirect(url_for("movers_page", welcome=1))
            return redirect(url_for("watchlist", saved=1))

        subs = preloaded_subs if preloaded_subs is not None else db.get_subscriptions(user["id"])
        start = request.args.get("start") if request.args.get("start") in ("india", "us", "metals", "indexes") else None
        try:
            lvl = float(request.args.get("lvl", ""))
        except ValueError:
            lvl = None
        lvl = lvl if lvl in config.START_LEVELS else None
        first_run = not subs and not fund_rows and start is None and not request.args.get("saved")   # a brand-new, empty watchlist
        return render_template(
            "watchlist.html", fund_rows=fund_rows, first_run=first_run, start=start or "india", lvl=lvl, levels=config.START_LEVELS, user=user, tab="watchlist", sections=catalog.grouped(keep=subs), totals=catalog.tab_totals(), subs=subs,
            default_threshold=catalog.default_threshold, saved=bool(request.args.get("saved")),
            limit=config.MAX_WATCHLIST_ITEMS, active=user["active"],
            mkts=[markets.market_status(m, datetime.now(timezone.utc)) for m in ("India", "US")],
        )

    @app.route("/watchlist/search")
    def watchlist_search():
        """Rows for the Indian companies the watchlist page does not list up front, matching what was typed, so any of
        the thousands on the NSE can be found without sending them all to every phone. JSON: {html, more}."""
        user = current_user()
        if not user:
            return Response("{}", status=401, mimetype="application/json")
        q = " ".join(request.args.get("q", "").lower().split())[:40]
        hits = [i for text, i in _FIND_MORE if q in text] if len(q) >= 2 else []
        hits.sort(key=lambda i: (not i["name"].lower().startswith(q), i["name"].lower()))
        try:
            lvl = float(request.args.get("lvl", ""))
        except ValueError:
            lvl = None
        shown = [{**i, "search": catalog.search_text(i)} for i in hits[:FIND_MORE_LIMIT]]
        html = render_template("_wl_rows.html", rows=shown, subs=db.get_subscriptions(user["id"]),
                               lvl=lvl if lvl in config.START_LEVELS else None, default_threshold=catalog.default_threshold)
        resp = Response(json.dumps({"html": html, "more": max(0, len(hits) - FIND_MORE_LIMIT)}), mimetype="application/json")
        resp.headers["Cache-Control"] = "no-store"
        return resp

    # ---------- buckets ----------

    def _clean_name(raw: str) -> str:
        return " ".join(raw.split())[:40]

    def _owns(b: dict) -> bool:
        u = current_user()
        return bool(u and u["id"] == b["user_id"])

    def _bucket_or_404(user, bucket_id: int) -> dict:
        b = db.get_bucket(user["id"], bucket_id)
        if not b:
            abort(404)
        return b

    @app.route("/buckets", methods=["GET", "POST"])
    def buckets_tab():
        if request.method == "GET":                       # a person, their buckets, the stocks in them and the prices: all at once
            uid = session.get("uid")
            user, rest = _load(lambda: db.list_buckets(uid), lambda: db.bucket_items_for_user(uid), lambda: db.quotes_for_buckets(uid), lambda: db.bucket_funds_for_user(uid)) if uid else (None, [])
            rows_items_quotes = tuple(rest)
        else:
            user = current_user()
        if not user:
            return redirect(url_for("index"))
        if request.method == "POST":
            check_csrf()
            name = _clean_name(request.form.get("name", ""))
            if not name:
                return page("Name your bucket", "Give the bucket a name, like \u201cBanks\u201d or \u201cUS tech\u201d.", 400)
            new_id = db.create_bucket(user["id"], name, limit=config.MAX_BUCKETS)
            if new_id is None:
                return page("Too many buckets", f"You can have up to {config.MAX_BUCKETS} buckets.", 400)
            return redirect(url_for("bucket_page", bucket_id=new_id))
        _seen("buckets")
        rows, by_bucket, quotes, funds_by = rows_items_quotes
        cards = [{**b, **bucketmath.with_funds(bucketmath.view(by_bucket.get(b["id"], []), quotes), bucketmath.fund_rows(funds_by.get(b["id"], [])))} for b in rows]
        return render_template("buckets.html", user=user, tab="buckets", cards=cards,
                               flag_pct=f"{config.BUCKET_FLAG_PCT:g}", limit=config.MAX_BUCKETS)

    @app.route("/buckets/<int:bucket_id>")
    def bucket_page(bucket_id):
        uid = session.get("uid")
        if not uid or not 0 < bucket_id < 2**31:
            user, rest = (current_user(), [None, {}, {}, {}, [], {}]) if uid else (None, [])
        else:
            since7 = (datetime.now(timezone.utc).date() - timedelta(days=7)).isoformat()
            user, rest = _load(lambda: db.get_bucket(uid, bucket_id), lambda: db.bucket_items_for([bucket_id]), lambda: db.quotes_for_buckets(uid, bucket_id),
                               lambda: db.perf_for_bucket(bucket_id), lambda: db.briefs_since(since7),
                               lambda: db.bucket_funds_for([bucket_id]))      # all at once: each is a round trip to a far database
        if not user:
            return redirect(url_for("index"))
        b, by_bucket, quotes, bucket_perf, brief_rows, funds_by = rest
        if not b:
            abort(404)
        _seen("buckets")
        items = by_bucket.get(b["id"], [])
        fund_items = funds_by.get(b["id"], []) if funds_by else []
        q = " ".join(request.args.get("q", "").lower().split())[:40]
        have = {i["symbol"] for i in items}
        results = []
        if q:
            results = [i for i in catalog.ITEMS if i["type"] in catalog.TRADED and i["symbol"] not in have
                       and q in catalog.search_text(i)][:12]
        popular = [catalog.BY_SYMBOL[x] for x in _POPULAR if x in catalog.BY_SYMBOL and x not in have] if not items and not q else []
        view = bucketmath.with_funds(bucketmath.view(items, quotes), bucketmath.fund_rows(fund_items))
        story = _bucket_story(b, items, view, request.args.get("view"), request.args.get("x"), bucket_perf, brief_rows, fund_items)
        return render_template("bucket.html", user=user, tab="buckets", b=b, popular=popular, read_ai=reader.ai_ready(), have_symbols=" ".join(sorted(have)), v=view, story=story,
                               synced=_synced_text(quotes), q=q, results=results, flag_pct=f"{config.BUCKET_FLAG_PCT:g}",
                               full=len(items) + len(fund_items) >= config.MAX_BUCKET_ITEMS, max_items=config.MAX_BUCKET_ITEMS,
                               changed=request.args.get("changed"), n_added=request.args.get("n", type=int), skipped=request.args.get("skipped", type=int),
                               watch_limit=config.MAX_WATCHLIST_ITEMS,
                               share_url=f"{config.BASE_URL}/b/{b['share_token']}" if b.get("share_token") else None)

    def _bucket_story(b: dict, items: list, view: dict, mode_arg, amount_arg, perf: dict, brief_rows: list, fund_items: Optional[list] = None) -> dict:
        """The bucket's own history for its page: created date, the chart, a small line per stock, "if you had put in X" and the saved news. Built
        from stored daily closes and quotes only, so opening the page never waits on a data provider."""
        syms = [i["symbol"] for i in items]
        by_sym = {i["symbol"]: i for i in items}
        series = {s: bucketstory.series_of(perf.get(s)) for s in syms}
        since = {s: bucketstory.path_since(series[s], by_sym[s]["added_at"]) for s in syms}
        for f in fund_items or []:                                                      # funds count like stocks: their NAV path from the day they were added
            fs = bucketstory.series_of_fund(f["series"])
            series["MF:" + f["code"]] = fs
            since["MF:" + f["code"]] = bucketstory.path_since(fs, f["added_at"])
        avg_since = bucketstory.average(since)
        mode = mode_arg if mode_arg in ("since", "3m") else ("since" if len(avg_since) >= bucketstory.MIN_POINTS else "3m")
        paths = since if mode == "since" else {s: bucketstory.path_window(series[s]) for s in series}
        points = avg_since if mode == "since" else bucketstory.average(paths)
        for r in view["rows"]:
            vals = [p for _, p in paths.get(r["symbol"], [])]
            r["spark"] = charts.geometry(vals, 72, 26, 3) if len(vals) >= bucketstory.MIN_POINTS else None
        try:
            amount = float(amount_arg) if amount_arg else 10000.0
        except ValueError:
            amount = 10000.0
        amount = min(max(amount, 100.0), 1e9)
        for r in view.get("fund_rows", []):
            vals = [p for _, p in paths.get("MF:" + r["code"], [])]
            r["spark"] = charts.geometry(vals, 72, 26, 3) if len(vals) >= bucketstory.MIN_POINTS else None
        return {"created": bucketstory.age_text(b["created_at"]), "mode": mode, "chart": bucketstory.chart(points) if points else None,
                "since_ok": len(avg_since) >= bucketstory.MIN_POINTS, "amount": int(amount) if amount == int(amount) else amount,
                "invest": bucketstory.invested(amount, [r["pct"] for r in view["rows"]] + [r["pct"] for r in view.get("fund_rows", [])]), "news": _news_cards(set(syms), brief_rows)}

    def _sync_bucket_watch(user, bucket_id: int) -> dict:
        """Make every stock in the bucket also a watchlist stock (dip alerts), at the usual alert level for that stock."""
        items = db.bucket_items_for([bucket_id])[bucket_id]
        syms = [i["symbol"] for i in items if i["symbol"] in catalog.BY_SYMBOL]
        return db.watch_missing(user["id"], syms, catalog.default_threshold, config.MAX_WATCHLIST_ITEMS)

    @app.route("/buckets/<int:bucket_id>/watch", methods=["POST"])
    def bucket_watch(bucket_id):
        user = current_user()
        if not user:
            return redirect(url_for("index"))
        check_csrf()
        b = _bucket_or_404(user, bucket_id)
        on = request.form.get("on") == "1"
        db.set_also_watch(b["id"], on)
        if not on:
            return redirect(url_for("bucket_page", bucket_id=b["id"], changed="watch_off"))
        res = _sync_bucket_watch(user, b["id"])
        return redirect(url_for("bucket_page", bucket_id=b["id"], changed="watch_on", n=len(res["added"]), skipped=len(res["full"]) or None))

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

    @app.route("/buckets/<int:bucket_id>/overflow", methods=["POST"])
    def bucket_overflow(bucket_id):
        """Start the next bucket ("Name 2") from a full one and add what did not fit."""
        user = current_user()
        if not user:
            return redirect(url_for("index"))
        check_csrf()
        b = _bucket_or_404(user, bucket_id)
        symbols = [x for x in dict.fromkeys(request.form.getlist("symbol")) if (catalog.BY_SYMBOL.get(x) or {}).get("type") in catalog.TRADED][:config.MAX_BUCKET_ITEMS]
        codes = [c for c in dict.fromkeys(request.form.getlist("fund")) if c.isdigit() and db.fund_get(c)][:config.MAX_BUCKET_ITEMS - len(symbols)]
        if not symbols and not codes:
            return page("Nothing to add", "There was nothing to move to a new bucket.", 400)
        name = _next_bucket_name(b["name"], [x["name"] for x in db.list_buckets(user["id"])])
        new_id = db.create_bucket(user["id"], name, limit=config.MAX_BUCKETS)
        if new_id is None:
            return page("Too many buckets", f"You can have up to {config.MAX_BUCKETS} buckets.", 400)
        if symbols:
            prices = _starting_prices(symbols)
            db.add_bucket_items(new_id, [(x, prices[x]) for x in symbols], limit=config.MAX_BUCKET_ITEMS)
        for c in codes:
            db.add_bucket_fund(new_id, c)
        if b.get("also_watch"):
            db.set_also_watch(new_id, True)
            if symbols:
                _sync_bucket_watch(user, new_id)
        back = request.form.get("back", "")
        if re.fullmatch(r"/(stock/[A-Za-z0-9.&_-]{1,40}|fund/\d{1,12})", back):
            return redirect(back + "?saved=bucket")
        return redirect(url_for("bucket_page", bucket_id=new_id))

    @app.route("/buckets/<int:bucket_id>/add", methods=["POST"])
    def bucket_add(bucket_id):
        user = current_user()
        if not user:
            return redirect(url_for("index"))
        check_csrf()
        b = _bucket_or_404(user, bucket_id)
        wanted = list(dict.fromkeys(request.form.getlist("symbol")))[:config.MAX_BUCKET_ITEMS]   # in order, no repeats
        if not wanted or any((catalog.BY_SYMBOL.get(s) or {}).get("type") not in catalog.TRADED for s in wanted):
            return page("Couldn't add that", "That stock isn't available.", 400)
        have = {i["symbol"] for i in db.bucket_items_for([b["id"]])[b["id"]]}
        new = [s for s in wanted if s not in have]
        if not new:  # all already there: nothing to do, and no price lookup
            return redirect(url_for("bucket_page", bucket_id=b["id"]))
        back = request.form.get("back", "")
        if len(have) >= config.MAX_BUCKET_ITEMS:  # cheap early exit; the insert below re-checks atomically
            return _bucket_full(user, b, symbols=new, back=back)
        prices = _starting_prices(new)
        outcome = db.add_bucket_items(b["id"], [(s, prices[s]) for s in new], limit=config.MAX_BUCKET_ITEMS)
        added = sum(v == "added" for v in outcome.values())
        if b.get("also_watch") and added:
            _sync_bucket_watch(user, b["id"])
        if "full" in outcome.values():                                         # some (or all) did not fit: offer the next bucket for those
            return _bucket_full(user, b, symbols=[x for x, v in outcome.items() if v == "full"], back=back, added=added)
        partial = False
        if added and re.fullmatch(r"/stock/[A-Za-z0-9.&_-]{1,40}", back):                       # added from a stock page: stay on it
            return redirect(back + "?saved=bucket")
        return redirect(url_for("bucket_page", bucket_id=b["id"], n=added if added > 1 else None,
                                changed=("partial" if partial else "added") if added else None))

    @app.route("/buckets/<int:bucket_id>/find")
    def bucket_find(bucket_id):
        """Find stocks by what their chart has done (MACD, RSI, averages, 52-week range) and company size, tick the ones to add. The numbers
        are worked out each night for every stock we track; this page only reads them. Adding goes through the ordinary add route."""
        user = current_user()
        if not user:
            return redirect(url_for("index"))
        b = _bucket_or_404(user, bucket_id)
        picked = screener.parse(request.args)
        market = request.args.get("market") if request.args.get("market") in ("India", "US") else None
        bounds = {"mega": (config.CAP_MEGA_USD, None), "large": (config.CAP_LARGE_USD, config.CAP_MEGA_USD),
                  "mid": (config.CAP_MID_USD, config.CAP_LARGE_USD), "small": (None, config.CAP_MID_USD)}
        size = request.args.get("size") if request.args.get("size") in bounds else "any"
        have = {i["symbol"] for i in db.bucket_items_for([b["id"]])[b["id"]]}
        total, sized = db.screen_counts()
        found = rows = None
        if picked and total:
            found = db.screen_find(screener.conditions(picked, db.screen), market, bounds.get(size))
            rows = []
            for r in found["rows"]:
                item = catalog.BY_SYMBOL.get(r["symbol"])
                if item:
                    sz = movers.size_of(r["cap_usd"]) if r.get("cap_usd") else None
                    rows.append({"symbol": r["symbol"], "name": item["name"], "market": item["group"], "size": sz,
                                 "size_label": movers.SIZE_LABELS.get(sz, ""), "line": screener.facts_line(r), "have": r["symbol"] in have})
        return render_template("bucket_find.html", user=user, tab="buckets", b=b, groups=screener.GROUPS, criteria=screener.CRITERIA, sel=dict(picked),
                               picked=bool(picked), market=market or "all", size=size, rows=rows, found=found, total=total, sized=sized,
                               room=max(0, config.MAX_BUCKET_ITEMS - len(have)), max_items=config.MAX_BUCKET_ITEMS, max_picked=screener.MAX_PICKED)

    @app.route("/buckets/<int:bucket_id>/import", methods=["GET", "POST"])
    def bucket_import(bucket_id):
        """Find the stocks in an uploaded photo, screenshot or document and show them to tick before anything is added.
        Nothing is stored: the preview carries the symbols, and 'Add' goes through the ordinary add route."""
        user = current_user()
        if not user:
            return redirect(url_for("index"))
        b = _bucket_or_404(user, bucket_id)
        if request.method == "GET":
            return redirect(url_for("bucket_page", bucket_id=b["id"]))
        request.max_content_length = reader.MAX_UPLOAD + 200_000      # this route alone accepts a file (the site default is 64 KB)
        check_csrf()
        upload = request.files.get("file")
        if not upload or not upload.filename:
            return page("Choose a file", "Pick a photo, screenshot or document that shows your stocks.", 400)
        data = upload.read(reader.MAX_UPLOAD + 1)

        def claim():
            outcome = db.claim_read(user["id"], config.READ_PER_USER_DAILY, config.READ_DAILY_BUDGET)
            if outcome == "user":
                raise reader.ReadError(f"You've used today's {config.READ_PER_USER_DAILY} photo reads. Documents still work, "
                                       "or search for the stock instead. Your reads reset at midnight UTC (5:30 AM IST).")
            if outcome == "site":
                raise reader.ReadError("Photo reading is very busy today. Try again tomorrow, or search for the stock instead.")

        try:
            result = reader.read_upload(upload.filename, data, claim=claim, refund=lambda: db.refund_read(user["id"]))
        except reader.ReadError as exc:
            return page("We couldn't read that", str(exc), 400)
        log.info("bucket import: via=%s found=%d unknown=%d", result.via, len(result.found),
                 len(result.unknown) + len(result.suggestions) + len(result.unpriced))
        have = {i["symbol"] for i in db.bucket_items_for([b["id"]])[b["id"]]}
        new = [i for i in result.found if i["symbol"] not in have]
        room = max(0, config.MAX_BUCKET_ITEMS - len(have))
        return render_template("bucket_import.html", user=user, tab="buckets", b=b, new=new, already=[i for i in result.found if i["symbol"] in have],
                               unknown=result.unknown, suggestions=result.suggestions, unpriced=result.unpriced, room=room, checked={i["symbol"] for i in new[:room]}, via=result.via,
                               max_items=config.MAX_BUCKET_ITEMS, found=len(result.found))

    @app.route("/buckets/<int:bucket_id>/remove", methods=["POST"])
    def bucket_remove(bucket_id):
        user = current_user()
        if not user:
            return redirect(url_for("index"))
        check_csrf()
        b = _bucket_or_404(user, bucket_id)
        db.remove_bucket_item(b["id"], request.form.get("symbol", ""))
        return redirect(url_for("bucket_page", bucket_id=b["id"], changed="removed"))

    @app.route("/buckets/<int:bucket_id>/rename", methods=["POST"])
    def bucket_rename(bucket_id):
        user = current_user()
        if not user:
            return redirect(url_for("index"))
        check_csrf()
        b = _bucket_or_404(user, bucket_id)
        name = _clean_name(request.form.get("name", ""))
        if not name:
            return page("Name your bucket", "A bucket needs a name.", 400)
        db.rename_bucket(b["id"], name)
        return redirect(url_for("bucket_page", bucket_id=b["id"], changed="renamed"))

    @app.route("/buckets/<int:bucket_id>/share", methods=["POST"])
    def bucket_share(bucket_id):
        user = current_user()
        if not user:
            return redirect(url_for("index"))
        check_csrf()
        b = _bucket_or_404(user, bucket_id)
        action = request.form.get("action", "")
        if action == "off":
            db.set_share(b["id"], None, False)
        elif action in ("on", "perf"):
            if not db.bucket_items_for([b["id"]])[b["id"]]:
                return page("Add a stock first", "A bucket needs at least one stock before it can be shared.", 400)
            token = b.get("share_token") or secrets.token_urlsafe(9)
            perf = bool(b.get("share_perf")) if action == "on" else request.form.get("perf") == "1"
            db.set_share(b["id"], token, perf)
        else:
            abort(400)
        return redirect(url_for("bucket_page", bucket_id=b["id"], changed="shared" if action != "off" else "unshared"))

    def _shared_model(b: dict) -> dict:
        """Exactly what a shared bucket reveals: name, holdings (stocks and funds) and (only if the owner chose) the average."""
        items = db.bucket_items_for([b["id"]])[b["id"]]
        fund_items = db.bucket_funds_for([b["id"]])[b["id"]]
        stocks = [{"name": catalog.name_of(i["symbol"]), "market": "IN" if markets.market_of(i["symbol"]) == "India" else "US"} for i in items]
        stocks += [{"name": f["name"], "market": "MF"} for f in fund_items]
        if not stocks:
            abort(404)  # the owner emptied it: there is nothing to show until they add a stock again
        noun = ("holding" if len(stocks) == 1 else "holdings") if fund_items else ("stock" if len(stocks) == 1 else "stocks")
        m = {"name": b["name"], "n": len(stocks), "stocks": stocks, "noun": noun}
        if b.get("share_perf"):
            v = bucketmath.with_funds(bucketmath.view(items, db.quotes_for([i["symbol"] for i in items])), bucketmath.fund_rows(fund_items))
            if v["n_priced"]:
                m.update(avg_text=v["average_text"], tone=v["tone"], n_priced=v["n_priced"])
        return m

    def _shared_or_404(token: str) -> dict:
        b = db.get_shared_bucket(token)
        if not b:
            abort(404)
        return b

    @app.route("/b/<token>")
    def shared_bucket(token):
        b = _shared_or_404(token)
        m = _shared_model(b)
        resp = app.make_response(render_template("shared.html", user=current_user(), tab="buckets" if _owns(b) else None, m=m, token=token, base=config.BASE_URL, mine=_owns(b)))
        resp.headers["X-Robots-Tag"] = "noindex"
        return resp

    @app.route("/b/<token>/<kind>.png")
    def shared_card(token, kind):
        if kind not in ("story", "link"):
            abort(404)
        png = card.render(_shared_model(_shared_or_404(token)), kind)
        resp = Response(png, mimetype="image/png")
        resp.headers["Cache-Control"] = "public, max-age=1800"
        resp.headers["X-Robots-Tag"] = "noindex"
        if request.args.get("download"):
            resp.headers["Content-Disposition"] = 'attachment; filename="buydips-bucket.png"'
        return resp

    @app.route("/buckets/<int:bucket_id>/delete", methods=["POST"])
    def bucket_delete(bucket_id):
        user = current_user()
        if not user:
            return redirect(url_for("index"))
        check_csrf()
        db.delete_bucket(_bucket_or_404(user, bucket_id)["id"])
        return redirect(url_for("buckets_tab"))

    @app.route("/alerts")
    def alerts():
        user = current_user()
        if not user:
            return redirect(url_for("index"))
        _seen("alerts")
        return render_template("alerts.html", user=user, tab="alerts", groups=_alert_groups(user["id"]),
                               active=user["active"], n_watched=len(db.get_subscriptions(user["id"])) + len(db.fund_subs_get(user["id"])))

    @app.route("/markets")
    def markets_tab():
        user = current_user()
        if not user:
            return redirect(url_for("index"))
        now = datetime.now(timezone.utc)
        cards = [{**markets.market_status(m, now), "holidays": markets.upcoming_holidays(m, now)}
                 for m in ("India", "US")]
        return render_template("markets.html", user=user, tab="watchlist", cards=cards)

    @app.route("/settings")
    def settings():
        user = current_user()
        if not user:
            return redirect(url_for("index"))
        return render_template("settings.html", user=user, tab="settings", active=user["active"],
                               n_watched=len(db.get_subscriptions(user["id"])),
                               changed=request.args.get("changed"))

    @app.route("/settings/brief", methods=["POST"])
    def settings_brief():
        user = current_user()
        if not user:
            return redirect(url_for("index"))
        check_csrf()
        on = request.form.get("on") == "1"
        db.set_brief_email(user["id"], on)
        if request.form.get("back") == "movers":
            return redirect(url_for("movers_page", emailed="1" if on else None))
        return redirect(url_for("settings", changed="brief_on" if on else "brief_off"))

    @app.route("/settings/digest", methods=["POST"])
    def settings_digest():
        user = current_user()
        if not user:
            return redirect(url_for("index"))
        check_csrf()
        on = request.form.get("on") == "1"
        db.set_digest_email(user["id"], on)
        return redirect(url_for("settings", changed="digest_on" if on else "digest_off"))

    @app.route("/settings/wake", methods=["POST"])
    def settings_wake():
        user = current_user()
        if not user:
            return redirect(url_for("index"))
        check_csrf()
        on = request.form.get("on") == "1"
        db.set_wake_email(user["id"], on)
        if request.form.get("back") == "waking":
            return redirect(url_for("movers_waking", emailed="1" if on else "0"))
        return redirect(url_for("settings", changed="wake_on" if on else "wake_off"))

    @app.route("/digest/preview")
    def digest_preview():
        """The signed-in person's own copy of today's market email, in the browser, so they can see exactly what is sent (nothing is emailed)."""
        user = current_user()
        if not user:
            return redirect(url_for("index"))
        cache = tracker.load()
        _subject, _text, html = digest.render(digest.build(user["id"], digest.build_shared(cache=cache), cache))
        resp = Response(html, mimetype="text/html")
        resp.headers["Cache-Control"] = "private, no-store"
        return resp

    @app.route("/settings/alerts", methods=["POST"])
    def settings_alerts():
        user = current_user()
        if not user:
            return redirect(url_for("index"))
        check_csrf()
        on = request.form.get("on") == "1"
        db.set_active(user["id"], on)
        return redirect(url_for("settings", changed="on" if on else "off"))

    @app.route("/manifest.webmanifest")
    def manifest():
        resp = send_from_directory(app.static_folder, "manifest.webmanifest", mimetype="application/manifest+json")
        resp.headers["Cache-Control"] = "public, max-age=86400"
        return resp

    @app.route("/unsubscribe/<token>", methods=["GET", "POST"])
    def unsubscribe(token):
        user_id = links.read_unsubscribe_token(token)
        if user_id is None or not db.get_user(user_id):
            return page("Invalid link", "This unsubscribe link isn't valid.", 400)
        if request.method == "POST":  # also used by mail clients' one-click unsubscribe
            db.unsubscribe_user(user_id)
            return page("Unsubscribed", "You won't get any more buyDips emails. You can sign in again any time "
                                        "to turn alerts back on.")
        return render_template("unsubscribe.html", token=token, user=None)

    @app.route("/delete-account", methods=["POST"])
    def delete_account():
        user = current_user()
        if not user:
            return redirect(url_for("index"))
        check_csrf()
        db.delete_user(user["id"])
        session.clear()
        return page("Account deleted", "Your email address, watchlist, buckets and alert history have been permanently deleted.")

    @app.route("/logout", methods=["POST"])
    def logout():
        check_csrf()
        session.clear()
        return redirect(url_for("index"))

    def _level(raw) -> float:
        try:
            v = float(raw)
        except (TypeError, ValueError):
            return 3.0
        return v if v in config.START_LEVELS else 3.0

    @app.route("/performance")
    def performance_page():
        """How the followed stocks have done over a week, a month, three months and a year, from stored daily figures."""
        user = current_user()
        if not user:
            return redirect(url_for("index"))
        today = datetime.now(timezone.utc).date().isoformat()
        subs, own_perf, bench_perf = db.parallel(lambda: db.get_subscriptions(user["id"]), lambda: db.perf_for_followed(user["id"]), lambda: db.perf_for(list(performance.BENCH.values())))
        found, looked, ran = db.parallel(lambda: db.worthy_briefs(list(subs), briefs.since_day()), lambda: db.briefs_on(subs, today), lambda: db.brief_run_done(today))
        perf = {**own_perf, **bench_perf}
        model = performance.build(subs, perf)
        text = performance.template_summary(model) if subs else ""
        cards = sorted((briefs.view(s, b, perf.get(s)) for s, b in found.items()), key=lambda v: (-v["material"], v["name"]))
        status = {"ran": ran, "followed": len([s for s in subs if catalog.BY_SYMBOL.get(s, {}).get("type") != "index"]),
                  "researched": len(looked)}
        token = user.get("perf_share_token")
        return render_template("performance.html", user=user, tab="watchlist", m=model, summary=text, cards=cards, pct=performance.pct, status=status,
                               can_share=performance.share_model(model) is not None, token=token,
                               share_url=f"{config.BASE_URL}/p/{token}" if token else None, changed=request.args.get("changed"))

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

    # ---------- starter lists ("themes") ----------

    def _theme_rows(theme: dict) -> list:
        caps_by, facts = db.all_caps(), db.facts_light()
        quotes = db.quotes_for(theme["symbols"])
        rows = []
        for sym in theme["symbols"]:
            size = movers.size_of(caps_by[sym]) if sym in caps_by else None
            f = facts.get(sym) or {}
            traded = movers.traded_usd(sym, (quotes.get(sym) or {}).get("price"), f.get("avg_volume"))
            rk = movers.risk(size, None, traded, f.get("beta")) if (size or traded or f.get("beta")) else None
            rows.append({"symbol": sym, "name": catalog.name_of(sym), "market": "US" if catalog.BY_SYMBOL[sym]["group"] == "US" else "India",
                         "size": size, "size_label": movers.SIZE_LABELS.get(size, ""), "sector": f.get("sector"), "risk": rk})
        return rows

    @app.route("/themes")
    def themes_page():
        user = current_user()
        if not user:
            return redirect(url_for("index"))
        return render_template("themes.html", user=user, tab=None, themes=themes.THEMES)

    @app.route("/themes/<slug>")
    def theme_page(slug):
        user = current_user()
        theme = themes.BY_SLUG.get(slug)
        if not user:
            return redirect(url_for("index"))
        if not theme:
            abort(404)
        have = set(db.get_subscriptions(user["id"]))
        return render_template("theme.html", user=user, tab=None, t=theme, rows=_theme_rows(theme), have=have,
                               limit=config.MAX_WATCHLIST_ITEMS, bucket_limit=config.MAX_BUCKET_ITEMS, themes=themes.THEMES)

    def _theme_picks(theme: dict) -> list:
        return [s for s in dict.fromkeys(request.form.getlist("symbol")) if s in theme["symbols"]]

    @app.route("/themes/<slug>/watch", methods=["POST"])
    def theme_watch(slug):
        user = current_user()
        theme = themes.BY_SLUG.get(slug)
        if not user:
            return redirect(url_for("index"))
        check_csrf()
        if not theme:
            abort(404)
        picks = _theme_picks(theme)
        if not picks:
            return page("Pick some stocks", "Tick the stocks you want, then press the button.", 400)
        out = db.watch_missing(user["id"], picks, catalog.default_threshold, config.MAX_WATCHLIST_ITEMS)
        return redirect(url_for("watchlist", saved=1) if out["added"] else url_for("theme_page", slug=slug))

    @app.route("/themes/<slug>/bucket", methods=["POST"])
    def theme_bucket(slug):
        user = current_user()
        theme = themes.BY_SLUG.get(slug)
        if not user:
            return redirect(url_for("index"))
        check_csrf()
        if not theme:
            abort(404)
        picks = _theme_picks(theme)[:config.MAX_BUCKET_ITEMS]
        if not picks:
            return page("Pick some stocks", "Tick the stocks you want, then press the button.", 400)
        new_id = db.create_bucket(user["id"], theme["title"][:60], limit=config.MAX_BUCKETS)
        if new_id is None:
            return page("Too many buckets", f"You can have up to {config.MAX_BUCKETS} buckets.", 400)
        prices = _starting_prices(picks)
        db.add_bucket_items(new_id, [(s, prices[s]) for s in picks], limit=config.MAX_BUCKET_ITEMS)
        return redirect(url_for("bucket_page", bucket_id=new_id, n=len(picks) if len(picks) > 1 else None, changed="added"))

    # ---------- find any stock ----------

    _SEARCHABLE = [(catalog.search_text(i), i) for i in catalog.ITEMS if i["type"] in catalog.TRADED]

    @app.route("/search")
    def search_page():
        """Matches for what was typed, stocks and mutual funds in two groups (the page works without JavaScript; with it, the box answers as you type and this
        is the fallback). `type` narrows it to stocks or funds."""
        q = " ".join(request.args.get("q", "").lower().split())[:40]
        kind = request.args.get("type") if request.args.get("type") in ("stocks", "funds") else "all"
        hits, fhits = [], []
        if len(q) >= 2:
            if kind != "funds":
                hits = [i for text, i in _SEARCHABLE if q in text]
                hits.sort(key=lambda i: (not (i["name"].lower().startswith(q) or i["symbol"].lower().startswith(q)), i["name"].lower()))
            if kind != "stocks":
                fhits = db.fund_search(q, 30 if kind == "funds" else 8)
        cap = 30 if kind == "stocks" else 8 if kind == "all" else 0
        return render_template("search.html", user=safe_user(), q=q, hits=hits[:cap], fhits=fhits, kind=kind, more=max(0, len(hits) - cap) if cap else 0, tab="search")

    def _fund_view(code: str) -> Optional[dict]:
        row = db.fund_get(code)
        if not row:
            return None
        series = funds_mod.unpack(row["series"])
        vals = funds_mod.navs(series)
        ordered = sorted(series.items())
        prev = ordered[-2][1] if len(ordered) >= 2 else None
        return {**row, "series_map": series, "vals": vals, "moves": funds_mod.moves(series), "day": (row["nav"] / prev - 1) * 100 if prev else None,
                "geo": charts.geometry(vals[-252:], w=360, h=140) if len(vals) >= 10 else None, "nav_text": f"\u20b9{row['nav']:,.2f}",
                "nav_on": datetime.fromisoformat(row["nav_date"]).strftime("%d %b %Y")}

    @app.route("/api/funds")
    def api_funds():
        """Fund matches for the search box: [{c: code, n: name, a: fund house, k: category, p: plan, v: NAV}], at most 8."""
        q = " ".join(request.args.get("q", "").split())[:60]
        rows = db.fund_search(q, 8) if len(q) >= 2 else []
        resp = jsonify([{"c": r["code"], "n": r["name"], "a": r["amc"], "k": r["category"], "p": r["plan"], "v": r["nav"]} for r in rows])
        resp.headers["Cache-Control"] = "private, max-age=60"
        return resp

    def _sip_model(args) -> dict:
        """Everything the SIP calculator shows for a set of address parameters (request.args or a saved plan's), every value clamped to a sensible range."""
        key = args.get("k") if args.get("k") in sipmod.BY_KEY else "grow"
        base = sipmod.BY_KEY.get(key, sipmod.GROW)
        goal = key != "grow"
        years = int(sipmod.clean(args.get("y"), 1, 40, base["years"]))
        rate = sipmod.clean(args.get("r"), 0, 25, base["rate"])
        step = sipmod.clean(args.get("s"), 0, 25, base["step"])
        cost = sipmod.clean(args.get("c"), 10_000, 10_000_000_000, base.get("cost", 2_500_000))
        infl = sipmod.clean(args.get("n"), 0, 20, base.get("infl", 6.0))
        m = sipmod.clean(args.get("m"), 100, 10_000_000, base.get("monthly", 10000))
        target = sipmod.future_cost(cost, years, infl)
        monthly = sipmod.needed_monthly(target, years, rate, step) if goal else m
        pr = sipmod.project(monthly, years, rate, step)
        fund = None
        code = args.get("fund", "") or ""
        if code.isdigit():
            fv = _fund_view(code)
            if fv:
                fund = {"code": code, "name": fv["name"]}
        return {"goal": goal, "key": key, "base": base, "years": years, "rate": rate, "step": step, "cost": int(cost), "infl": infl, "m": int(m), "target": target,
                "monthly": monthly, "pr": pr, "today": args.get("t") == "1", "fund": fund}

    def _sip_plan_text(v: dict) -> tuple:
        """(canonical address, title, summary) for a plan: what is stored and listed."""
        q = [("k", v["key"]), ("y", v["years"]), ("r", f"{v['rate']:g}"), ("s", f"{v['step']:g}")]
        if v["goal"]:
            q += [("c", v["cost"]), ("n", f"{v['infl']:g}")]
            summary = f"{sipmod.short(v['cost'])} today \u00b7 {v['years']} years \u00b7 {sipmod.short(v['monthly'])} a month"
        else:
            q += [("m", v["m"])] + ([("t", 1)] if v["today"] else [])
            summary = f"{sipmod.short(v['m'])} a month \u00b7 {v['years']} years \u00b7 about {sipmod.short(v['pr']['final'])}"
        if v["fund"]:
            q.append(("fund", v["fund"]["code"]))
            summary += f" \u00b7 {v['fund']['name']}"
        return "&".join(f"{k}={val}" for k, val in q), v["base"]["name"], summary[:240]

    def _ago(when) -> str:
        secs = max(0, (db._now() - when).total_seconds())
        if secs < 90:
            return "just now"
        if secs < 3600:
            return f"{int(secs // 60)} min ago"
        if secs < 86400:
            h = int(secs // 3600)
            return f"{h} hour{'s' if h != 1 else ''} ago"
        d = int(secs // 86400)
        return "yesterday" if d == 1 else f"{d} days ago"

    def _sip_plans_html(user) -> str:
        plans = [{**p, "ago": _ago(p["updated_at"])} for p in db.sip_plans_for(user["id"])] if user else []
        return render_template("_sip_plans.html", user=user, plans=plans)

    @app.route("/sip")
    def sip_page():
        """The SIP calculator: public, the first answer is worked out here (so it works without scripts and a shared link says something), and sip.js
        updates everything live. Everything is in the address. Two ways in: a goal (what it costs today, how long, what it will cost then) or a plain monthly amount.
        Signed-in people also get their recent plans, saved as they use it."""
        view = _sip_model(request.args)
        view["qs"] = _sip_plan_text(view)[0]
        user = safe_user()
        resp = app.make_response(render_template("sip.html", user=user, tab=None, v=view, fund=view["fund"], S=sipmod, goals=sipmod.GOALS, grow=sipmod.GROW,
                                                 plans_html=_sip_plans_html(user)))
        resp.headers["Cache-Control"] = "private, no-store"
        return resp

    @app.route("/sip/card.png")
    def sip_card():
        """The result of a plan as a picture (the dark panel), for sharing and for link previews. Drawn from the address alone."""
        v = _sip_model(request.args)
        pr, s = v["pr"], sipmod
        if v["goal"]:
            lead = f"To have {s.short(v['target'])} in {v['years']} years (what {s.short(v['cost'])} costs today), put in each month"
            big = s.short(v["monthly"])
            sub = f"You put in {s.short(pr['invested'])}; growth adds {s.short(pr['gain'])}."
        else:
            lead = f"{s.short(v['m'])} a month for {v['years']} years could become about"
            big = s.short(pr["final"])
            sub = f"You put in {s.short(pr['invested'])}; growth adds {s.short(pr['gain'])}."
        note = f"At {v['rate']:g}% a year" + (f", raised {v['step']:g}% yearly" if v["step"] else "")
        png = card.render_sip({"lead": lead, "big": big, "sub": sub, "inv_pct": pr["invested"] / pr["final"] * 100 if pr["final"] else 100.0, "note": note,
                               "rows": [(r["year"], r["invested"], r["value"]) for r in pr["by_year"]]})
        resp = Response(png, mimetype="image/png")
        resp.headers["Cache-Control"] = "public, max-age=3600"
        return resp

    @app.route("/sip/plans", methods=["GET", "POST"])
    def sip_plans():
        """GET: the recent-plans list as a fragment. POST (from sip.js, a moment after someone changes a plan): record it, updating the same row for the rest of that visit."""
        user = current_user()
        if request.method == "GET":
            return _sip_plans_html(user)
        if not user:
            return jsonify({"ok": False}), 401
        check_csrf()
        qs = request.form.get("qs", "")[:400]
        view = _sip_model(MultiDict(parse_qsl(qs)))
        canon, title, summary = _sip_plan_text(view)
        plan_id = request.form.get("id", type=int)
        new_id = db.sip_plan_save(user["id"], canon, title, summary, plan_id)
        return jsonify({"ok": True, "id": new_id})

    @app.route("/sip/plans/<int:plan_id>/remove", methods=["POST"])
    def sip_plan_remove(plan_id):
        user = current_user()
        if not user:
            return redirect(url_for("index"))
        check_csrf()
        db.sip_plan_remove(user["id"], plan_id)
        if request.headers.get("X-Requested-With") == "fetch":
            return _sip_plans_html(user)
        return redirect(url_for("sip_page") + "#sip-plans")

    @app.route("/api/fund/<code>/series")
    def api_fund_series(code):
        """A fund's stored NAV history for the SIP calculator's 'real fund' view: {name, series: [[date, nav], ...]} oldest first."""
        row = db.fund_get(code) if code.isdigit() else None
        if not row:
            abort(404)
        resp = jsonify({"name": row["name"], "series": [[d, v] for d, v in sorted(funds_mod.unpack(row["series"]).items())]})
        resp.headers["Cache-Control"] = "private, max-age=3600"
        return resp

    @app.route("/fund/<code>")
    def fund_page(code):
        """A mutual fund's own page: NAV, how it has moved, its chart and what it is. Data is AMFI's, stored by the nightly funds job."""
        v = _fund_view(code) if code.isdigit() else None
        if not v:
            abort(404)
        user = safe_user()
        fee = db.fund_fee_get(code)
        cost = funds_mod.fee_cost(fee["ter_direct"], fee["ter_regular"]) if fee and fee["ter_direct"] and fee["ter_regular"] and fee["ter_regular"] > fee["ter_direct"] else None
        ctx = fundstats.context(fundstats.peek(), code)
        held = db.holdings_get(holdings_mod.scheme_key(v["name"]))
        hold = holdings_mod.summarise(held[0]["rows"], held[1]["rows"] if len(held) > 1 else None) if held else None
        if hold:
            hold.update(as_of=held[0]["as_of"], amc=held[0]["amc"], prev=held[1]["as_of"] if len(held) > 1 else None, everything=sorted(held[0]["rows"], key=lambda r: -r["pct"]),
                        as_of_text=holdings_mod.nice_date(held[0]["as_of"]), prev_text=holdings_mod.nice_date(held[1]["as_of"]) if len(held) > 1 else "")
        try:
            amount = min(max(float(request.args.get("x", "") or 10000), 100.0), 1e8)
        except ValueError:
            amount = 10000.0
        periods = [(m, label, funds_mod.what_if(v["series_map"], amount, m)) for m, label in funds_mod.WHAT_IF_PERIODS]
        periods = [(m, label, w) for m, label, w in periods if w]
        pick = request.args.get("p", type=int)
        chosen = next((w for m, label, w in periods if m == pick), periods[1][2] if len(periods) > 1 else (periods[0][2] if periods else None))
        following, my_buckets, in_buckets = (db.fund_subs_get(user["id"]), db.list_buckets(user["id"]), {}) if user else ({}, [], {})
        if my_buckets:
            in_buckets = {bid: True for bid, rows_ in db.bucket_funds_for([b["id"] for b in my_buckets]).items() if any(x["code"] == code for x in rows_)}
        saved = request.args.get("saved") if request.args.get("saved") in ("watch", "unwatch", "bucket") else None
        resp = app.make_response(render_template("fund.html", user=user, tab=None, f=v, note=funds_mod.SOURCE_NOTE, watching=code in following, alert=following.get(code),
                                                 alert_default=funds_mod.default_alert(v["category"]), saved=saved,
                                                 my_buckets=my_buckets, in_buckets=in_buckets, fee=fee, cost=cost, ctx=ctx, hold=hold,
                                                 whatif=chosen, whatif_periods=[(m, label) for m, label, _ in periods], whatif_amount=int(amount) if amount == int(amount) else amount))
        resp.headers["Cache-Control"] = "private, no-store"
        return resp

    @app.route("/fund/<code>/watch", methods=["POST"])
    def fund_watch(code):
        """Follow a mutual fund (with the usual alert level for its kind) or stop following it."""
        user = current_user()
        if not user:
            return redirect(url_for("index"))
        check_csrf()
        row = db.fund_get(code) if code.isdigit() else None
        if not row:
            abort(404)
        if request.form.get("on") == "1":
            mine = db.fund_subs_get(user["id"])
            if code not in mine:
                if len(mine) + len(db.get_subscriptions(user["id"])) >= config.MAX_WATCHLIST_ITEMS:
                    return page("Watchlist is full", f"You can watch up to {config.MAX_WATCHLIST_ITEMS} items in all. Remove one on your watchlist first.", 400)
                db.fund_sub_set(user["id"], code, funds_mod.default_alert(row["category"]))
        else:
            db.fund_sub_remove(user["id"], code)
        return redirect(url_for("fund_page", code=code, saved="watch" if request.form.get("on") == "1" else "unwatch"))

    @app.route("/fund/<code>/bucket", methods=["POST"])
    def fund_bucket(code):
        """Add the fund to the chosen bucket (at its latest NAV) and come back to the fund page."""
        user = current_user()
        if not user:
            return redirect(url_for("index"))
        check_csrf()
        if not (code.isdigit() and db.fund_get(code)):
            abort(404)
        try:
            bid = int(request.form.get("bucket", ""))
        except ValueError:
            abort(400)
        b = _bucket_or_404(user, bid)
        have = len(db.bucket_items_for([b["id"]]).get(b["id"], [])) + len(db.bucket_funds_for([b["id"]]).get(b["id"], []))
        if have >= config.MAX_BUCKET_ITEMS:
            return _bucket_full(user, b, funds=[code], back=f"/fund/{code}")
        db.add_bucket_fund(b["id"], code)
        return redirect(url_for("fund_page", code=code, saved="bucket"))

    @app.route("/buckets/<int:bucket_id>/fund/<code>/remove", methods=["POST"])
    def bucket_fund_remove(bucket_id, code):
        user = current_user()
        if not user:
            return redirect(url_for("index"))
        check_csrf()
        b = _bucket_or_404(user, bucket_id)
        db.remove_bucket_fund(b["id"], code)
        return redirect(url_for("bucket_page", bucket_id=b["id"], changed="removed"))

    @app.route("/fund/<code>/link.png")
    def fund_card(code):
        v = _fund_view(code) if code.isdigit() else None
        if not v:
            abort(404)
        png = card.render_stock({"name": v["name"], "symbol": v["amc"] or "Mutual fund", "market": "MF", "price": v["nav_text"], "day": v["day"], "live": False,
                                 "moves": [(m["label"], m["pct"]) for m in v["moves"] if m["label"] != "1D"][:4], "series": v["vals"][-252:], "size": f"{v['plan']} plan",
                                 "read": None, "extra_label": "About this fund", "news": [x for x in (v.get("category"), "Data from AMFI India") if x]})
        resp = Response(png, mimetype="image/png")
        resp.headers["Cache-Control"] = "public, max-age=3600"
        return resp

    @app.route("/stock/<symbol>")
    def stock_page(symbol):
        """A stock's own page: price and moves, its chart in plain words, recent headlines, and buttons to add it to the watchlist or a bucket."""
        item = catalog.BY_SYMBOL.get(symbol)
        if not item or item["type"] not in catalog.TRADED:
            abort(404)
        uid = session.get("uid")
        if uid:
            user, (subs, my_buckets, perf, cap_by, why_used, bucket_rows, lq_all) = _load(
                lambda: db.get_subscriptions(uid), lambda: db.list_buckets(uid), lambda: db.perf_for([symbol]), db.all_caps, lambda: db.reads_used_today(uid, "why"),
                lambda: db.bucket_items_for_user(uid), lambda: live.get([symbol], refresh=False))          # one round of reads, not one after another
        else:
            perf, cap_by, lq_all = db.parallel(lambda: db.perf_for([symbol]), db.all_caps, lambda: live.get([symbol], refresh=False))
            user, subs, my_buckets, why_used, bucket_rows = None, {}, [], 0, {}
        own = perf.get(symbol) if perf else None
        closes = charts.closes(own["series"]) if own and own.get("series") else []
        as_of = None
        if len(closes) >= 60:
            try:
                as_of = json.loads(own["series"])[-1][0][:10]
            except (ValueError, TypeError, IndexError, KeyError):
                as_of = None
        else:
            hit = tracker.load().get(symbol)
            if hit and len(hit["closes"]) >= 20:
                closes, as_of = [float(x) for x in hit["closes"]], hit["as_of"]
            else:
                closes, as_of = stockpage.live_closes(symbol)
        as_of = as_of or datetime.now(timezone.utc).date().isoformat()
        row = tech.from_closes(symbol, closes) if len(closes) >= 60 else None
        in_buckets = {bid: True for bid, rows_ in bucket_rows.items() if any(x["symbol"] == symbol for x in rows_)}
        cap = cap_by.get(symbol)
        cur = catalog.currency_symbol(symbol)
        day = stockpage.day_change(closes) if closes else None
        px, px_note, px_t, px_open = (f"{cur}{closes[-1]:,.2f}" if closes else None), None, None, False
        lq = lq_all.get(symbol)                                                  # a saved price newer than the close, if there is one
        if lq and (not closes or lq["session"] >= as_of[:10]):
            px, day, px_t, px_open = f"{cur}{lq['price']:,.2f}", lq["chg"], lq["t"], lq["open"]
            px_note = f"Close of {datetime.fromisoformat(lq['session']).strftime('%d %b')}" if not lq["open"] else "Updating"
        saved = request.args.get("saved") if request.args.get("saved") in ("watch", "unwatch", "bucket") else None
        page = render_template(
            "stock.html", user=user, tab=None, item=item, symbol=symbol, price=px, day=day, px_note=px_note, px_t=px_t, px_open=px_open,
            as_of=datetime.fromisoformat(as_of).strftime("%d %b"), moves=stockpage.moves(closes) if closes else [],
            from_high=(1 - closes[-1] / max(closes[-252:])) * 100 if len(closes) >= 200 else None,
            size=movers.SIZE_LABELS[movers.size_of(cap)] if cap else None, r=_tech_open_view(row, as_of, lq["price"] if (lq and closes and (lq["open"] or lq["session"] > as_of[:10])) else None) if row else None,
            info=tech.INFO, watching=symbol in subs,
            alert=subs.get(symbol), alert_default=catalog.default_threshold(symbol), offered=catalog.offered(item), my_buckets=my_buckets, in_buckets=in_buckets,
            saved=saved, ai_on=bool(config.ANTHROPIC_API_KEY and user), why_left=max(0, config.WHY_PER_USER_DAILY - why_used), why_total=config.WHY_PER_USER_DAILY,
            news_url="https://news.google.com/search?q=" + quote(f"{item['name']} stock"), cur=cur)
        resp = app.make_response(page)
        resp.headers["Cache-Control"] = "private, no-store"
        return resp

    @app.route("/stock/<symbol>/link.png")
    def stock_card(symbol):
        """The picture WhatsApp, X and others show when a stock link is shared. Built from stored figures only, never a live lookup."""
        item = catalog.BY_SYMBOL.get(symbol)
        if not item or item["type"] not in catalog.TRADED:
            abort(404)
        perf, cap_by, lq_all = db.parallel(lambda: db.perf_for([symbol]), db.all_caps, lambda: live.get([symbol], refresh=False))
        own = perf.get(symbol)
        closes = charts.closes(own["series"]) if own and own.get("series") else []
        last_day = str(own.get("last_date") or "")[:10] if own else ""
        if len(closes) < 60:                                                            # not followed by anyone: the nightly list holds a year of closes for it
            hit = tracker.load().get(symbol)
            if hit and len(hit["closes"]) >= 20:
                closes, last_day = [float(x) for x in hit["closes"]], str(hit["as_of"])[:10]
        cur = catalog.currency_symbol(symbol)
        day = stockpage.day_change(closes) if closes else None
        px, lq, live_on = (f"{cur}{closes[-1]:,.2f}" if closes else None), lq_all.get(symbol), False
        if lq and (not closes or lq["session"] >= last_day):
            px, day, live_on = f"{cur}{lq['price']:,.2f}", lq["chg"], lq["open"]
        read = None
        if len(closes) >= 60:
            row = tech.from_closes(symbol, closes)
            read = tech.TREND_WORDS[row["trend"]][0] if row else None
        cap = cap_by.get(symbol)
        try:
            heads = [t for t, _ in stockpage.headlines(symbol)[0]][:2]                  # saved for six hours, so only the first card for a stock waits on it
        except Exception:  # noqa: BLE001  (a card without news is better than no card)
            heads = []
        png = card.render_stock({"news": heads, "name": item["name"], "symbol": symbol, "market": "IN" if symbol.endswith((".NS", ".BO")) else "US", "price": px, "day": day,
                                 "live": live_on, "moves": [(m["label"], m["pct"]) for m in stockpage.moves(closes)] if closes else [], "series": closes[-252:],
                                 "size": (movers.SIZE_LABELS[movers.size_of(cap)] + " company") if cap else None, "read": read})
        resp = Response(png, mimetype="image/png")
        resp.headers["Cache-Control"] = "public, max-age=1800"
        return resp

    @app.route("/stock/<symbol>/news")
    def stock_news(symbol):
        """The headlines box of a stock page. Looking them up can take a second or two, so the page loads first and fetches this after."""
        item = catalog.BY_SYMBOL.get(symbol)
        if not item or item["type"] not in catalog.TRADED:
            abort(404)
        news, busy = stockpage.headlines(symbol)
        resp = app.make_response(render_template("_stock_news.html", news=[{"title": t, "ago": stockpage.ago(w)} for t, w in news], news_busy=busy,
                                                 news_url="https://news.google.com/search?q=" + quote(f"{item['name']} stock")))
        resp.headers["Cache-Control"] = "private, max-age=300"
        return resp

    @app.route("/stock/<symbol>/bucket", methods=["POST"])
    def stock_bucket(symbol):
        """Add the stock to the chosen bucket and come back here (the same checks as adding from the bucket's own page)."""
        user = current_user()
        if not user:
            return redirect(url_for("index"))
        try:
            bid = int(request.form.get("bucket", ""))
        except ValueError:
            abort(400)
        return bucket_add(bid)

    @app.route("/stock/<symbol>/watch", methods=["POST"])
    def stock_watch(symbol):
        """Add the stock to the watchlist (with the usual alert level for its kind) or take it off."""
        user = current_user()
        item = catalog.BY_SYMBOL.get(symbol)
        if not user:
            return redirect(url_for("index"))
        check_csrf()
        if not item or item["type"] not in catalog.TRADED:
            abort(404)
        subs = db.get_subscriptions(user["id"])
        if request.form.get("on") == "1":
            if symbol not in subs:
                if not catalog.offered(item):
                    return page("Couldn't add that", "That stock isn't available to new followers.", 400)
                if len(subs) >= config.MAX_WATCHLIST_ITEMS:
                    return page("Watchlist is full", f"You can watch up to {config.MAX_WATCHLIST_ITEMS} items. Remove one on your watchlist first.", 400)
                subs[symbol] = catalog.default_threshold(symbol)
        else:
            subs.pop(symbol, None)
        db.set_subscriptions(user["id"], subs)
        return redirect(url_for("stock_page", symbol=symbol, saved="watch" if request.form.get("on") == "1" else "unwatch"))

    @app.route("/movers")
    def movers_page():
        """The Movers tab: four cards (the market's move tracker, your watchlist, your buckets, technical patterns), each a short headline from
        stored results. The detail lives on the pages behind them."""
        uid = session.get("uid")
        if not uid:
            return redirect(url_for("index"))
        if request.args.get("welcome") or request.args.get("emailed"):                      # the first-visit and opt-in notes live on the tracker page
            return redirect(url_for("movers_streaks", scope="mine", **request.args.to_dict()))
        user, (followed, perf, my_buckets, my_funds, latest_flow) = _load(
            lambda: db.followed_symbols(uid), lambda: db.perf_for_followed(uid), lambda: db.list_buckets(uid), lambda: db.fund_subs_get(uid),
            lambda: db.sector_notes_newest(flows.TAG_US_DAY))
        if not user:
            return redirect(url_for("index"))
        cache = tracker.load()
        own = {sym: charts.closes(p["series"]) for sym, p in perf.items() if p.get("series")}

        def week(direction, mine_only):                                    # the same ranking the Early tracker lists, so tile and list always agree
            return tracker.build(cache, direction=direction, n=5, sizes=set(), markets=set(), themed=set(), q="", sort="move", watch=set(followed),
                                 buckets=set(), own_closes=own, cap_by={}, only_mine=mine_only)
        up, down = week("up", False), week("down", False)
        tc = tech.mine_summary(tracker.load(), {sym: charts.closes(p["series"]) for sym, p in perf.items() if p.get("series")}, followed) if followed else {"read": 0, "new": 0}
        stocks_in_buckets = sum(len(v) for v in db.bucket_items_for([b["id"] for b in my_buckets]).values()) if my_buckets else 0
        newest = max((r["as_of"] for r in cache.values()), default=None)
        age = (datetime.now(timezone.utc).date() - datetime.fromisoformat(newest).date()).days if newest else None
        card = {"market_up": len(up["rest"]), "market_down": len(down["rest"]),
                "built": bool(cache),
                "updated": None if age is None else "today" if age == 0 else "yesterday" if age == 1 else f"{age} days ago",
                "followed": len(followed), "mine_up": len(up["yours"]), "mine_down": len(down["yours"]),
                "buckets": len(my_buckets), "bucket_stocks": stocks_in_buckets,
                "reads": tc["read"], "reads_new": tc["new"]}
        if latest_flow and latest_flow["points"]:
            day = latest_flow["points"][0]
            card["flows"] = {"buy": flows.usd(day["buy"]), "sell": flows.usd(day["sell"]), "text": flows.nice(latest_flow["week"])}
        return render_template("movers_home.html", user=user, tab="movers", c=card, f=_fund_tiles(my_funds))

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

    @app.route("/funds/<kind>")
    def funds_list(kind):
        """Mutual fund rankings from the stored NAVs: biggest moves, funds in a dip, leaders against their category, and Direct against Regular."""
        if kind not in ("movers", "dips", "leaders", "plans"):
            abort(404)
        rows = fundstats.load()
        a = request.args
        group = a.get("g") if a.get("g") in dict(fundstats.GROUPS) else "equity"
        period = a.get("p") if a.get("p") in ("1d", "1w", "1m", "2m", "3m", "6m", "1y", "all") else ("1y" if kind == "leaders" else "1m")
        if period == "all" and kind != "leaders":
            period = "1m"
        if period in ("1d", "1w") and kind == "leaders":
            period = "1y"
        direction = "down" if a.get("d") == "down" else "up"
        data = {"movers": lambda: fundstats.movers(rows, period, group, direction), "dips": lambda: fundstats.dips(rows, group), "leaders": lambda: fundstats.leaders(rows, group, period=period),
                "plans": lambda: fundstats.plan_gaps(rows)}[kind]()
        resp = app.make_response(render_template("fund_list.html", user=safe_user(), tab="movers", kind=kind, g=group, groups=fundstats.GROUPS, p=period, d=direction, data=data,
                                                 built=bool(rows), newest=datetime.fromisoformat(rows[0]["nav_date"]).strftime("%d %b %Y") if rows else None,
                                                 periods=(("1d", "1D"), ("1w", "1W"), ("1m", "1M"), ("2m", "2M"), ("3m", "3M"), ("6m", "6M"), ("1y", "1Y")),
                                                 plabel={"1m": "1 month", "2m": "2 months", "3m": "3 months", "6m": "6 months", "1y": "a year"}.get(period, "a year"),
                                                 leader_periods=(("1m", "1M"), ("2m", "2M"), ("3m", "3M"), ("6m", "6M"), ("1y", "1Y"), ("all", "Ahead in every period")), note=funds_mod.SOURCE_NOTE))
        resp.headers["Cache-Control"] = "private, no-store"
        return resp

    def _sectors_data(args):
        market = args.get("m") if args.get("m") in ("India", "US") else "India"
        period = args.get("p") if args.get("p") in sectormod.BY_KEY and args.get("p") != "1d" else "1m"
        details = {sym: f["sector"] for sym, f in db.facts_light().items() if f.get("sector")}
        return market, period, sectormod.build(tracker.load(), sectormod.sector_map(market, details), market, period)

    @app.route("/movers/sectors")
    def movers_sectors():
        """Which sectors did well and which did not: each sector's middle stock move over a week to a year, for India or the US. Public, like the fund lists.
        Outcomes only (what already happened); a short weekly note on the news around the leading and lagging sectors, when there is one."""
        market, period, data = _sectors_data(request.args)
        rows = data["rows"]
        up = sum(1 for r in rows if r["stats"][period]["med"] > 0)
        notes = db.sector_notes_latest(market) if rows else {}
        qs = f"m={market}&p={period}"
        as_of_text = datetime.fromisoformat(data["as_of"]).strftime("%-d %b %Y") if data["as_of"] else ""
        light = db.facts_light()
        coming = sectormod.upcoming(datetime.now(timezone.utc).date(), market, sectormod.sector_map(market, {k: f["sector"] for k, f in light.items() if f.get("sector")}),
                                    {k: f.get("next_earnings") for k, f in light.items()})
        news, gov = db.sector_notes_latest(sectormod.tag(market, "n")), db.sector_notes_latest(sectormod.tag(market, "g"))
        drivers = sectormod.drivers_for(market, period, db.sector_notes_latest("drv"))
        stamp = lambda items: [{**h, "ago": sectormod.ago_text(h.get("at", "")) or (h.get("w") or "")} for h in items]      # noqa: E731  (how long ago each was published)
        for r in rows:
            r["due"] = coming["due"].get(r["sector"], 0)
            r["news"] = stamp((news.get(r["key"]) or {}).get("points", []))
            r["fresh"] = sectormod.fresh_count(r["news"])
            r["gov"] = stamp((gov.get(r["key"]) or {}).get("points", []))
            r["today_news"] = sectormod.fresh_items(r["news"] + r["gov"])                          # what the pop-up sheet over a tile lists
            r["watch"] = [d for d in drivers if r["sector"] in d["raws"]]
        latest = [{**h, "ago": sectormod.ago_text(h["at"])} for h in sectormod.top_news(rows)]
        stored_world = db.sector_notes_latest(sectormod.tag(market, "w"))
        world = []
        for key, _q, label, matters in sectormod.WORLD[market]:                  # the wider picture, in our order, today's headlines only
            items = [h for h in (stored_world.get(key) or {}).get("points", []) if (hrs := sectormod.hours_ago(h.get("at", ""))) is not None and -1 <= hrs <= 30]
            items = sorted(items, key=lambda h: h.get("at", ""), reverse=True)
            if items:
                world.append({"key": key, "label": label, "matters": matters, "items": stamp(items[:3])})
        newest = max([v["updated"] for v in news.values() if v.get("updated")] or [None])
        feed_text = sectormod.ago_text(newest.strftime("%Y-%m-%dT%H:%M")) if newest else ""
        today_rows = sorted([r for r in rows if r["stats"].get("1d")], key=lambda r: r["stats"]["1d"]["med"], reverse=True)
        today_up = sum(1 for r in today_rows if r["stats"]["1d"]["med"] > 0)
        resp = app.make_response(render_template("sectors.html", today_rows=today_rows, today_up=today_up, coming=coming, drivers=drivers, latest=latest, world=world, feed_text=feed_text, user=safe_user(), tab="movers", data=data, as_of_text=as_of_text, m=market, p=period, periods=sectormod.PERIODS, notes=notes, qs=qs,
                                                 plabel=sectormod.BY_KEY[period][2], up=up, S=sectormod, steady_up=[r for r in rows if r["steady"] == "up"],
                                                 steady_down=[r for r in rows if r["steady"] == "down"]))
        resp.headers["Cache-Control"] = "private, no-store"
        return resp

    @app.route("/movers/sectors/card.png")
    def movers_sectors_card():
        """The scoreboard as a picture for sharing and link previews: every sector's move for the chosen market and period."""
        market, period, data = _sectors_data(request.args)
        if not data["rows"]:
            abort(404)
        nice = datetime.fromisoformat(data["as_of"]).strftime("%-d %b %Y") if data["as_of"] else ""
        label = "India" if market == "India" else "US (Nasdaq-100)"
        if request.args.get("p") == "today":                          # today's heat map: the last session's move, with a count where a sector has headlines
            news = db.sector_notes_latest(sectormod.tag(market, "n"))
            rows = sorted([r for r in data["rows"] if r["stats"].get("1d")], key=lambda r: r["stats"]["1d"]["med"], reverse=True)
            if not rows:
                abort(404)
            png = card.render_today({"market_line": label, "sub": f"Last session's move{', ' + nice if nice else ''}",
                                     "rows": [(r["name"], r["stats"]["1d"]["med"], sectormod.fresh_count((news.get(r["key"]) or {}).get("points", []))) for r in rows]})
        else:
            png = card.render_sectors({"market_line": label, "sub": f"Over {sectormod.BY_KEY[period][2]}" + (f", to {nice}" if nice else ""),
                                       "rows": [(r["name"], r["stats"][period]["med"]) for r in data["rows"]]})
        resp = Response(png, mimetype="image/png")
        resp.headers["Cache-Control"] = "public, max-age=1800"
        return resp

    def _flows_view():
        days = [{"date": d["week"], **d["notes"]["day"][0]} for d in db.sector_notes_days(flows.TAG_US_DAY, flows.HISTORY_DAYS) if d["notes"].get("day")]
        deals_all = db.sector_notes_days(flows.TAG_US_DEALS, 1)
        news = (db.sector_notes_latest(flows.TAG_US_NEWS).get("news") or {}).get("points", [])
        return flows.view_us(days, deals_all[0] if deals_all else None, news)

    @app.route("/movers/flows/card.png")
    def movers_flows_card():
        """The US insider figures as a picture for sharing and link previews."""
        model = flows.card_model(_flows_view())
        if not model:
            abort(404)
        resp = Response(card.render_flows(model), mimetype="image/png")
        resp.headers["Cache-Control"] = "public, max-age=1800"
        return resp

    @app.route("/movers/flows")
    def movers_flows():
        """US: what company insiders bought and sold (SEC Form 4) in the stocks we follow, stored a day at a time. India: links to NSE's own FII/DII and large-deals pages
        (NSE's terms do not allow us to collect and republish its figures). Public, like the sector page."""
        market = "India" if request.args.get("m") == "India" else "US"
        resp = app.make_response(render_template("flows.html", user=safe_user(), tab="movers", v=_flows_view() if market == "US" else {}, m=market, fmt=flows.usd))
        resp.headers["Cache-Control"] = "private, no-store"
        return resp

    @app.route("/results")
    def results_page():
        """Company results: who reports in the next two weeks, the newest quarters on file (revenue and profit), and a search that shows one company's last five quarters.
        Read from the stored Yahoo data. Public, like the sector page."""
        market = "US" if request.args.get("m") == "US" else "India"
        q = (request.args.get("q") or "")[:40]
        resp = app.make_response(render_template("results.html", user=safe_user(), tab="movers", v=resultsmod.view(market, tracker.load(), query=q), m=market))
        resp.headers["Cache-Control"] = "private, no-store"
        return resp

    @app.route("/algo")
    def algo_page():
        """Algo picks: a ranked buy-the-dip shortlist built from the stored prices, company details and quarterly results. Public, like Results."""
        market = "US" if request.args.get("m") == "US" else "India"
        resp = app.make_response(render_template("algo.html", user=safe_user(), tab="movers", v=algomod.view(market, tracker.load()), m=market))
        resp.headers["Cache-Control"] = "private, no-store"
        return resp

    @app.route("/results/compare")
    def results_compare():
        """Up to three companies' newest quarters side by side. The address holds the choice (?s=A&s=B), so it can be shared; "add" and "remove" build the next address."""
        from urllib.parse import urlencode
        market = "US" if request.args.get("m") == "US" else "India"
        chosen = []
        for sym in request.args.getlist("s") + ([request.args["add"]] if request.args.get("add") else []):
            if sym in catalog.BY_SYMBOL and sym not in chosen and catalog.BY_SYMBOL[sym].get("type") == "stock":
                chosen.append(sym)
        chosen = chosen[:resultsmod.MAX_COMPARE]
        url = lambda syms: "/results/compare?" + urlencode([("m", market)] + [("s", x) for x in syms])      # noqa: E731
        cache = tracker.load()
        q = (request.args.get("q") or "")[:40]
        stored = {r["symbol"]: r for r in db.earnings_all(market)}
        found = []
        if q.strip():
            ql = q.strip().lower()
            found = [{"symbol": x, "name": catalog.name_of(x), "add": url(chosen + [x])} for x in sorted(stored, key=lambda x: -(cache.get(x, {}).get("liq") or 0))
                     if x not in chosen and x in catalog.BY_SYMBOL and ql in catalog.search_text(catalog.BY_SYMBOL[x])][:6]
        data = resultsmod.compare(chosen, market)
        suggest = []
        if chosen and len(chosen) < resultsmod.MAX_COMPARE:
            suggest = [{**p_, "add": url(chosen + [p_["symbol"]])} for p_ in resultsmod.peers(chosen[0], market, cache) if p_["symbol"] not in chosen]
        resp = app.make_response(render_template("compare.html", user=safe_user(), tab="movers", m=market, d=data, q=q, found=found, suggest=suggest, chosen=chosen,
                                                 removes=[{"symbol": x, "name": catalog.name_of(x), "url": url([y for y in chosen if y != x])} for x in chosen]))
        resp.headers["Cache-Control"] = "private, no-store"
        return resp

    @app.route("/news")
    def news_page():
        """The News tile: today's headlines in ten sections, India or US, from the stored two-hourly search. Public, like the sector page."""
        market = "India" if request.args.get("m") == "India" else "US"
        v = newsdesk.view(market)
        shown = [x for x in v["sections"] if x["rows"]]
        want = request.args.get("s", "")
        active = want if any(x["key"] == want for x in shown) else (shown[0]["key"] if shown else "")      # the tag in the address, else the first with news
        resp = app.make_response(render_template("news.html", user=safe_user(), tab="movers", v=v, m=market, shown=shown, active=active))
        resp.headers["Cache-Control"] = "private, no-store"
        return resp

    @app.route("/movers/patterns")
    def movers_patterns():
        """Technical patterns: each stock's chart in plain words (the 50 and 200-day averages, MACD, RSI, the 52-week range), your own stocks first,
        with tags and counts like the Early tracker, search and sort. Opening a row shows a clear chart and what each measure means."""
        uid = session.get("uid")
        if not uid:
            return redirect(url_for("index"))
        a = request.args
        trend = a.get("tr") if a.get("tr") in ("up", "mixed", "down") else ""
        pick = lambda name, opts: [x for x in a.getlist(name) if x in dict(opts)]   # noqa: E731
        macd, rsi, rng = pick("macd", tech.MACD), pick("rsi", tech.RSI), pick("rg", tech.RANGE)
        markets = [x for x in a.getlist("mk") if x in tracker.MARKETS]
        themed = [x for x in a.getlist("th") if x in themes.BY_SLUG]
        sort = a.get("sort") if a.get("sort") in tech.SORTS else "new"
        q = (a.get("q") or "").strip()[:40]
        only = a.get("only") == "1"
        try:
            lim = max(tracker.PAGE, min(int(a.get("lim", tracker.PAGE)), 200))
        except ValueError:
            lim = tracker.PAGE
        user, (watch, buck, perf) = _load(lambda: set(db.get_subscriptions(uid)), lambda: db.bucket_symbols(uid), lambda: db.perf_for_followed(uid))
        if not user:
            return redirect(url_for("index"))
        cache = tracker.load()
        own = {sym: charts.closes(p["series"]) for sym, p in perf.items() if p.get("series")}
        res = tech.build(cache, own_closes=own, watch=watch, buckets=buck, trend=trend, macd=set(macd), rsi=set(rsi), rng=set(rng), markets=set(markets),
                         themed=set(themed), q=q, sort=sort, only_mine=only)
        newest = max((r["as_of"] for r in cache.values()), default=datetime.now(timezone.utc).date().isoformat())

        def view(r):
            word, why = tech.TREND_WORDS[r["trend"]]
            macd_state = "rising" if "rising" in r["macd"] else "falling" if "falling" in r["macd"] else None
            return {**{k: v for k, v in r.items() if k not in ("closes",)}, "word": word, "why": why, "macd_state": macd_state,
                    "news": tech.news_line(r["nums"]), "chart": charts.geometry(tracker._spark(r["closes"], 129), 92, 30, 3), "tone": r["trend"],
                    "price_text": tech.money_fn(r["symbol"])[1](r["price"]), "rsi_word": {"high": "Stretched up", "low": "Stretched down", "calm": "Calm", None: ""}[r["rsi"]]}
        yours = [view(r) for r in res["yours"][:lim]]
        rest = [view(r) for r in res["rest"][:lim]]
        state = {"tr": trend, "macd": macd, "rsi": rsi, "rg": rng, "mk": markets, "th": themed, "q": q, "sort": sort, "only": only, "lim": lim}

        def u(**ch) -> str:
            """The page's address with a change applied: a trend, sort, one tag switched on or off, or more rows."""
            s = {k: (list(v) if isinstance(v, list) else v) for k, v in state.items()}
            for k, v in ch.items():
                if k.startswith("toggle_"):
                    group = k[7:]
                    if group == "only":
                        s["only"] = not s["only"]
                    elif group in s:
                        s[group] = [x for x in s[group] if x != v] if v in s[group] else s[group] + [v]
                elif k == "clear":
                    s.update(macd=[], rsi=[], rg=[], mk=[], th=[], only=False)
                elif k == "more":
                    s["lim"] += tracker.PAGE
                else:
                    s[k] = v
            if "lim" not in ch and "more" not in ch:
                s["lim"] = tracker.PAGE
            pairs = ([("tr", s["tr"])] if s["tr"] else []) + [("macd", x) for x in s["macd"]] + [("rsi", x) for x in s["rsi"]] + [("rg", x) for x in s["rg"]]
            pairs += [("mk", x) for x in s["mk"]] + [("th", x) for x in s["th"]]
            if s["only"]:
                pairs.append(("only", "1"))
            if s["q"]:
                pairs.append(("q", s["q"]))
            if s["sort"] != "new":
                pairs.append(("sort", s["sort"]))
            if s["lim"] != tracker.PAGE:
                pairs.append(("lim", s["lim"]))
            return "/movers/patterns" + ("?" + urlencode(pairs) if pairs else "")

        f = res["facets"]
        picked = len(macd) + len(rsi) + len(rng) + len(markets) + len(themed) + (1 if only else 0)
        page = render_template(
            "movers_patterns.html", user=user, tab="movers", st=state, u=u, sorts=tech.SORTS, facets=f, yours=yours, rest=rest,
            themes=sorted(themes.THEMES, key=lambda t: (t["slug"] not in themed, -f["theme"][t["slug"]])), picked=picked, built=bool(cache),
            n_yours=len(res["yours"]), n_rest=len(res["rest"]), rest_more=max(0, len(res["rest"]) - len(rest)), yours_more=max(0, len(res["yours"]) - len(yours)),
            unread=res["unread"], n_followed=len(watch | buck), have_q=bool(q), info=tech.INFO, trends=tech.TREND, macds=tech.MACD, rsis=tech.RSI, ranges=tech.RANGE,
            as_of=datetime.fromisoformat(newest).strftime("%d %b"))
        resp = app.make_response(page)
        resp.headers["Cache-Control"] = "private, no-store"
        return resp

    def _tech_open_view(r: dict, as_of: str, latest: Optional[float] = None) -> dict:
        """What the opened part of a technical row (and a stock page) needs: the clear chart, the plain-word states and the details."""
        word, why = tech.TREND_WORDS[r["trend"]]
        return {**{k: v for k, v in r.items() if k != "closes"}, "d": tech.detail(r, as_of, latest), "word": word, "why": why, "tone": r["trend"],
                "macd_state": "rising" if "rising" in r["macd"] else "falling" if "falling" in r["macd"] else None,
                "rsi_word": {"high": "Stretched up", "low": "Stretched down", "calm": "Calm", None: ""}[r["rsi"]]}

    @app.route("/movers/patterns/row")
    def movers_patterns_row():
        """The opened part of one row on the Technical patterns page (chart, MACD, RSI, averages, details), fetched when a row is opened so the
        page itself stays small."""
        uid = session.get("uid")
        if not uid:
            return Response("", status=401)
        sym = request.args.get("sym", "")
        user, (watch, buck, perf) = _load(lambda: set(db.get_subscriptions(uid)), lambda: db.bucket_symbols(uid), lambda: db.perf_for_followed(uid))
        if not user:
            return Response("", status=401)
        cache = tracker.load()
        own = {x: charts.closes(p["series"]) for x, p in perf.items() if p.get("series")}
        r = tech.single(cache, own, sym, sym in (watch | buck))
        if not r:
            return Response('<p class="tx-small">We can\'t read this chart yet. It needs about three months of prices.</p>', mimetype="text/html")
        newest = max((x["as_of"] for x in cache.values()), default=datetime.now(timezone.utc).date().isoformat())
        view = _tech_open_view(r, (cache.get(sym) or {}).get("as_of", newest) if not r["mine"] else newest)
        resp = Response(render_template("_tech_body.html", r=view, info=tech.INFO), mimetype="text/html")
        resp.headers["Cache-Control"] = "private, no-store"
        return resp

    @app.route("/movers/tracker")
    def movers_tracker():
        """The Early tracker: every stock ranked by its move over a chosen period (1 week to 6 months, or your own), Rising or Falling, with tags to
        filter by your lists, company size, market and theme. Each tag shows how many stocks it would give. Your own stocks come first, highlighted."""
        uid = session.get("uid")
        if not uid:
            return redirect(url_for("index"))
        a = request.args
        direction = "down" if a.get("dir") == "down" else "up"
        per = tracker.parse_period(a)
        sizes = [x for x in a.getlist("size") if x in tracker.SIZES]
        markets = [x for x in a.getlist("mk") if x in tracker.MARKETS]
        themed = [x for x in a.getlist("th") if x in themes.BY_SLUG]
        sort = a.get("sort") if a.get("sort") in tracker.SORTS else "move"
        q = (a.get("q") or "").strip()[:40]
        only = a.get("only") == "1"
        try:
            lim = max(tracker.PAGE, min(int(a.get("lim", tracker.PAGE)), 200))
        except ValueError:
            lim = tracker.PAGE
        user, (watch, buck, perf, cap_by, brief_rows, why_used) = _load(
            lambda: set(db.get_subscriptions(uid)), lambda: db.bucket_symbols(uid), lambda: db.perf_for_followed(uid), db.all_caps,
            lambda: db.briefs_since((datetime.now(timezone.utc).date() - timedelta(days=max(7, config.MOVERS_ANSWER_DAYS))).isoformat()),
            lambda: db.reads_used_today(uid, "why"))
        if not user:
            return redirect(url_for("index"))
        cache = tracker.load()
        own = {s: charts.closes(p["series"]) for s, p in perf.items() if p.get("series")}
        quotes = None
        if per["key"] == "today":                                                         # today's move needs today's prices: the saved live ones, freshened for your stocks
            live.get(sorted(watch | buck))
            quotes = db.quotes_all()
        res = tracker.build(cache, direction=direction, n=per["n"], sizes=set(sizes), markets=set(markets), themed=set(themed), q=q, sort=sort,
                            watch=watch, buckets=buck, own_closes=own, cap_by=cap_by, only_mine=only, quotes=quotes)
        saved = {}
        for b in brief_rows:
            if b["day"] >= movers.since(datetime.now(timezone.utc).date().isoformat()):
                saved[b["symbol"]] = b

        def view(r):
            b = saved.get(r["symbol"])
            sp = tracker._spark(r["closes"], per["n"])
            return {**{k: v for k, v in r.items() if k != "closes"}, "tone": "up" if r["ret"] >= 0 else "down", "pct": f"{r['ret']:+.1f}%",
                    "chart": charts.geometry(sp, 92, 30, 3), "state": "none" if not b else "ready" if b["worthy"] else "nothing",
                    "brief": b if b and b["worthy"] else None}
        yours = [view(r) for r in res["yours"][:50]]
        rest_all = res["rest"]
        rest = [view(r) for r in rest_all[:lim]]

        state = {"dir": direction, "p": per["key"], "cn": per["custom"][0] if per["custom"] else None, "cu": per["custom"][1] if per["custom"] else None,
                 "size": sizes, "mk": markets, "th": themed, "q": q, "sort": sort, "only": only, "lim": lim}

        def u(**ch) -> str:
            """The page's address with a change applied: a new direction, period or sort, one tag switched on or off, or more rows."""
            s = {k: (list(v) if isinstance(v, list) else v) for k, v in state.items()}
            for k, v in ch.items():
                if k.startswith("toggle_"):
                    group = {"size": "size", "mk": "mk", "th": "th"}.get(k[7:])
                    if group:
                        s[group] = [x for x in s[group] if x != v] if v in s[group] else s[group] + [v]
                    elif k == "toggle_only":
                        s["only"] = not s["only"]
                elif k == "clear":
                    s["size"], s["mk"], s["th"], s["only"] = [], [], [], False
                elif k == "more":
                    s["lim"] = s["lim"] + tracker.PAGE
                else:
                    s[k] = v
            if "lim" not in ch and "more" not in ch:
                s["lim"] = tracker.PAGE
            pairs = []
            if s["dir"] != "up":
                pairs.append(("dir", s["dir"]))
            if s["p"] != "1w":
                pairs.append(("p", s["p"]))
                if s["p"] == "custom" and s["cn"]:
                    pairs += [("cn", s["cn"]), ("cu", s["cu"])]
            pairs += [("size", x) for x in s["size"]] + [("mk", x) for x in s["mk"]] + [("th", x) for x in s["th"]]
            if s["only"]:
                pairs.append(("only", "1"))
            if s["q"]:
                pairs.append(("q", s["q"]))
            if s["sort"] != "move":
                pairs.append(("sort", s["sort"]))
            if s["lim"] != tracker.PAGE:
                pairs.append(("lim", s["lim"]))
            return "/movers/tracker" + ("?" + urlencode(pairs) if pairs else "")

        picked = len(sizes) + len(markets) + len(themed) + (1 if only else 0)
        newest = max((r["as_of"] for r in cache.values()), default=None)
        page = render_template("tracker.html", user=user, tab="movers", st=state, u=u, per=per, periods=tracker.PERIODS, sorts=tracker.SORTS, units=tracker.UNITS,
                               themes=sorted(themes.THEMES, key=lambda t: (t["slug"] not in themed, -res["facets"]["theme"][t["slug"]])), facets=res["facets"], sizes_all=tracker.SIZES, yours=yours, rest=rest, rest_more=max(0, len(rest_all) - len(rest)),
                               n_yours=len(res["yours"]), n_rest=len(rest_all), picked=picked, built=bool(cache),
                               as_of=datetime.fromisoformat(newest).strftime("%d %b") if newest else None,
                               ai_on=bool(config.ANTHROPIC_API_KEY), why_left=max(0, config.WHY_PER_USER_DAILY - why_used), why_total=config.WHY_PER_USER_DAILY,
                               n_followed=len(watch | buck), sizes_known=len(cap_by), size_labels=tracker.SIZE_LABEL, have_q=bool(q))
        resp = app.make_response(page)
        resp.headers["Cache-Control"] = "private, no-store"                                  # per person and always current: never reused by the browser
        return resp

    @app.route("/movers/waking")
    def movers_waking():
        """Quiet stocks that have started moving: flat for about three months, then a rise on far more trading than usual. Every company size,
        because that is how a little-followed stock gets seen early. Filter by when it started, by size and by how strong the sign is."""
        uid = session.get("uid")
        if not uid:
            return redirect(url_for("index"))
        user, (followed, cap_by) = _load(lambda: db.followed_symbols(uid), db.all_caps)
        if not user:
            return redirect(url_for("index"))
        when = request.args.get("when") if request.args.get("when") in ("today", "3d", "2w") else "today"
        size = request.args.get("size") if request.args.get("size") in ("all", "small", "bigger") else "all"
        strong = request.args.get("level") == "strong"
        limit = {"today": 0, "3d": 2, "2w": 9}[when]
        day = db.latest_movers_day()
        every = [m for m in (db.movers_on(day, "wake") if day else []) if m["symbol"] in catalog.BY_SYMBOL]
        rows = []
        for m in sorted(every, key=lambda m: (m["w3"], -m["score"])):
            if (m["w3"] or 0) > limit or (strong and m["tier"] != 1):
                continue
            sz = movers.size_of(cap_by.get(m["symbol"]))
            if (size == "small") != (sz == "small") and size != "all":
                continue
            item = catalog.BY_SYMBOL[m["symbol"]]
            woke = datetime.fromisoformat(m["woke_on"]) if m.get("woke_on") else None
            rows.append({"symbol": m["symbol"], "name": item["name"], "path": f"/stock/{quote(m['symbol'], safe='')}", "jump": m["w1"], "volume_x": m["w2"], "since": m["move"],
                         "when": "Today" if (m["w3"] or 0) == 0 else woke.strftime("%a %d %b") if woke else "Recently", "strong": m["tier"] == 1,
                         "size": sz, "size_label": movers.SIZE_LABELS[sz], "mine": m["symbol"] in followed,
                         "market": "India" if item["group"] == "India" else "US", "price": f"{catalog.currency_symbol(m['symbol'])}{m['price']:,.2f}"})
        rows.sort(key=lambda r: (not r["mine"],))                                   # the person's own stocks first, the scan's order after
        counts = {w: sum((m["w3"] or 0) <= lim for m in every) for w, lim in (("today", 0), ("3d", 2), ("2w", 9))}
        return render_template("movers_waking.html", user=user, tab="movers", rows=rows, day=day, when=when, size=size, strong=strong, counts=counts,
                               emailed=request.args.get("emailed"))

    @app.route("/movers/streaks")
    def movers_streaks():
        """What has moved over the last 1 to 3 weeks (or months), rising or falling. The person's own stocks are worked out from
        current prices every time the page opens and come first; the rest of the market comes from the daily update."""
        uid = session.get("uid")
        if not uid:
            return redirect(url_for("index"))
        kind = "down" if request.args.get("dir") == "down" else "up"
        span = "months" if request.args.get("span") == "months" else "weeks"
        sort = request.args.get("sort") if request.args.get("sort") in movers.SORTS else "best"
        scope = request.args.get("scope") if request.args.get("scope") in ("market", "mine") else "all"   # the whole market, only your stocks, or both on one page
        # Everything the page needs from the database, fetched at the same time (one round trip's wait, not six).
        user, (followed, perf, scan_rows, brief_rows, cap_by, facts, why_used) = _load(
            lambda: db.followed_symbols(uid), lambda: db.perf_for_followed(uid), lambda: db.movers_latest(span, uid),
            lambda: db.briefs_since((datetime.now(timezone.utc).date() - timedelta(days=max(7, config.MOVERS_ANSWER_DAYS))).isoformat()),
            db.all_caps, db.facts_light, lambda: db.reads_used_today(uid, "why"))
        if not user:
            return redirect(url_for("index"))
        live, loading, mine_as_of, covered, refreshing = _fresh_for(followed, perf)
        scan_day = scan_rows[0]["day"] if scan_rows else None
        day = scan_day or datetime.now(timezone.utc).date().isoformat()
        rows = [r for r in scan_rows if r["symbol"] not in covered] + live                     # a followed stock we have prices for comes only from them
        sized = movers.sized_enough(scan_rows, cap_by)                                         # no sizes yet (first run): show everything, no size row
        size = request.args.get("size") if request.args.get("size") in movers.SIZE_VIEWS else "bigger"
        sizes = movers.sizes_of(rows, cap_by) if sized else {}
        all_rows = rows                                                                        # the summary box describes the whole list, whatever size is chosen
        followed_in = len(followed)
        if sized:                                                                              # the chosen sizes apply to the person's own stocks and to the rest alike
            allowed = movers.SIZE_VIEWS[size]
            rows = [r for r in rows if sizes[r["symbol"]] in allowed]
            followed_in = sum(movers.size_of(cap_by.get(s)) in allowed for s in followed)
        for r in rows:
            r.setdefault("name", catalog.name_of(r["symbol"]))                                  # for the A to Z order
        lay = movers.layout(rows, followed, kind, span, sort=sort)
        saved = {}
        for b in brief_rows:                                                                   # answers still current for this list (oldest first: the newest wins)
            if b["day"] >= movers.since(day):
                saved[b["symbol"]] = b
        view = lambda rs: [_mover_view(r, day, saved, followed, sizes, facts) for r in rs if r["symbol"] in catalog.BY_SYMBOL]
        mine_week = [r for r in all_rows if r["symbol"] in followed and r["span"] == "weeks"]
        age = (datetime.now(timezone.utc).date() - datetime.fromisoformat(scan_day).date()).days if scan_day else None
        model = {"mine": {t: view(lay["mine"][t]) for t in movers.TIERS},
                 "others": {t: (view(lay["others"][t][0]), view(lay["others"][t][1]), lay["others"][t][2]) for t in movers.TIERS},
                 "why_left": max(0, config.WHY_PER_USER_DAILY - why_used), "why_total": config.WHY_PER_USER_DAILY,
                 "followed_in": followed_in, "n_mine": lay["n_mine"], "n_others": lay["n_others"], "followed": len(followed), "loading": loading, "refreshing": refreshing,
                 "hero_up": sum(r["kind"] == "up" for r in mine_week), "hero_down": sum(r["kind"] == "down" for r in mine_week),
                 "hero_names": [{"name": catalog.name_of(r["symbol"]), "symbol": r["symbol"], "kind": r["kind"], "move": f"{r['move']:+.1f}%"}
                                for r in sorted(mine_week, key=lambda r: -abs(r["move"])) if r["symbol"] in catalog.BY_SYMBOL][:12],
                 "news": _news_cards(followed, brief_rows) if followed else [],
                 "updated": None if age is None or len(scan_rows) < config.MOVERS_MIN_SCAN else "today" if age == 0 else "yesterday" if age == 1 else f"{age} days ago",
                 "old": age is not None and age >= 4,
                 "built": len(scan_rows) >= config.MOVERS_MIN_SCAN,
                 "list_path": f"/l/{scan_day}" if scan_day else None,
                 "list_url": f"{config.BASE_URL}/l/{scan_day}", "list_title": "The market's biggest risers and fallers on buyDips",
                 "mine_as_of": datetime.fromisoformat(mine_as_of).strftime("%a %d %b") if mine_as_of else None}
        return render_template("movers.html", user=user, tab="movers", scope=scope, kind=kind, span=span, sort=sort, size=size, sized=sized, m=model, welcome=bool(request.args.get("welcome")),
                               emailed=bool(request.args.get("emailed")),
                               ai_on=bool(config.ANTHROPIC_API_KEY), have_scan=bool(scan_day))

    @app.route("/movers/why", methods=["POST"])
    def movers_why():
        """Look for the news behind one stock's move. Free when the answer is already saved or no headline looks important; only
        otherwise does it use AI, within a per-person daily allowance. JSON: {html}."""
        user = current_user()
        if not user:
            return Response("{}", status=401, mimetype="application/json")
        check_csrf()
        sym = request.form.get("sym", "")
        span = "months" if request.form.get("span") == "months" else "weeks"
        day = db.latest_movers_day() or datetime.now(timezone.utc).date().isoformat()
        m = None
        if sym in catalog.BY_SYMBOL and request.form.get("n", "").isdigit():                 # asked from the Early tracker: any stock, any period
            n = max(2, min(int(request.form["n"]), tracker.MAX_DAYS))
            own = db.perf_for([sym]).get(sym)
            closes = charts.closes(own["series"]) if own and own.get("series") else (tracker.load().get(sym) or {}).get("closes")
            m = tracker.synth_mover(sym, n, closes) if closes else None
        if not m and sym in catalog.BY_SYMBOL:
            m = db.mover_for(sym, day, span)
        if not m and sym in db.followed_symbols(user["id"]):                                # one of their own stocks, flagged just now
            live, _ = movers.live_results(db.perf_for([sym]), [sym])
            m = next((r for r in live if r["span"] == span), None)
        if not m:
            return Response(json.dumps({"html": render_template("_mover_ai_frag.html", state="msg", text="That stock isn't on this list.")}), status=404, mimetype="application/json")

        def reply(state, b=None, text=""):
            html = render_template("_mover_ai_frag.html", state=state, b=b, text=text, sym=sym, span=span)
            r = Response(json.dumps({"html": html}), mimetype="application/json")
            r.headers["Cache-Control"] = "no-store"
            return r

        saved = db.recent_brief(sym, movers.since(day))
        if saved:
            return reply("ready" if saved["worthy"] else "nothing", saved)
        if not config.ANTHROPIC_API_KEY:
            return reply("msg", text="News explanations aren't switched on right now.")
        if time.monotonic() < _why_failed.get(sym, 0):                                      # it just failed: do not hammer the research service
            return reply("msg", text="We couldn't reach the research service for this stock a moment ago. Try again in a few minutes.")
        claim = db.claim_read(user["id"], config.WHY_PER_USER_DAILY, config.WHY_DAILY_BUDGET, "why")
        if claim == "user":
            return reply("msg", text=f"You've used today's {config.WHY_PER_USER_DAILY} lookups. They reset at midnight UTC (5:30 AM IST).")
        if claim == "site":
            return reply("msg", text="Lookups are very busy today. Try again tomorrow.")
        if not _why_slot.acquire(blocking=False):
            db.refund_read(user["id"], "why")
            return reply("msg", text="Another lookup is running. Try again in a moment.")
        try:
            with db.stock_lock(sym) as got:                                                  # one lookup per stock at a time, on every worker
                if not got:
                    db.refund_read(user["id"], "why")
                    return reply("msg", text="Someone else is looking this one up. Try again in a moment.")
                saved = db.recent_brief(sym, movers.since(day))                              # the lock holder has probably just saved it
                if saved:
                    db.refund_read(user["id"], "why")                                        # nothing new was asked, so it costs them nothing
                    return reply("ready" if saved["worthy"] else "nothing", saved)
                res = movers.explain(YahooProvider(), sym, m, day)
        finally:
            _why_slot.release()
        if res["state"] == "failed":
            db.refund_read(user["id"], "why")
            _why_failed[sym] = time.monotonic() + config.WHY_FAIL_PAUSE_SECONDS
            return reply("msg", text="We couldn't reach the research service just now. Try again in a few minutes.")
        log.info("movers why: state=%s", res["state"])
        return reply(res["state"], res["brief"])

    def _mover_or_404(day: str, span: str, symbol: str) -> dict:
        if not re.fullmatch(r"\d{4}-\d{2}-\d{2}", day) or span not in ("weeks", "months") or symbol not in catalog.BY_SYMBOL:
            abort(404)
        m = db.mover_for(symbol, day, span)
        if not m and day in (db.latest_movers_day(), datetime.now(timezone.utc).date().isoformat()):
            # Not in the market-wide list (it fails that list's liquidity bar) but flagged on the prices we hold: still shareable.
            live, _ = movers.live_results(db.perf_for([symbol]), [symbol])
            m = next((r for r in live if r["span"] == span), None)
        if not m:
            abort(404)
        return _mover_view(m, day, db.briefs_recent([symbol], movers.since(day)), set())

    def _market_list(day: str, by: str, n: int = 25, size: str = "bigger") -> dict:
        """The market's biggest risers and fallers over one period (1 week, 1 month or 3 months), from the saved nightly list: every flagged
        stock with its 1 week, 1 month and 3 month moves worked out from the stored closes, plus any news already saved for it. Nothing here
        looks anything up or asks AI."""
        if not re.fullmatch(r"\d{4}-\d{2}-\d{2}", day) or by not in ("1w", "1m", "3m"):
            abort(404)
        seen = {}
        for span in ("weeks", "months"):                                                    # a stock on both lists counts once
            for r in db.movers_on(day, span):
                if r["symbol"] in catalog.BY_SYMBOL and r["symbol"] not in seen:
                    seen[r["symbol"]] = r
        if len(seen) < max(1, config.MOVERS_MIN_SCAN // 2):                                 # nothing real to share yet
            abort(404)
        cap_by = db.all_caps()
        sized = movers.sized_enough(list(seen.values()), cap_by)
        size = size if size in movers.SIZE_VIEWS else "bigger"
        if sized:                                                                           # a shared list leaves out small companies unless asked
            seen = {s: r for s, r in seen.items() if movers.size_of(cap_by.get(s)) in movers.SIZE_VIEWS[size]}
        else:
            size = "all"
        news = db.briefs_recent(list(seen), movers.since(day))
        rows = []
        for sym, r in seen.items():
            p = movers.periods(r)
            if p[by] is None:
                continue
            b = news.get(sym)
            rows.append({"symbol": sym, "name": catalog.name_of(sym), "p": p, "value": p[by], "path": f"/m/{day}/{r['span']}/{quote(sym, safe='')}",
                         "news": b["headline"] if b and b.get("worthy") and b.get("headline") else None,
                         "as_of": r.get("as_of")})
        ups = sorted((r for r in rows if r["value"] > 0), key=lambda r: -r["value"])[:n]
        downs = sorted((r for r in rows if r["value"] < 0), key=lambda r: r["value"])[:n]
        dates = sorted(r["as_of"] for r in rows if r.get("as_of"))
        label = {"1w": "1 week", "1m": "1 month", "3m": "3 months"}[by]
        return {"ups": ups, "downs": downs, "by": by, "label": label, "total": len(rows), "day": day,
                "title": f"Market movers over {label}", "path": f"/l/{day}", "url": f"{config.BASE_URL}/l/{day}?by={by}" + ("" if size == "bigger" else f"&size={size}"),
                "size": size, "sized": sized, "q": f"by={by}" + ("" if size == "bigger" else f"&size={size}"),
                "as_of": datetime.fromisoformat(dates[-1]).strftime("%d %b") if dates else None,
                "day_label": datetime.fromisoformat(day).strftime("%d %b %Y")}

    @app.route("/l/<day>")
    def list_page(day):
        v = _market_list(day, request.args.get("by", "1w"), size=request.args.get("size", "bigger"))
        resp = app.make_response(render_template("list.html", user=safe_user(), tab=None, v=v, base=config.BASE_URL))
        resp.headers["X-Robots-Tag"] = "noindex"
        return resp

    @app.route("/l/<day>/<fmt>.png")
    def list_image(day, fmt):
        if fmt not in ("story", "link"):
            abort(404)
        v = _market_list(day, request.args.get("by", "1w"), 5, request.args.get("size", "bigger"))
        shown = 5 if fmt == "story" else 3
        png = card.render_list({"title": v["title"], "by": v["by"], "as_of": v["as_of"],
                                "sub": f"Top {shown} risers and fallers of {v['total']}" + (" bigger companies" if v["size"] == "bigger" else " on today's list"),
                                "ups": [{"name": r["name"], "p": r["p"]} for r in v["ups"]],
                                "downs": [{"name": r["name"], "p": r["p"]} for r in v["downs"]]}, fmt)
        resp = Response(png, mimetype="image/png")
        resp.headers["Cache-Control"] = "public, max-age=1800"
        resp.headers["X-Robots-Tag"] = "noindex"
        if request.args.get("download"):
            resp.headers["Content-Disposition"] = f'attachment; filename="buydips-movers-{v["by"]}.png"'
        return resp

    @app.route("/m/<day>/<span>/<symbol>")
    def mover_page(day, span, symbol):
        v = _mover_or_404(day, span, symbol)
        resp = app.make_response(render_template("mover.html", user=safe_user(), tab=None, r=v, base=config.BASE_URL,
                                                 day_label=datetime.fromisoformat(day).strftime("%d %b %Y")))
        resp.headers["X-Robots-Tag"] = "noindex"
        return resp

    @app.route("/m/<day>/<span>/<symbol>/<kind>.png")
    def mover_image(day, span, symbol, kind):
        if kind not in ("story", "link", "chart"):
            abort(404)
        v = _mover_or_404(day, span, symbol)
        if len(v["spark"]) < 10:
            abort(404)
        b = v.get("brief")
        png = card.render_mover({"name": v["name"], "market": "US" if v["market"] == "US" else "IN", "title": v["title"], "move_text": v["move_text"],
                                 "over": v["over"], "tone": v["tone"], "parts": list(reversed(v["parts"])), "story": " ".join(v["story"]),
                                 "news": b["headline"] if b and b.get("headline") else None, "series": v["spark"], "chart_label": "Last 3 months",
                                 "as_of": v["as_of_text"]}, kind)
        resp = Response(png, mimetype="image/png")
        resp.headers["Cache-Control"] = "public, max-age=1800"
        resp.headers["X-Robots-Tag"] = "noindex"
        if request.args.get("download"):
            resp.headers["Content-Disposition"] = f'attachment; filename="buydips-{symbol.split(".")[0].lower()}.png"'
        return resp

    def _brief_or_404(day: str, symbol: str):
        if not re.fullmatch(r"\d{4}-\d{2}-\d{2}", day) or symbol not in catalog.BY_SYMBOL:
            abort(404)
        b = db.get_brief(symbol, day)
        if not b or not b["worthy"]:
            abort(404)        # a brief that wasn't notable is never public
        return briefs.view(symbol, b, db.perf_for([symbol]).get(symbol))

    @app.route("/brief/<day>/<symbol>")
    def brief_page(day, symbol):
        v = _brief_or_404(day, symbol)
        resp = app.make_response(render_template("brief.html", user=safe_user(), tab=None, b=v, base=config.BASE_URL))
        resp.headers["X-Robots-Tag"] = "noindex"
        return resp

    @app.route("/brief/<day>/<symbol>/<kind>.png")
    def brief_image(day, symbol, kind):
        if kind not in ("story", "link", "chart"):
            abort(404)
        v = _brief_or_404(day, symbol)
        if len(v["values"]) < 10:
            abort(404)
        png = card.render_brief({"name": v["name"], "market": v["market"], "headline": v["headline"], "series": v["values"],
                                 "tone": v["tone"], "move": v["move"], "signals": v["signals"]}, kind)
        resp = Response(png, mimetype="image/png")
        resp.headers["Cache-Control"] = "public, max-age=1800"
        resp.headers["X-Robots-Tag"] = "noindex"
        if request.args.get("download"):
            resp.headers["Content-Disposition"] = f'attachment; filename="buydips-{symbol.split(".")[0].lower()}.png"'
        return resp

    @app.route("/performance/share", methods=["POST"])
    def performance_share():
        user = current_user()
        if not user:
            return redirect(url_for("index"))
        check_csrf()
        action = request.form.get("action", "")
        if action == "off":
            db.set_perf_share(user["id"], None)
        elif action == "on":
            subs = db.get_subscriptions(user["id"])
            if not performance.share_model(performance.build(subs, db.perf_for(list(subs) + list(performance.BENCH.values())))):
                return page("Nothing to share yet", "Your price history is still being gathered. Try again tomorrow.", 400)
            db.set_perf_share(user["id"], user.get("perf_share_token") or secrets.token_urlsafe(9))
        else:
            abort(400)
        return redirect(url_for("performance_page", changed="shared" if action == "on" else "unshared"))

    def _perf_share_or_404(token: str) -> dict:
        owner = db.get_perf_share_user(token)
        if not owner:
            abort(404)
        subs = db.get_subscriptions(owner["id"])
        m = performance.share_model(performance.build(subs, db.perf_for(list(subs) + list(performance.BENCH.values()))))
        if not m:
            abort(404)      # they unfollowed everything, or history isn't there: nothing to show
        return m

    @app.route("/p/<token>")
    def shared_performance(token):
        m = _perf_share_or_404(token)
        owner = db.get_perf_share_user(token)
        resp = app.make_response(render_template("shared_perf.html", user=current_user(), tab=None, m=m, token=token, base=config.BASE_URL,
                                                 mine=bool(current_user() and current_user()["id"] == owner["id"])))
        resp.headers["X-Robots-Tag"] = "noindex"
        return resp

    @app.route("/p/<token>/<kind>.png")
    def shared_performance_card(token, kind):
        if kind not in ("story", "link"):
            abort(404)
        resp = Response(card.render(_perf_share_or_404(token), kind), mimetype="image/png")
        resp.headers["Cache-Control"] = "public, max-age=1800"
        resp.headers["X-Robots-Tag"] = "noindex"
        if request.args.get("download"):
            resp.headers["Content-Disposition"] = 'attachment; filename="buydips-performance.png"'
        return resp

    @app.route("/import", methods=["GET", "POST"])
    def import_holdings():
        """Switch on alerts for the stocks in a broker's holdings file (or pasted names). Nothing from the file is kept."""
        user = current_user()
        if not user:
            return redirect(url_for("index"))
        if request.method == "GET":
            return render_template("import.html", user=user, tab="watchlist", result=None, levels=config.START_LEVELS)
        request.max_content_length = importer.MAX_BYTES + 200_000   # this page alone accepts a file (the site default is 64 KB)
        check_csrf()
        upload, pasted = request.files.get("file"), request.form.get("pasted", "")
        try:
            if upload and upload.filename:
                rows, loose = importer.read_file(upload.filename, upload.read(importer.MAX_BYTES + 1)), False
            elif pasted.strip():
                rows, loose = importer.read_text(pasted[:200_000]), True
            else:
                return page("Choose a file", "Pick your holdings file, or paste your stock names.", 400)
        except importer.ImportError_ as exc:
            return page("We couldn't read that", str(exc), 400)
        found, unknown = importer.find_holdings(rows, loose)
        following = db.get_subscriptions(user["id"])
        new = [i for i in found if i["symbol"] not in following]
        room = max(0, config.MAX_WATCHLIST_ITEMS - len(following))
        result = {"new": new, "already": [i for i in found if i["symbol"] in following], "unknown": unknown,
                  "room": room, "checked": {i["symbol"] for i in new[:room]}, "found": len(found)}
        return render_template("import.html", user=user, tab="watchlist", result=result, levels=config.START_LEVELS,
                               lvl=_level(request.form.get("lvl")), limit=config.MAX_WATCHLIST_ITEMS)

    @app.route("/import/confirm", methods=["POST"])
    def import_confirm():
        user = current_user()
        if not user:
            return redirect(url_for("index"))
        check_csrf()
        lvl = _level(request.form.get("lvl"))
        merged = dict(db.get_subscriptions(user["id"]))
        for symbol in request.form.getlist("sym"):
            item = catalog.BY_SYMBOL.get(symbol)
            if item and item["type"] in catalog.TRADED and catalog.offered(item):
                merged.setdefault(symbol, lvl)         # followed ones keep their own level
        if len(merged) > config.MAX_WATCHLIST_ITEMS:
            return page("That's too many", f"A watchlist holds up to {config.MAX_WATCHLIST_ITEMS} items and this would make "
                        f"{len(merged)}. Go back and untick a few.", 400)
        db.set_subscriptions(user["id"], merged)
        return redirect(url_for("watchlist", saved=1))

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
