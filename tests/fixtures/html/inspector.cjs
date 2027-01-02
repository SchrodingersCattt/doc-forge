const assert = require("node:assert/strict");
const fs = require("node:fs");
const vm = require("node:vm");
const { script, metadata, handles } = JSON.parse(fs.readFileSync(0, "utf8"));
let active;

class Element {
  constructor(attrs = {}, tag = "") {
    this.tag = tag;
    this.attrs = attrs;
    this.classList = new Set();
    this.classList.remove = this.classList.delete;
    this.children = [];
    this.listeners = {};
    this.textContent = "";
  }
  get firstChild() { return this.children[0]; }
  appendChild(child) { this.children.push(child); return child; }
  removeChild(child) { this.children.splice(this.children.indexOf(child), 1); }
  replaceChildren(...children) { this.children = children; }
  contains(child) { return this.children.some(item => item === child || item.contains(child)); }
  getAttribute(name) { return this.attrs[name] ?? null; }
  setAttribute(name, value) { this.attrs[name] = value; }
  closest(selector) { return selector === "[data-df-ref]" && this.attrs["data-df-ref"] ? this : null; }
  addEventListener(name, fn) { this.listeners[name] = fn; }
  focus() { active = this; }
}

const ids = Object.fromEntries(
  ["df-inspector", "df-inspector-body", "df-inspector-title", "df-inspector-close", "df-inspector-status", "df-metadata"]
    .map(id => [id, new Element()])
);
const body = ids["df-inspector-body"];
const panel = ids["df-inspector"];
const live = ids["df-inspector-status"];
Object.values(ids).slice(1, 4).forEach(element => panel.appendChild(element));
ids["df-metadata"].textContent = metadata;
const [opener, measurement] = handles.map(attrs => new Element(attrs));
const document = new Element();
document.getElementById = id => ids[id];
document.createElement = tag => new Element({}, tag);
document.createElementNS = (_, tag) => document.createElement(tag);
document.body = new Element();
document.querySelectorAll = () => [opener, measurement];
vm.runInNewContext(script, { document, window: {} });
document.listeners.click({ target: measurement });
assert.match(live.textContent, /state unavailable$/);
document.listeners.click({ target: opener });
function visibleText(element) {
  const children = element.tag === "details" && !element.open
    ? element.children.filter(child => child.tag === "summary") : element.children;
  return [element.textContent, ...children.map(visibleText)].join(" ");
}
assert.equal(ids["df-inspector-title"].textContent, "Derived measurement");
assert.match(visibleText(body), /12\.6 cm/);
assert.match(visibleText(body), /Upstream evidence.*Combine samples/);
findText(body, "Combine samples").listeners.click();
assert.match(visibleText(body), /Reduce the input series/);
assert.ok(body.children.some(el => el.tag === "details" && visibleText(el).includes("Verification details")));
document.listeners.click({target: opener});
assert.match(visibleText(body), /Primary sample/);
assert.ok(findText(body, "Primary sample"));
assert.doesNotMatch(visibleText(body), /sha256:|Pinned version|Occurrence/);
assert.ok(body.children.some(child => child.tag === "details" && child.children[0].textContent === "Verification details"));
assert.equal(document.body.classList.has("df-inspector-open"), true);
function findText(element, text) {
  if (element.textContent === text) { return element; }
  return element.children.map(child => findText(child, text)).find(Boolean);
}
assert.doesNotMatch(visibleText(body), /Observation 8/);
const more = findText(body, "Show 1 more links");
more.listeners.click();
assert.match(visibleText(body), /Observation 8/);
findText(body, "Observation 8").listeners.click();
assert.equal(ids["df-inspector-title"].textContent, "Observation 8");
document.listeners.click({ target: opener });
findText(body, "Primary sample").listeners.click();
findText(body, "Archive input").listeners.click();
assert.doesNotMatch(visibleText(body), /SHA-256|Local source/);
assert.ok(findText(body, "Local source | SHA-256 " + "b".repeat(64)));
document.listeners.click({ target: opener });
findText(body, "Primary sample").listeners.click();
assert.match(live.textContent, /state stale$/);
assert.ok(findText(body, "9007199254740993"));
assert.doesNotMatch(visibleText(body), /sha256:|9007199254740993/);
document.listeners.keydown({ key: "Escape" });
assert.equal(panel.hidden, true);
assert.equal(document.body.classList.has("df-inspector-open"), false);
assert.equal(active, opener);
