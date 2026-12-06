"""Sign-in, contact, settings, alerts and account deletion.

Routes are registered onto the app by register(app, c): `c` carries the shared helpers made in create_app (sign-in, csrf, page rendering and so on)."""
import re
import threading
from datetime import datetime, timezone
from flask import abort, redirect, render_template, request, send_from_directory, session, url_for
from . import config, db, emails, links, markets
from . import web
from .web import EMAIL_RE, _alert_groups, _announce_new_user, log


def register(app, c):
    _client_ip = c._client_ip
    _home = c._home
    _seen = c._seen
    check_csrf = c.check_csrf
    current_user = c.current_user
    page = c.page
    safe_user = c.safe_user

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
        ok = web.send_email(owner, f"buyDips message from {email}",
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
            sent = web.send_email(email, subject, text, html=html)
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
            web._background(_announce_new_user, email)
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
