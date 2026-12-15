"""The stylesheet and the search script of the HTML archive (constants: no channel text).

Both are written inline, and the Content-Security-Policy of every page allows exactly these
texts by their SHA-256 hash (`markup.content_security_policy`): that works the same from
``file://`` in every browser, where `'self'` has no reliable meaning.
"""

from __future__ import annotations

STYLE = """
:root{color-scheme:light dark;--bg:#fff;--fg:#1f2328;--muted:#59636e;--line:#d1d9e0;--card:#f6f8fa;
--chip:#eaeef2;--accent:#0b5cad;--ok:#17733a;--warn:#8a5c00;--off:#5f6873;--spoiler:#b8c0c9;--mark:#fff1a8}
@media (prefers-color-scheme:dark){:root{--bg:#0f1216;--fg:#e6e9ed;--muted:#a4adb8;--line:#2b323b;
--card:#161b22;--chip:#222a33;--accent:#7ab6ff;--ok:#56d364;--warn:#e3b341;--off:#8f99a5;--spoiler:#4a535e;
--mark:#5c4a00}}
*{box-sizing:border-box}
html{-webkit-text-size-adjust:100%;text-size-adjust:100%}
body{margin:0;background:var(--bg);color:var(--fg);overflow-wrap:anywhere;
font:16px/1.55 system-ui,-apple-system,"Segoe UI",Roboto,"Noto Sans","Helvetica Neue",Arial,sans-serif}
a{color:var(--accent);text-underline-offset:.15em}
a:focus-visible,.spoiler:focus-visible,input:focus-visible,summary:focus-visible{
outline:2px solid var(--accent);outline-offset:2px;border-radius:2px}
.wrap{max-width:46rem;margin:0 auto;padding:0 1rem}
.skip{position:absolute;left:-9999px;top:0}
.skip:focus{left:.5rem;top:.5rem;z-index:3;background:var(--bg);padding:.3rem .6rem;
border:1px solid var(--line)}
header.site{border-bottom:1px solid var(--line);background:var(--card)}
header.site .wrap{display:flex;flex-wrap:wrap;align-items:baseline;gap:.25rem 1.25rem;padding-top:.6rem;
padding-bottom:.6rem}
header.site .home{font-weight:600;color:var(--fg);text-decoration:none}
nav.site ul{display:flex;flex-wrap:wrap;gap:.2rem 1rem;list-style:none;margin:0;padding:0;font-size:.95rem}
nav.site [aria-current]{color:var(--fg);font-weight:600;text-decoration:none}
main{padding-bottom:2rem}
h1{font-size:1.65rem;line-height:1.25;margin:1.2rem 0 .3rem}
h2{font-size:1.2rem;margin:1.6rem 0 .5rem}
h3{font-size:1.05rem;margin:1.2rem 0 .4rem}
.lead{color:var(--muted);margin:.2rem 0 1rem}
h2.day{position:sticky;top:0;z-index:1;margin:1.2rem 0 .4rem;padding:.3rem 0;text-align:center;
font-size:.85rem;
font-weight:600;color:var(--muted);background:var(--bg)}
article.post{margin:.6rem 0;padding:.7rem 1rem .8rem;background:var(--card);border:1px solid var(--line);
border-radius:.6rem}
article.post:target,.files [id]:target,li:target{outline:2px solid var(--accent);outline-offset:2px}
.meta{display:flex;flex-wrap:wrap;align-items:baseline;gap:.15rem .7rem;font-size:.85rem;color:var(--muted)}
.meta a{color:inherit}
.meta .when{font-weight:600;color:var(--fg);text-decoration:none}
.badge{display:inline-block;padding:0 .45em;border-radius:1em;background:var(--chip);color:var(--fg);
font-size:.78rem}
.fwd,.reply,.svc{margin:.35rem 0 0;font-size:.9rem;color:var(--muted)}
.reply{border-left:3px solid var(--line);padding-left:.6rem}
.text{white-space:pre-wrap;margin:.45rem 0 0}
blockquote{margin:.3rem 0;padding:.15rem .75rem;border-left:3px solid var(--accent);background:var(--chip);
border-radius:0 .3rem .3rem 0}
code,pre{font-family:ui-monospace,SFMono-Regular,Consolas,"Liberation Mono",Menlo,monospace;font-size:.9em}
code{background:var(--chip);padding:0 .25em;border-radius:.25em}
pre{white-space:pre-wrap;background:var(--chip);padding:.5rem .7rem;border-radius:.35rem;margin:.3rem 0}
pre code{background:none;padding:0}
.spoiler{background:var(--spoiler);border-radius:.25em;cursor:pointer}
.spoiler,.spoiler *{color:transparent}
.spoiler:hover,.spoiler:focus{background:var(--chip)}
.spoiler:hover,.spoiler:hover *,.spoiler:focus,.spoiler:focus *{color:inherit}
a.ext::after{content:"\\2197";display:inline-block;margin-left:.1em;font-size:.8em;text-decoration:none}
.real-target,.blocked{font-size:.85em;color:var(--muted)}
.files{display:grid;gap:.6rem;margin-top:.6rem}
.files.grid{grid-template-columns:repeat(auto-fill,minmax(13rem,1fr))}
figure{margin:0}
img,video{display:block;height:auto;max-height:78vh;object-fit:contain;background:var(--chip);
border-radius:.4rem}
img{max-width:100%}
video{width:100%;aspect-ratio:16/9}
video.round{max-width:18rem;aspect-ratio:1}
audio{display:block;width:100%}
figcaption,.file{display:flex;flex-wrap:wrap;align-items:baseline;gap:.1rem .6rem;font-size:.88rem;
margin-top:.25rem}
.file.card{padding:.45rem .6rem;border:1px solid var(--line);border-radius:.45rem;background:var(--bg)}
.name{font-weight:600}
.type{padding:0 .4em;border-radius:.3em;background:var(--chip);color:var(--fg);font-size:.72rem;
font-weight:600;
letter-spacing:.03em}
.size,.where,.dur,.count,.note,.local{color:var(--muted)}
.local{flex-basis:100%;font-size:.85rem}.local code{user-select:all}
.where{font-size:.85rem}
.st{white-space:nowrap;font-size:.85rem}
.st::before{content:"";display:inline-block;width:.55em;height:.55em;margin-right:.35em;border-radius:50%;
background:currentColor}
.st.done{color:var(--ok)}.st.drive{color:var(--accent)}.st.partial{color:var(--warn)}.st.off{color:var(--off)}
.off .name{font-weight:400;color:var(--muted)}
.buttons{display:flex;flex-wrap:wrap;gap:.4rem;margin-top:.6rem}
.button{display:inline-block;padding:.2rem .65rem;border:1px solid var(--line);border-radius:.4rem;
background:var(--bg);text-decoration:none;font-size:.9rem}
span.button{color:var(--muted)}
.pager{display:flex;flex-wrap:wrap;justify-content:space-between;gap:.4rem 1rem;margin:1rem 0;
font-size:.95rem}
.pager .up{text-align:center}
ol.rows,ul.rows{list-style:none;margin:.5rem 0;padding:0}
.rows li{display:flex;flex-wrap:wrap;gap:.1rem .7rem;padding:.45rem 0;border-bottom:1px solid var(--line)}
.rows time{color:var(--muted);font-size:.88rem;white-space:nowrap;margin-right:.5rem}
.rows a{text-decoration:none}.rows a time{text-decoration:underline}
.rows .snip{color:var(--fg)}.rows a:hover .snip,.rows a:focus .snip{text-decoration:underline}
.months{display:grid;grid-template-columns:repeat(auto-fill,minmax(8.5rem,1fr));gap:.15rem 1rem;
list-style:none;
margin:.3rem 0 .8rem;padding:0}
ul.tags{display:flex;flex-wrap:wrap;gap:.3rem .9rem;list-style:none;margin:.5rem 0;padding:0}
ul.tree,ul.tree ul{list-style:none;margin:0;padding:0}
ul.tree ul{padding-left:1.1rem;border-left:1px solid var(--line);margin-left:.3rem}
ul.tree li{margin:.15rem 0}
section.folder h2{font-size:1.05rem;margin:1.4rem 0 .3rem}
dl.facts{display:grid;grid-template-columns:max-content 1fr;gap:.2rem 1rem;margin:.8rem 0}
dl.facts dt{color:var(--muted)}dl.facts dd{margin:0}
.notice{margin:1rem 0;padding:.6rem .9rem;border-left:4px solid var(--accent);background:var(--card);
border-radius:0 .4rem .4rem 0}
input[type=search]{width:100%;font:inherit;padding:.55rem .75rem;border:1px solid var(--line);
border-radius:.5rem;
background:var(--bg);color:var(--fg)}
mark{background:var(--mark);color:inherit;border-radius:.15em}
footer.site{border-top:1px solid var(--line);color:var(--muted);font-size:.85rem;padding:1rem 0 2rem}
@media (max-width:32rem){body{font-size:15.5px}.wrap{padding:0 .6rem}article.post{padding:.6rem .7rem;
border-radius:.45rem}h1{font-size:1.4rem}}
@media print{body{background:#fff;color:#000;
font-size:11pt}header.site,.pager,.skip,.search,footer.site nav{
display:none}article.post{break-inside:avoid;background:none;border-color:#aaa}a{color:#000}
a.ext::after{content:" (" attr(href) ")";font-size:.8em}.spoiler,.spoiler *{color:inherit;background:none}
h2.day{position:static}video,audio{display:none}img{max-height:40vh}}
""".strip()

