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
