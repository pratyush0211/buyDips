"""The watchlist, buckets and shared bucket pages.

Routes are registered onto the app by register(app, c): `c` carries the shared helpers made in create_app (sign-in, csrf, page rendering and so on)."""
import json
import re
import secrets
from typing import Optional
from datetime import datetime, timedelta, timezone
from flask import Response, abort, redirect, render_template, request, session, url_for
from . import funds as funds_mod, bucketstory, buckets as bucketmath, card, catalog, charts, config, db, markets, movers, reader, screener
from . import data
from . import web
from .web import _FIND_MORE, _POPULAR, _synced_text, log


def register(app, c):
    _bucket_full = c._bucket_full
    _bucket_or_404 = c._bucket_or_404
    _load = c._load
    _news_cards = c._news_cards
    _next_bucket_name = c._next_bucket_name
    _seen = c._seen
    check_csrf = c.check_csrf
    current_user = c.current_user
    page = c.page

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
        shown = [{**i, "search": catalog.search_text(i)} for i in hits[:web.FIND_MORE_LIMIT]]
        html = render_template("_wl_rows.html", rows=shown, subs=db.get_subscriptions(user["id"]),
                               lvl=lvl if lvl in config.START_LEVELS else None, default_threshold=catalog.default_threshold)
        resp = Response(json.dumps({"html": html, "more": max(0, len(hits) - web.FIND_MORE_LIMIT)}), mimetype="application/json")
        resp.headers["Cache-Control"] = "no-store"
        return resp


    # ---------- buckets ----------

    def _clean_name(raw: str) -> str:
        return " ".join(raw.split())[:40]


    def _owns(b: dict) -> bool:
        u = current_user()
        return bool(u and u["id"] == b["user_id"])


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
            prices = web._starting_prices(symbols)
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
        prices = web._starting_prices(new)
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

    return {"bucket_add": bucket_add}