#: Search over the data block of `search.html`. It builds every element with the DOM (no
#: `innerHTML`), checks the page names it links to, and keeps the query in the address
#: (``#q=…``) so that going back to the page shows the same results. The posts come folded
#: (`tgdl.indexer.text.fold`, at build time); the query is folded with the block's table, one
#: lookup per character (`fold.search_table`), never with the browser's own rules.
SCRIPT = """
(function () {
  "use strict";
  var LIMIT = 200;
  var PAGE = /^[A-Za-z0-9][A-Za-z0-9._-]*\\.html$/;
  var data = JSON.parse(document.getElementById("search-data").textContent);
  var pages = data.pages, posts = data.posts, table = data.fold || {};
  var input = document.getElementById("q");
  var list = document.getElementById("results");
  var status = document.getElementById("status");
  var timer = 0;
  function has(o, k) { return Object.prototype.hasOwnProperty.call(o, k); }
  function foldText(s) {
    var out = "";
    for (var i = 0; i < s.length; ) {
      var ch = String.fromCodePoint(s.codePointAt(i));
      out += has(table, ch) ? table[ch] : ch;
      i += ch.length;
    }
    return out;
  }
  function excerpt(text, ftext, word) {
    text = text.replace(/\\s+/g, " ");
    var at = Math.max(0, ftext.replace(/\\s+/g, " ").indexOf(word));
    var start = Math.max(0, Math.floor(at * text.length / Math.max(1, ftext.length)) - 60);
    var end = Math.min(text.length, start + 220);
    return (start > 0 ? "\\u2026" : "") + text.slice(start, end) + (end < text.length ? "\\u2026" : "");
  }
  function marked(text, words) {
    var frag = document.createDocumentFragment();
    var f = "", from = [], to = [], i, k;
    for (i = 0; i < text.length; ) {
      var ch = String.fromCodePoint(text.codePointAt(i)), c = foldText(ch);
      for (k = 0; k < c.length; k++) { from.push(i); to.push(i + ch.length); }
      f += c;
      i += ch.length;
    }
    var spans = [];
    words.forEach(function (w) {
      var at = f.indexOf(w);
      while (at >= 0) { spans.push([from[at], to[at + w.length - 1]]); at = f.indexOf(w, at + w.length); }
    });
    spans.sort(function (a, b) { return a[0] - b[0]; });
    var pos = 0;
    spans.forEach(function (s) {
      if (s[0] < pos) { return; }
      frag.appendChild(document.createTextNode(text.slice(pos, s[0])));
      var m = document.createElement("mark");
      m.textContent = text.slice(s[0], s[1]);
      frag.appendChild(m);
      pos = s[1];
    });
    frag.appendChild(document.createTextNode(text.slice(pos)));
    return frag;
  }
  function row(p, ftext, words) {
    var page = pages[p[0]];
    if (typeof page !== "string" || !PAGE.test(page) || typeof p[1] !== "number") { return null; }
    var li = document.createElement("li");
    var a = document.createElement("a");
    a.href = page + "#m" + p[1];
    var t = document.createElement("time");
    t.textContent = p[2];
    a.appendChild(t);
    var s = document.createElement("span");
    s.className = "snip";
    s.dir = "auto";
    s.appendChild(marked(excerpt(p[3], ftext, words[0]), words));
    a.appendChild(s);
    li.appendChild(a);
    return li;
  }
  function run() {
    var words = foldText(input.value).split(" ").filter(function (w) { return w.length > 0; });
    list.textContent = "";
    try { location.replace("#q=" + encodeURIComponent(input.value)); } catch (e) { /* not kept */ }
    if (!words.length) { status.textContent = ""; return; }
    var found = 0;
    for (var i = posts.length - 1; i >= 0; i--) {
      var f = posts[i][4], all = true;
      for (var j = 0; j < words.length; j++) { if (f.indexOf(words[j]) < 0) { all = false; break; } }
      if (!all) { continue; }
      found++;
      if (found <= LIMIT) { var li = row(posts[i], f, words); if (li) { list.appendChild(li); } }
    }
    status.textContent = found === 0 ? "No post matches." :
      found === 1 ? "1 post, newest first." :
      found.toLocaleString("en-US") + " posts, newest first" +
      (found > LIMIT ? "; the first " + LIMIT + " are shown." : ".");
  }
  input.addEventListener("input", function () { clearTimeout(timer); timer = setTimeout(run, 150); });
  var m = /^#q=(.*)$/.exec(location.hash);
  if (m) { try { input.value = decodeURIComponent(m[1]); } catch (e) { input.value = ""; } run(); }
  document.getElementById("search-form").hidden = false;
})();
""".strip()
