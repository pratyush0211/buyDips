// "Why?" on a stock: asks the server for the saved news, or for a new lookup, and puts it on the card.
(function () {
  var form = document.getElementById("whyform");
  if (!form) return;
  document.addEventListener("click", function (e) {
    var btn = e.target.closest("[data-why]");
    if (!btn || btn.disabled) return;
    var card = btn.closest(".mv-card");
    var slot = card && card.querySelector("[data-slot]");
    if (!slot) return;
    var label = btn.innerHTML;
    btn.disabled = true;
    btn.textContent = "Looking\u2026";
    var body = new URLSearchParams();
    body.set("csrf", form.elements.csrf.value);
    body.set("sym", btn.getAttribute("data-why"));
    body.set("span", btn.getAttribute("data-span") || "weeks");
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


// Tapping a stock's card (anywhere that is not a button or link) opens its details page.
document.addEventListener("click", function (e) {
  var card = e.target.closest(".mv-card[data-detail]");
  if (!card || e.target.closest("a, button, summary, details, input, select, textarea, label")) return;
  if (window.getSelection && String(window.getSelection())) return;
  window.location.href = card.getAttribute("data-detail");
});
