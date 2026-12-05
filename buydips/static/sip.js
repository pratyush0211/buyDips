/* SIP calculator. The page arrives with a first answer worked out by the server (buydips/sip.py); this script redoes the same sums as you move the sliders,
   draws the rest (split, chart, milestones, cost of waiting) and can replay your SIP on a real fund's past prices. Keep the arithmetic identical to sip.py. */
(function () {
  "use strict";
  var root = document.querySelector("[data-sip]");
  if (!root) return;
  var $ = function (s) { return root.querySelector(s); };
  var $$ = function (s) { return Array.prototype.slice.call(root.querySelectorAll(s)); };
  var out = $("[data-out]"), hist = $("[data-hist]");
  var INFLATION = 6, BAND = 3;
  var MILES = [1e5, 5e5, 1e6, 2.5e6, 5e6, 1e7, 2.5e7, 5e7, 1e8, 5e8];
  var ONES = ["", "one", "two", "three", "four", "five", "six", "seven", "eight", "nine", "ten", "eleven", "twelve", "thirteen", "fourteen", "fifteen", "sixteen", "seventeen", "eighteen", "nineteen"];
  var TENS = ["", "", "twenty", "thirty", "forty", "fifty", "sixty", "seventy", "eighty", "ninety"];
  var fund = null;           // {code, name, series: [[date, nav], ...]} once one is picked

  /* ---------- the sums (mirror of sip.py) ---------- */
  function project(monthly, years, pct, step) {
    var i = Math.pow(1 + pct / 100, 1 / 12) - 1, value = 0, invested = 0, rows = [{ year: 0, invested: 0, value: 0 }];
    for (var m = 0; m < years * 12; m++) {
      var dep = monthly * Math.pow(1 + step / 100, Math.floor(m / 12));
      value = (value + dep) * (1 + i);
      invested += dep;
      if ((m + 1) % 12 === 0) rows.push({ year: (m + 1) / 12, invested: invested, value: value });
    }
    return { final: value, invested: invested, gain: value - invested, rows: rows };
  }
  function needed(target, years, pct, step) { var u = project(1, years, pct, step).final; return u ? target / u : 0; }
  function futureCost(cost, years, infl) { return cost * Math.pow(1 + infl / 100, years); }
  function todays(x, years) { return x / Math.pow(1 + INFLATION / 100, years); }

  /* ---------- how numbers are written ---------- */
  function inr(x) {
    var n = Math.round(x), s = String(Math.abs(n));
    if (s.length > 3) {
      var head = s.slice(0, -3), tail = s.slice(-3), parts = [];
      while (head.length > 2) { parts.unshift(head.slice(-2)); head = head.slice(0, -2); }
      if (head) parts.unshift(head);
      s = parts.join(",") + "," + tail;
    }
    return (n < 0 ? "-" : "") + s;
  }
  function short(x) {
    var a = Math.abs(x), v, unit;
    if (a >= 1e7) { v = a / 1e7; unit = "crore"; } else if (a >= 1e5) { v = a / 1e5; unit = "lakh"; } else return "₹" + inr(x);
    return "₹" + v.toFixed(2).replace(/0+$/, "").replace(/\.$/, "") + " " + unit;
  }
  function below100(n) { return n < 20 ? ONES[n] : TENS[Math.floor(n / 10)] + (n % 10 ? "-" + ONES[n % 10] : ""); }
  function below1000(n) { return n < 100 ? below100(n) : ONES[Math.floor(n / 100)] + " hundred" + (n % 100 ? " " + below100(n % 100) : ""); }
  function words(n) {
    n = Math.floor(n);
    if (n <= 0) return "zero";
    var parts = [], units = [[1e7, "crore"], [1e5, "lakh"], [1e3, "thousand"]];
    units.forEach(function (u) { if (n >= u[0]) { parts.push(below100(Math.floor(n / u[0])) + " " + u[1]); n %= u[0]; } });
    if (n) parts.push(below1000(n));
    return parts.join(" ");
  }
  function esc(t) { return String(t).replace(/[&<>"]/g, function (c) { return { "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;" }[c]; }); }
  function num(id, fallback) {
    var el = $("#" + id), v = parseFloat(String(el ? el.value : "").replace(/,/g, ""));
    return isNaN(v) ? fallback : v;
  }
  function clamp(v, lo, hi) { return Math.min(Math.max(v, lo), hi); }
  function perDay(monthly) { return "₹" + inr(monthly * 12 / 365) + " a day"; }

  /* ---------- reading the form ---------- */
  function state() {
    var key = $("#sip-k").value, goal = key !== "grow";
    return { key: key, goal: goal, years: Math.round(clamp(num("sip-y", 15), 1, 40)), rate: clamp(num("sip-r", 12), 0, 25), step: clamp(num("sip-s", 0), 0, 25),
             cost: clamp(num("sip-c", 2500000), 10000, 1e10), infl: clamp(num("sip-n", 6), 0, 20), m: clamp(num("sip-m", 10000), 100, 1e7), today: $("#sip-t").checked };
  }

  /* ---------- drawing ---------- */
  var W = 360, H = 190, L = 6, R = 6, T = 24, B = 28;
  function chart(rows) {
    var n = rows.length, top = 1, i;
    rows.forEach(function (r) { top = Math.max(top, r.value); });
    var base = H - B, xs = [], y = function (v) { return T + (base - T) * (1 - v / top); };
    for (i = 0; i < n; i++) xs.push(L + (W - L - R) * i / Math.max(n - 1, 1));
    function area(key) {
      var pts = rows.map(function (r, k) { return xs[k].toFixed(1) + " " + y(r[key]).toFixed(1); }).join(" L");
      return "M" + xs[0].toFixed(1) + " " + base + " L" + pts + " L" + xs[n - 1].toFixed(1) + " " + base + " Z";
    }
    var last = rows[n - 1].year, mid = Math.round(last / 2);
    return '<svg class="sip-chart" viewBox="0 0 ' + W + " " + H + '" role="img" aria-label="Your money year by year: what you put in, and what it grows to">' +
      '<path class="sip-a-val" d="' + area("value") + '"/><path class="sip-a-in" d="' + area("invested") + '"/>' +
      '<line class="sip-axis" x1="' + L + '" x2="' + (W - R) + '" y1="' + base + '" y2="' + base + '"/>' +
      '<text x="' + L + '" y="16">' + short(top) + '</text>' +
      '<text x="' + L + '" y="' + (H - 6) + '">Now</text>' + (last > 3 ? '<text x="' + (L + (W - L - R) * mid / last) + '" y="' + (H - 6) + '" text-anchor="middle">' + mid + ' yrs</text>' : "") +
      '<text x="' + (W - R) + '" y="' + (H - 6) + '" text-anchor="end">' + last + ' yrs</text></svg>';
  }
  function legendHtml(pr) {
    var inPct = pr.final ? pr.invested / pr.final * 100 : 100, gPct = 100 - inPct;
    return '<svg class="sip-split" viewBox="0 0 100 8" role="img" aria-label="' + Math.round(inPct) + '% is your money, ' + Math.round(gPct) + '% is growth" preserveAspectRatio="none">' +
      '<rect class="sip-s-in" x="0" y="0" width="' + inPct.toFixed(2) + '" height="8"/><rect class="sip-s-gain" x="' + inPct.toFixed(2) + '" y="0" width="' + gPct.toFixed(2) + '" height="8"/></svg>' +
      '<ul class="sip-legend"><li><i class="k-in"></i>You put in <b>' + short(pr.invested) + '</b> (' + Math.round(inPct) + '%)</li><li><i class="k-gain"></i>Growth adds <b>' + short(pr.gain) + '</b> (' + Math.round(gPct) + '%)</li></ul>';
  }
  function milesHtml(rows) {
    var hits = [];
    MILES.forEach(function (m) { for (var k = 0; k < rows.length; k++) if (rows[k].value >= m) { hits.push({ m: m, y: rows[k].year }); break; } });
    hits = hits.slice(-4);
    if (!hits.length) return "";
    return '<h3>Milestones</h3><ul class="sip-list">' + hits.map(function (h) { return "<li><span>" + short(h.m) + "</span><b>by year " + h.y + "</b></li>"; }).join("") + "</ul>";
  }

  function render() {
    var s = state(), html, pr, monthly, target;
    target = futureCost(s.cost, s.years, s.infl);
    monthly = s.goal ? needed(target, s.years, s.rate, s.step) : s.m;
    pr = project(monthly, s.years, s.rate, s.step);
    if (s.goal) {
      html = '<p class="sip-lead">To have <b>' + short(target) + "</b> in " + s.years + " years" + (s.infl ? " (what " + short(s.cost) + " costs today, after prices rise " + (Math.round(s.infl * 10) / 10) + "% a year)" : "") + ", put in</p>" +
        '<p class="sip-big">' + short(monthly) + "<small> a month</small></p>" +
        '<p class="sip-sub">That is about ' + perDay(monthly) + (s.step ? ", and you raise it " + s.step + "% every year, so the first month is the smallest" : "") + ".</p>";
    } else {
      html = '<p class="sip-lead">₹' + inr(s.m) + " a month for " + s.years + " years could become about</p>" + '<p class="sip-big">' + short(pr.final) + "</p>" +
        (s.today ? '<p class="sip-sub">In today\'s money, after ' + INFLATION + "% yearly price rises, that is about <b>" + short(todays(pr.final, s.years)) + "</b>.</p>" : "") +
        '<p class="sip-sub">That is about ' + perDay(s.m) + ".</p>";
    }
    html += legendHtml(pr);
    html += '<p class="sip-per100">Every ₹100 you put in becomes about <b>₹' + inr(pr.invested ? pr.final / pr.invested * 100 : 100) + "</b>.</p>";
    // what if growth is different from what we assumed
    var lo = Math.max(s.rate - BAND, 0), hi = s.rate + BAND;
    if (s.goal) {
      html += '<h3>If growth is not what you expect</h3><ul class="sip-list"><li><span>Growth ' + (Math.round(lo * 10) / 10) + '% a year</span><b>₹' + inr(needed(target, s.years, lo, s.step)) + ' a month</b></li>' +
        '<li><span>Growth ' + (Math.round(hi * 10) / 10) + '% a year</span><b>₹' + inr(needed(target, s.years, hi, s.step)) + " a month</b></li></ul>";
    } else {
      html += '<h3>If growth is not what you expect</h3><ul class="sip-list"><li><span>Growth ' + (Math.round(lo * 10) / 10) + '% a year</span><b>' + short(project(monthly, s.years, lo, s.step).final) + "</b></li>" +
        '<li><span>Growth ' + (Math.round(hi * 10) / 10) + '% a year</span><b>' + short(project(monthly, s.years, hi, s.step).final) + "</b></li></ul>";
    }
    html += '<h3>Year by year</h3>' + chart(pr.rows) + '<p class="sip-key"><i class="k-in"></i>What you put in <i class="k-gain"></i>What it grows to</p>';
    html += milesHtml(pr.rows);
    // the cost of starting late
    var rowsW = [1, 3, 5].filter(function (d) { return d < s.years; }).map(function (d) {
      if (s.goal) return "<li><span>Start " + d + (d === 1 ? " year" : " years") + " late</span><b>₹" + inr(needed(target, s.years - d, s.rate, s.step)) + " a month</b></li>";
      var f = project(monthly, s.years - d, s.rate, s.step).final;
      return "<li><span>Start " + d + (d === 1 ? " year" : " years") + " late</span><b>" + short(f) + " (" + short(pr.final - f) + " less)</b></li>";
    });
    if (rowsW.length) html += "<h3>The cost of waiting</h3><ul class=\"sip-list\">" + rowsW.join("") + "</ul>";
    out.innerHTML = html;
    var mini = $("[data-mini]");
    if (mini) mini.textContent = s.goal ? short(monthly) + " a month" : short(pr.final) + " in " + s.years + " years";
    sayAmounts();
    paintHistory();
    keepAddress();
  }

  function sayAmounts() {
    [["sip-c", "sip-c-say", ""], ["sip-m", "sip-m-say", " a month"]].forEach(function (p) {
      var el = $("#" + p[1]), v = num(p[0], 0);
      if (el) el.textContent = v >= 1 ? words(v).replace(/^./, function (c) { return c.toUpperCase(); }) + " rupees" + p[2] + (p[0] === "sip-m" ? ", about " + perDay(v) : "") : "";
    });
    var r = num("sip-r", 12), h = $("#sip-r-hint");
    if (h) h.textContent = r <= 8 ? "A careful assumption, like debt funds. It suits goals a few years away." : r <= 10.5 ? "A middle assumption, like a mix of debt and equity." : r <= 13 ? "A growth assumption, like equity funds over many years. It can fall short, and equity funds can fall for years." : "An optimistic assumption. Few funds keep this up for long, so check the lower case below.";
  }

  var planId = null, saveTimer = null, touched = false, lastQs = "";
  function keepAddress() {                                 // the plan lives in the link, so it can be shared
    var s = state(), q = ["k=" + s.key, "y=" + s.years, "r=" + s.rate, "s=" + s.step];
    if (s.goal) { q.push("c=" + Math.round(s.cost), "n=" + s.infl); } else { q.push("m=" + Math.round(s.m)); if (s.today) q.push("t=1"); }
    if (fund) q.push("fund=" + fund.code);
    lastQs = q.join("&");
    var sb = $("[data-sip-share]");                        // the share button always carries the plan on screen right now
    if (sb) { sb.setAttribute("data-image", "/sip/card.png?" + lastQs); sb.setAttribute("data-url", location.origin + "/sip?" + lastQs); }
    try { history.replaceState(null, "", "/sip?" + lastQs); } catch (e) { /* private mode */ }
    if (touched && root.getAttribute("data-save")) { clearTimeout(saveTimer); saveTimer = setTimeout(savePlan, 2500); }
  }
  function refreshPlans() {
    var box = $("[data-plans]");
    if (!box) return;
    fetch("/sip/plans", { credentials: "same-origin" }).then(function (r) { return r.text(); }).then(function (h) { box.innerHTML = h; });
  }
  function savePlan() {                                    // a moment after the last change: keep this plan (the same row for the rest of this visit)
    var body = new FormData();
    body.append("csrf", root.getAttribute("data-csrf")); body.append("qs", lastQs);
    if (planId) body.append("id", planId);
    fetch("/sip/plans", { method: "POST", body: body, credentials: "same-origin" }).then(function (r) { return r.ok ? r.json() : null; }).then(function (j) {
      if (j && j.ok) { planId = j.id; refreshPlans(); }
    }).catch(function () { /* saving is a convenience: never get in the way */ });
  }
  root.addEventListener("input", function () { touched = true; });
  root.addEventListener("click", function (e) { if (e.target.closest("button:not([type=submit])")) touched = true; });
  root.addEventListener("submit", function (e) {           // removing a saved plan: no page reload, so a plan in progress is not lost
    var f = e.target.closest(".sip-plan-rm");
    if (!f) return;
    e.preventDefault();
    fetch(f.action, { method: "POST", body: new FormData(f), credentials: "same-origin", headers: { "X-Requested-With": "fetch" } })
      .then(function (r) { return r.text(); }).then(function (h) { $("[data-plans]").innerHTML = h; });
  });

  /* ---------- a real fund's past ---------- */
  function addMonths(iso, n) {
    var d = new Date(iso + "T00:00:00Z"), day = d.getUTCDate(), t = new Date(Date.UTC(d.getUTCFullYear(), d.getUTCMonth() + n, 1));
    var last = new Date(Date.UTC(t.getUTCFullYear(), t.getUTCMonth() + 1, 0)).getUTCDate();
    t.setUTCDate(Math.min(day, last));
    return t.toISOString().slice(0, 10);
  }
  function onOrAfter(series, day) { for (var i = 0; i < series.length; i++) if (series[i][0] >= day) return series[i]; return null; }
  function gap(a, b) { return Math.round((new Date(b + "T00:00:00Z") - new Date(a + "T00:00:00Z")) / 864e5); }
  function replay(series, amount, months) {
    var end = series[series.length - 1], start = addMonths(end[0], -months), first = onOrAfter(series, start);
    if (!first || gap(start, first[0]) > 7 || first[1] <= 0) return null;
    var units = 0, put = 0;
    for (var k = 0; k < months; k++) { var buy = onOrAfter(series, addMonths(start, k)); if (buy && buy[1] > 0) { units += amount / buy[1]; put += amount; } }
    var value = units * end[1];
    return { months: months, put: put, value: value, pct: (value / put - 1) * 100, pace: Math.pow(end[1] / first[1], 365 / Math.max(gap(first[0], end[0]), 1)) - 1 };
  }
  function paintHistory() {
    if (!hist) return;
    if (!fund) { hist.innerHTML = ""; return; }
    var s = state(), amount = s.goal ? needed(futureCost(s.cost, s.years, s.infl), s.years, s.rate, s.step) : s.m;
    var rows = [[6, "6 months"], [12, "1 year"], [24, "2 years"], [36, "3 years"]].map(function (p) { var r = replay(fund.series, amount, p[0]); return r ? [p[1], r] : null; }).filter(Boolean);
    var html = '<p class="sip-lead">If you had put <b>₹' + inr(amount) + "</b> a month into <a href=\"/fund/" + esc(fund.code) + '">' + esc(fund.name) + "</a></p>";
    if (!rows.length) { hist.innerHTML = html + '<p class="sip-hint">We do not hold enough price history for this fund yet.</p>'; return; }
    html += '<ul class="sip-list">' + rows.map(function (p) {
      var r = p[1];
      return "<li><span>Over the last " + p[0] + "</span><b>₹" + inr(r.put) + " became " + short(r.value) + ' <em class="' + (r.pct >= 0 ? "tone-up" : "tone-down") + '">' + (r.pct >= 0 ? "+" : "") + r.pct.toFixed(1) + "%</em></b></li>";
    }).join("") + "</ul>";
    var long = rows.filter(function (p) { return p[1].months >= 12; }).pop();
    if (long) {
      var pace = Math.round(long[1].pace * 1000) / 10;
      html += '<p class="sip-hint">Its price moved at about <b>' + pace + "% a year</b> over that stretch. Past runs are short and do not repeat on schedule. <button type=\"button\" class=\"sip-link\" data-use-rate=\"" + clamp(pace, 0, 25) + '">Use ' + pace + '% in my plan</button></p>';
    }
    hist.innerHTML = html + '<p class="sip-hint">A real SIP also pays fund fees, which are already inside the fund\'s price. Taxes and exit loads are not counted.</p>';
  }
  function pickFund(code, name) {
    var res = $("#sip-fres"), q = $("#sip-fq");
    res.hidden = true; q.setAttribute("aria-expanded", "false");
    fetch("/api/fund/" + encodeURIComponent(code) + "/series", { credentials: "same-origin" }).then(function (r) { return r.ok ? r.json() : Promise.reject(); }).then(function (j) {
      fund = { code: code, name: j.name || name, series: j.series || [] };
      q.value = fund.name;
      render();
    }).catch(function () { hist.innerHTML = '<p class="sip-hint">Could not load that fund. Try again in a moment.</p>'; });
  }
  var timer = null;
  function searchFunds() {
    var q = $("#sip-fq"), res = $("#sip-fres"), text = q.value.trim();
    if (text.length < 2) { res.hidden = true; q.setAttribute("aria-expanded", "false"); return; }
    clearTimeout(timer);
    timer = setTimeout(function () {
      fetch("/api/funds?q=" + encodeURIComponent(text)).then(function (r) { return r.json(); }).then(function (rows) {
        res.innerHTML = rows.length ? rows.map(function (f) { return '<li role="option"><button type="button" data-code="' + esc(f.c) + '" data-name="' + esc(f.n) + '"><b>' + esc(f.n) + "</b><small>" + esc(f.a || "") + " · " + esc(f.p) + "</small></button></li>"; }).join("") : '<li class="sip-none">No fund found</li>';
        res.hidden = false; q.setAttribute("aria-expanded", "true");
      });
    }, 200);
  }

  /* ---------- wiring ---------- */
  function setValue(id, v) { var el = $("#" + id); if (!el) return; el.value = id === "sip-c" || id === "sip-m" ? inr(v) : v; pair(el); }
  function pair(el) {                                        // a slider and its number box show the same value
    var other = $("#" + el.getAttribute("data-pair"));
    if (!other) return;
    var v = parseFloat(String(el.value).replace(/,/g, ""));
    if (isNaN(v)) return;
    other.value = other.type === "range" ? clamp(v, +other.min, +other.max) : (v === Math.round(v) ? v : v.toFixed(1));
  }
  $$("[data-pair]").forEach(function (el) {
    el.addEventListener("input", function () { pair(el); render(); });
  });
  function liveCommas(el) {                                   // 2500000 shows as 25,00,000 while you type, and the cursor stays where it was
    var pos = el.selectionStart || 0, digitsBefore = el.value.slice(0, pos).replace(/\D/g, "").length, d = el.value.replace(/\D/g, "").slice(0, 11);
    el.value = d ? inr(+d) : "";
    var n = 0, i = 0;
    for (; i < el.value.length && n < digitsBefore; i++) if (/\d/.test(el.value.charAt(i))) n++;
    try { el.setSelectionRange(i, i); } catch (e) { /* some keyboards do not allow it */ }
  }
  ["sip-c", "sip-m"].forEach(function (id) {
    var el = $("#" + id);
    el.addEventListener("input", function () { liveCommas(el); render(); });
  });
  $("#sip-t").addEventListener("change", render);
  $$("[data-quick]").forEach(function (box) {
    box.addEventListener("click", function (e) {
      var b = e.target.closest("button[data-v]");
      if (!b) return;
      var id = box.getAttribute("data-quick");
      setValue(id, parseFloat(b.getAttribute("data-v")));
      if (id === "sip-r") { var r = $("#sip-r-r"); if (r) r.value = b.getAttribute("data-v"); }
      render();
    });
  });
  function showFor(goal) {
    $$("[data-for]").forEach(function (el) { el.hidden = el.getAttribute("data-for") !== (goal ? "goal" : "grow"); });
  }
  $$(".sip-goal").forEach(function (b) {
    b.addEventListener("click", function () {
      var key = b.getAttribute("data-goal"), goal = key !== "grow";
      $("#sip-k").value = key;
      $$(".sip-goal").forEach(function (o) { o.setAttribute("aria-pressed", o === b ? "true" : "false"); });
      $("#sip-goal-line").textContent = b.getAttribute("data-line") || "";
      showFor(goal);
      setValue("sip-y", +b.getAttribute("data-years"));
      setValue("sip-r", +b.getAttribute("data-rate"));
      setValue("sip-s", +b.getAttribute("data-step"));
      if (goal) { setValue("sip-c", +b.getAttribute("data-cost")); setValue("sip-n", +b.getAttribute("data-infl")); } else { setValue("sip-m", +b.getAttribute("data-monthly")); }
      render();
    });
  });
  var fq = $("#sip-fq");
  fq.addEventListener("input", searchFunds);
  $("#sip-fres").addEventListener("click", function (e) { var b = e.target.closest("button[data-code]"); if (b) pickFund(b.getAttribute("data-code"), b.getAttribute("data-name")); });
  hist.addEventListener("click", function (e) {
    var b = e.target.closest("[data-use-rate]");
    if (b) { setValue("sip-r", +b.getAttribute("data-use-rate")); render(); }
  });
  document.addEventListener("keydown", function (e) { if (e.key === "Escape") { $("#sip-fres").hidden = true; fq.setAttribute("aria-expanded", "false"); } });
  $("[data-form]").addEventListener("submit", function (e) { e.preventDefault(); render(); });

  window.buyDipsSip = { project: project, needed: needed, inr: inr, short: short, words: words, replay: replay, chart: chart };   // read by the checks that keep this identical to sip.py
  showFor(state().goal);
  ["sip-c", "sip-m", "sip-y", "sip-n", "sip-r", "sip-s"].forEach(function (id) { var el = $("#" + id); if (el) pair(el); });
  render();
  if (root.getAttribute("data-fund")) pickFund(root.getAttribute("data-fund"), "");
})();
