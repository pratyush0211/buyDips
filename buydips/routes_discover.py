"""Performance, themes, search, shared performance pages and holdings import.

Routes are registered onto the app by register(app, c): `c` carries the shared helpers made in create_app (sign-in, csrf, page rendering and so on)."""
import secrets
from datetime import datetime, timezone
from flask import Response, abort, redirect, render_template, request, url_for
from . import briefs, card, catalog, config, db, importer, movers, performance, themes
from . import web


def register(app, c):
    _level = c._level
    check_csrf = c.check_csrf
    current_user = c.current_user
    page = c.page
    safe_user = c.safe_user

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
        prices = web._starting_prices(picks)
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
