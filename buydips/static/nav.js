/* Tells the browser which way a page change goes, so the slide (see style.css) pushes in or pops back like iOS.
   A page directly inside another one in the same section (/movers -> /movers/tracker, /buckets -> /buckets/3) is a push; the reverse is a pop;
   anything else (switching tabs, filters on the same page) has no animation. Runs in <head> because the browser fires pagereveal early. */
(function () {
  if (!("onpagereveal" in window) && !("onpageswap" in window)) return;
  function where(u) {
    try {
      var p = new URL(u, location.href);
      if (p.origin !== location.origin) return null;
      var parts = p.pathname.replace(/\/+$/, "").split("/").filter(Boolean);
      return { top: parts[0] || "", n: parts.length };
    } catch (e) { return null; }
  }
  function direction(from, to) {
    var a = where(from), b = where(to);
    if (!a || !b || a.top !== b.top || a.top === "") return null;
    return b.n > a.n ? "push" : b.n < a.n ? "pop" : null;
  }
  function apply(vt, from, to) {
    var d = direction(from, to);
    if (d) vt.types.add(d); else vt.skipTransition();
  }
  window.addEventListener("pageswap", function (e) {
    try { if (e.viewTransition && e.activation) apply(e.viewTransition, e.activation.from.url, e.activation.entry.url); } catch (x) {}
  });
  window.addEventListener("pagereveal", function (e) {
    try {
      if (!e.viewTransition) return;
      var act = window.navigation && window.navigation.activation;
      apply(e.viewTransition, act && act.from ? act.from.url : document.referrer, location.href);
    } catch (x) {}
  });
})();
