// Tapping a sector tile in "What's happening today" opens a sheet with that sector's headlines from the last 24 hours, so there is nothing to scroll to.
// Tapping a sector name in the news (or following a link with #s-...) opens that sector's full card instead.
(function () {
  function openCard(id) {
    var el = id && document.getElementById(id);
    var d = el && el.querySelector("details");
    if (d) d.open = true;
  }
  var sheet = document.getElementById("sec-sheet");
  var canShow = sheet && typeof sheet.showModal === "function";
  function show(key) {
    var panes = sheet.querySelectorAll("[data-sheet]");
    var found = null;
    for (var i = 0; i < panes.length; i++) {
      var on = panes[i].getAttribute("data-sheet") === key;
      panes[i].hidden = !on;
      if (on) found = panes[i];
    }
    if (!found) return false;
    sheet.querySelector("[data-sheet-title]").textContent = found.getAttribute("data-title");
    sheet.scrollTop = 0;
    if (!sheet.open) sheet.showModal();
    return true;
  }
  document.addEventListener("click", function (e) {
    var t = e.target;
    var tile = canShow && t.closest && t.closest("a[data-sheet-for]");
    if (tile && !(e.metaKey || e.ctrlKey || e.shiftKey)) {
      if (show(tile.getAttribute("data-sheet-for"))) e.preventDefault();
      return;
    }
    if (sheet && t.closest && t.closest("[data-sheet-close]")) { sheet.close(); return; }
    if (sheet && t === sheet) { sheet.close(); return; }              // a tap on the dimmed area behind the sheet
    var a = t.closest && t.closest('a[href^="#s-"]');
    if (a) {
      if (sheet && sheet.open) sheet.close();
      openCard(a.getAttribute("href").slice(1));
    }
  });
  if (location.hash.indexOf("#s-") === 0) openCard(location.hash.slice(1));
})();
