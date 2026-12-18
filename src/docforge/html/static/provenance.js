/* Offline, embeddable inspector for docforge.provenance.v1 */
(function (host) {
  "use strict";
  function make(tag, text, cls) {
    const el = document.createElement(tag);
    if (text != null) el.textContent = String(text);
    if (cls) el.className = cls;
    return el;
  }
  function button(label, action, cls) {
    const b = make("button", label, cls);
    b.type = "button";
    b.addEventListener("click", action);
    return b;
  }
  function connect(group, reverse) {
    const ns = "http" + "://www.w3.org/2000/svg";
    const svg = document.createElementNS(ns, "svg");
    svg.setAttribute("viewBox", "0 0 100 28");
    svg.setAttribute("aria-hidden", "true");
    svg.setAttribute("class", "df-wire");
    const path = document.createElementNS(ns, "path");
    path.setAttribute("d", "M50 0V26 M44 20L50 26L56 20");
    if (reverse) path.setAttribute("transform", "rotate(180 50 14)");
    svg.appendChild(path);
    group.appendChild(svg);
  }
  class ProvenanceInspector {
    constructor(container, graph, navigate) {
      this.container = container;
      this.nodes = graph.nodes;
      this.navigate = navigate || (ref => this.inspect(ref));
      this.up = new Map();
      this.down = new Map();
      for (const {source, target} of graph.edges) {
        if (!this.up.has(target)) this.up.set(target, new Set());
        if (!this.down.has(source)) this.down.set(source, new Set());
        this.up.get(target).add(source);
        this.down.get(source).add(target);
      }
    }
    draw(ref, target, downstream = false) {
      const relations = downstream ? this.down : this.up;
      const view = make("div", null, "df-graph");
      const row = (keys, active, prefix=[]) => {
        const list = make("div", null, "df-tier");
        const show = start => {
          for (const key of keys.slice(start, start + 8)) {
            const n = this.nodes[key];
            const item = make("div", null, "df-node " + (active ? "df-origin " : "") +
              (n?.kind === "activity" ? "df-activity" : ""));
            const title = n?.title || "Unavailable evidence";
            item.appendChild(!active && n && !n.gap
              ? button(title, () => this.navigate(key,[...prefix,key],downstream), "df-edge") : make("strong", title));
            item.appendChild(make("small", n?.stage || ({occurrence:"In document",entity:"Data source"})[n?.kind] || n?.kind || "Unknown"));
            list.appendChild(item);
          }
          if (start + 8 < keys.length) {
            const more = button("Show " + (keys.length - start - 8) + " more links", () => {
              list.removeChild(more);
              show(start + 8);
            }, "df-more");
            list.appendChild(more);
          }
        };
        show(0);
        view.appendChild(list);
      };
      row([ref], true);
      let keys = [ref];
      const prefix=[];
      // Only extend a single unambiguous branch. A fork is explored by selection.
      const visited = new Set([ref]);
      for (let level = 0; level < 3; level++) {
        keys = Array.from(relations.get(keys[0]) || []).filter(k => !visited.has(k));
        if (!keys.length) break;
        connect(view, !downstream);
        row(keys, false, prefix.slice());
        prefix.push(keys[0]);
        if (keys.length !== 1) break;
        visited.add(keys[0]);
      }
      target.appendChild(view);
    }
    graph(ref, target, direction) {
      const canvas=make("div");
      const actions=target.appendChild(make("div",null,"df-directions"));
      const counts=[this.up.get(ref)?.size || 0,this.down.get(ref)?.size || 0];
      const tabs=[];
      const redraw=down=>{
        canvas.replaceChildren();
        tabs.forEach((b,i)=>b.setAttribute("aria-pressed",String(i===Number(down))));
        this.onDirection?.(down);
        this.draw(ref,canvas,down);
      };
      for (const [i,name] of ["Upstream evidence","Downstream uses"].entries()){
        const tab=button(name+" · "+counts[i],()=>redraw(Boolean(i)));
        tab.disabled=!counts[i];
        tabs.push(tab);actions.appendChild(tab);
      }
      target.appendChild(canvas);
      redraw(!counts[0] || (Boolean(direction) && !!counts[1]));
    }
    inspect(ref,direction) {
      const n = this.nodes[ref];
      if (!n) throw new Error("Unknown evidence node");
      const box = this.container;
      while (box.firstChild) box.removeChild(box.firstChild);
      if (n.value != null) box.appendChild(make("p", String(n.value) + (n.unit ? " " + n.unit : ""), "df-reading"));
      box.appendChild(make("h3", n.title));
      if (n.summary) box.appendChild(make("p", n.summary));
      if (n.status) box.appendChild(make("small", n.status, "df-status"));
      if (this.up.has(ref) || this.down.has(ref)) this.graph(ref, box,direction);
      if (n.preview?.length) {
        const details = box.appendChild(make("details"));
        details.appendChild(make("summary", "Source preview"));
        const table = details.appendChild(make("table"));
        n.preview.forEach((cells, i) => {
          const tr = table.appendChild(make("tr"));
          cells.forEach(cell => tr.appendChild(make(i ? "td" : "th", cell)));
        });
      }
      const details = box.appendChild(make("details", null, "df-verification"));
      details.appendChild(make("summary", "Verification details"));
      details.appendChild(make("pre", JSON.stringify({reference:ref, ...n.verification}, null, 2)));
    }
  }
  host.ProvenanceInspector = ProvenanceInspector;
})(window);
