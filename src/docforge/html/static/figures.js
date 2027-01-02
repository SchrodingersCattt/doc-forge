/* Independent native panels. A renderer owns its view, never the inspector. */
(function (host) {
  "use strict";
  const colors = ["#166c8b","#bd4f28","#378062","#804f91","#c78919","#3e5397","#994669"];
  function el(tag, text, cls) {
    const e = document.createElement(tag);
    if (text != null) e.textContent = text;
    if (cls) e.className = cls;
    return e;
  }
  function svg(parent, tag, attrs, text) {
    const e = document.createElementNS("http://www.w3.org/2000/svg",tag);
    for (const [key, val] of Object.entries(attrs)) e.setAttribute(key,val);
    if (text != null) e.textContent = text;
    parent.appendChild(e);
    return e;
  }
  function control(parent, name, fn) {
    const b = parent.appendChild(el("button",name));
    b.type = "button";
    b.addEventListener("click",fn);
    return b;
  }
  function fmt(x) { return Number(x.toPrecision(5)); }
  function chart(box,p,select) {
    const traces = p.series;
    const points = traces.flatMap(t => t.points);
    const heat = p.kind === "heatmap";
    const span = k => {
      const v = points.map(d=>d[k]);
      const errors = points.map(d=>k==="y" ? Number(d.error || 0) : 0);
      let low = Math.min(...v.map((n,i)=>n-errors[i])), high = Math.max(...v.map((n,i)=>n+errors[i]));
      if (k==="y" && p.kind==="bar") { low=Math.min(low,0); high=Math.max(high,0); }
      const n = new Set(v).size;
      const pad = (high-low || Math.abs(high) || 1) * (heat || (p.kind==="bar" && k==="x") ? .5/Math.max(n-1,1) : .055);
      return [low-pad,high+pad];
    };
    const [xl,xh]=span("x"),[yl,yh]=span("y");
    const X=x=>86+500*(x-xl)/(xh-xl), Y=y=>268-242*(y-yl)/(yh-yl);
    const plot = svg(box,"svg",{viewBox:"-46 0 685 338",class:"wb-plot","aria-label":p.title,role:"group"});
    const text=(x,y,label,attrs={})=>svg(plot,"text",{x,y,"text-anchor":"middle",...attrs},label);
    for (let i=0;i<=4;i++) {
      const x=86+125*i,y=268-60.5*i;
      svg(plot,"path",{d:"M86 "+y+"H586",stroke:"#dae3e8"});
      text(x,292,fmt(xl+(xh-xl)*i/4));
      text(75,y+5,fmt(yl+(yh-yl)*i/4),{"text-anchor":"end"});
    }
    svg(plot,"path",{d:"M86 26V268H586",stroke:"#627383",fill:"none"});
    text(336,323,p.xLabel);
    text(0,0,p.yLabel,{transform:"translate(-23 147) rotate(-90)"});
    const legend=box.appendChild(el("div",null,"wb-legend"));
    const hover=box.appendChild(el("output","Choose a point · arrow keys move along a series","wb-tip"));
    const dx=500/new Set(points.map(d=>d.x)).size,dy=242/new Set(points.map(d=>d.y)).size;
    const [zl,zh]=heat ? p.zRange || span("z") : [0,1];
    if (heat) legend.appendChild(el("span",p.zLabel+" · "+fmt(zl)+" (light) – "+fmt(zh)+" (dark)"));
    traces.forEach((t,i)=>{
      const color=colors[i%colors.length], kind=t.kind || p.kind;
      const g=svg(plot,"g",{fill:color,"aria-label":t.name});
      const key=control(legend,t.name,()=>{const hide=g.getAttribute("display")!=="none";
        g.setAttribute("display",hide?"none":"inline"); key.setAttribute("aria-pressed",String(!hide));});
      key.setAttribute("aria-pressed","true");
      key.style.borderLeft="5px solid "+color;
      if (kind==="line") svg(g,"polyline",{points:t.points.map(d=>[X(d.x),Y(d.y)].join(",")).join(" "),fill:"none",stroke:color,"stroke-width":2});
      const marks=[];
      t.points.forEach((d,j)=>{
        const x=X(d.x),y=Y(d.y);
        if (d.error) svg(g,"path",{stroke:color,d:"M"+x+" "+Y(d.y-d.error)+"V"+Y(d.y+d.error)});
        let mark;
        if (heat) {
          const f=Math.min(1,Math.max(0,(d.z-zl)/(zh-zl || 1)));
          mark=svg(g,"rect",{x:x-dx/2,y:y-dy/2,width:dx+.25,height:dy+.25,fill:"hsl("+(50-32*f)+" 85% "+(91-65*f)+"%)"});
        } else if (kind==="bar") {
          const w=dx*.75/traces.length;
          mark=svg(g,"rect",{x:x-dx*.375+i*w,y:Math.min(Y(0),y),width:w,height:Math.max(1,Math.abs(y-Y(0)))});
        } else mark=svg(g,"circle",{cx:x,cy:y,r:t.points.length>90?2.35:4.8});
        marks.push(mark);
        const label=[t.name,d.label,fmt(d.x)+", "+fmt(d.y),d.z==null?null:fmt(d.z),d.error?"±"+fmt(d.error):null].filter(Boolean).join(" · ");
        mark.setAttribute("class","wb-mark");
        mark.setAttribute("tabindex",j===0?"0":"-1");
        mark.setAttribute("role","button");
        mark.setAttribute("aria-label",label);
        const choose=()=>select(d.selector,d.resource || p.resource,label,d);
        mark.addEventListener("click",choose);
        for (const e of ["focus","pointerenter"]) mark.addEventListener(e,()=>{hover.textContent=label;});
        mark.addEventListener("keydown",event=>{
          if (["Enter"," "].includes(event.key)) { event.preventDefault();choose(); }
          if (["ArrowRight","ArrowLeft"].includes(event.key)) {
            event.preventDefault();
            marks[j+(event.key==="ArrowRight"?1:-1)]?.focus();
          }
        });
      });
    });
  }
  function mount(box,figure,p) {
    const select=(selector,resource=p.resource,label=p.title,record=null)=>
      box.dispatchEvent(new CustomEvent("resource.select",{bubbles:true,detail:{
        type:"resource.select",figure,panel:p.id,resource,selector,label,record,origin:p.ref,
        axes:[p.xLabel,p.yLabel,p.zLabel].filter(Boolean)
      }}));
    const head=box.appendChild(el("div",null,"wb-head"));
    control(head,"("+p.id+")  "+p.title,()=>select(p.selector,p.ref));
    let viewer;
    if (p.kind==="scene") {
      const canvas=box.appendChild(el("div",null,"wb-scene"));
      viewer=host.DocForgeScene.mount(canvas,p.scene,(selector,record)=>select([p.selector,selector].join("/"),p.resource,record?.element+" · "+p.title,record));
    } else if (p.kind==="image") {
      const img=box.appendChild(el("img"));
      img.src=p.image; img.alt=p.title;
      img.addEventListener("click",()=>select(p.selector));
      control(head,"Zoom",()=>box.classList.toggle("wb-zoom"));
    } else chart(box,p,select);
    if (p.note) box.appendChild(el("p",p.note,"wb-note"));
    return {dispose(){viewer?.dispose();box.replaceChildren();}};
  }
  host.DocForgeFigure={mount};
})(window);
