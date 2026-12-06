"""Mutual funds: the fund page, fund lists, API and the SIP calculator.

Routes are registered onto the app by register(app, c): `c` carries the shared helpers made in create_app (sign-in, csrf, page rendering and so on)."""
from typing import Optional
from urllib.parse import parse_qsl
from werkzeug.datastructures import MultiDict
from datetime import datetime
from flask import Response, abort, jsonify, redirect, render_template, request, url_for
from . import fundstats, holdings as holdings_mod, sip as sipmod, funds as funds_mod, card, charts, config, db
from . import data


def register(app, c):
    _bucket_full = c._bucket_full
    _bucket_or_404 = c._bucket_or_404
    check_csrf = c.check_csrf
    current_user = c.current_user
    page = c.page
    safe_user = c.safe_user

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
