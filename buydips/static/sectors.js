// Tapping a sector tile (or a sector name in the news) opens that sector's card, so its details are on screen straight away.
(function () {
  function openCard(id) {
    var el = id && document.getElementById(id);
    var d = el && el.querySelector("details");
    if (d) d.open = true;
  }
  document.addEventListener("click", function (e) {
    var a = e.target.closest && e.target.closest('a[href^="#s-"]');
    if (a) openCard(a.getAttribute("href").slice(1));
  });
  if (location.hash.indexOf("#s-") === 0) openCard(location.hash.slice(1));
})();
