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
  function flow(box,p,select) {
    const elView=box.appendChild(el("div",null,"wb-echart"));
    const plot=host.echarts.init(elView);
    const points=p.series[0].points;
    const names=Array.from(new Set(points.flatMap(d=>[d.from,d.to])));
    const links=points.map((d,i)=>({source:d.from,target:d.to,value:d.y,index:i}));
    plot.setOption({animation:false,tooltip:{renderMode:"richText",confine:true},
      series:[{type:"sankey",left:8,right:8,top:10,bottom:10,nodeWidth:8,nodeGap:1,
        layoutIterations:4,draggable:false,emphasis:{focus:"adjacency"},
        data:names.map(name=>({name})),links,label:{show:false},
        lineStyle:{color:"source",opacity:0.6}}]});
    plot.on("click",e=>{if(e.dataType==="edge"){
      const d=points[e.data.index];
      select(d.selector,d.resource,d.label,d);
    }});
    const observer=new ResizeObserver(()=>{if(elView.clientWidth)plot.resize();});
    observer.observe(elView);
    return {dispose(){observer.disconnect();plot.dispose();}};
  }
  function comparison(box,p,select) {
    for (const s of p.series) {
      if (s.samples && !s.points) {
        s.points=s.samples.map(([x,y,row,low,high,end])=>({
          x,y,row,low,high,resource:s.resource,field:s.field,
          selector:"#row["+row+(end?":"+end:"")+"]/"+s.field
        }));
      }
    }
    const view=box.appendChild(el("div",null,"wb-echart"));
    const plot=host.echarts.init(view);
    const series=[], legend=[], byKey=new Map();
    const toolbar=box.appendChild(el("div",null,"wb-tools"));
    const picker=toolbar.appendChild(el("select"));
    picker.setAttribute("aria-label","Inspect series");
    const input=toolbar.appendChild(el("input"));
    input.type="number";input.min="1";input.value="1";
    input.setAttribute("aria-label","Sample number");
    const describe=(s,d)=>s.name+" · "+(d.label||d.selector)+" · "+d.x+", "+Number(d.y.toPrecision(6));
    function choose(i,j){
      const s=p.series[i], d=s?.points[j];
      if(!d)return;
      picker.value=String(i);
      input.max=s.points.length;
      input.value=j+1;
      select(d.selector,d.resource || p.resource,describe(s,d),d);
    }
    control(toolbar,"Inspect",()=>choose(+picker.value,input.valueAsNumber-1));
    picker.onchange=()=>{input.max=p.series[+picker.value].points.length;input.value=1;};
    const grid={left:52,right:p.secondLabel?52:18,top:68,bottom:80};
    const palette=["#4A90C4","#C97A50","#3DA882","#9867ae","#687e8e","#d09728","#339aa4","#9c434a","#777"];
    p.series.forEach((s,i)=>{
      const color=/^#[0-9a-f]{6}$/i.test(s.color)?s.color:palette[i%palette.length];
      const values=s.points;
      legend.push(s.name);
      picker.add(new Option(s.name,String(i)));
      const axis=s.axis===1?1:0;
      const transform=v=>p.symlog && axis===0 ? Math.sign(v)*(Math.abs(v)<=0.05?Math.abs(v)/0.09:0.05/0.09+Math.log10(Math.abs(v)/0.05)):v;
      if(values.every(d=>Number.isFinite(d.low)&&Number.isFinite(d.high))){
        series.push({type:"custom",name:s.name,silent:true,animation:false,yAxisIndex:axis,
          renderItem:(_,api)=>{
            const coords=values.map(d=>api.coord([d.x,transform(d.low)])).concat(values.slice().reverse().map(d=>api.coord([d.x,transform(d.high)])));
            return {type:"polygon",shape:{points:coords},style:{fill:color,opacity:0.18}};
          },data:[[values[0].x,values[0].y]],clip:true});
      }
      const idx=series.length;
      byKey.set(idx,i);
      series.push({name:s.name,type:s.markersOnly?"scatter":p.kind,yAxisIndex:axis,showAllSymbol:true,symbol:s.symbol==="rect"?"rect":"circle",
        symbolSize:s.symbol==="rect"?[1,10]:s.fitLine?1:values.length>500?2:values.length>100?3:values.length>20?4:6,clip:true,
        lineStyle:{color,width:1.8,type:s.dashed?"dashed":"solid"},
        itemStyle:{color},emphasis:{scale:2},
        data:values.map((d,j)=>({value:[d.x,transform(d.y)],index:j})),
        ...(p.reference&&i===0?{markLine:{symbol:"none",silent:true,lineStyle:{type:"dotted",color:"#888"},
          label:{show:false},data:[{yAxis:p.reference.value}]}}:{})});
      if(values.some(d=>Number.isFinite(d.error))){
        series.push({type:"custom",name:s.name,silent:true,clip:true,yAxisIndex:axis,
          data:values.filter(d=>Number.isFinite(d.error)).map(d=>[d.x,d.y,d.error]),
          renderItem:(_,api)=>{
            const [x,y]=api.coord([api.value(0),api.value(1)-api.value(2)]);
            const top=api.coord([api.value(0),api.value(1)+api.value(2)])[1];
            return {type:"polyline",shape:{points:[[x-3,y],[x+3,y],[x,y],[x,top],[x-3,top],[x+3,top]]},style:{stroke:"#333",fill:null}};
          }});
      }
    });
    picker.onchange();
    const axis={type:p.logY?"log":"value",name:p.yLabel,min:p.yMin,max:p.yMax,scale:true,
      ...(p.symlog?{axisLabel:{formatter:v=>(v<=0.05/0.09?v*0.09:0.05*Math.pow(10,v-0.05/0.09)).toPrecision(2)}}:{}),
      nameLocation:"middle",nameGap:38,splitLine:{show:false},axisLine:{show:true,onZero:false}};
    plot.setOption({animation:false,grid,series,legend:{data:legend,type:"scroll",top:3,textStyle:{fontSize:10}},
      tooltip:{trigger:"item",renderMode:"richText",confine:true,formatter:v=>{
        const s=p.series[byKey.get(v.seriesIndex)];
        return s?describe(s,s.points[v.data.index]):"";
      }},
      xAxis:{type:p.categories?"category":p.logX?"log":"value",data:p.categories,
        min:p.xMin,max:p.xMax,inverse:!!p.inverse,scale:true,name:p.xLabel,nameLocation:"middle",nameGap:30,
        splitLine:{show:false},axisLine:{onZero:false},axisLabel:{fontSize:10,hideOverlap:true}},
      yAxis:p.secondLabel?[axis,{...axis,name:p.secondLabel,min:p.secondMin,max:p.secondMax}]:axis,
      dataZoom:[{type:"slider",height:15,bottom:6,filterMode:"none"}]});
    plot.on("click",e=>{if(byKey.has(e.seriesIndex))choose(byKey.get(e.seriesIndex),e.data.index);});
    const observer=new ResizeObserver(()=>{if(view.clientWidth)plot.resize();});
    observer.observe(view);
    return {dispose(){observer.disconnect();plot.dispose();}};
  }
  function echartsPanel(box,p,select) {
    const toolbar=box.appendChild(el("div",null,"wb-tools"));
    const picker=toolbar.appendChild(el("select"));
    picker.setAttribute("aria-label","Data series");
    p.series.forEach((s,i)=>picker.add(new Option(s.name,String(i))));
    const canvas=box.appendChild(el("div",null,"wb-echart"));
    const chart=host.echarts.init(canvas,null,{renderer:"canvas"});
    const tip=box.appendChild(el("div",null,"wb-tip"));
    tip.setAttribute("aria-live","polite");
    const series=()=>p.series[Number(picker.value)];
    const numberLabel=toolbar.appendChild(el("label","Sample "));
    const field=numberLabel.appendChild(el("input"));
    field.type="number";field.min="1";field.value="1";
    field.setAttribute("aria-label","Sample number");
    const describe=d=>series().name+" · "+(d.label || d.selector)+" · "+d.x+", "+d.y;
    function choose(i) {
      const d=series().points[i];
      if (!d) return;
      field.value=String(i+1);
      tip.textContent=describe(d);
      select(d.selector,d.resource || p.resource,series().name+" · "+(d.label || d.selector),d);
    }
    control(toolbar,"Inspect sample",()=>choose(field.valueAsNumber-1));
    field.addEventListener("keydown",ev=>{if(ev.key==="Enter")choose(field.valueAsNumber-1);});
    function render(full=false) {
      const s=series(), data=s.points;
      field.max=String(data.length);
      field.value="1";
      tip.textContent=data.length.toLocaleString("en-US")+" samples · Click a point or enter its sample number.";
      const end=full?null:p.initialEnd;
      const reference=p.reference;
      chart.setOption({
        animation:false,color:[colors[Number(picker.value)%colors.length]],
        grid:{left:58,right:22,top:39,bottom:94},
        tooltip:{trigger:"item",renderMode:"richText",confine:true,
          formatter:item=>describe(data[item.data.index])},
        xAxis:{type:"value",name:p.xLabel,nameLocation:"middle",nameGap:29,scale:true,
          splitLine:{show:false},axisLine:{onZero:false}},
        yAxis:{type:"value",name:p.yLabel,scale:true,splitLine:{lineStyle:{color:"#e5e8eb"}}},
        dataZoom:[{type:"slider",filterMode:"filter",height:22,bottom:12,
          ...(end==null?{start:0,end:100}:{start:0,endValue:end})},
          {type:"inside",zoomOnMouseWheel:"ctrl",moveOnMouseMove:true}],
        series:[{type:p.kind,name:s.name,clip:true,showAllSymbol:true,symbol:"circle",
          symbolSize:full && data.length>100?4:9,lineStyle:{width:2},
          emphasis:{scale:1.5},data:data.map((d,i)=>({value:[d.x,d.y],index:i,
            ...(d.highlight?{itemStyle:{color:"#ae4228",borderWidth:1,borderColor:"#fff"},symbolSize:13}:{})})),
          ...(reference?{markLine:{silent:true,symbol:"none",
            lineStyle:{color:"#ac4329",type:"dashed"},label:{position:"insideEndTop",formatter:()=>reference.label},
            data:[{yAxis:reference.value}]}}:{})}]
      },true);
    }
    control(toolbar,"Full range",()=>render(true));
    control(toolbar,"Reset",()=>render());
    picker.addEventListener("change",()=>render());
    chart.on("click",event=>{if(event.componentType==="series")choose(event.data.index);});
    const observer=new ResizeObserver(()=>{if(canvas.clientWidth)chart.resize();});
    observer.observe(canvas);
    render();
    return {dispose(){observer.disconnect();chart.dispose();}};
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
      viewer=host.DocForgeScene.mount(canvas,{...p.scene,showCell:p.showCell},(selector,record)=>select([p.selector,selector].join("/"),p.siteResources?.[record.index] || p.resource,(p.siteLabels?.[record.index] || record.element)+" · "+p.title,record));
    } else if (p.kind==="image") {
      const img=box.appendChild(el("img"));
      img.src=p.image; img.alt=p.title;
      img.addEventListener("click",()=>select(p.selector));
      control(head,"Zoom",()=>box.classList.toggle("wb-zoom"));
    } else if (p.renderer === 'echarts') viewer=(p.kind==="sankey"?flow:p.compare?comparison:echartsPanel)(box,p,select);
    else chart(box,p,select);
    if (p.note) box.appendChild(el("p",p.note,"wb-note"));
    return {dispose(){viewer?.dispose();box.replaceChildren();}};
  }
  host.DocForgeFigure={mount};
})(window);
