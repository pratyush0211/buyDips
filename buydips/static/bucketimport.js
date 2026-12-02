// "Add from a photo or file": choosing a file sends it straight away, and the page says what is happening while it is read
// (a picture can take several seconds). Without JavaScript the "Read it" button does the same job.
(function () {
  var form = document.querySelector("[data-readform]");
  if (!form) return;
  var input = form.querySelector("input[type=file]");
  var status = document.getElementById("readstatus");
  var note = document.getElementById("readnote");
  var pill = form.querySelector(".readpill");
  var label = form.querySelector(".readlabel");
  var original = label ? label.textContent : "";
  var LIMIT = 8 * 1000 * 1000;

  function say(text) {
    if (!status) return;
    status.textContent = text;
    status.hidden = !text;
    if (note) note.hidden = !!text;
  }
  function reset() {
    form.reset();
    delete form.dataset.sent;
    form.removeAttribute("aria-busy");
    if (pill) pill.classList.remove("is-busy");
    if (label) label.textContent = original;
    say("");
  }

  input.addEventListener("change", function () {
    var file = input.files && input.files[0];
    if (!file) return;
    if (file.size > LIMIT) {
      say("That file is over 8 MB. Crop the picture or send a smaller file.");
      input.value = "";
      return;
    }
    if (form.dataset.sent) return;
    form.dataset.sent = "1";
    form.setAttribute("aria-busy", "true");
    if (pill) pill.classList.add("is-busy");
    if (label) label.textContent = "Reading\u2026";
    say("Reading " + file.name + ". This can take a few seconds.");
    if (form.requestSubmit) form.requestSubmit(); else form.submit();
  });
  window.addEventListener("pageshow", function (e) { if (e.persisted) reset(); });   // back button: ready for another file
})();
