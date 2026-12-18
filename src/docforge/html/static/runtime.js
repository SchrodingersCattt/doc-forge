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
  var SKIP = { upstream: true, gaps: true, panels: true, producer: true };
  var TYPES = { data: "Data", figure: "Figure", claim: "Claim", relation: "Relation" };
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
  function refButton(ref, label) {
    var button = make("button", label || ref, "df-ref-link");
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
  function describe(title, entry, detail) {
    detail.appendChild(make("h3", title));
    detail.appendChild(fields(entry, 0));
  }
  function records(ref) {
    var whole = withoutSelector(ref);
    return entriesFor(ref).concat(whole === ref ? [] : entriesFor(whole));
  }
  function first(entries, key) {
    for (var i = 0; i < entries.length; i++) {
      if (isObject(entries[i]) && own(entries[i], key) && entries[i][key] !== null) {
        return entries[i][key];
      }
    }
  }
  function titleFor(ref, entries, element) {
    var label = first(entries, "label");
    if (typeof label === "string" && label.trim()) { return label; }
    var kind = ref.split(":", 1)[0];
    if (kind === "figure" && element && element.querySelector) {
      var caption = element.querySelector("figcaption");
      if (caption && caption.textContent.trim()) { return caption.textContent.trim(); }
    }
    if (first(entries, "record")) { return "Plot data point"; }
    var id = withoutVersion(withoutSelector(ref)).split(":").slice(1).join(":");
    return (TYPES[kind] || "Evidence") + (id ? ": " + id.replace(/[-_]+/g, " ") : "");
  }
  function scalar(value) {
    return typeof value === "number" ? (Object.is(value, -0) ? "-0" : String(value)) :
      typeof value === "string" ? value : typeof value === "boolean" ? String(value) : "";
  }
  function summaryScalar(value) {
    var text = scalar(value);
    return /\bsha-?256\s*[:=]?\s*[a-f0-9]{64}\b/i.test(text) ? "" : text;
  }
  function quantity(entries) {
    var raw = first(entries, "value");
    var value = isObject(raw) ? raw.value : raw;
    var unit = scalar(isObject(raw) ? raw.unit : first(entries, "unit"));
    var uncertainty = scalar(isObject(raw) ? raw.uncertainty : first(entries, "uncertainty"));
    var text = summaryScalar(value);
    if (!text) { return ""; }
    return text + (uncertainty ? " ± " + uncertainty : "") + (unit ? " " + unit : "");
  }
  function summary(entries, element) {
    var display = scalar(first(entries, "display"));
    if (display) {
      var unit = scalar(first(entries, "display_unit"));
      return display + (unit ? " " + unit : "");
    }
    var datum = quantity(entries);
    if (datum) { return datum; }
    var record = first(entries, "record");
    var units = first(entries, "units") || {};
    if (isObject(record)) {
      return Object.keys(record).filter(function (field) {
        return field !== "key" && summaryScalar(record[field]);
      }).slice(0, 3).map(function (field) {
        return field.replace(/_/g, " ") + ": " + scalar(record[field]) +
          (typeof units[field] === "string" && units[field] ? " " + units[field] : "");
      }).join(" · ");
    }
    return summaryScalar(first(entries, "statement")) ||
      (element && element.classList.contains && element.classList.contains("df-data") ?
        summaryScalar(element.textContent || "").trim().slice(0, 120) : "");
  }
  function upstreamItems(entries) {
    var links = new Set();
    var gaps = [];
    entries.forEach(function (entry) {
      if (Array.isArray(entry.upstream)) { entry.upstream.forEach(function (item) { links.add(item); }); }
      if (Array.isArray(entry.gaps)) { gaps = gaps.concat(entry.gaps); }
    });
    return Array.from(links).concat(gaps);
  }
  function evidenceGraph(ref, entries) {
    const nodes = Object.create(null);
    const edges = [];
    for (const key of new Set([...Object.keys(resources), ...Object.keys(relations), ref])) {
      const rows = key === ref ? entries : records(key);
      nodes[key] = {kind:"entity", title:titleFor(key, rows)};
      let dest = key;
      const producer = first(rows, "producer");
      if (producer && producer.title) {
        dest = producer.id || "activity:" + key;
        nodes[dest] = { ...producer, kind:"activity", verification:{code:producer.code} };
        edges.push({source:dest, target:key});
      }
      for (const item of upstreamItems(rows)) {
        let source = item;
        if (typeof item !== "string" || !knownEntry(item)) {
          source = "gap:" + edges.length;
          nodes[source] = {gap:true, kind:"gap", title:STATES[item?.state] || "Evidence unavailable"};
        }
        edges.push({source, target:dest});
      }
    }
    const graph = {nodes, edges};
    const visit = key => {
      if (nodes[key]?.kind !== "activity") return show(key);
      clear(body);
      heading.textContent = "Operation";
      new window.ProvenanceInspector(body, graph, visit).inspect(key);
      heading.focus();
    };
    const inspector = new window.ProvenanceInspector(body, graph, visit);
    if (inspector.up.has(ref) || inspector.down.has(ref)) inspector.graph(ref, body);
  }
  function collapsible(title) {
    var detail = make("details");
    detail.appendChild(make("summary", title));
    body.appendChild(detail);
    return detail;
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
    select(element);
    heading.textContent = titleFor(ref, entries, element);
    var headline = summary((local ? [local] : []).concat(entries), element);
    if (headline) { body.appendChild(make("p", headline, "df-inspector-value")); }
    var badge = make("span", state === "current" ? "Current version" : STATES[state], "df-inspector-state");
    badge.setAttribute("data-state", state);
    body.appendChild(badge);
    if (!entries.length) {
      body.appendChild(make("p", "No inspection metadata was supplied for this reference."));
    }
    var panels = first(entries, "panels");
    if (Array.isArray(panels)) {
      var parts = make("ul");
      panels.forEach(function (part) {
        if (typeof part === "string" && knownEntry(part)) {
          parts.appendChild(make("li")).appendChild(refButton(part, titleFor(part, records(part))));
        }
      });
      if (parts.firstChild) { block("Figure panels", parts); }
    }
    var upstream = upstreamItems(entries);
    evidenceGraph(ref, entries);
    if (!upstream.length && entries.length && !(Array.isArray(panels) && panels.length)) {
      body.appendChild(make("p", "No upstream evidence recorded for this selection."));
    }
    if (meta.lineage_limited === true) {
      body.appendChild(make("p", "Lineage truncated: some upstream evidence is outside this preview."));
    }
    var same = handles().filter(function (other) {
      return other !== element && other.getAttribute("data-df-ref") === ref;
    });
    if (same.length) {
      var uses = make("ul");
      same.forEach(function (other) {
        var where = other.getAttribute("data-df-occurrence") || "(no occurrence id)";
        var text = (other.textContent || "").replace(/\s+/g, " ").trim().slice(0, 60);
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
      collapsible(element ? "Also used in this page" : "Used in this page").appendChild(uses);
    }
    var detail = collapsible("Verification details");
    var pins = make("dl");
    row(pins, "Reference", make("span", ref));
    if (whole !== ref) { row(pins, "Selector", make("span", ref.slice(whole.length + 1))); }
    if (occurrence) { row(pins, "Occurrence", make("span", occurrence)); }
    detail.appendChild(pins);
    if (local) { describe("This occurrence", local, detail); }
    exact.forEach(function (entry) { describe("Recorded for this reference", entry, detail); });
    base.forEach(function (entry) { describe("Recorded for the whole resource", entry, detail); });
    panel.hidden = false;
    if (doc.body) { doc.body.classList.add("df-inspector-open"); }
    live.textContent = "Inspector: " + withoutVersion(ref) + ", state " + state;
    heading.focus();
  }
  function close() {
    panel.hidden = true;
    if (doc.body) { doc.body.classList.remove("df-inspector-open"); }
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
