"""The Sectors dashboard and its share pictures.

Routes are registered onto the app by register(app, c): `c` carries the shared helpers made in create_app (sign-in, csrf, page rendering and so on)."""
from datetime import datetime, timezone
from flask import Response, abort, render_template, request
from . import sectors as sectormod, card, db, tracker
from . import data


def register(app, c):
    safe_user = c.safe_user

    def _sectors_data(args):
        market = args.get("m") if args.get("m") in ("India", "US") else "India"
        period = args.get("p") if args.get("p") in sectormod.BY_KEY and args.get("p") != "1d" else "1m"
        details = {sym: f["sector"] for sym, f in db.facts_light().items() if f.get("sector")}   # remembered for a minute inside facts_light
        return market, period, sectormod.build_cached(tracker.load(), sectormod.sector_map(market, details), market, period)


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
