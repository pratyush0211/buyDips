"""The website: sign in with an emailed link, pick what to watch, unsubscribe."""

import gzip
import json
import logging
import re
import secrets
import threading
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone

from flask import Flask, Response, abort, g, redirect, render_template, request, send_from_directory, session, url_for

from . import briefs, buckets as bucketmath, card, catalog, config, db, emails, importer, links, markets, performance, reader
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


def _fetch_quotes(symbols: list) -> dict:
    """Live prices for newly added stocks in one provider call: {symbol: Quote}. Empty if the provider is slow or down
    (the next sync fills the prices in)."""
    try:
        return _price_pool.submit(YahooProvider().fetch, symbols).result(timeout=8)
    except Exception:  # noqa: BLE001
        return {}


from . import icons  # noqa: E402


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
        if c and datetime.utcnow() - c["updated_at"] < timedelta(hours=6):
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
    """The user's alert history as [{day, rows}], newest first, with times in Indian Standard Time."""
    now = datetime.now(timezone.utc).astimezone(markets.IST)
    groups = []
    for r in db.alerts_for_user(user_id):
        when = r["sent_at"].replace(tzinfo=timezone.utc).astimezone(markets.IST)
        gap = (now.date() - when.date()).days
        day = "Today" if gap == 0 else "Yesterday" if gap == 1 else when.strftime("%a %d %b")
        cur = catalog.currency_symbol(r["symbol"])
        row = {
            "name": catalog.name_of(r["symbol"]), "symbol": r["symbol"],
            "time": markets._clock(when) + " IST",
            "drop": None if r["change_pct"] is None else f"\u2212{abs(r['change_pct']):.2f}%",
            "detail": None if r["price"] is None else f"{cur}{r['price']:,.2f} vs {cur}{r['prev_close']:,.2f} close",
            "level": None if r["threshold_pct"] is None else f"{r['threshold_pct']:g}%",
        }
        if not groups or groups[-1]["day"] != day:
            groups.append({"day": day, "rows": []})
        groups[-1]["rows"].append(row)
    return groups


