"use strict";
document.querySelectorAll("[data-probe]").forEach(function (tile) {
  var out = tile.querySelector(".probe");
  var ctl = new AbortController();
  var timer = setTimeout(function () { ctl.abort(); }, 8000);
  out.textContent = "checking";
  fetch(tile.getAttribute("data-probe"), {mode: "no-cors", credentials: "include", cache: "no-store", signal: ctl.signal})
    .then(function () { out.textContent = "answers"; out.className = "probe badge ok"; })
    .catch(function () { out.textContent = "unreachable"; out.className = "probe badge bad"; })
    .finally(function () { clearTimeout(timer); });
});

// Live name check with the provisioner's rules. The server and the agent
// check again; this only explains a refusal before the form is sent.
document.querySelectorAll("form[data-create]").forEach(function (form) {
  var input = form.querySelector("input[name=persona]");
  var hint = document.getElementById("new-persona-hint");
  var reserved = (form.getAttribute("data-reserved") || "").split(" ");
  var taken = (form.getAttribute("data-taken") || "").split(" ");
  function check() {
    var v = input.value, msg = "";
    if (v && !/^[a-z][a-z0-9-]{0,25}$/.test(v)) { msg = "Not allowed. " + hint.getAttribute("data-rule"); }
    else if (v && reserved.indexOf(v) >= 0) { msg = "That name is reserved for Haven."; }
    else if (v && taken.indexOf(v) >= 0) { msg = "A persona with that name already exists."; }
    input.setCustomValidity(msg);
    hint.textContent = msg || hint.getAttribute("data-rule");
    hint.className = msg ? "hint bad" : "hint";
  }
  input.addEventListener("input", check);
  check();
});

// Hermes and Canvas need internet to reach a model provider. Ticking one turns
// internet on and shows the warning, unless the owner already chose internet.
document.querySelectorAll("form[data-create]").forEach(function (form) {
  var apps = form.querySelectorAll("input[name=apps][data-model-app]");
  var warning = form.querySelector("[data-model-warning]");
  if (!apps.length || !warning) { return; }
  var chosen = false;
  form.querySelectorAll("input[name=internet]").forEach(function (r) {
    r.addEventListener("change", function () { chosen = true; });
  });
  apps.forEach(function (box) {
    box.addEventListener("change", function () {
      var any = Array.prototype.some.call(apps, function (b) { return b.checked; });
      warning.hidden = !any;
      if (any && !chosen) { form.querySelector("input[name=internet][value=on]").checked = true; }
    });
  });
});

// Capabilities (#604): unchecking Hermes clears them, and the closed dropdown counts them.
document.querySelectorAll("details.capabilities").forEach(function (details) {
  var form = details.closest("form");
  var hermes = form.querySelector("input[name=apps][value=hermes]");
  var boxes = details.querySelectorAll("input[name=capabilities]");
  var label = details.querySelector("[data-capability-count]");
  function count() {
    var n = Array.prototype.filter.call(boxes, function (b) { return b.checked; }).length;
    label.textContent = "Capabilities: " + (n ? n + " selected" : "none selected");
  }
  boxes.forEach(function (b) { b.addEventListener("change", count); });
  if (hermes) {
    hermes.addEventListener("change", function () {
      if (!hermes.checked) { boxes.forEach(function (b) { b.checked = false; }); count(); }
    });
  }
});

// At least one app: a persona with none is disabled, which is a separate step.
document.querySelectorAll("form[data-need-app]").forEach(function (form) {
  var boxes = form.querySelectorAll("input[name=apps]");
  if (!boxes.length) { return; }
  function check() {
    var any = Array.prototype.some.call(boxes, function (b) { return b.checked; });
    boxes[0].setCustomValidity(any ? "" : "Pick at least one app.");
  }
  boxes.forEach(function (b) { b.addEventListener("change", check); });
  check();
});

// Sidebar toggle on narrow screens. Without JavaScript the Menu link goes to
// the #nav anchor, which CSS shows with :target.
(function () {
  var toggle = document.querySelector("[data-nav-toggle]");
  var close = document.querySelector("[data-nav-close]");
  if (!toggle) { return; }
  toggle.setAttribute("aria-expanded", "false");
  toggle.addEventListener("click", function (event) {
    event.preventDefault();
    var open = document.body.classList.toggle("nav-open");
    toggle.setAttribute("aria-expanded", open ? "true" : "false");
    if (open) { document.getElementById("nav").querySelector("a").focus(); }
  });
  if (close) {
    close.addEventListener("click", function () {
      document.body.classList.remove("nav-open");
      toggle.setAttribute("aria-expanded", "false");
    });
  }
})();

// Bulk actions on the Personas table (#478) and the Archived personas page (#506). The form is a plain GET and works without script;
// this only counts the selection, enables the buttons and wires "select all".
document.querySelectorAll("form[data-bulk]").forEach(function (form) {
  var boxes = form.querySelectorAll("tbody input[name=persona], tbody input[name=archive]");
  var all = form.querySelector("[data-select-all]");
  var count = form.querySelector("[data-selected-count]");
  var empty = count.textContent;
  var buttons = form.querySelectorAll("button[type=submit]");
  function update() {
    var n = Array.prototype.filter.call(boxes, function (b) { return b.checked; }).length;
    count.textContent = n ? n + " selected" : empty;
    buttons.forEach(function (b) { b.disabled = n === 0; });
    if (all) { all.checked = n > 0 && n === boxes.length; all.indeterminate = n > 0 && n < boxes.length; }
  }
  boxes.forEach(function (b) { b.addEventListener("change", update); });
  if (all) {
    all.hidden = false;
    all.addEventListener("change", function () {
      boxes.forEach(function (b) { b.checked = all.checked; });
      update();
    });
  }
  update();
});

// The one-time Matrix code (#632). The address becomes the page without a code, so a reload or Back shows
// none, and Copy appears only where the browser can do it.
document.querySelectorAll("[data-once]").forEach(function (box) {
  var again = box.getAttribute("data-once");
  history.replaceState(null, "", again);
  window.addEventListener("pageshow", function (event) {
    if (event.persisted) { location.replace(again); }
  });
});
document.querySelectorAll("[data-copy]").forEach(function (button) {
  if (!navigator.clipboard) { return; }
  button.hidden = false;
  button.addEventListener("click", function () {
    navigator.clipboard.writeText(document.getElementById(button.getAttribute("data-copy")).textContent)
      .then(function () { button.textContent = "Copied"; }, function () { button.textContent = "Select the code and copy it"; });
  });
});
