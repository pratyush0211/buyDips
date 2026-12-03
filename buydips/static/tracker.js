// Early tracker: every tap on a control swaps the lists in place (no full reload), and the address is kept up to date so a reload or a shared
// link shows the same view. Without JavaScript every control is an ordinary link or form and works the same, one page load at a time.
(function () {
  var root = document.querySelector("[data-tracker]");
  if (!root) return;
  var PATH = root.getAttribute("data-tracker") || "/movers/tracker";                   // the tracker and the technical patterns page share this script
  document.documentElement.classList.add("js");                              // hides the no-JavaScript Search button, shows the "?" help button
  var top = document.getElementById("tr-top"), rest = document.getElementById("tr-rest");

  // The first-visit guide: open until closed once (remembered on this device); the "?" beside the title brings it back.
  var intro = document.getElementById("tr-intro"), KEY = "buydips.trackerGuide";
  var seen = function () { try { return localStorage.getItem(KEY) === "1"; } catch (e) { return false; } };
  if (intro) {
    if (seen()) intro.hidden = true;
    root.addEventListener("click", function (e) {
      if (e.target.closest("[data-intro-close]")) {
        intro.hidden = true;
        try { localStorage.setItem(KEY, "1"); } catch (err) {}
        var h = root.querySelector("[data-intro-open]"); if (h) h.focus();
      } else if (e.target.closest("[data-intro-open]")) {
        intro.hidden = false; intro.scrollIntoView({ block: "start", behavior: "smooth" });
        var x = intro.querySelector(".tr-intro-x"); if (x) x.focus({ preventScroll: true });
      }
    });
  }
  var token = 0;

  function mark(a) {                                                         // answer the tap at once; the lists follow when they arrive
    if (a.getAttribute("role") === "checkbox") {
      var on = a.classList.toggle("on");
      a.setAttribute("aria-checked", on ? "true" : "false");
    } else if (a.hasAttribute("aria-current") === false && !a.closest("details")) {
      var group = a.parentNode;
      Array.prototype.forEach.call(group.querySelectorAll("[aria-current]"), function (x) { x.removeAttribute("aria-current"); });
      a.setAttribute("aria-current", "true");
    }
  }

  function show(url) {
    var mine = ++token;
    root.setAttribute("aria-busy", "true");
    fetch(url, { credentials: "same-origin", headers: { "X-Requested-With": "fetch" } })
      .then(function (r) {
        if (!r.ok || new URL(r.url).pathname !== PATH) throw new Error("not the tracker");
        return r.text();
      })
      .then(function (html) {
        if (mine !== token) return;                                          // a newer tap has already asked for something else
        var doc = new DOMParser().parseFromString(html, "text/html");
        var t = doc.getElementById("tr-top"), r = doc.getElementById("tr-rest");
        if (!t || !r) throw new Error("unexpected page");
        top.innerHTML = t.innerHTML;
        rest.innerHTML = r.innerHTML;
        history.replaceState(null, "", url);
        var live = document.getElementById("tr-live"), sum = rest.querySelector(".tr-summary");
        if (live && sum) live.textContent = sum.textContent;                 // a screen reader hears the new result count
        root.removeAttribute("aria-busy");
      })
      .catch(function () { location.href = url; });                          // anything odd: just go there the normal way
  }

  // Technical patterns: a row's chart and details load when it is first opened, so the list itself stays light.
  root.addEventListener("toggle", function (e) {
    var d = e.target;
    if (!d.open || !d.matches || !d.matches("details")) return;
    var box = d.querySelector(".tx-body[data-src]");
    if (!box || box.getAttribute("data-loaded")) return;
    box.setAttribute("data-loaded", "1");
    fetch(box.getAttribute("data-src"), { credentials: "same-origin" })
      .then(function (r) { if (!r.ok) throw new Error("load"); return r.text(); })
      .then(function (html) { box.innerHTML = html; })
      .catch(function () { box.removeAttribute("data-loaded"); box.innerHTML = '<p class="tx-small">Couldn\'t load the chart. Close this row and open it again.</p>'; });
  }, true);

  root.addEventListener("click", function (e) {
    var a = e.target.closest("a[data-tr]");
    if (!a || e.metaKey || e.ctrlKey || e.shiftKey || e.button) return;
    e.preventDefault();
    var menu = a.closest("details[data-menu]");
    if (menu) menu.removeAttribute("open");
    mark(a);
    show(a.href);
  });

  root.addEventListener("submit", function (e) {
    var f = e.target.closest("form[data-tr-form]");
    if (!f) return;
    e.preventDefault();
    show(f.action + "?" + new URLSearchParams(new FormData(f)).toString());
  });

  var search = root.querySelector("[data-tr-search]");
  if (search) {
    var box = search.querySelector("input[type=search]"), timer = null;
    var go = function () {
      var p = new URLSearchParams(location.search);                          // the current choices live in the address, not in stale hidden fields
      var q = box.value.trim();
      if (q) p.set("q", q); else p.delete("q");
      p.delete("lim");
      show(PATH + (p.toString() ? "?" + p.toString() : ""));
    };
    box.addEventListener("input", function () { clearTimeout(timer); timer = setTimeout(go, 280); });
    search.addEventListener("submit", function (e) { e.preventDefault(); clearTimeout(timer); go(); });
  }
})();
