// The only script in the GUI. Every page still works without it.

// Copy button: formatted (for Word and e-mail) plus plain text (for anything else).
document.querySelectorAll("[data-copy]").forEach(function (button) {
  var text = document.getElementById(button.dataset.copy);
  var html = document.getElementById(button.dataset.copyHtml || "");
  if (!text || !navigator.clipboard) return;
  button.hidden = false;
  function show(word) {
    button.textContent = word;
    setTimeout(function () { button.textContent = "Copy"; }, 2000);
  }
  function done() { show("Copied"); }
  function blocked() { show("Copy blocked: use Download"); }
  button.addEventListener("click", function () {
    if (html && window.ClipboardItem) {
      var clone = html.cloneNode(true);
      clone.querySelectorAll(".nocopy, details:not([open]) > :not(summary)").forEach(function (n) { n.remove(); });
      var item = new ClipboardItem({
        "text/html": new Blob([clone.innerHTML], { type: "text/html" }),
        "text/plain": new Blob([text.value], { type: "text/plain" })
      });
      navigator.clipboard.write([item]).then(done, function () { navigator.clipboard.writeText(text.value).then(done, blocked); });
    } else {
      navigator.clipboard.writeText(text.value).then(done, blocked);
    }
  });
});

// "Still open" signal: lets the program stop by itself soon after its window is closed (--idle-exit).
if (document.getElementById("busy")) {
  setInterval(function () { fetch("/alive", { cache: "no-store" }).catch(function () {}); }, 15000);
}

// "Please wait" panel for buttons that take a while (data-busy="message").
var busy = document.getElementById("busy");
document.addEventListener("submit", function (event) {
  var button = event.submitter;
  if (!busy || !button || !button.dataset.busy) return;
  document.getElementById("busytext").textContent = button.dataset.busy;
  busy.hidden = false;
  // Disable after the browser has read the form (a disabled button's value would not be sent),
  // so a second click cannot start the same work twice.
  setTimeout(function () {
    event.target.querySelectorAll("button").forEach(function (b) { b.disabled = true; });
  }, 0);
});
// Coming back with the browser's Back button shows the page as it was left: reset it.
window.addEventListener("pageshow", function () {
  if (busy) busy.hidden = true;
  document.querySelectorAll("form button").forEach(function (b) { b.disabled = false; });
});

// After Convert code, bring the English into view when it sits below the code (narrow windows).
if (location.search.indexOf("converted=1") >= 0) {
  var result = document.getElementById("result");
  if (result && result.getBoundingClientRect().top > window.innerHeight * 0.6) {
    result.scrollIntoView({ behavior: "smooth", block: "start" });
  }
}

// "What to send": show only the chosen mode's panel; the offline demo offers Analysis only.
// Without this script every panel shows and the server still checks the choice.
var modes = document.getElementById("modes");
if (modes) {
  var provider = document.getElementById("provider");
  var showMode = function () {
    var sends = provider && provider.selectedOptions[0] && provider.selectedOptions[0].dataset.sends === "1";
    modes.querySelectorAll("input[data-needs-ai]").forEach(function (r) {
      r.disabled = !sends;
      if (!sends && r.checked) { modes.querySelector("input[value=analysis]").checked = true; }
    });
    document.getElementById("demo-only").hidden = sends;
    var chosen = modes.querySelector("input[name=send_mode]:checked");
    document.querySelectorAll(".mode-panel").forEach(function (p) {
      p.hidden = !chosen || p.dataset.mode !== chosen.value;
    });
  };
  modes.addEventListener("change", showMode);
  if (provider) provider.addEventListener("change", showMode);
  showMode();
}
