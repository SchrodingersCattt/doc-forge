"use strict";
// All repository text reaches the page through textContent or form values.
(() => {
  const main = document.getElementById("main");
  const status = document.getElementById("status");
  const alertBox = document.getElementById("error");
  const fragment = new URLSearchParams(location.hash.slice(1));
  let token = fragment.get("token");
  if (token) {
    sessionStorage.setItem("docforge-token", token);
    history.replaceState(null, "", "/");
  } else token = sessionStorage.getItem("docforge-token") || "";

  // A new private address opened in this tab changes only the fragment.
  addEventListener("hashchange", () => location.reload());

  function el(name, props = {}, ...children) {
    const node = document.createElement(name);
    for (const [key, value] of Object.entries(props)) {
      if (key === "onclick" || key === "onsubmit") node.addEventListener(key.slice(2), value);
      else if (key in node && typeof value !== "string") node[key] = value;
      else node.setAttribute(key, value);
    }
    for (const child of children.flat()) if (child != null) node.append(child instanceof Node ? child : String(child));
    return node;
  }
  async function api(path, body) {
    const options = { headers: { "X-Docforge-Token": token }, credentials: "omit" };
    if (body !== undefined) {
      options.method = "POST";
      options.headers["Content-Type"] = "application/json";
      options.body = JSON.stringify(body);
    }
    const response = await fetch("/api/" + path, options);
    const value = await response.json();
    if (!response.ok) throw Object.assign(new Error(value.error.message), { info: value.error });
    return value;
  }
  const query = (path, values) => path + "?" + new URLSearchParams(values);
  function showError(error) {
    status.textContent = "";
    const info = error.info || {};
    const parts = [el("strong", {}, info.code || "error"), ": " + error.message];
    if (info.current_text !== undefined) parts.push(el("div", { class: "versions" },
      el("section", {}, el("h3", {}, "Version on disk"), el("pre", {}, info.current_text)),
      el("section", {}, el("h3", {}, "Your version"), el("pre", {}, info.submitted_text))));
    else if (info.current_spec) parts.push(el("div", { class: "versions" },
      el("section", {}, el("h3", {}, "Version on disk"), json(info.current_spec)),
      el("section", {}, el("h3", {}, "Your version"), json(info.submitted_spec))));
    alertBox.replaceChildren(...parts);
  }
  async function act(label, work) {
    alertBox.replaceChildren();
    status.textContent = label + "…";
    try { await work(); status.textContent = label + ": done"; } catch (error) { showError(error); }
  }
  const button = (label, work) => el("button", { type: "button", onclick: () => act(label, work) }, label);
  const json = (value) => el("pre", { tabindex: "0" }, JSON.stringify(value, null, 2));
  const detail = (label, value) => el("details", {}, el("summary", {}, label), json(value));
  function table(caption, heads, rows) {
    return el("table", {}, el("caption", {}, caption), el("thead", {}, el("tr", {}, heads.map((h) => el("th", { scope: "col" }, h)))),
      el("tbody", {}, rows.map((row) => el("tr", {}, row.map((cell) => el("td", {}, cell ?? ""))))));
  }
  function field(label, input) { return el("label", {}, label + " ", input); }
  const input = (value, type = "text") => { const node = el("input", { type }); node.value = value ?? ""; if (type === "number") node.step = "any"; return node; };
  function frame(result, title) {
    const link = el("a", { href: result.view, download: result.filename }, "Download " + result.filename);
    const view = /^(text\/html|application\/pdf|image\/)/.test(result.media_type) ? el("iframe", { src: result.view, title }) : null;
    return el("section", {}, el("h3", {}, title), el("p", {}, result.digest), link, view);
  }

  const surfaces = {
    async documents() {
      const { documents } = await api("documents");
      const area = el("section", { "aria-label": "Source" });
      main.append(table("Targets", ["Target", "Outputs", "Depends on", "Sources"], documents.map((item) => [
        item.id, item.outputs.join(", "), item.depends_on.join(", "),
        el("span", {}, item.sources.map((source) => button("Open " + source.path, () => openSource(area, source.path)))),
      ])), area);
    },
    async figures() {
      const { figures } = await api("figures");
      const area = el("section", { "aria-label": "Figure" });
      main.append(el("div", { class: "row" }, figures.map((item) => button("Open figure " + item.id, () => openFigure(area, item.id)))), area);
      if (!figures.length) main.append("No saved figure is declared.");
    },
    async data() {
      const report = await api("data");
      if (report.state !== "available") return main.append(report.message);
      const area = el("section", { "aria-label": "Datum" });
      const ref = input("");
      const inspect = async (text) => {
        const found = await api(query("data/inspect", { ref: text }));
        ref.value = text;
        area.replaceChildren(el("h3", {}, text), el("h4", {}, "Value"), json(found.datum), el("h4", {}, "Upstream trace"),
          json(found.trace), el("h4", {}, "Downstream impact"), json(found.impact),
          found.incomplete.length ? el("p", {}, "Incomplete: " + found.incomplete.join("; ")) : "");
      };
      main.append(table("Registered data", ["Artifact", "State", "Detail"], report.artifacts.map((item) => [
        button("Inspect data:" + item.id, () => inspect("data:" + item.id)), item.state, item.message])),
        el("div", { class: "row" }, field("Reference", ref), button("Inspect reference", () => inspect(ref.value))), area);
    },
    async audit() {
      const report = await api("audit");
      if (report.state !== "available") return main.append(report.message);
      main.append(el("p", {}, "Strict gate: " + report.gate.status), el("h3", {}, "Missing audit plan"), json(report.plan),
        detail("Every requirement", report.status), el("p", {}, "Checks run only from the command line: docforge obligations run."));
    },
    async claims() {
      const report = await api("claims");
      if (report.state !== "available") return main.append(report.message);
      const states = Object.fromEntries(report.claims.map((item) => [item.claim ?? item.id, item]));
      const reviewer = input(""), note = input("");
      const verdict = el("select", {}, ["accepted", "needs-revision", "rejected"].map((name) => el("option", { value: name }, name)));
      main.append(el("fieldset", {}, el("legend", {}, "Review"), field("Your name", reviewer), field("Verdict", verdict), field("Note", note)));
      for (const claim of report.graph.claims) main.append(el("section", {}, el("h3", {}, claim.id + " [" + claim.kind + "]"),
        el("p", {}, claim.statement), claim.scope ? el("p", {}, "Scope: " + claim.scope) : null,
        detail("Evidence and review state", states[claim.id] ?? claim),
        button("Record review of " + claim.id, async () => { await api("claims/review", { claim: claim.id, revision: report.revision,
          reviewer: reviewer.value, verdict: verdict.value, note: note.value }); await open("claims"); })));
      main.append(detail("Relations", report.graph.relations ?? []), el("h3", {}, "Checks"), json(report.check),
        report.incomplete.length ? el("p", {}, "Not checked: " + report.incomplete.join("; ")) : "");
    },
    async configs() { main.append(await configForm(false)); },
    async builds() {
      const area = el("section", { "aria-label": "Build result" });
      const show = async () => {
        const state = await api("builds");
        area.replaceChildren();
        const viewer = el("section", { "aria-label": "Preview" });
        if (state.last) area.append(el("h3", {}, "Last build: " + state.last.publication_status),
          el("p", {}, "Snapshot " + state.last.snapshot), el("p", {}, "Gate: " + state.last.gate.state +
            (state.last.previous_release_kept ? "; the previous release was kept" : "")),
          el("h4", {}, "Diagnostics"), json(state.last.diagnostics), detail("Losses and limitations", state.last.losses));
        if (state.release.state === "published") area.append(el("h3", {}, "Current release"),
          el("p", {}, "Snapshot " + state.release.snapshots.join(", ")),
          table("Artifacts", ["Artifact", "Size", "SHA-256", ""], state.release.artifacts.map((item) => [item.id, item.size, item.sha256,
            button("Open " + item.id, async () => viewer.replaceChildren(frame(await api("artifact", { id: item.id }), item.id)))])), viewer);
        else area.append(el("p", {}, "Nothing is published yet."));
      };
      main.append(button("Build everything", async () => { await api("builds/run", { request: {} }); await show(); }), area);
      await show();
    },
    async changes() { const value = await api("changes"); main.append(value.state === "available" ? json(value.changes) : "Unavailable: " + value.message); },
  };

  async function openSource(area, path) {
    const show = (source) => {
      const full = el("textarea", { class: "full", spellcheck: false });
      full.value = source.text.replace(/\r\n/g, "\n");
      const detach = el("input", { type: "checkbox" });
      const blocks = source.blocks.map((block) => {
        const text = el("textarea", { spellcheck: false });
        text.value = block.text;
        return el("section", {}, field("Block " + block.anchor + (block.unique ? "" : " (not unique: edit the whole file)"), text),
          block.unique ? button("Save block", async () => show(await api("source/patch", {
            path, anchor: block.anchor, block_digest: block.digest, text: text.value, allow_detach: detach.checked }))) : null);
      });
      area.replaceChildren(el("h3", {}, path), el("p", {}, source.digest),
        field("Allow removing anchors or data bindings", detach), ...blocks,
        el("details", {}, el("summary", {}, "Whole file"), field("Source text", full), button("Save file", async () =>
          show(await api("source/save", { path, base_digest: source.digest, text: full.value, allow_detach: detach.checked })))));
    };
    show(await api(query("source", { path })));
  }

  async function openFigure(area, id) {
    const figure = await api(query("figure", { id }));
    const inputs = {};
    for (const key of ["width_mm", "height_mm", "dpi", "columns"]) inputs[key] = input(figure.spec[key], "number");
    const panels = figure.spec.panels.map((panel) => ({ panel, title: input(panel.title),
      style: Object.fromEntries(Object.entries(panel.style ?? {}).map(([key, value]) => [key, input(value, key === "color" ? "color" : "number")])) }));
    const edited = () => ({ ...figure.spec, ...Object.fromEntries(Object.entries(inputs).map(([key, node]) => [key, Number(node.value)])),
      panels: panels.map(({ panel, title, style }) => ({ ...panel, title: title.value, ...(panel.style ? { style:
        Object.fromEntries(Object.entries(style).map(([key, node]) => [key, key === "color" ? node.value : Number(node.value)])) } : {}) })) });
    const view = el("section", { "aria-label": "Rendered figure" });
    const format = el("select", {}, ["html", "svg", "png", "pdf"].map((name) => el("option", { value: name }, name)));
    const render = async () => { const made = await api("figure/render", { id, format: format.value, spec: edited() });
      view.replaceChildren(frame(made, id + "." + made.format)); };
    area.replaceChildren(el("h3", {}, id), el("fieldset", {}, el("legend", {}, "Visual settings"),
      Object.entries(inputs).map(([key, node]) => field(key, node))),
      ...panels.map(({ panel, title, style }) => el("fieldset", {}, el("legend", {}, "Panel " + panel.id),
        field("title", title), Object.entries(style).map(([key, node]) => field(key, node)),
        el("p", {}, panel.dataset ? `${panel.dataset}: ${panel.x}, ${panel.y} (fixed)` : panel.kind))),
      el("div", { class: "row" }, field("Format", format), button("Preview and export", render), button("Save figure", async () => {
        await api("figure/save", { id, base_digest: figure.digest, spec: edited() }); await openFigure(area, id); })), view);
    await render();
  }

  async function configForm() {
    const config = await api("configs");
    const selected = config.targets.map((item) => ({ id: item.id, box: el("input", { type: "checkbox", value: item.id }) }));
    const profile = el("select", {}, el("option", { value: "" }, "none"), config.profiles.map((name) => el("option", { value: name }, name)));
    const strict = el("input", { type: "checkbox" });
    const controls = [];
    const forms = config.forms.map((form) => el("fieldset", {}, el("legend", {}, form.backend + " (" + form.format + ")"),
      form.fields.map((item) => {
        const control = item.type === "boolean" || item.type === "choice"
          ? el("select", {}, ["", ...(item.type === "boolean" ? ["true", "false"] : item.choices)].map((name) => el("option", { value: name }, name || "(declared value)")))
          : el("input", { type: ["number", "integer"].includes(item.type) ? "number" : "text", placeholder: "(declared value)" });
        if (item.type === "number") control.step = "any";
        control.disabled = !item.permitted;
        control.title = "Default: " + JSON.stringify(item.default);
        controls.push([item, control]);
        return field(item.name, control);
      })));
    const request = () => {
      const overrides = {};
      for (const [item, control] of controls) if (control.value !== "") overrides[item.name] =
        ["number", "integer"].includes(item.type) ? Number(control.value) : ["boolean", "json"].includes(item.type) ? JSON.parse(control.value) : control.value;
      return { targets: selected.filter((item) => item.box.checked).map((item) => item.id), profile: profile.value || null,
        overrides, strict: strict.checked };
    };
    const out = el("section", { "aria-label": "Resolved configuration" });
    return el("section", {}, el("fieldset", {}, el("legend", {}, "Targets (none selected builds all)"), selected.map((item) => field(item.id, item.box))),
      el("div", { class: "row" }, field("Profile", profile), field("Strict", strict)), forms,
      el("div", { class: "row" }, button("Check configuration", async () => { const found = await api("configs/check", { request: request() });
        out.replaceChildren(el("p", {}, "Snapshot " + found.snapshot), json(found.builds)); }),
      button("Build with this configuration", async () => { await api("builds/run", { request: request() }); await open("builds"); })), out);
  }

  async function open(name) {
    for (const item of document.querySelectorAll("#nav button")) item.toggleAttribute("aria-current", false);
    const current = document.querySelector(`#nav button[data-name="${name}"]`);
    if (current) current.setAttribute("aria-current", "page");
    main.replaceChildren(el("h2", {}, name[0].toUpperCase() + name.slice(1)));
    await surfaces[name]();
  }
  act("Open workspace", async () => {
    const overview = await api("overview");
    document.getElementById("project").textContent = overview.root;
    document.getElementById("nav").replaceChildren(...overview.surfaces.filter((name) => surfaces[name]).map((name) => el("li", {},
      el("button", { type: "button", "data-name": name, onclick: () => act("Open " + name, () => open(name)) }, name[0].toUpperCase() + name.slice(1)))));
    await open("documents");
  });
})();
