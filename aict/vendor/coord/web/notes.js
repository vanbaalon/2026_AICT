/* coord: render Markdown + math in /notes and /chat (vendored marked, DOMPurify, KaTeX + auto-render).
   Each .md element holds its raw Markdown in <pre class="raw">; if the libraries do not load, that raw text stays.
   Math is lifted out before the Markdown pass (so $, _ and \ inside it are never touched by Markdown), put back
   as plain text after sanitizing, and typeset by KaTeX auto-render: $...$ and $$...$$ first, \(...\) and \[...\] too. */
(function () {
  "use strict";
  var MACROS = {"\\ok": "\\textbf{[P]}", "\\tst": "\\textbf{[T]}", "\\op": "\\textbf{[O]}",
                "\\vf": "\\texttt{v4:#1}", "\\pc": "\\texttt{PC:#1}"};
  var ENVS = ["equation", "equation*", "align", "align*", "gather", "gather*", "multline", "multline*",
              "eqnarray", "eqnarray*", "displaymath", "flalign", "flalign*", "alignat", "alignat*"];
  var DELIMS = [{left: "$$", right: "$$", display: true}, {left: "$", right: "$", display: false},
                {left: "\\[", right: "\\]", display: true}, {left: "\\(", right: "\\)", display: false}];

  function esc(s) {
    return s.replace(/&/g, "&amp;").replace(/</g, "&lt;").replace(/>/g, "&gt;").replace(/"/g, "&quot;");
  }

  // Split Markdown into protected math (returned in `math`) and the rest; code spans and fences are left alone.
  function protect(src) {
    var out = "", math = [], i = 0, n = src.length;
    function ph(html) { math.push(html); return "KXMATH" + (math.length - 1) + "X"; }
    function closeDollar(j) {
      while (j < n) {
        var c = src[j];
        if (c === "\\") { j += 2; continue; }
        if (c === "$") return j;
        if (c === "\n" && src[j + 1] === "\n") return -1;
        j++;
      }
      return -1;
    }
    while (i < n) {
      var c = src[i];
      if (c === "`") {
        var m = /^`+/.exec(src.slice(i))[0], k = m.length;
        if (k >= 3 && (i === 0 || src[i - 1] === "\n")) {
          var nl = src.indexOf("\n", i), lang = nl < 0 ? "" : src.slice(i + k, nl).trim();
          var end = src.indexOf("\n" + m, nl < 0 ? n : nl);
          var stop = end < 0 ? n : src.indexOf("\n", end + 1 + k);
          stop = stop < 0 ? n : stop;
          if (lang === "math" && nl >= 0) {
            var body = src.slice(nl + 1, end < 0 ? n : end);
            out += ph(esc("$$" + body + "$$")); i = stop; continue;
          }
          out += src.slice(i, stop); i = stop; continue;
        }
        var j = src.indexOf(m, i + k);
        if (j >= 0) { out += src.slice(i, j + k); i = j + k; continue; }
        out += m; i += k; continue;
      }
      if (c === "\\" && i + 1 < n) {
        var d = src[i + 1];
        if (d === "(" || d === "[") {
          var close = d === "(" ? "\\)" : "\\]", e = src.indexOf(close, i + 2);
          if (e >= 0) { out += ph(esc(src.slice(i, e + 2))); i = e + 2; continue; }
        }
        if (d === "$") { out += ph("<span class=\"dollar\">$</span>"); i += 2; continue; }
        if (src.startsWith("\\begin{", i)) {
          var env = /^\\begin\{([A-Za-z*]+)\}/.exec(src.slice(i));
          if (env && ENVS.indexOf(env[1]) >= 0) {
            var endTag = "\\end{" + env[1] + "}", f = src.indexOf(endTag, i);
            if (f >= 0) { out += ph(esc("$$" + src.slice(i, f + endTag.length) + "$$")); i = f + endTag.length; continue; }
          }
        }
        out += src.slice(i, i + 2); i += 2; continue;
      }
      if (c === "$") {
        if (src.startsWith("$$", i)) {
          var g = src.indexOf("$$", i + 2);
          if (g >= 0) { out += ph(esc(src.slice(i, g + 2))); i = g + 2; continue; }
        } else {
          var h = closeDollar(i + 1);
          if (h > i + 1) { out += ph(esc(src.slice(i, h + 1))); i = h + 1; continue; }
        }
        out += ph("<span class=\"dollar\">$</span>"); i++; continue;
      }
      out += c; i++;
    }
    return {text: out, math: math};
  }

  var PATH_RE = /^[\w.\-\/]+\.[A-Za-z0-9]{1,6}(#L\d+)?$|^[\w.\-]+\/[\w.\-\/]+$/;
  var HASH_RE = /^(?=[0-9a-f]*[a-f])(?=[0-9a-f]*\d)[0-9a-f]{7,40}$/i;

  function linkify(root) {
    // file links written as relative Markdown links, e.g. [v4:123](notes/v4.tex#L123)
    root.querySelectorAll("a[href]").forEach(function (a) {
      var h = a.getAttribute("href");
      if (!/^([a-z]+:|\/|#)/i.test(h)) a.setAttribute("href", "/file?path=" + encodeURIComponent(h.replace(/#.*$/, "")));
      if (/^https?:/i.test(h) || /^\/file\?/.test(a.getAttribute("href"))) { a.target = "_blank"; a.rel = "noopener"; }
    });
    root.querySelectorAll("code").forEach(function (c) {
      if (c.closest("pre") || c.closest("a")) return;
      var t = c.textContent.trim(), href = null;
      if (HASH_RE.test(t)) href = "/commit/" + t;
      else if (PATH_RE.test(t) && t.indexOf("/") >= 0 || /\.(json|tex|md|py|wl|wls|nb|wb|txt|csv|hpp|cpp|pdf|log)$/.test(t)) href = "/file?path=" + encodeURIComponent(t.replace(/#.*$/, ""));
      if (href) { var a = document.createElement("a"); a.href = href; a.target = "_blank"; a.rel = "noopener"; c.parentNode.insertBefore(a, c); a.appendChild(c); }
    });
    // #123 -> chat message, note:12 or [[N12]] -> log entry
    var walker = document.createTreeWalker(root, NodeFilter.SHOW_TEXT, {
      acceptNode: function (nd) {
        return nd.parentNode.closest("a,code,pre,.katex,.katex-display,script,style") ? NodeFilter.FILTER_REJECT : NodeFilter.FILTER_ACCEPT;
      }});
    var nodes = [];
    while (walker.nextNode()) nodes.push(walker.currentNode);
    var RX = /(^|[^\w&\/])#(\d{2,6})\b|\bnote:(\d+)\b|\[\[N(\d+)\]\]/g;
    nodes.forEach(function (nd) {
      var s = nd.nodeValue, last = 0, m, frag = null;
      RX.lastIndex = 0;
      while ((m = RX.exec(s))) {
        frag = frag || document.createDocumentFragment();
        var pre = m[1] || "", start = m.index + pre.length;
        frag.appendChild(document.createTextNode(s.slice(last, start)));
        var a = document.createElement("a");
        if (m[2]) { a.href = "/chat?id=" + m[2]; a.textContent = "#" + m[2]; a.title = "chat message #" + m[2]; }
        else { var id = m[3] || m[4]; a.href = "/notes?id=" + id; a.textContent = "N" + id; a.title = "log entry N" + id; }
        frag.appendChild(a);
        last = m.index + m[0].length;
      }
      if (frag) { frag.appendChild(document.createTextNode(s.slice(last))); nd.parentNode.replaceChild(frag, nd); }
    });
  }

  function typeset(el) {
    if (window.renderMathInElement) {
      try {
        window.renderMathInElement(el, {delimiters: DELIMS, throwOnError: false, macros: Object.assign({}, MACROS),
                                        ignoredTags: ["script", "noscript", "style", "textarea", "pre", "code", "option"]});
      } catch (e) { /* leave the TeX visible */ }
    }
  }

  function renderMd(el) {
    if (el.dataset.done) return;
    var raw = el.querySelector("pre.raw");
    if (!raw || !window.marked || !window.DOMPurify) return;      // libraries missing: keep the raw text
    var p = protect(raw.textContent);
    var html = window.DOMPurify.sanitize(window.marked.parse(p.text, {gfm: true, breaks: false}));
    html = html.replace(/KXMATH(\d+)X/g, function (_, k) { return p.math[+k]; });
    var div = document.createElement("div");
    div.className = "rendered";
    div.innerHTML = html;
    typeset(div);
    linkify(div);
    raw.style.display = "none";
    el.appendChild(div);
    el.dataset.done = "1";
  }

  function renderVisible(root) {
    root.querySelectorAll(".md").forEach(function (el) {
      var d = el.closest("details");
      if (!d || d.open) renderMd(el);
    });
  }

  document.addEventListener("DOMContentLoaded", function () {
    document.querySelectorAll(".tex").forEach(function (el) { el.dataset.tex = "1"; typeset(el); });   // titles, summaries: math only
    renderVisible(document);
    document.addEventListener("toggle", function (e) {
      if (e.target.tagName === "DETAILS" && e.target.open) renderVisible(e.target);
    }, true);
    var st = document.getElementById("renderstate");
    if (st) st.textContent = (window.marked && window.DOMPurify ? "Markdown" : "raw text (Markdown library not loaded)")
      + " · " + (window.renderMathInElement ? "KaTeX" : "math as TeX source (KaTeX not loaded)");
  });
  function renderAll(root) {                                          // used by live updates and filter changes
    root.querySelectorAll(".tex").forEach(function (el) { if (!el.dataset.tex) { el.dataset.tex = "1"; typeset(el); } });
    renderVisible(root);
  }
  window.coordRender = {protect: protect, renderMd: renderMd, renderAll: renderAll};
})();