def create_app() -> Flask:
    local = config.BASE_URL.startswith("http://127.0.0.1")
    if not local and (config.SECRET_KEY == "dev-only-change-me" or len(config.SECRET_KEY) < 32):
        raise RuntimeError(
            "SECRET_KEY is missing or too short. Set it to the same long random value (32+ characters) "
            "used by the GitHub SECRET_KEY secret."
        )

    app = Flask(__name__)
    app.secret_key = config.SECRET_KEY
    app.config.update(
        SESSION_COOKIE_HTTPONLY=True,
        SESSION_COOKIE_SAMESITE="Lax",
        SESSION_COOKIE_SECURE=config.BASE_URL.startswith("https://"),
        MAX_CONTENT_LENGTH=64 * 1024,
    )
    db.init_db()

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

    app.jinja_env.globals.update(
        csrf_token=csrf_token, year=datetime.utcnow().year, contact_email=config.CONTACT_EMAIL,
        base_url=config.BASE_URL, icon=icons.badge
    )

    @app.after_request
    def security_headers(resp):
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

    @app.route("/")
    def index():
        if safe_user():  # signed in: open straight on the app, like an iPhone app would
            return redirect(url_for("watchlist"))
        indexes = [i for i in catalog.ITEMS if i["type"] == "index" and catalog.offered(i)]
        examples = ["Nifty 50", "Nifty Bank", "Nasdaq-100", "Reliance", "TCS", "HDFC Bank", "Infosys", "Apple", "NVIDIA", "Microsoft", "Gold BeES"]
        return render_template(
            "index.html", user=safe_user(), n_indexes=len(indexes),
            n_india=sum(i["type"] == "stock" and i["group"] == "India" for i in catalog.ITEMS),
            n_us=sum(i["type"] == "stock" and i["group"] == "US" for i in catalog.ITEMS), examples=examples,
        )

    @app.route("/privacy")
    def privacy():
        return render_template("privacy.html", user=safe_user())

    @app.route("/login", methods=["POST"])
    def login():
        check_csrf()
        email = db.normalize_email(request.form.get("email", ""))
        if not EMAIL_RE.match(email) or len(email) > 254:
            return page("Check your email address", "That doesn't look like a valid email address.", 400)

        # Same response whether or not the address is known, and at most one link per minute.
        wait = db.seconds_since_login_link(email)
        if wait is None or wait >= config.LOGIN_LINK_COOLDOWN_SECONDS:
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
        session["uid"] = user["id"]
        return redirect(url_for("watchlist"))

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
        user = current_user()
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
            return redirect(url_for("watchlist", saved=1))

        subs = db.get_subscriptions(user["id"])
        start = request.args.get("start") if request.args.get("start") in ("india", "us", "metals", "indexes") else None
        try:
            lvl = float(request.args.get("lvl", ""))
        except ValueError:
            lvl = None
        lvl = lvl if lvl in config.START_LEVELS else None
        first_run = not subs and start is None and not request.args.get("saved")   # a brand-new, empty watchlist
        return render_template(
            "watchlist.html", first_run=first_run, start=start or "india", lvl=lvl, levels=config.START_LEVELS, user=user, tab="watchlist", sections=catalog.grouped(keep=subs), totals=catalog.tab_totals(), subs=subs,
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
        rows = db.list_buckets(user["id"])
        items = db.bucket_items_for([b["id"] for b in rows])
        quotes = db.quotes_for({i["symbol"] for v in items.values() for i in v})
        cards = [{**b, **bucketmath.view(items[b["id"]], quotes)} for b in rows]
        return render_template("buckets.html", user=user, tab="buckets", cards=cards,
                               flag_pct=f"{config.BUCKET_FLAG_PCT:g}", limit=config.MAX_BUCKETS)

    @app.route("/buckets/<int:bucket_id>")
    def bucket_page(bucket_id):
        user = current_user()
        if not user:
            return redirect(url_for("index"))
        b = _bucket_or_404(user, bucket_id)
        _seen("buckets")
        items = db.bucket_items_for([b["id"]])[b["id"]]
        quotes = db.quotes_for([i["symbol"] for i in items])
        q = " ".join(request.args.get("q", "").lower().split())[:40]
        have = {i["symbol"] for i in items}
        results = []
        if q:
            results = [i for i in catalog.ITEMS if i["type"] in catalog.TRADED and i["symbol"] not in have
                       and q in catalog.search_text(i)][:12]
        popular = [catalog.BY_SYMBOL[x] for x in _POPULAR if x in catalog.BY_SYMBOL and x not in have] if not items and not q else []
        return render_template("bucket.html", user=user, tab="buckets", b=b, popular=popular, read_ai=reader.ai_ready(), have_symbols=" ".join(sorted(have)), v=bucketmath.view(items, quotes),
                               synced=_synced_text(quotes), q=q, results=results, flag_pct=f"{config.BUCKET_FLAG_PCT:g}",
                               full=len(items) >= config.MAX_BUCKET_ITEMS, max_items=config.MAX_BUCKET_ITEMS,
                               changed=request.args.get("changed"), n_added=request.args.get("n", type=int),
                               share_url=f"{config.BASE_URL}/b/{b['share_token']}" if b.get("share_token") else None)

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
        full = ("Bucket is full", f"A bucket can hold up to {config.MAX_BUCKET_ITEMS} stocks.", 400)
        if len(have) >= config.MAX_BUCKET_ITEMS:  # cheap early exit; the insert below re-checks atomically
            return page(*full)
        prices = _starting_prices(new)
        outcome = db.add_bucket_items(b["id"], [(s, prices[s]) for s in new], limit=config.MAX_BUCKET_ITEMS)
        added = sum(v == "added" for v in outcome.values())
        if not added and "full" in outcome.values():
            return page(*full)
        partial = "full" in outcome.values()
        return redirect(url_for("bucket_page", bucket_id=b["id"], n=added if added > 1 else None,
                                changed=("partial" if partial else "added") if added else None))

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
        log.info("bucket import: via=%s found=%d unknown=%d", result.via, len(result.found), len(result.unknown))
        have = {i["symbol"] for i in db.bucket_items_for([b["id"]])[b["id"]]}
        new = [i for i in result.found if i["symbol"] not in have]
        room = max(0, config.MAX_BUCKET_ITEMS - len(have))
        return render_template("bucket_import.html", user=user, tab="buckets", b=b, new=new, already=[i for i in result.found if i["symbol"] in have],
                               unknown=result.unknown, room=room, checked={i["symbol"] for i in new[:room]}, via=result.via,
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
        """Exactly what a shared bucket reveals: name, stocks and (only if the owner chose) the average."""
        items = db.bucket_items_for([b["id"]])[b["id"]]
        stocks = [{"name": catalog.name_of(i["symbol"]), "market": "IN" if markets.market_of(i["symbol"]) == "India" else "US"}
                  for i in items]
        if not stocks:
            abort(404)  # the owner emptied it: there is nothing to show until they add a stock again
        m = {"name": b["name"], "n": len(stocks), "stocks": stocks}
        if b.get("share_perf"):
            v = bucketmath.view(items, db.quotes_for([i["symbol"] for i in items]))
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
        resp.headers["Cache-Control"] = "public, max-age=300"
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
                               active=user["active"], n_watched=len(db.get_subscriptions(user["id"])))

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
        return redirect(url_for("settings", changed="brief_on" if on else "brief_off"))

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
        subs = db.get_subscriptions(user["id"])
        model = performance.build(subs, db.perf_for(list(subs) + list(performance.BENCH.values())))
        text = performance.template_summary(model) if subs else ""
        found = db.worthy_briefs(list(subs), briefs.since_day())
        perf = db.perf_for(list(found))
        cards = sorted((briefs.view(s, b, perf.get(s)) for s, b in found.items()), key=lambda v: (-v["material"], v["name"]))
        today = datetime.now(timezone.utc).date().isoformat()
        looked = db.briefs_on(subs, today)
        status = {"ran": db.brief_run_done(today), "followed": len([s for s in subs if catalog.BY_SYMBOL.get(s, {}).get("type") != "index"]),
                  "researched": len(looked)}
        token = user.get("perf_share_token")
        return render_template("performance.html", user=user, tab="watchlist", m=model, summary=text, cards=cards, pct=performance.pct, status=status,
                               can_share=performance.share_model(model) is not None, token=token,
                               share_url=f"{config.BASE_URL}/p/{token}" if token else None, changed=request.args.get("changed"))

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
        resp.headers["Cache-Control"] = "public, max-age=300"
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
        resp.headers["Cache-Control"] = "public, max-age=300"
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

    @app.route("/healthz")
    def healthz():
        return "ok"

    return app
