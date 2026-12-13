"""The style sheets and the inspector script that are inlined into every page.

They are Python string constants so that they ship in the wheel without
package data.  The page allows exactly these texts through its Content
Security Policy by SHA-256 hash, so nothing here may be edited in a generated
page without the browser refusing it.

``BASE_CSS`` carries what the contract relies on: the screen-reader-only
helper, the text markers for states that are not ``current``, and the layout
of the inspector panel.  ``THEME_CSS`` is the default look and is not part of
the contract; ``render_document(theme=...)`` replaces it.

``INSPECTOR_JS`` is plain ES2017 with no dependencies.  It reads the
``df-metadata`` element, builds every node with ``createElement`` and
``textContent``, and uses no ``innerHTML``, ``eval``, network request, cookie
or storage.
"""

from __future__ import annotations


BASE_CSS = """\
.df-sr-only{position:absolute;width:1px;height:1px;overflow:hidden;clip:rect(0 0 0 0);white-space:nowrap}
[data-df-ref]{cursor:pointer}
[data-df-ref]:focus{outline:2px solid;outline-offset:2px}
[data-df-ref][data-df-state="stale"]::after{content:" [stale]"}
[data-df-ref][data-df-state="unknown"]::after{content:" [unknown]"}
[data-df-ref][data-df-state="unavailable"]::after{content:" [unavailable]"}
svg [data-df-ref]:not([data-df-state="current"]){outline:1px dashed}
.df-invalid-handle::after{content:" [invalid reference]"}
.df-selected{outline:2px dotted;outline-offset:2px}
.df-align-left{text-align:left}
.df-align-center{text-align:center}
.df-align-right{text-align:right}
.df-inspector{position:fixed;top:0;right:0;bottom:0;width:26rem;max-width:100%;overflow:auto;box-sizing:border-box;padding:1rem;z-index:10}
.df-inspector[hidden]{display:none}
.df-inspector dl{display:grid;grid-template-columns:max-content 1fr;gap:.25rem .75rem;margin:0 0 1rem}
.df-inspector dt{font-weight:600}
.df-inspector dd{margin:0;overflow-wrap:anywhere}
.df-inspector ul{margin:0;padding-left:1.2rem}
.df-inspector button{font:inherit;cursor:pointer}
.df-ref-link{background:none;border:0;padding:0;text-decoration:underline;text-align:left;overflow-wrap:anywhere}
@media print{.df-inspector{display:none}}
"""

THEME_CSS = """\
:root{color-scheme:light dark;--df-fg:#1b1b1b;--df-bg:#fff;--df-muted:#5a5a5a;--df-line:#c8c8c8;--df-panel:#f5f5f5;--df-accent:#0b57a4}
@media (prefers-color-scheme:dark){:root{--df-fg:#e6e6e6;--df-bg:#161616;--df-muted:#a8a8a8;--df-line:#444;--df-panel:#222;--df-accent:#8ab8ff}}
body{margin:0;color:var(--df-fg);background:var(--df-bg);font:1rem/1.55 system-ui,sans-serif}
main{max-width:46rem;margin:0 auto;padding:1.5rem 1rem 4rem}
h1,h2,h3,h4,h5,h6{line-height:1.25}
a{color:var(--df-accent)}
pre{overflow:auto;padding:.75rem;background:var(--df-panel)}
code,.df-math{font-family:ui-monospace,monospace;font-size:.95em}
.df-math-set,.df-math math{font-family:Georgia,"Times New Roman",serif}
.df-math-display{display:block;margin:1rem 0;overflow:auto}
.df-math-note{display:block;color:var(--df-muted);font-family:system-ui,sans-serif;font-size:.85rem}
table{border-collapse:collapse;margin:1rem 0}
th,td{border:1px solid var(--df-line);padding:.3rem .6rem;vertical-align:top}
caption,figcaption,.df-caption,.df-table-note{color:var(--df-muted);font-size:.95em;text-align:left;padding:.3rem 0}
figure{margin:1.5rem 0}
figure img,figure svg{max-width:100%;height:auto}
blockquote{margin:1rem 0;padding-left:1rem;border-left:3px solid var(--df-line)}
.df-data,.df-claim,.df-relation{border-bottom:1px dotted var(--df-accent)}
[data-df-ref]::after{color:var(--df-muted);font-size:.85em}
.df-unrepresented,.df-missing,.df-unsafe-link,.df-invalid-handle{border:1px dashed var(--df-line)}
.df-summary,.df-page-footer{color:var(--df-muted);font-size:.9em}
.df-inspector{color:var(--df-fg);background:var(--df-panel);border-left:1px solid var(--df-line)}
.df-ref-link{color:var(--df-accent)}
"""

