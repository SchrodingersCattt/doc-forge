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
  const roles={occurrence:"In document",entity:"Data",activity:"Processing step"};
  const captions={used:"input to",generated:"produces",identified:"select row",record:"contains",
    implements:"defines",reads:"read by",resolves:"resolves to",pins:"pins revision",listed:"listed in",
    "same bytes":"same file digest","archived association":"archived with","inventory":"listed for"};
  function addReferences(box,node){
    for(const link of node.links || []){
      let url;
      try {url=new URL(link.url);} catch {continue;}
      if(url.protocol!=="https:" || url.username || url.password)continue;
      const a=make("a",link.label,"df-source-link");
      a.href=url.href;a.title=url.href;a.rel="noopener noreferrer";a.target="_blank";a.referrerPolicy="no-referrer";
      box.appendChild(a);
    }
  }
  function overview(box,steps){
    if(!steps?.length)return;
    const region=make("details",null,"df-flow");
    region.open=true;
    region.appendChild(make("summary","How this result was produced"));
    const seq=make("ol");
    for(const step of steps){
      const li=make("li");
      li.appendChild(make("small",step.stage));
      li.appendChild(make("strong",step.title));
      if(step.detail)li.appendChild(make("span",step.detail));
      seq.appendChild(li);
    }
    region.appendChild(seq);box.appendChild(region);
  }
  class ProvenanceInspector {
    constructor(container, graph, navigate) {
      this.container = container;
      this.nodes = graph.nodes;
      this.navigate = navigate || (ref => this.inspect(ref));
      this.up = new Map();
      this.down = new Map();
      this.edgeLabels=new Map();
      for (const {source, target, relation} of graph.edges) {
        this.edgeLabels.set(JSON.stringify([source,target]),relation);
        if (!this.up.has(target)) this.up.set(target, new Set());
        if (!this.down.has(source)) this.down.set(source, new Set());
        this.up.get(target).add(source);
        this.down.get(source).add(target);
      }
    }
    draw(ref, target, downstream = false) {
      const relations = downstream ? this.down : this.up;
      const view = make("div", null, "df-graph");
      const levels=[{keys:[ref],active:true}];
      const seen=new Set([ref]), prefix=[];
      let current=ref;
      for(let i=0;i<4;i++){
        const keys=[...(relations.get(current)||[])].filter(k=>!seen.has(k));
        if(!keys.length)break;
        levels.push({keys,prefix:prefix.slice(),parent:current});
        if(keys.length!==1)break;
        current=keys[0];seen.add(current);prefix.push(current);
      }
      if(!downstream)levels.reverse();
      const row = ({keys, active, prefix=[],parent}) => {
        const list = make("div", null, "df-tier");
        const show = start => {
          for (const key of keys.slice(start, start + 8)) {
            const n = this.nodes[key];
            const item = make("div", null, "df-node " + (active ? "df-origin " : "") +
              (n?.kind === "activity" ? "df-activity" : ""));
            const title = n?.title || "Unavailable evidence";
            item.appendChild(make("small", (active?"Selected · ":"")+(n?.stage || roles[n?.kind] || n?.kind || "Unknown")));
            item.appendChild(!active && n && !n.gap
              ? button(title, () => this.navigate(key,[...prefix,key],downstream), "df-edge") : make("strong", title));
            if(n?.kind==="activity" && n.summary && !active) item.appendChild(make("div",n.summary,"df-method"));
            if(!active && keys.length>1){
              const edge=this.edgeLabels.get(JSON.stringify(downstream?[parent,key]:[key,parent]));
              if(edge)item.appendChild(make("div",captions[edge] || edge,"df-relation"));
            }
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
      levels.forEach((level,i)=>{
        if(i){
          const prev=levels[i-1];
          const single=prev.keys.length===1 && level.keys.length===1;
          const edge=single?this.edgeLabels.get(JSON.stringify([prev.keys[0],level.keys[0]])):null;
          const label=edge?(captions[edge] || edge):(single?"feeds":downstream?"used by":"inputs & references");
          view.appendChild(make("div","↓  "+label,"df-transition"));
        }
        row(level);
      });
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
      addReferences(box,n);
      overview(box,n.flow);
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
