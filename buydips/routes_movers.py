"""Movers: the daily lists, patterns, tracker, streaks, 'why' and the shareable list and brief pages.

Routes are registered onto the app by register(app, c): `c` carries the shared helpers made in create_app (sign-in, csrf, page rendering and so on)."""
import json
import re
import time
from urllib.parse import urlencode, quote
from datetime import datetime, timedelta, timezone
from flask import Response, abort, redirect, render_template, request, session, url_for
from . import briefs, card, catalog, charts, config, db, live, markets, movers, themes, tech, tracker
from . import web
from .web import log


def register(app, c):
    _fresh_for = c._fresh_for
    _fund_tiles = c._fund_tiles
    _load = c._load
    _mover_view = c._mover_view
    _news_cards = c._news_cards
    _tech_open_view = c._tech_open_view
    _why_failed = c._why_failed
    _why_slot = c._why_slot
    check_csrf = c.check_csrf
    current_user = c.current_user
    safe_user = c.safe_user

    @app.route("/movers")
    def movers_page():
        """The Movers tab: four cards (the market's move tracker, your watchlist, your buckets, technical patterns), each a short headline from
        stored results. The detail lives on the pages behind them."""
        uid = session.get("uid")
        if not uid:
            return redirect(url_for("index"))
        if request.args.get("welcome") or request.args.get("emailed"):                      # the first-visit and opt-in notes live on the tracker page
            return redirect(url_for("movers_streaks", scope="mine", **request.args.to_dict()))
        user, (followed, perf, my_buckets, my_funds) = _load(
            lambda: db.followed_symbols(uid), lambda: db.perf_for_followed(uid), lambda: db.list_buckets(uid), lambda: db.fund_subs_get(uid))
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
        return render_template("movers_home.html", user=user, tab="movers", c=card, f=_fund_tiles(my_funds))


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
                res = movers.explain(web.YahooProvider(), sym, m, day)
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
