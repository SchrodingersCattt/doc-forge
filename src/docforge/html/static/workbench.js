(function () {
  "use strict";
  const data = JSON.parse(document.getElementById("wb-data").textContent);
  const side = document.getElementById("df-inspector");
  const body = document.getElementById("df-inspector-body");
  const title = document.getElementById("df-inspector-title");
  const graph = data.compact ? window.DocForgeRecords : data.graph;
  const loaded=new Map();
  window.DocForgePanels=Object.create(null);
  function load(name) {
    if (!loaded.has(name)) loaded.set(name,new Promise((resolve,reject)=>{
      const el=document.createElement("script");
      el.src=data.prefix+"assets/"+name+".js";
      el.onload=resolve; el.onerror=()=>{loaded.delete(name);reject(new Error(name));};
      document.body.appendChild(el);
    }));
    return loaded.get(name);
  }
  async function prepare(key,i) {
    const desc=data.figures[key][i];
    if (desc.kind==="scene") {
      for (const name of ["crystal-core","atomaestro"]) await load(name);
    }
    if (desc.renderer==="echarts") await load("echarts.min");
    const name="panel-"+key+"-"+i;
    await load(name);
    const panel=window.DocForgePanels[name];
    if(panel.kind==="scene" && panel.scene.asset){
      const ref=panel.scene.asset;
      if(!/^structure-[0-9a-f]{64}$/.test(ref))throw Error("Unregistered structure");
      await load(ref);
      return {...panel,scene:window.DocForgePanels[ref]};
    }
    return panel;
  }
  let active, opener, viewer, originLabel;
  const trail=[];
  let position=-1, expanded=false;
  const inspector=new window.ProvenanceInspector(body,graph,(key,route,down)=>{
    trail.splice(position+1);
    for(const next of route || [key]){
      if(next!==trail[position]?.key){
        trail.push({key:next,via:down?"used by":"from"});
        position++;
      }
    }
    display(trail[position].key,false);
  });
  const nav=document.createElement("nav");
  nav.className="wb-journey";
  nav.setAttribute("aria-label","Evidence path");
  body.before(nav);
  function control(parent,label,action,cls=""){
    const b=document.createElement("button");
    b.type="button"; b.textContent=label; b.className=cls;
    b.addEventListener("click",action);
    parent.appendChild(b);
    return b;
  }
  function jump(index){
    position=index;
    display(trail[position].key,false);
  }
  function drawTrail(){
    nav.replaceChildren();
    const bar=document.createElement("div");
    bar.className="wb-journey-controls";
    nav.appendChild(bar);
    control(bar,"← Back",()=>jump(position-1)).disabled=position===0;
    control(bar,"Forward →",()=>jump(position+1)).disabled=position+1===trail.length;
    const label=document.createElement("span");
    label.textContent=position?position+(position===1?" step":" steps")+" from start":"Start";
    bar.appendChild(label);
    const origin=control(nav,originLabel,()=>{
      jump(0);
      active?.scrollIntoView({block:"center",behavior:"instant"});
    },"wb-origin-link");
    origin.title=originLabel;
    origin.setAttribute("aria-label","Return to "+originLabel);
    if(!position)origin.setAttribute("aria-current","step");
    if(position>3){
      control(nav,expanded?"Collapse path":"Show "+(position-2)+" earlier steps",()=>{
        expanded=!expanded;drawTrail();
      },"wb-path-more");
    }
    const route=document.createElement("ol");
    route.className="wb-route";
    nav.appendChild(route);
    for(let i=expanded||position<=3?1:position-1;i<=position;i++){
      const item=trail[i], node=graph.nodes[item.key];
      const line=document.createElement("li");
      const relation=document.createElement("span");
      relation.textContent=item.via;
      line.appendChild(relation);
      const link=control(line,node.title,()=>jump(i));
      link.title=node.title;
      if(i===position) link.setAttribute("aria-current","step");
      const peers=item.via==="from"?inspector.up:inspector.down;
      const choices=[...(peers.get(trail[i-1].key)||[])].filter(k=>graph.nodes[k]&&!graph.nodes[k].gap);
      if(choices.length>1){
        const choose=document.createElement("select");
        choose.className="wb-branches";
        choose.setAttribute("aria-label","Switch branch at step "+i);
        choose.title=choices.length+" alternatives from "+graph.nodes[trail[i-1].key].title;
        choose.add(new Option(choices.length+" paths","",true,true));
        for(const k of choices) choose.add(new Option((k===item.key?"✓ ":"")+graph.nodes[k].title,k));
        choose.addEventListener("change",()=>{
          if (!choose.value) return;
          if(choose.value===item.key){jump(i);return;}
          position=i-1;
          inspector.navigate(choose.value,[choose.value],item.via==="used by");
        });
        line.appendChild(choose);
      }
      route.appendChild(line);
    }
    route.scrollTop=route.scrollHeight;
  }
  function structureButton(node){
    if(!node.structure || !/^structure-[0-9a-f]{64}$/.test(node.structure.asset))return;
    const area=document.createElement("section");
    area.className="wb-structure-source";
    const message=document.createElement("p");
    const mount=document.createElement("div");
    mount.className="wb-scene";mount.hidden=true;
    const toggle=control(area,"View structure",async()=>{
      if(!mount.hidden){
        viewer?.dispose();viewer=null;mount.hidden=true;
        toggle.textContent="View structure";message.textContent="";return;
      }
      toggle.disabled=true;
      message.textContent="Preparing the selected structure…";
      try{
        for(const asset of ["crystal-core","atomaestro",node.structure.asset])await load(asset);
        if(!body.contains(area)||side.hidden)return;
        const payload=window.DocForgePanels[node.structure.asset];
        const info=payload.structure;
        mount.hidden=false;
        viewer=window.DocForgeScene.mount(mount,payload,(_,selected)=>{
          const site=info.sites[selected.index];
          if(!site)return;
          message.textContent=site.label+" · source index "+site.source+" · occupancy "+site.occupancy+
            " · symmetry #"+(site.symmetry+1)+" · image ["+site.image.join(", ")+"] · "+
            site.position.map(x=>x.toFixed(3)).join(", ")+" Å";
        });
        toggle.textContent="Hide structure";
        message.textContent=info.format+" · frame "+info.frame+" · "+info.sites.length+
          " displayed sites · "+info.bonds+" bonds. Select a site for its source identity.";
      }catch{
        message.textContent="View unavailable. Check the file digest, format and element mapping.";
        mount.hidden=true;
      }finally{toggle.disabled=false;}
    },"wb-view-structure");
    area.append(mount,message);
    message.setAttribute("aria-live","polite");
    const status=body.querySelector(".df-status") || body.querySelector("h3");
    status.after(area);
  }
  function display(key,push=true) {
    if (!Object.hasOwn(graph.nodes,key)) return;
    if(push){
      trail.length=0; trail.push({key}); position=0; expanded=false;
      const tag=active?.closest(".wb-table")?.id || active?.closest("[data-figure]")?.dataset.figure;
      const section=active?.closest("section")?.querySelector("h2,h3")?.textContent;
      const context=tag?(tag.startsWith("table-")?tag.replace("table-","Table "):"Figure "+tag):section || "Article";
      const suffix=active?.nextSibling?.textContent?.match(/^\s*(%|[a-zA-ZµÅ°]+)(?=[.,;\s)]|$)/);
      const unit=active?.classList.contains("wb-value") && suffix && /^(?:%|°C|K|[fpnum]?s|[µnm]?m|Å|eV|Hz|kJ|mol|Pa)$/.test(suffix[1]) ? " "+suffix[1]:"";
      originLabel=context+" · "+graph.nodes[key].title+unit;
    }
    viewer?.dispose();viewer=null;
    const state=trail[position];
    inspector.inspect(key,state.down);
    structureButton(graph.nodes[key]);
    drawTrail();
    side.hidden=false;
    title.textContent="Evidence inspector";
    document.body.classList.add("df-inspector-open");
    side.scrollTop=0;
    title.focus({preventScroll:true});
    window.dispatchEvent(new Event("resize"));
  }
  inspector.onDirection=down=>{trail[position].down=down;};
  inspector.onReferences=window.DocForgeSourceLinks;
  function close() {
    viewer?.dispose();viewer=null;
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

    let key=d.resource;
    if (d.origin && d.origin!==key) {
      const source=key;
      key="occurrence:selection";
      const point=d.record;
      graph.nodes[key]={kind:"occurrence",title:d.label,
        value:point ? [point.x,point.y,point.z].filter(x=>x!=null).map(x=>Number(x.toPrecision(7))).join(" · ") : undefined,
        unit:point?.unit,
        summary:[graph.nodes[d.origin].title,d.axes?.join(" / "),Array.isArray(d.selector)?d.selector.length+" contributing records":
          point?.element ? "Display index "+point.index : null].filter(Boolean).join(" · "),
        verification:d, status:graph.nodes[source].status,
        preview:point ? [[d.axes?.[0] || "x",d.axes?.[1] || "y",...(point.z==null?[]:["z"])],[point.x,point.y,...(point.z==null?[]:[point.z])]] : undefined};
      graph.nodes[key].flow=graph.nodes[d.origin]?.flow || graph.nodes[source]?.flow;
      const upstream=new Set([source]);
      for (const item of point?.contributors || []) {
        if (!Object.hasOwn(graph.nodes,item.resource)) continue;
        const id="record:"+JSON.stringify([item.resource,item.selector]);
        graph.nodes[id]={kind:"entity",title:item.label,status:graph.nodes[item.resource].status,
          verification:{selector:item.selector,source:item.resource}};
        inspector.up.set(id,new Set([item.resource]));
        upstream.add(id);
      }
      inspector.up.set(key,upstream);
      if (point && !point.element && graph.nodes[d.origin]) {
        inspector.up.get(key).add(d.origin);
      }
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
    if(img?.dataset.full) {

      const upgrade=()=>{img.src=img.dataset.full;};
      if(window.IntersectionObserver) {
        const o=new IntersectionObserver(entries=>{if(entries[0].isIntersecting){upgrade();o.disconnect();}});
        o.observe(img);
      } else upgrade();
    }
    let mounted=false;
    function show(interactive) {
      img.hidden=interactive;
      grid.hidden=!interactive;
      toggle.textContent=interactive?"Publication image":"Explore panels";
      toggle.setAttribute("aria-pressed",String(interactive));
      if (interactive && !mounted) {
        data.figures[key].forEach((desc,i)=>{
          const box=grid.appendChild(document.createElement("section"));
          box.className="wb-panel"; box.id="panel-"+key+"-"+desc.id;
          const mount=async()=>{
            try {
              const panel=data.compact?await prepare(key,i):desc;
              if (panel.kind==="image" && !panel.image) panel.image=img.dataset.full;
              box.textContent="";
              window.DocForgeFigure.mount(box,"figure:"+key,panel);
            } catch {
              box.textContent="Panel unavailable. Check the extracted assets folder.";
              img.hidden=false;
            }
          };
          if (data.compact && window.IntersectionObserver) {
            box.style.minHeight="340px";
            box.textContent="Loading panel…";
            const observer=new IntersectionObserver(entries=>{
              if(entries.some(e=>e.isIntersecting)){observer.disconnect();mount();}
            },{rootMargin:"240px"});
            observer.observe(box);
          } else mount();
        });
        mounted=true;
      }
      if (interactive) window.dispatchEvent(new Event("resize"));
    }
    toggle.addEventListener("click",()=>show(grid.hidden));
    if (data.standalone || (!fig.dataset.original && data.figures[key].some(p=>p.renderer==="echarts"))) show(true);
    if (fig.dataset.original && !data.standalone) toggle.textContent="Inspect data";
    fig.addEventListener("explore",()=>show(true));
  }
  for (const a of document.querySelectorAll('a[href*="#panel-"]')) {
    const hash=a.hash.slice(1), [,key,id]=hash.split("-");
    if (data.figures[key] && !data.figures[key].some(p=>p.id===id)) a.hash="figure-"+key;
  }
  function locate() {
    if (!location.hash.startsWith("#panel-")) return;
    const key=location.hash.split("-")[1];
    const fig=document.getElementById("figure-"+key)?.closest("figure");
    fig?.dispatchEvent(new Event("explore"));
    const wanted=document.getElementById(location.hash.slice(1)) ||
      Array.from(fig?.querySelectorAll(".wb-panel") || []).find(panel=>panel.id.startsWith(location.hash.slice(1)));
    (wanted || fig)?.scrollIntoView();
  }
  window.addEventListener("hashchange",locate);
  locate();
})();
