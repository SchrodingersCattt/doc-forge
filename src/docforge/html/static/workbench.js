(function () {
  "use strict";
  const data = JSON.parse(document.getElementById("wb-data").textContent);
  const side = document.getElementById("df-inspector");
  const body = document.getElementById("df-inspector-body");
  const title = document.getElementById("df-inspector-title");
  const graph = data.graph;
  let active, opener;
  const stack = [];
  const inspector = new window.ProvenanceInspector(body,graph,key=>display(key));
  function display(key,push=true) {
    if (!Object.hasOwn(graph.nodes,key)) return;
    if (push && stack.at(-1)!==key) stack.push(key);
    inspector.inspect(key);
    if (stack.length>1) {
      const back=document.createElement("button");
      back.textContent="← Back to selection";
      back.addEventListener("click",()=>{stack.length=1;display(stack[0],false);});
      body.prepend(back);
    }
    side.hidden=false;
    title.textContent="Evidence inspector";
    document.body.classList.add("df-inspector-open");
    side.scrollTop=0;
    title.focus({preventScroll:true});
    window.dispatchEvent(new Event("resize"));
  }
  function close() {
    side.hidden=true;
    document.body.classList.remove("df-inspector-open");
    active?.classList.remove("wb-active");
    opener?.focus({preventScroll:true});
    window.dispatchEvent(new Event("resize"));
  }
  document.getElementById("df-inspector-close").addEventListener("click",close);
  document.addEventListener("resource.select",event=>{
    const d=event.detail;
    if (!Object.hasOwn(graph.nodes,d.resource)) return;
    opener=document.activeElement;
    active?.classList.remove("wb-active");
    active=event.target;
    active.classList.add("wb-active");
    stack.length=0;
    let key=d.resource;
    if (d.origin && d.origin!==key) {
      const source=key;
      key="occurrence:selection";
      const point=d.record;
      graph.nodes[key]={kind:"occurrence",title:d.label,
        value:point ? [point.x,point.y,point.z].filter(x=>x!=null).map(x=>Number(x.toPrecision(7))).join(" · ") : undefined,
        unit:point?.unit,
        summary:[graph.nodes[d.origin].title,d.axes?.join(" / "),Array.isArray(d.selector)?d.selector.length+" contributing records":
          point?.element ? "Site "+point.index : null].filter(Boolean).join(" · "),
        verification:d, status:graph.nodes[source].status,
        preview:point ? [["x","y",...(point.z==null?[]:["z"])],[point.x,point.y,...(point.z==null?[]:[point.z])]] : undefined};
      inspector.up.set(key,new Set([source]));
    }
    display(key);
    const rect=active.getBoundingClientRect();
    if (rect.bottom<80 || rect.top>window.innerHeight-30) active.scrollIntoView({block:"center"});
  });
  function choose(e) {
    const target=e.target.closest("[data-evidence]");
    if (!target || e.target.closest("a")) return;
    const resource=target.dataset.evidence;
    target.dispatchEvent(new CustomEvent("resource.select",{bubbles:true,detail:{type:"resource.select",resource,
      selector:graph.nodes[resource].verification?.selector}}));
  }
  document.addEventListener("click",choose);
  document.addEventListener("keydown",e=>{
    if (e.key==="Escape" && !side.hidden) close();
    if (["Enter"," "].includes(e.key) && e.target.matches('[role="button"][data-evidence]')) {
      e.preventDefault();choose(e);
    }
  });
  for (const fig of document.querySelectorAll("[data-figure]")) {
    const key=fig.dataset.figure;
    const grid=fig.querySelector(".wb-grid"), img=fig.querySelector(":scope > img");
    const toggle=fig.querySelector("[data-toggle]");
    let mounted=false;
    function show(interactive) {
      img.hidden=interactive;
      grid.hidden=!interactive;
      toggle.textContent=interactive?"Publication image":"Explore panels";
      toggle.setAttribute("aria-pressed",String(interactive));
      if (interactive && !mounted) {
        for (const panel of data.figures[key]) {
          const box=grid.appendChild(document.createElement("section"));
          box.className="wb-panel"; box.id="panel-"+key+"-"+panel.id;
          window.DocForgeFigure.mount(box,"figure:"+key,panel);
        }
        mounted=true;
      }
      if (interactive) window.dispatchEvent(new Event("resize"));
    }
    toggle.addEventListener("click",()=>show(grid.hidden));
    if (data.standalone) show(true);
    fig.addEventListener("explore",()=>show(true));
  }
  function locate() {
    if (!location.hash.startsWith("#panel-")) return;
    const key=location.hash.split("-")[1];
    const fig=document.getElementById("figure-"+key);
    fig?.dispatchEvent(new Event("explore"));
    const wanted=document.getElementById(location.hash.slice(1)) ||
      Array.from(fig?.querySelectorAll(".wb-panel") || []).find(panel=>panel.id.startsWith(location.hash.slice(1)));
    (wanted || fig)?.scrollIntoView();
  }
  window.addEventListener("hashchange",locate);
  locate();
})();
