"""The stock page, its card, news and add-to-watchlist actions.

Routes are registered onto the app by register(app, c): `c` carries the shared helpers made in create_app (sign-in, csrf, page rendering and so on)."""
import json
from urllib.parse import quote
from datetime import datetime, timezone
from flask import Response, abort, redirect, render_template, request, session, url_for
from . import card, catalog, charts, config, db, live, movers, stockpage, tech, tracker


def register(app, c):
    _load = c._load
    _tech_open_view = c._tech_open_view
    bucket_add = c.bucket_add
    check_csrf = c.check_csrf
    current_user = c.current_user
    page = c.page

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
