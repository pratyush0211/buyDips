// Small helpers shared by every page. No inline scripts: the site's CSP only allows files from itself.
document.addEventListener("submit", function (e) {
  var msg = e.target.getAttribute("data-confirm");
  if (msg && !window.confirm(msg)) e.preventDefault();
});

// Forms marked data-busy="..." show that something is happening as soon as they are sent (the server can take a few
// seconds to answer), and ignore a second tap. The page is restored if the browser brings it back from its cache.
document.addEventListener("submit", function (e) {
  var f = e.target, text = f.getAttribute && f.getAttribute("data-busy");
  if (e.defaultPrevented || !text) return;
  if (f.dataset.sent) { e.preventDefault(); return; }
  var b = f.querySelector("button:not([type=button])");
  if (!b) return;
  f.dataset.sent = "1";
  b.dataset.label = b.innerHTML;
  b.textContent = text;
  b.insertBefore(Object.assign(document.createElement("span"), { className: "spinner" }), b.firstChild);
  b.classList.add("is-busy");
  f.setAttribute("aria-busy", "true");
});
window.addEventListener("pageshow", function (e) {
  if (!e.persisted) return;
  Array.prototype.forEach.call(document.querySelectorAll("form[data-busy]"), function (f) {
    var b = f.querySelector("button.is-busy");
    if (b) { b.innerHTML = b.dataset.label; b.classList.remove("is-busy"); }
    delete f.dataset.sent;
    f.removeAttribute("aria-busy");
  });
});

// A sign-up form marked data-autoemail sends itself as soon as the email is complete, the way the 6-digit code box does:
// right after an email is pasted or picked by the browser, when the person leaves the box or presses Go, or a moment after
// they finish typing one of the big mail domains. A half-typed address is never sent: it must look complete (name@site.tld).
(function () {
  var COMPLETE = /^[^\s@]+@[^\s@]+\.[A-Za-z]{2,}$/;
  var COMMON = /@(gmail\.com|yahoo\.com|yahoo\.co\.in|outlook\.com|hotmail\.com|icloud\.com|rediffmail\.com|live\.com|proton\.me|protonmail\.com)$/i;
  function send(input) {
    var f = input.form;
    if (!f || f.dataset.sent || !COMPLETE.test(input.value.trim())) return;
    input.value = input.value.trim();
    if (f.requestSubmit) f.requestSubmit(); else f.submit();
  }
  Array.prototype.forEach.call(document.querySelectorAll("form[data-autoemail] input[type=email]"), function (input) {
    var timer = null;
    input.addEventListener("paste", function () { setTimeout(function () { send(input); }, 0); });
    input.addEventListener("change", function () { send(input); });                      // leaving the box, or the browser filled it in
    input.addEventListener("input", function () {
      clearTimeout(timer);
      var v = input.value.trim();
      if (COMMON.test(v) && COMPLETE.test(v)) timer = setTimeout(function () { send(input); }, 700);
    });
  });
})();

// Scroll reveals and count-up numbers. Only things below the fold are hidden (so nothing flashes),
// and people who prefer reduced motion, or browsers without IntersectionObserver, just see the finished page.
(function () {
  var calm = window.matchMedia && window.matchMedia("(prefers-reduced-motion: reduce)").matches;
  var els = Array.prototype.slice.call(document.querySelectorAll(".reveal"));
  if (!els.length || calm || !("IntersectionObserver" in window)) return;

  function countUp(box) {
    var n = box.querySelector("[data-count]");
    if (!n) return;
    var end = parseInt(n.getAttribute("data-count"), 10), t0 = null;
    if (!end) return;
    function tick(t) {
      if (t0 === null) t0 = t;
      var p = Math.min(1, (t - t0) / 1100);
      n.textContent = String(Math.round(end * (1 - Math.pow(1 - p, 3))));
      if (p < 1) requestAnimationFrame(tick);
    }
    n.textContent = "0";
    requestAnimationFrame(tick);
  }

  var line = window.innerHeight * 0.92;
  els.forEach(function (el) { if (el.getBoundingClientRect().top > line) el.classList.add("pre"); });
  var io = new IntersectionObserver(function (entries) {
    entries.forEach(function (e) {
      if (!e.isIntersecting) return;
      e.target.classList.remove("pre");
      countUp(e.target);
      io.unobserve(e.target);
    });
  }, { threshold: 0.18 });
  els.forEach(function (el) { io.observe(el); });
})();

