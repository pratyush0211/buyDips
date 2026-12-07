// News page: one kind of news at a time. The tabs are real links (?s=kind), so without this script the page still works, one kind per load.
// With it, choosing a tab fades the current list out and the new one in, without reloading.
(function () {
  var tabs = document.querySelectorAll("[data-tab]");
  if (!tabs.length) return;
  var calm = window.matchMedia && window.matchMedia("(prefers-reduced-motion: reduce)").matches;
  var busy = null;
  function panel(key) { return document.querySelector('[data-panel="' + key + '"]'); }
  function show(key, fromKeyboard) {
    var next = panel(key);
    var cur = document.querySelector("[data-panel]:not([hidden])");
    if (!next || next === cur) return;
    tabs.forEach(function (t) {
      var on = t.getAttribute("data-tab") === key;
      t.setAttribute("aria-selected", on ? "true" : "false");
      t.tabIndex = on ? 0 : -1;
      if (on) {
        t.scrollIntoView({ inline: "center", block: "nearest", behavior: calm ? "auto" : "smooth" });
        if (fromKeyboard) t.focus();
      }
    });
    try { var u = new URL(location.href); u.searchParams.set("s", key); history.replaceState(null, "", u.pathname + u.search); } catch (e) { /* the address just keeps its old tag */ }
    clearTimeout(busy);
    if (calm || !cur) { if (cur) cur.hidden = true; next.hidden = false; return; }
    cur.classList.add("is-out");
    busy = setTimeout(function () {
      cur.hidden = true;
      cur.classList.remove("is-out");
      next.classList.add("is-out");
      next.hidden = false;
      void next.offsetWidth;                                         // let the browser paint the faded state first, so the fade-in runs
      next.classList.remove("is-out");
    }, 200);
  }
  tabs.forEach(function (t) {
    t.addEventListener("click", function (e) {
      if (e.metaKey || e.ctrlKey || e.shiftKey) return;
      e.preventDefault();
      show(t.getAttribute("data-tab"), false);
    });
    t.addEventListener("keydown", function (e) {
      var i = Array.prototype.indexOf.call(tabs, t);
      var to = e.key === "ArrowRight" ? i + 1 : e.key === "ArrowLeft" ? i - 1 : e.key === "Home" ? 0 : e.key === "End" ? tabs.length - 1 : -1;
      if (to < 0) return;
      e.preventDefault();
      show(tabs[(to + tabs.length) % tabs.length].getAttribute("data-tab"), true);
    });
    t.tabIndex = t.getAttribute("aria-selected") === "true" ? 0 : -1;
    if (t.tabIndex === 0) t.scrollIntoView({ inline: "center", block: "nearest" });          // a tag chosen from the address starts in view
  });
})();
