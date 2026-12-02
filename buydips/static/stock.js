// A stock page opens instantly with what we already hold. If we have no details for it (or only old ones), ask the server to fetch them from
// Yahoo for this one stock, then reload to show them. They are saved, so the next person who opens it reads them straight away.
(function () {
  var box = document.getElementById("st-live");
  if (!box) return;
  var msg = box.querySelector("[data-msg]");
  var retry = box.querySelector("[data-retry]");
  var key = "stlive:" + box.getAttribute("data-symbol");
  function failed(text) {
    box.classList.add("is-failed");
    msg.textContent = text || "We couldn't get the details just now. Try again in a few minutes.";
    retry.hidden = false;
  }
  function run() {
    retry.hidden = true;
    box.classList.remove("is-failed");
    var body = new URLSearchParams();
    body.set("csrf", box.getAttribute("data-csrf"));
    fetch(box.getAttribute("data-url"), { method: "POST", body: body, credentials: "same-origin", headers: { "Accept": "application/json" } })
      .then(function (r) { return r.json(); })
      .then(function (d) {
        if (d.ok) {
          try { sessionStorage.setItem(key, "1"); } catch (e) {}
          window.location.reload();
        } else {
          failed(d.text);
        }
      })
      .catch(function () { failed(); });
  }
  retry.addEventListener("click", run);
  var done = false;
  try { done = sessionStorage.getItem(key) === "1"; } catch (e) {}
  if (done) { msg.textContent = "These details may be a little out of date."; return; }     // already reloaded once: do not loop
  run();
})();
