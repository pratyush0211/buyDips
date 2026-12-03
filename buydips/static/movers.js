// "Why?" on a stock: asks the server for the saved news, or for a new lookup, and puts it on the card.
(function () {
  var form = document.getElementById("whyform");
  if (!form) return;
  document.addEventListener("click", function (e) {
    var btn = e.target.closest("[data-why]");
    if (!btn || btn.disabled) return;
    var card = btn.closest(".mv-card, [data-row]");
    var slot = card && card.querySelector("[data-slot]");
    if (!slot) return;
    var label = btn.innerHTML;
    btn.disabled = true;
    btn.textContent = "Looking\u2026";
    var body = new URLSearchParams();
    body.set("csrf", form.elements.csrf.value);
    body.set("sym", btn.getAttribute("data-why"));
    body.set("span", btn.getAttribute("data-span") || "weeks");
    if (btn.getAttribute("data-n")) body.set("n", btn.getAttribute("data-n"));       // the Early tracker: how many trading days the move covers
    fetch("/movers/why", { method: "POST", body: body, credentials: "same-origin", headers: { "Accept": "application/json" } })
      .then(function (r) { return r.json(); })
      .then(function (d) {
        if (!d || !d.html) throw new Error("empty");
        slot.innerHTML = d.html;
        btn.remove();                                   // the answer replaces the button; a limit message leaves nothing to press again
      })
      .catch(function () {
        btn.disabled = false;
        btn.innerHTML = label;
        slot.innerHTML = '<p class="mv-quiet">Something went wrong. Try again.</p>';
      });
  });
})();

// When prices are being updated behind the page, reload once, a few seconds later, so the figures are today's.
(function () {
  if (!document.querySelector("[data-refreshing]")) return;
  var KEY = "mv-reloaded", last = 0;
  try { last = parseInt(sessionStorage.getItem(KEY) || "0", 10); } catch (e) {}
  if (Date.now() - last < 30000) return;                         // never twice in a row: no reload loops
  setTimeout(function () {
    try { sessionStorage.setItem(KEY, String(Date.now())); } catch (e) {}
    location.reload();
  }, 7000);
})();




// iOS-style pull-down menus: one open at a time; a tap outside, or Escape, closes them.
(function () {
  function closeAll(except) {
    document.querySelectorAll("details[data-menu][open]").forEach(function (d) { if (d !== except) d.removeAttribute("open"); });
  }
  document.addEventListener("click", function (e) {
    var menu = e.target.closest("details[data-menu]");
    if (e.target === menu) { menu.removeAttribute("open"); return; }       // a tap on the dimmed backdrop (phones)
    closeAll(menu);
  });
  document.addEventListener("keydown", function (e) { if (e.key === "Escape") closeAll(null); });
})();

// Chart read: filter by trend and re-order without reloading. Without JavaScript every row simply shows, in the server's order.
(function () {
  var sec = document.querySelector(".cr");
  if (!sec) return;
  var list = sec.querySelector("[data-cr-list]"), ctl = sec.querySelector("[data-cr-controls]");
  var more = sec.querySelector("[data-cr-more]"), empty = sec.querySelector("[data-cr-empty]");
  if (!list || !ctl) return;
  var LIMIT = 6, state = { trend: "all", sort: "new", all: false };
  var rows = [].slice.call(list.children);
  var rank = { up: 0, mixed: 1, down: 2 };
  var score = function (r) { return parseInt(r.getAttribute("data-score"), 10) || 0; };
  var name = function (r) { return r.getAttribute("data-name") || ""; };
  var byName = function (a, b) { return name(a) < name(b) ? -1 : name(a) > name(b) ? 1 : 0; };
  var sorters = {
    "new": function (a, b) { return score(b) - score(a) || byName(a, b); },
    up: function (a, b) { return rank[a.getAttribute("data-trend")] - rank[b.getAttribute("data-trend")] || score(b) - score(a) || byName(a, b); },
    down: function (a, b) { return rank[b.getAttribute("data-trend")] - rank[a.getAttribute("data-trend")] || score(b) - score(a) || byName(a, b); },
    az: byName
  };
  function render() {
    var shown = rows.filter(function (r) { return state.trend === "all" || r.getAttribute("data-trend") === state.trend; }).sort(sorters[state.sort]);
    rows.forEach(function (r) { r.hidden = true; });
    shown.forEach(function (r, i) { list.appendChild(r); r.hidden = !state.all && i >= LIMIT; });
    empty.hidden = shown.length > 0;
    var extra = shown.length - LIMIT;
    more.hidden = state.all || extra <= 0;
    more.textContent = "Show " + extra + " more";
  }
  ctl.hidden = false;
  ctl.querySelectorAll("[data-trend]").forEach(function (b) {
    b.addEventListener("click", function () {
      state.trend = b.getAttribute("data-trend"); state.all = false;
      ctl.querySelectorAll("[data-trend]").forEach(function (o) { o.setAttribute("aria-pressed", o === b ? "true" : "false"); });
      render();
    });
  });
  ctl.querySelectorAll("[data-sort]").forEach(function (b) {
    b.addEventListener("click", function () {
      state.sort = b.getAttribute("data-sort"); state.all = false;
      ctl.querySelectorAll("[data-sort]").forEach(function (o) { o.setAttribute("aria-checked", o === b ? "true" : "false"); });
      ctl.querySelector("[data-cr-sortlabel]").textContent = b.textContent;
      var d = b.closest("details"); if (d) d.removeAttribute("open");
      render();
    });
  });
  more.addEventListener("click", function () { state.all = true; render(); });
  render();
})();
