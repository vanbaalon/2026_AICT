/* coord: live updates and instant filters for /notes (research log) and /chat (chat archive).
   - Filters apply on change (text fields after a short pause); the list is fetched and swapped in place and the
     URL is updated with history.replaceState, so the address stays a permalink.
   - Every 5 s (only while the tab is visible) the page asks for new or edited items after its cursor and
     inserts them: at the top when newest first, in their section in document order; edited entries are replaced
     in place. Inserted nodes get Markdown + KaTeX through coordRender. A pill offers to jump up when you have
     scrolled away. /notes remembers the chosen order in localStorage. */
(function () {
  "use strict";
  var POLL_MS = 5000;
  var isNotes = location.pathname.indexOf("/notes") === 0;
  var SORT_KEY = "coord.notes.sort";
  var form, touched = {}, timer = null, busy = false, pending = 0, pill = null;

  function lay() { return document.querySelector(".lay[data-live]"); }
  function render(node) { if (window.coordRender && node) window.coordRender.renderAll(node); }
  function store(k, v) { try { localStorage.setItem(k, v); } catch (e) { /* private mode */ } }
  function load(k) { try { return localStorage.getItem(k); } catch (e) { return null; } }

  function setLive(state) {
    var el = document.getElementById("live");
    if (!el) return;
    el.textContent = state === "on" ? "● live" : state === "hidden" ? "○ paused (tab hidden)" : "○ offline";
    el.style.color = state === "on" ? "#2e8b57" : "";
  }

  // ---------------------------------------------------------------- filters
  function formParams() {
    var p = new URLSearchParams();
    new FormData(form).forEach(function (v, k) {
      if (k === "imported" || k === "sort") return;
      if (String(v).trim() !== "") p.set(k, String(v).trim());
    });
    var imp = form.querySelector("input[type=checkbox][name=imported]");
    if (imp && touched.imported) p.set("imported", imp.checked ? "1" : "0");
    var sort = form.querySelector("select[name=sort]");
    var timed = p.get("since") || p.get("until");
    if (sort && (touched.sort || (isNotes && !timed && load(SORT_KEY) === sort.value))) p.set("sort", sort.value);
    return p;
  }

  function apply() {
    var p = formParams(), url = location.pathname + (p.toString() ? "?" + p.toString() : "");
    busy = true;
    return fetch(url, {headers: {"X-Coord-Partial": "1"}}).then(function (r) { return r.text(); }).then(function (html) {
      var doc = new DOMParser().parseFromString(html, "text/html");
      var hdr = doc.getElementById("hdr"), cur = document.getElementById("hdr");
      var rs = document.getElementById("renderstate"), rsText = rs ? rs.textContent : null;
      if (hdr && cur) cur.innerHTML = hdr.innerHTML;
      if (rsText !== null && document.getElementById("renderstate")) document.getElementById("renderstate").textContent = rsText;
      document.querySelectorAll("p.err").forEach(function (e) { e.remove(); });
      doc.querySelectorAll("p.err").forEach(function (e) { cur && cur.after(document.importNode(e, true)); });
      var nl = doc.querySelector(".lay"), ol = document.querySelector(".lay");
      if (nl && ol) { var imp = document.importNode(nl, true); ol.replaceWith(imp); render(imp); }
      ["sort", "imported"].forEach(function (name) {           // the server may have chosen a default
        var src = doc.querySelector("form.flt [name=" + name + "]" + (name === "imported" ? "[type=checkbox]" : ""));
        var dst = form.querySelector("[name=" + name + "]" + (name === "imported" ? "[type=checkbox]" : ""));
        if (src && dst && document.activeElement !== dst) {
          if (name === "imported") dst.checked = src.checked; else dst.innerHTML = src.innerHTML;
        }
      });
      history.replaceState(null, "", url);
      hidePill();
    }).catch(function () { setLive("off"); }).then(function () { busy = false; });
  }

  function wireForm() {
    form = document.querySelector("form.flt");
    if (!form || !lay()) return false;
    form.addEventListener("submit", function (e) { e.preventDefault(); apply(); });
    form.querySelectorAll("select, input[type=checkbox]").forEach(function (el) {
      el.addEventListener("change", function () {
        touched[el.name] = true;
        if (el.name === "sort" && isNotes) store(SORT_KEY, el.value);
        apply();
      });
    });
    form.querySelectorAll("input[type=text], input:not([type]), input[type=search]").forEach(function (el) {
      el.addEventListener("input", function () { clearTimeout(timer); timer = setTimeout(apply, 600); });
    });
    return true;
  }

  // ---------------------------------------------------------------- live insertion
  function frag(html) {
    var t = document.createElement("template");
    t.innerHTML = html.trim();
    return t.content.firstElementChild;
  }

  function flash(node) {
    node.classList.add("flash");
    setTimeout(function () { node.classList.remove("flash"); }, 2500);
  }

  function showPill(n) {
    pending += n;
    if (window.scrollY < 250) { pending = 0; return; }
    if (!pill) {
      pill = document.createElement("button");
      pill.className = "livepill";
      pill.addEventListener("click", function () { window.scrollTo({top: 0, behavior: "smooth"}); hidePill(); });
      document.body.appendChild(pill);
    }
    pill.textContent = "↑ " + pending + " new";
    pill.style.display = "";
  }

  function hidePill() { pending = 0; if (pill) pill.style.display = "none"; }

  function bumpCount(n) {
    var b = document.querySelector("#hdr b");
    if (b && /^\d+$/.test(b.textContent)) b.textContent = String(+b.textContent + n);
  }

  function noteNotice(n, text) {
    var el = document.getElementById("livenote");
    if (!el) {
      el = document.createElement("a");
      el.id = "livenote"; el.href = "#"; el.className = "livenote";
      el.addEventListener("click", function (e) { e.preventDefault(); el.remove(); apply(); });
      var h = document.getElementById("hdr");
      if (h) h.appendChild(el);
    }
    el.dataset.n = String((+el.dataset.n || 0) + n);
    el.textContent = " · " + el.dataset.n + " " + text + " (refresh)";
  }

  function handleNotes(L, d) {
    var order = L.dataset.order, page = +L.dataset.page || 0, items = L.querySelector(".items"), top = 0;
    if (L.dataset.mode === "id") {                         // a permalink page: only refresh the entry shown
      d.items.forEach(function (it) {
        var ex = document.getElementById("n-" + it.id);
        if (ex && ex.dataset.rev !== String(it.rev)) { var n = frag(it.html); ex.replaceWith(n); render(n); flash(n); }
      });
      return;
    }
    d.items.forEach(function (it) {
      var ex = document.getElementById("n-" + it.id), node = frag(it.html);
      if (ex) {
        if (ex.dataset.rev === String(it.rev)) return;
        if (order === "updated" && page === 0 && it.matches) { ex.remove(); items.prepend(node); top++; }
        else ex.replaceWith(node);
        render(node); flash(node);
        return;
      }
      if (!it.matches || !it.new) return;
      if ((order === "created" || order === "updated") && page === 0) {
        items.prepend(node); render(node); flash(node); top++; bumpCount(1);
      } else if (order === "doc") {
        var h = document.getElementById("sec-" + it.section);
        if (!h) { noteNotice(1, "new entr" + "ies in other sections or pages"); return; }
        var at = h;
        while (at.nextElementSibling && at.nextElementSibling.tagName === "ARTICLE") at = at.nextElementSibling;
        at.after(node); render(node); flash(node); bumpCount(1);
      } else {
        noteNotice(1, "new matching entr" + "ies");
      }
    });
    if (top) showPill(top);
  }

  function handleChat(L, d) {
    var order = L.dataset.order, page = +L.dataset.page || 0, items = L.querySelector(".items"), top = 0;
    var fresh = d.items.filter(function (it) { return !document.getElementById("m-" + it.id); });
    if (!fresh.length) return;
    if (L.dataset.mode === "id" || L.dataset.mode === "fts" || order !== "new" || page !== 0) {
      noteNotice(fresh.length, "new matching message(s)");
      return;
    }
    var box = items.querySelector(":scope > .livenew");
    if (!box) { box = document.createElement("div"); box.className = "livenew"; items.prepend(box); }
    fresh.slice().reverse().forEach(function (it) {          // items come newest first
      var node = frag(it.html); box.prepend(node); render(node); flash(node); top++;
    });
    bumpCount(top);
    showPill(top);
  }

  function poll() {
    var L = lay();
    if (!L) return;
    if (document.hidden) { setLive("hidden"); return; }
    if (busy) return;
    var p = new URLSearchParams(location.search);
    ["ts", "id", "page"].forEach(function (k) { p.delete(k); });
    if (isNotes) { p.set("ts", L.dataset.ts || ""); p.set("id", L.dataset.id || "0"); }
    else p.set("id", L.dataset.id || "0");
    fetch(L.dataset.live + "?" + p.toString()).then(function (r) { return r.json(); }).then(function (d) {
      if (lay() !== L) return;                              // the list was replaced meanwhile
      if (isNotes) handleNotes(L, d); else handleChat(L, d);
      if (d.cursor) { if (d.cursor.ts !== undefined) L.dataset.ts = d.cursor.ts; L.dataset.id = d.cursor.id; }
      setLive("on");
    }).catch(function () { setLive("off"); });
  }

  document.addEventListener("DOMContentLoaded", function () {
    if (!wireForm()) return;
    setLive(document.hidden ? "hidden" : "on");
    var sp = new URLSearchParams(location.search), sort = form.querySelector("select[name=sort]");
    var stored = isNotes ? load(SORT_KEY) : null;
    if (sort && stored && !sp.get("sort") && !sp.get("since") && !sp.get("until") && !sp.get("id") && stored !== sort.value &&
        sort.querySelector("option[value='" + stored + "']")) {
      sort.value = stored; touched.sort = true; apply();     // the remembered order
    }
    setInterval(poll, POLL_MS);
    document.addEventListener("visibilitychange", function () { if (!document.hidden) poll(); else setLive("hidden"); });
    window.addEventListener("scroll", function () { if (window.scrollY < 150) hidePill(); }, {passive: true});
  });
})();
