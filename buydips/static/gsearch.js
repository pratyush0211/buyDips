// Find any stock: type, see matches, open one. The stock list is fetched once (the browser keeps it for a day) and searched right here.
// Without JavaScript the form opens the search page instead.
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
    }).catch(function () { loading = false; });
  }
  function rank(it, q) {
    if (it.sym.indexOf(q) === 0 || it.name.indexOf(q) === 0) return 0;
    if (it.name.indexOf(" " + q) !== -1) return 1;
    return 2;
  }
  function el(tag, cls, text) { var e = document.createElement(tag); if (cls) e.className = cls; if (text !== undefined) e.textContent = text; return e; }

  forms.forEach(function (form) {
    var input = form.querySelector("input[name=q]"), list = form.querySelector(".gs-list");
    var active = -1, shown = [];
    function close() { list.hidden = true; input.setAttribute("aria-expanded", "false"); active = -1; }
    function mark(n) {
      var lis = list.children;
      active = n;
      for (var k = 0; k < lis.length; k++) lis[k].classList.toggle("on", k === n);
      if (n >= 0 && lis[n]) { input.setAttribute("aria-activedescendant", lis[n].id); lis[n].scrollIntoView({ block: "nearest" }); }
    }
    function render() {
      var q = input.value.trim().toLowerCase();
      list.innerHTML = "";
      if (q.length < 2 || !items) { close(); return; }
      shown = items.filter(function (it) { return it.hay.indexOf(q) !== -1; })
        .sort(function (a, b) { return rank(a, q) - rank(b, q) || (a.name < b.name ? -1 : 1); }).slice(0, 8);
      if (!shown.length) {
        var none = el("li", "gs-none", "Nothing matches. Try the everyday name or the ticker."); none.setAttribute("role", "presentation"); list.appendChild(none);
      }
      shown.forEach(function (it, k) {
        var li = el("li"); li.id = form.id + "-o" + k; li.setAttribute("role", "option");
        var a = el("a"); a.href = "/stock/" + encodeURIComponent(it.s);
        var b = el("span", "ico ico-" + it.c, it.i); b.setAttribute("aria-hidden", "true");
        var t = el("span", "gs-t"); t.appendChild(el("b", "", it.n)); t.appendChild(el("small", "", it.s + " \u00b7 " + it.g + (it.e ? " \u00b7 ETF" : "")));
        a.appendChild(b); a.appendChild(t); li.appendChild(a); list.appendChild(li);
      });
      list.hidden = false; input.setAttribute("aria-expanded", "true"); active = -1;
    }
    input.addEventListener("focus", function () { load(render); });
    input.addEventListener("input", function () { load(render); });
    input.addEventListener("keydown", function (e) {
      var n = shown.length;
      if (e.key === "ArrowDown" && n) { e.preventDefault(); mark((active + 1) % n); }
      else if (e.key === "ArrowUp" && n) { e.preventDefault(); mark((active - 1 + n) % n); }
      else if (e.key === "Escape") { close(); }
    });
    form.addEventListener("submit", function (e) {
      if (!items || !shown.length || list.hidden) return;                          // nothing to jump to: the search page answers
      e.preventDefault();
      location.href = "/stock/" + encodeURIComponent(shown[active >= 0 ? active : 0].s);
    });
    document.addEventListener("click", function (e) { if (!form.contains(e.target)) close(); });
  });
})();