// Settings switches save as soon as they're flipped.
document.addEventListener("change", function (e) {
  var t = e.target;
  if (t && t.hasAttribute && t.hasAttribute("data-autosubmit") && t.form) t.form.submit();
});

// Sharing: the phone's own share sheet (WhatsApp, Instagram, Messages...) with the card image attached when the
// browser allows it, otherwise the link alone, otherwise copy the link. Safari only lets share() run inside the tap
// itself, so the image is fetched when the page loads and the tap shares it without waiting for anything.
(function () {
  var file = null;
  function say(msg) {
    var el = document.querySelector("[data-share-status]");
    if (el) el.textContent = msg;
  }
  function copy(text) {
    if (navigator.clipboard && navigator.clipboard.writeText) {
      return navigator.clipboard.writeText(text).then(function () { say("Link copied."); }, function () { say("Press and hold the link to copy it."); });
    }
    var box = document.getElementById("sharelink");
    if (box) { box.select(); try { document.execCommand("copy"); say("Link copied."); } catch (e) { say("Press and hold the link to copy it."); } }
  }
  // Every share button that names a picture (data-image) shares that picture with the link. The picture is fetched the moment
  // someone points at, touches or tabs to the button (and at once for the first one on the page), so it is ready by the click.
  var files = new WeakMap(), pending = new WeakMap(), sources = new WeakMap();
  function fresh(b) {                                   // a button whose picture changed (the SIP calculator's does) must not share the old one
    var src = b.getAttribute("data-image");
    if (sources.get(b) !== src) { sources.set(b, src); files.delete(b); pending.delete(b); }
  }
  function load(b) {
    fresh(b);
    if (pending.has(b)) return pending.get(b);
    var p = (window.fetch && window.File ? fetch(b.getAttribute("data-image")) : Promise.reject())
      .then(function (r) { return r.ok ? r.blob() : null; })
      .then(function (blob) { if (!blob) return null; var f = new File([blob], "buydips.png", { type: "image/png" }); files.set(b, f); return f; })
      .catch(function () { return null; });
    pending.set(b, p);
    return p;
  }
  function ready(b) {                                   // the picture if it arrives within a couple of seconds, else nothing
    fresh(b);
    if (files.has(b)) return Promise.resolve(files.get(b));
    return Promise.race([load(b), new Promise(function (res) { setTimeout(function () { res(null); }, 2500); })]);
  }
  var first = document.querySelector("[data-share][data-image]");
  if (first) load(first);
  ["pointerenter", "touchstart", "focusin"].forEach(function (ev) {
    document.addEventListener(ev, function (e) {
      var t = e.target.closest && e.target.closest("[data-share][data-image]");
      if (t) load(t);
    }, { passive: true });
  });
  document.addEventListener("click", function (e) {
    var c = e.target.closest && e.target.closest("[data-copy]");
    if (c) { copy(c.getAttribute("data-copy")); return; }
    var b = e.target.closest && e.target.closest("[data-share]");
    if (!b) return;
    var url = b.getAttribute("data-url"), title = b.getAttribute("data-title"), text = title + " on buyDips";
    if (!navigator.share) { copy(url); return; }
    (b.hasAttribute("data-image") ? ready(b) : Promise.resolve(null)).then(function (file) {
      var withImage = file && navigator.canShare && navigator.canShare({ files: [file] });
      var p = withImage ? navigator.share({ files: [file], title: title, text: text + " " + url })
                        : navigator.share({ title: title, text: text, url: url });
      return p.catch(function (err) {
        if (err && err.name === "AbortError") return;
        if (withImage) { navigator.share({ title: title, text: text, url: url }).catch(function (e2) { if (!e2 || e2.name !== "AbortError") copy(url); }); }
        else copy(url);
      });
    });
  });
})();
