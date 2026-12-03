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
