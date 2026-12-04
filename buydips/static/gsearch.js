// Find any stock or mutual fund: type, see matches in two groups, open one. The stock list is fetched once (the browser keeps it for a day) and searched
// right here; funds are looked up on the server as you type (there are thousands). Without JavaScript the form opens the search page instead.
(function () {
  var forms = document.querySelectorAll("[data-gsearch]");
  if (!forms.length) return;
  document.documentElement.classList.add("js");
  var items = null, loading = false;
  function load(done) {
    if (items) return done();
    if (loading) return;
    loading = true;
    fetch("/catalog.json").then(function (r) { return r.json(); }).then(function (rows) {
      items = rows.map(function (r) {
        return { s: r.s, n: r.n, c: r.c, i: r.i, e: !!r.e, g: r.g === "I" ? "India" : "US", name: r.n.toLowerCase(), sym: r.s.toLowerCase(),
                 hay: (r.n + " " + r.s + " " + (r.a || "")).toLowerCase() };
      });
      loading = false; done();
    }).catch(function () { loading = false; done(); });
  }
  function rank(it, q) {
    if (it.sym.indexOf(q) === 0 || it.name.indexOf(q) === 0) return 0;
    if (it.name.indexOf(" " + q) !== -1) return 1;
    return 2;
  }
  function el(tag, cls, text) { var e = document.createElement(tag); if (cls) e.className = cls; if (text !== undefined) e.textContent = text; return e; }

  forms.forEach(function (form) {
    var input = form.querySelector("input[name=q]"), list = form.querySelector(".gs-list");
    var only = form.getAttribute("data-kind") || "all";                              // all, stocks or funds
    var active = -1, rows = [], fundTimer = null, seq = 0;
    function close() { list.hidden = true; input.setAttribute("aria-expanded", "false"); active = -1; }
    function mark(n) {
      var lis = list.querySelectorAll("li[role=option]");
      active = n;
      for (var k = 0; k < lis.length; k++) lis[k].classList.toggle("on", k === n);
      if (n >= 0 && lis[n]) { input.setAttribute("aria-activedescendant", lis[n].id); lis[n].scrollIntoView({ block: "nearest" }); }
    }
    function heading(text) { var h = el("li", "gs-group", text); h.setAttribute("role", "presentation"); return h; }
    function draw(stocks, funds, waiting) {
      list.innerHTML = ""; rows = [];
      if (stocks.length) {
        if (only === "all") list.appendChild(heading("Stocks"));
        stocks.forEach(function (it) {
          var li = el("li"); li.id = form.id + "-o" + rows.length; li.setAttribute("role", "option");
          var a = el("a"); a.href = "/stock/" + encodeURIComponent(it.s);
          var b = el("span", "ico ico-" + it.c, it.i); b.setAttribute("aria-hidden", "true");
          var t = el("span", "gs-t"); t.appendChild(el("b", "", it.n)); t.appendChild(el("small", "", it.s + " · " + it.g + (it.e ? " · ETF" : "")));
          a.appendChild(b); a.appendChild(t); li.appendChild(a); list.appendChild(li); rows.push(a.href);
        });
      }
      if (funds.length) {
        if (only === "all") list.appendChild(heading("Mutual funds"));
        funds.forEach(function (f) {
          var li = el("li"); li.id = form.id + "-o" + rows.length; li.setAttribute("role", "option");
          var a = el("a"); a.href = "/fund/" + encodeURIComponent(f.c);
          var t = el("span", "gs-t"); t.appendChild(el("b", "", f.n)); t.appendChild(el("small", "", (f.a || "") + " · " + f.p + " · NAV ₹" + Number(f.v).toFixed(2)));
          a.appendChild(t); li.appendChild(a); list.appendChild(li); rows.push(a.href);
        });
      }
      if (!rows.length) {
        var none = el("li", "gs-none", waiting ? "Searching…" : "Nothing matches. Try the everyday name, the ticker, or a fund house and fund name.");
        none.setAttribute("role", "presentation"); list.appendChild(none);
      }
      list.hidden = false; input.setAttribute("aria-expanded", "true"); active = -1;
    }
    function stockMatches(q) {
      if (only === "funds" || !items) return [];
      return items.filter(function (it) { return it.hay.indexOf(q) !== -1; })
        .sort(function (a, b) { return rank(a, q) - rank(b, q) || (a.name < b.name ? -1 : 1); }).slice(0, only === "all" ? 4 : 8);
    }
    function render() {
      var q = input.value.trim().toLowerCase();
      if (q.length < 2) { list.innerHTML = ""; close(); return; }
      var stocks = stockMatches(q), mine = ++seq;
      if (only === "stocks") { draw(stocks, [], false); return; }
      draw(stocks, [], true);                                                         // stocks at once; funds follow when the server answers
      clearTimeout(fundTimer);
      fundTimer = setTimeout(function () {
        fetch("/api/funds?q=" + encodeURIComponent(q)).then(function (r) { return r.json(); }).then(function (fs) {
          if (mine !== seq) return;                                                   // a newer keystroke took over
          draw(stocks, fs.slice(0, only === "all" ? 4 : 8), false);
        }).catch(function () { if (mine === seq) draw(stocks, [], false); });
      }, 200);
    }
    function start() { load(render); }
    input.addEventListener("focus", start);
    input.addEventListener("input", start);
    input.addEventListener("keydown", function (e) {
      var n = rows.length;
      if (e.key === "ArrowDown" && n) { e.preventDefault(); mark((active + 1) % n); }
      else if (e.key === "ArrowUp" && n) { e.preventDefault(); mark((active - 1 + n) % n); }
      else if (e.key === "Escape") { close(); }
    });
    form.addEventListener("submit", function (e) {
      if (list.hidden || !rows.length) return;                                        // nothing to jump to: the search page answers
      e.preventDefault();
      location.href = rows[active >= 0 ? active : 0];
    });
    document.addEventListener("click", function (e) { if (!form.contains(e.target)) close(); });
  });
})();
