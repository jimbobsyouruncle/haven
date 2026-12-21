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

// Hermes needs internet to reach a model provider. Ticking it turns internet
// on and shows the warning, unless the owner already chose internet.
document.querySelectorAll("form[data-create]").forEach(function (form) {
  var hermes = form.querySelector("input[name=apps][value=hermes]");
  var warning = form.querySelector("[data-hermes-warning]");
  if (!hermes || !warning) { return; }
  var chosen = false;
  form.querySelectorAll("input[name=internet]").forEach(function (r) {
    r.addEventListener("change", function () { chosen = true; });
  });
  hermes.addEventListener("change", function () {
    warning.hidden = !hermes.checked;
    if (hermes.checked && !chosen) { form.querySelector("input[name=internet][value=on]").checked = true; }
  });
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

// Password prompt for an action that needs re-entry (#472). The form posts to the auth
// service's /auth/reauth, which Caddy routes there, so this page never receives the
// password. Without script the same form posts normally and the auth service sends the
// browser back to "next". With script, "stay" hides the prompt once confirmed, so the
// action form below keeps what was typed, and "go" returns to "next".
document.querySelectorAll("form[data-reauth]").forEach(function (form) {
  var input = form.querySelector("input[name=password]");
  var note = form.querySelector("[data-reauth-error]");
  function fail(text) { note.textContent = text; note.hidden = false; }
  form.addEventListener("submit", function (event) {
    event.preventDefault();
    note.hidden = true;
    var body = new URLSearchParams(new FormData(form));
    input.value = "";
    fetch(form.getAttribute("action"), {method: "POST", body: body, credentials: "same-origin",
                                        cache: "no-store", redirect: "manual"})
      .then(function (res) {
        if (res.type === "opaqueredirect") {  // the auth service answers 302 when the password is right
          if (form.getAttribute("data-reauth") === "go") {
            window.location.assign(form.querySelector("input[name=next]").value);
          } else { form.hidden = true; }
        } else if (res.status === 401) { fail("That password was not accepted."); }
        else if (res.status === 429) { fail("Too many attempts. Wait a minute and try again."); }
        else { fail("Could not confirm the password. Reload the page and try again."); }
      })
      .catch(function () { fail("Could not reach the sign-in service."); });
  });
});

// Bulk actions on the Personas table (#478). The form is a plain GET and works without script;
// this only counts the selection, enables the buttons and wires "select all".
document.querySelectorAll("form[data-bulk]").forEach(function (form) {
  var boxes = form.querySelectorAll("tbody input[name=persona]");
  var all = form.querySelector("[data-select-all]");
  var count = form.querySelector("[data-selected-count]");
  var buttons = form.querySelectorAll("button[type=submit]");
  function update() {
    var n = Array.prototype.filter.call(boxes, function (b) { return b.checked; }).length;
    count.textContent = n ? n + " selected" : "Select personas, then choose an action.";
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
