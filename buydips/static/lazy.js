/* Parts of a page that are slow to fetch load after the page itself: <section data-lazy="/url"> holding a [data-lazy-box] is filled with that URL's HTML. */
(function () {
  [].slice.call(document.querySelectorAll("[data-lazy]")).forEach(function (sec) {
    var box = sec.querySelector("[data-lazy-box]");
    if (!box || !window.fetch) return;
    fetch(sec.getAttribute("data-lazy"), { credentials: "same-origin" })
      .then(function (r) { if (!r.ok) throw new Error("lazy"); return r.text(); })
      .then(function (html) { box.innerHTML = html; })
      .catch(function () { box.innerHTML = '<p class="mv-calm">Couldn\'t load this part. Reload the page to try again.</p>'; });
  });
})();
