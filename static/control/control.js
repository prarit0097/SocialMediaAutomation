/* Postzyo Control shared behaviours. No inline handlers (CSP script-src 'self').
   Loaded in <head> without defer so the saved theme applies before first paint.
   Hooks (see docs/control-panel-ui.md):
     [data-theme-toggle]            light/dark toggle, saved in localStorage
     [data-drawer-toggle]           mobile sidebar drawer ([data-drawer-close] closes)
     form[data-confirm="text"]      native confirm() before submit (also on buttons)
     [data-confirm-match="value"]   input that must equal value before its form can submit
     [data-copy="text"] / [data-copy-target="#id"]   copy to clipboard
     input[type=password]           gets a show/hide button (opt out: data-no-reveal)
     input[data-filter-input="#table"]  client-side row filter
     select[data-autosubmit]        submits its form on change
     [data-idle-seconds]            session countdown; reloads at 0 (server sends to sign-in)
     window.ctlToast(text, kind)    show a toast (kind: success|error|warning|info)
*/
(function () {
  "use strict";
  var root = document.documentElement;
  var THEME_KEY = "ctl-theme";

  function savedTheme() {
    try { return localStorage.getItem(THEME_KEY); } catch (e) { return null; }
  }
  var initial = savedTheme();
  if (initial === "light" || initial === "dark") root.setAttribute("data-theme", initial);

  function currentTheme() {
    var t = root.getAttribute("data-theme");
    if (t) return t;
    return window.matchMedia && window.matchMedia("(prefers-color-scheme: dark)").matches ? "dark" : "light";
  }

  function icon(name) {
    return '<svg class="ctl-icon" aria-hidden="true"><use href="#i-' + name + '"/></svg>';
  }

  function toast(text, kind) {
    kind = kind || "info";
    var box = document.getElementById("ctl-toasts");
    if (!box) return;
    var el = document.createElement("div");
    el.className = "ctl-toast ctl-toast-" + kind;
    el.setAttribute("role", kind === "error" ? "alert" : "status");
    el.setAttribute("data-toast", "");
    var map = { success: "check", error: "alert", warning: "warn" };
    el.innerHTML = '<svg class="ctl-icon ctl-toast-icon" aria-hidden="true"><use href="#i-' + (map[kind] || "info") + '"/></svg>' +
      '<div class="ctl-toast-body"></div><button class="ctl-toast-close" type="button" data-toast-close aria-label="Dismiss">' + icon("x") + "</button>";
    el.querySelector(".ctl-toast-body").textContent = text;
    box.appendChild(el);
    armToast(el);
  }
  window.ctlToast = toast;

  function dismiss(el) {
    if (!el || el.classList.contains("is-leaving")) return;
    el.classList.add("is-leaving");
    setTimeout(function () { el.remove(); }, 170);
  }

  function armToast(el) {
    if (el.classList.contains("ctl-toast-error") || el.classList.contains("ctl-toast-warning")) return; // stay until dismissed
    var timer = setTimeout(function () { dismiss(el); }, 7000);
    el.addEventListener("mouseenter", function () { clearTimeout(timer); });
    el.addEventListener("focusin", function () { clearTimeout(timer); });
  }

  function setThemeIcon(btn) {
    var dark = currentTheme() === "dark";
    btn.innerHTML = icon(dark ? "sun" : "moon");
    btn.setAttribute("aria-label", dark ? "Switch to light theme" : "Switch to dark theme");
    btn.title = btn.getAttribute("aria-label");
  }

  function copyText(text) {
    if (navigator.clipboard && window.isSecureContext) return navigator.clipboard.writeText(text);
    return new Promise(function (resolve, reject) {
      var ta = document.createElement("textarea");
      ta.value = text; ta.setAttribute("readonly", ""); ta.style.position = "fixed"; ta.style.opacity = "0";
      document.body.appendChild(ta); ta.select();
      try { document.execCommand("copy") ? resolve() : reject(); } catch (e) { reject(e); }
      ta.remove();
    });
  }

  function setDrawer(open) {
    document.body.classList.toggle("ctl-drawer-open", open);
    document.querySelectorAll("[data-drawer-toggle]").forEach(function (b) {
      b.setAttribute("aria-expanded", open ? "true" : "false");
      b.setAttribute("aria-label", open ? "Close navigation" : "Open navigation");
    });
    if (open) {
      var first = document.querySelector("#ctl-sidebar a, #ctl-sidebar summary");
      if (first) first.focus();
    }
  }

  function pad(n) { return (n < 10 ? "0" : "") + n; }

  function init() {
    // theme
    document.querySelectorAll("[data-theme-toggle]").forEach(function (btn) {
      setThemeIcon(btn);
      btn.addEventListener("click", function () {
        var next = currentTheme() === "dark" ? "light" : "dark";
        root.setAttribute("data-theme", next);
        try { localStorage.setItem(THEME_KEY, next); } catch (e) { /* private mode */ }
        document.querySelectorAll("[data-theme-toggle]").forEach(setThemeIcon);
      });
    });

    // drawer
    document.querySelectorAll("[data-drawer-toggle]").forEach(function (b) {
      b.addEventListener("click", function () { setDrawer(!document.body.classList.contains("ctl-drawer-open")); });
    });
    document.querySelectorAll("[data-drawer-close]").forEach(function (b) {
      b.addEventListener("click", function () { setDrawer(false); });
    });
    document.addEventListener("keydown", function (e) {
      if (e.key === "Escape" && document.body.classList.contains("ctl-drawer-open")) {
        setDrawer(false);
        var t = document.querySelector("[data-drawer-toggle]");
        if (t) t.focus();
      }
    });

    // collapsible nav groups remember their state; the active group always opens
    document.querySelectorAll("[data-nav-group]").forEach(function (d) {
      var key = "ctl-nav-" + d.getAttribute("data-nav-group");
      var hasActive = !!d.querySelector(".is-active");
      try { if (!hasActive && localStorage.getItem(key) === "closed") d.open = false; } catch (e) { /* ignore */ }
      d.addEventListener("toggle", function () {
        try { localStorage.setItem(key, d.open ? "open" : "closed"); } catch (e) { /* ignore */ }
      });
    });

    // toasts from server messages
    document.querySelectorAll("[data-toast]").forEach(armToast);
    document.addEventListener("click", function (e) {
      var c = e.target.closest("[data-toast-close]");
      if (c) dismiss(c.closest("[data-toast]"));
    });

    // confirm before submit (form or submit button carrying data-confirm)
    document.addEventListener("submit", function (e) {
      var form = e.target;
      var btn = e.submitter;
      var msg = (btn && btn.getAttribute("data-confirm")) || form.getAttribute("data-confirm");
      if (msg && !window.confirm(msg)) { e.preventDefault(); return; }
      if (btn && btn.classList.contains("ctl-btn") && !btn.hasAttribute("data-no-loading")) {
        setTimeout(function () { btn.classList.add("is-loading"); btn.setAttribute("aria-busy", "true"); }, 0);
        // downloads (CSV export) never navigate away: release the button again
        setTimeout(function () { btn.classList.remove("is-loading"); btn.removeAttribute("aria-busy"); }, 6000);
      }
    });

    // typed confirmation: <input data-confirm-match="delete user@example.com"> gates its form's submit buttons
    document.querySelectorAll("[data-confirm-match]").forEach(function (input) {
      var form = input.form;
      if (!form) return;
      var buttons = form.querySelectorAll('button[type="submit"], button:not([type]), input[type="submit"]');
      function sync() {
        var ok = input.value.trim() === input.getAttribute("data-confirm-match");
        buttons.forEach(function (b) { b.disabled = !ok; });
      }
      input.addEventListener("input", sync);
      sync();
    });

    // copy to clipboard
    document.addEventListener("click", function (e) {
      var b = e.target.closest("[data-copy], [data-copy-target]");
      if (!b) return;
      e.preventDefault();
      var text = b.getAttribute("data-copy");
      var sel = b.getAttribute("data-copy-target");
      if (sel) {
        var t = document.querySelector(sel);
        text = t ? ("value" in t && t.value !== undefined ? t.value : t.textContent) : "";
      }
      copyText((text || "").trim()).then(function () { toast("Copied to clipboard", "success"); },
        function () { toast("Copy failed. Select the text and copy it manually.", "error"); });
    });

    // password reveal
    document.querySelectorAll('input[type="password"]:not([data-no-reveal])').forEach(function (input) {
      if (input.closest(".ctl-input-group")) return;
      var wrap = document.createElement("span");
      wrap.className = "ctl-input-group";
      input.parentNode.insertBefore(wrap, input);
      wrap.appendChild(input);
      var b = document.createElement("button");
      b.type = "button"; b.className = "ctl-reveal"; b.innerHTML = icon("eye");
      b.setAttribute("aria-label", "Show value");
      b.setAttribute("aria-pressed", "false");
      if (input.id) b.setAttribute("aria-controls", input.id);
      b.addEventListener("click", function () {
        var show = input.type === "password";
        input.type = show ? "text" : "password";
        b.innerHTML = icon(show ? "eye-off" : "eye");
        b.setAttribute("aria-label", show ? "Hide value" : "Show value");
        b.setAttribute("aria-pressed", show ? "true" : "false");
      });
      wrap.appendChild(b);
    });

    // client-side table filter
    document.querySelectorAll("[data-filter-input]").forEach(function (input) {
      var table = document.querySelector(input.getAttribute("data-filter-input"));
      if (!table) return;
      var rows = Array.prototype.slice.call(table.tBodies[0] ? table.tBodies[0].rows : []);
      var empty = document.createElement("p");
      empty.className = "ctl-filter-empty";
      empty.textContent = "No rows match your filter.";
      table.parentNode.insertBefore(empty, table.nextSibling);
      input.addEventListener("input", function () {
        var q = input.value.trim().toLowerCase();
        var shown = 0;
        rows.forEach(function (r) {
          var hit = !q || r.textContent.toLowerCase().indexOf(q) !== -1;
          r.hidden = !hit;
          if (hit) shown++;
        });
        empty.classList.toggle("is-visible", rows.length > 0 && shown === 0);
      });
    });

    // auto-submit selects
    document.querySelectorAll("select[data-autosubmit]").forEach(function (s) {
      s.addEventListener("change", function () {
        if (!s.form) return;
        if (s.form.requestSubmit) s.form.requestSubmit(); else s.form.submit();
      });
    });

    // idle-timeout countdown (server-side idle window restarts on every page load)
    var timer = document.querySelector("[data-idle-seconds]");
    if (timer) {
      var total = parseInt(timer.getAttribute("data-idle-seconds"), 10) || 0;
      var display = timer.querySelector("[data-idle-display]") || timer;
      var deadline = Date.now() + total * 1000;
      var warned = false;
      var tick = function () {
        var left = Math.max(0, Math.round((deadline - Date.now()) / 1000));
        display.textContent = Math.floor(left / 60) + ":" + pad(left % 60);
        if (left <= 120) {
          timer.classList.add("is-warn");
          if (!warned) { warned = true; toast("Your session ends in 2 minutes. Open any page to stay signed in.", "warning"); }
        }
        if (left <= 0) { clearInterval(iv); window.location.reload(); }
      };
      var iv = setInterval(tick, 1000);
      tick();
    }
  }

  if (document.readyState === "loading") document.addEventListener("DOMContentLoaded", init);
  else init();
})();