INSPECTOR_JS = """\
(function () {
  "use strict";
  var doc = document;
  var panel = doc.getElementById("df-inspector");
  var heading = doc.getElementById("df-inspector-title");
  var body = doc.getElementById("df-inspector-body");
  var live = doc.getElementById("df-inspector-status");
  var closeButton = doc.getElementById("df-inspector-close");
  var source = doc.getElementById("df-metadata");
  if (!panel || !heading || !body || !live || !closeButton || !source) { return; }

  var meta = null;
  try { meta = JSON.parse(source.textContent); } catch (error) { meta = null; }
  if (!isObject(meta)) { meta = {}; }
  var resources = section("resources");
  var relations = section("relations");
  var occurrences = section("occurrences");

  var STATES = {
    current: "current: the shown value matches the pinned version",
    stale: "stale: a newer version or changed upstream evidence exists",
    unknown: "unknown: freshness could not be determined",
    unavailable: "unavailable: the evidence needed to decide is missing"
  };
  var LABELS = {
    label: "Label", statement: "Statement", type: "Relation type", source: "Source", target: "Target",
    value: "Value", display: "Displayed as", unit: "Unit", uncertainty: "Uncertainty",
    version: "Data version", operation: "Producing operation", parameters: "Parameters",
    evidence: "Evidence level", scope: "Scope", assumptions: "Assumptions",
    evidence_refs: "Evidence", limitations: "Limitations", record: "Plot-data record",
    state: "State recorded here"
  };
  var ORDER = Object.keys(LABELS);
  var SKIP = { upstream: true, gaps: true };
  var opener = null;
  var selected = null;

  function own(object, key) { return Object.prototype.hasOwnProperty.call(object, key); }
  function isObject(value) { return value !== null && typeof value === "object" && !Array.isArray(value); }
  function section(name) { return own(meta, name) && isObject(meta[name]) ? meta[name] : {}; }
  function entriesFor(key) {
    return [resources, relations].filter(function (section) {
      return own(section, key) && isObject(section[key]);
    }).map(function (section) { return section[key]; });
  }
  function withoutSelector(ref) { var cut = ref.indexOf("#"); return cut < 0 ? ref : ref.slice(0, cut); }
  function knownEntry(ref) { return entriesFor(ref).length || entriesFor(withoutSelector(ref)).length; }
  function withoutVersion(ref) {
    var head = withoutSelector(ref);
    var at = head.indexOf("@");
    return (at < 0 ? head : head.slice(0, at)) + ref.slice(head.length);
  }
  function make(tag, text, className) {
    var node = doc.createElement(tag);
    if (text !== undefined) { node.textContent = text; }
    if (className) { node.className = className; }
    return node;
  }
  function clear(node) { while (node.firstChild) { node.removeChild(node.firstChild); } }
  function handles() {
    return Array.prototype.filter.call(doc.querySelectorAll("[data-df-ref]"), function (node) {
      return !panel.contains(node);
    });
  }
  function refButton(ref) {
    var button = make("button", ref, "df-ref-link");
    button.type = "button";
    button.addEventListener("click", function () { show(ref, null); });
    return button;
  }
  function render(value, depth) {
    if (value === null || value === undefined) { return make("span", "(none)"); }
    if (typeof value === "string") { return knownEntry(value) ? refButton(value) : make("span", value); }
    if (typeof value !== "object") { return make("span", Object.is(value, -0) ? "-0" : String(value)); }
    if (depth > 5) {
      return make("span", JSON.stringify(value, function (key, item) { return Object.is(item, -0) ? "-0" : item; }));
    }
    if (Array.isArray(value)) {
      if (!value.length) { return make("span", "(none)"); }
      var list = make("ul");
      value.forEach(function (item) { list.appendChild(make("li")).appendChild(render(item, depth + 1)); });
      return list;
    }
    return fields(value, depth + 1);
  }
  function row(list, label, node) {
    list.appendChild(make("dt", label));
    list.appendChild(make("dd")).appendChild(node);
  }
  function fields(entry, depth) {
    var list = make("dl");
    var keys = ORDER.filter(function (key) { return own(entry, key); });
    Object.keys(entry).sort().forEach(function (key) {
      if (keys.indexOf(key) < 0 && !(depth === 0 && own(SKIP, key))) { keys.push(key); }
    });
    keys.forEach(function (key) {
      row(list, depth === 0 && own(LABELS, key) ? LABELS[key] : key, render(entry[key], depth));
    });
    return list;
  }
  function block(title, node) {
    body.appendChild(make("h3", title));
    body.appendChild(node);
  }
  function describe(title, entry) {
    block(title, fields(entry, 0));
    var upstreamItems = Array.isArray(entry.upstream) ? entry.upstream.slice() : [];
    if (Array.isArray(entry.gaps)) { upstreamItems = upstreamItems.concat(entry.gaps); }
    if (Array.isArray(entry.upstream) || Array.isArray(entry.gaps)) {
      var list = make("ul");
      upstreamItems.forEach(function (item) {
        var line = list.appendChild(make("li"));
        if (typeof item === "string" && knownEntry(item)) { line.appendChild(refButton(item)); }
        else if (typeof item === "string") { line.appendChild(make("span", item + " (no metadata in this page)")); }
        else if (isObject(item)) {
          var state = typeof item.state === "string" && own(STATES, item.state) ? item.state : "unknown";
          var evidence = typeof item.evidence === "string" ? item.evidence : "";
          line.appendChild(make("span", STATES[state] + (evidence ? " (" + evidence + ")" : "")));
        } else { line.appendChild(make("span", "unavailable")); }
      });
      block("Upstream", upstreamItems.length ? list : make("p", "(none recorded)"));
    }
  }
  function select(element) {
    if (selected) { selected.classList.remove("df-selected"); }
    selected = element;
    if (selected) { selected.classList.add("df-selected"); }
  }
  function show(ref, element) {
    var whole = withoutSelector(ref);
    var exact = entriesFor(ref);
    var base = whole === ref ? [] : entriesFor(whole);
    var entries = exact.concat(base);
    var occurrence = element ? element.getAttribute("data-df-occurrence") : null;
    var local = occurrence && own(occurrences, occurrence) ? occurrences[occurrence] : null;
    var states = [element && element.getAttribute("data-df-state"), local && local.state]
      .concat(entries.map(function (entry) { return entry.state; }))
      .filter(function (state) { return typeof state === "string" && own(STATES, state); });
    var state = entries.length && states.length
      ? states.find(function (state) { return state !== "current"; }) || "current"
      : "unknown";
    clear(body);
    if (meta.lineage_limited === true) {
      body.appendChild(make("p", "Lineage truncated: the walk stopped at its node or depth limit, so upstream evidence may be incomplete."));
    }
    select(element);
    heading.textContent = withoutVersion(ref);
    var summary = make("dl");
    row(summary, "Reference", make("span", ref));
    if (whole !== ref) { row(summary, "Selector", make("span", ref.slice(whole.length + 1))); }
    if (whole.indexOf("@") >= 0) { row(summary, "Pinned version", make("span", whole.slice(whole.indexOf("@") + 1))); }
    row(summary, "State", make("span", STATES[state]));
    if (occurrence) { row(summary, "Occurrence", make("span", occurrence)); }
    body.appendChild(summary);
    if (occurrence && own(occurrences, occurrence) && isObject(occurrences[occurrence])) {
      block("This occurrence", fields(occurrences[occurrence], 0));
    }
    if (!entries.length) {
      body.appendChild(make("p", "No inspection metadata was supplied for this reference, so its state is unknown."));
    }
    exact.forEach(function (entry) { describe("Recorded for this reference", entry); });
    base.forEach(function (entry) { describe("Recorded for " + whole, entry); });
    var same = handles().filter(function (other) {
      return other !== element && other.getAttribute("data-df-ref") === ref;
    });
    if (same.length) {
      var uses = make("ul");
      same.forEach(function (other) {
        var where = other.getAttribute("data-df-occurrence") || "(no occurrence id)";
        var text = (other.textContent || "").replace(/\\s+/g, " ").trim().slice(0, 60);
        var label = where + (text ? ": " + text : "") + " [" + other.getAttribute("data-df-state") + "]";
        var button = make("button", label, "df-ref-link");
        button.type = "button";
        button.addEventListener("click", function () {
          opener = other;
          if (other.scrollIntoView) { other.scrollIntoView({ block: "center" }); }
          show(other.getAttribute("data-df-ref"), other);
        });
        uses.appendChild(make("li")).appendChild(button);
      });
      block(element ? "Also used in this page" : "Used in this page", uses);
    }
    panel.hidden = false;
    live.textContent = "Inspector: " + withoutVersion(ref) + ", state " + state;
    heading.focus();
  }
  function close() {
    panel.hidden = true;
    select(null);
    live.textContent = "Inspector closed";
    if (opener && opener.focus) { opener.focus(); }
    opener = null;
  }

  closeButton.addEventListener("click", close);
  doc.addEventListener("click", function (event) {
    var target = event.target;
    if (!target || !target.closest || panel.contains(target) || target.closest("a[href]")) { return; }
    var handle = target.closest("[data-df-ref]");
    var selection = window.getSelection ? window.getSelection() : null;
    if (!handle || (selection && !selection.isCollapsed)) { return; }
    opener = handle;
    show(handle.getAttribute("data-df-ref"), handle);
  });
  doc.addEventListener("keydown", function (event) {
    var target = event.target;
    if (event.key === "Escape") {
      if (!panel.hidden) { close(); }
      return;
    }
    if (event.key !== "Enter" && event.key !== " ") { return; }
    if (!target || !target.hasAttribute || !target.hasAttribute("data-df-ref") || panel.contains(target)) { return; }
    event.preventDefault();
    opener = target;
    show(target.getAttribute("data-df-ref"), target);
  });
})();
"""


__all__ = ["BASE_CSS", "INSPECTOR_JS", "THEME_CSS"]
