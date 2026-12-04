/* Keeps prices on the page current, cheaply. It asks our own server (never Yahoo) for the saved prices of the stocks on the page, and only while
   the tab is showing and a market is open. The server answers from one shared table, so more visitors do not mean more load on Yahoo.
   Markup: an element with data-live="SYMBOL" holding [data-live-price], [data-live-chg] and [data-live-note]. */
(function () {
  var boxes = [].slice.call(document.querySelectorAll("[data-live]"));
  if (!boxes.length || !window.fetch) return;
  var syms = boxes.map(function (b) { return b.getAttribute("data-live"); });
  var tags = [].slice.call(document.querySelectorAll("[data-live-px]"));                      // the "Now" tag on a chart
  var timer = null, anyOpen = true, last = 0, quick = 0;

  function money(cur, n) { return cur + n.toLocaleString("en-US", { minimumFractionDigits: 2, maximumFractionDigits: 2 }); }
  function dayLabel(iso) {
    var d = new Date(iso + "T00:00:00Z");
    return isNaN(d) ? "" : d.toLocaleDateString("en-GB", { day: "2-digit", month: "short", timeZone: "UTC" });
  }
  function ago(t) {
    var s = Math.max(0, (Date.now() - new Date(t).getTime()) / 1000);
    return s < 90 ? "just now" : s < 3600 ? Math.round(s / 60) + " min ago" : Math.round(s / 3600) + " h ago";
  }
  function note(box) {
    var n = box.querySelector("[data-live-note]");
    if (n && n.getAttribute("data-open") && n.getAttribute("data-t")) n.textContent = "Updated " + ago(n.getAttribute("data-t"));
  }
  function tagText(cur, n) { return cur + n.toLocaleString("en-US", n < 1000 ? { minimumFractionDigits: 2, maximumFractionDigits: 2 } : { maximumFractionDigits: 0 }); }
  function apply(box, q) {
    tags.forEach(function (t) { if (t.getAttribute("data-live-px") === box.getAttribute("data-live")) t.textContent = tagText(q.cur, q.p); });
    var price = box.querySelector("[data-live-price]"), chg = box.querySelector("[data-live-chg]"), n = box.querySelector("[data-live-note]");
    if (price) price.textContent = money(q.cur, q.p);
    if (chg) {
      chg.hidden = false;
      chg.textContent = (q.c >= 0 ? "+" : "") + q.c.toFixed(2) + "% today";
      chg.classList.remove("tone-up", "tone-down");
      chg.classList.add(q.c >= 0 ? "tone-up" : "tone-down");
    }
    if (n) {
      if (q.o) { n.setAttribute("data-open", "1"); n.setAttribute("data-t", q.t); n.textContent = "Updated " + ago(q.t); }
      else { n.removeAttribute("data-open"); n.textContent = "Close of " + dayLabel(q.d); }
    }
  }
  function poll() {
    last = Date.now();
    fetch("/api/quotes?s=" + encodeURIComponent(syms.join(",")), { credentials: "same-origin" })
      .then(function (r) { if (!r.ok) throw new Error("quotes"); return r.json(); })
      .then(function (data) {
        var stale = false;
        anyOpen = false;
        boxes.forEach(function (b) {
          var q = data[b.getAttribute("data-live")];
          if (q) { apply(b, q); if (q.o) { anyOpen = true; if (q.a > 150) stale = true; } }
        });
        quick = stale ? quick + 1 : 0;                                         // the server refreshes a stale price in the background: look again soon, a few times
        return stale && quick <= 3 ? 6000 : 45000;
      })
      .catch(function () { return 45000; })                                    // keep what is shown; try again next time
      .then(schedule);
  }
  function schedule(delay) {
    clearTimeout(timer);
    if (!anyOpen || document.hidden) return;                                       // closed market or hidden tab: no requests at all
    timer = setTimeout(poll, typeof delay === "number" ? delay : 45000);
  }
  document.addEventListener("visibilitychange", function () {
    if (!document.hidden && anyOpen) { if (Date.now() - last > 30000) poll(); else schedule(); }
  });
  setInterval(function () { if (!document.hidden) boxes.forEach(note); }, 20000);
  poll();
})();
