const assert = require("node:assert/strict");
const fs = require("node:fs");
const vm = require("node:vm");
const { script, metadata, handles } = JSON.parse(fs.readFileSync(0, "utf8"));
let active;

class Element {
  constructor(attrs = {}) {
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
  contains(child) { return this.children.some(item => item === child || item.contains(child)); }
  getAttribute(name) { return this.attrs[name] ?? null; }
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
document.createElement = () => new Element();
document.querySelectorAll = () => [opener, measurement];
vm.runInNewContext(script, { document, window: {} });
document.listeners.click({ target: measurement });
assert.match(live.textContent, /state unavailable$/);
document.listeners.click({ target: opener });
function findText(element, text) {
  if (element.textContent === text) { return element; }
  return element.children.map(child => findText(child, text)).find(Boolean);
}
findText(body, measurement.getAttribute("data-df-ref")).listeners.click();
assert.match(live.textContent, /state stale$/);
assert.ok(findText(body, "9007199254740993"));
document.listeners.keydown({ key: "Escape" });
assert.equal(panel.hidden, true);
assert.equal(active, opener);
