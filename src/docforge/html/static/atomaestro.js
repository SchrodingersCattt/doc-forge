/* Read-only host for AtomAestro's pinned instanced WebGL geometry. */
(function(host){
  "use strict";
  const {basis,add,mul,sub,dot,vec,mesh,shaderProgram,upload,prepare}=host.DocForgeCrystal;
  const cohorts=new WeakMap();
  const point=(trace,i)=>[trace.x[i],trace.y[i],trace.z[i]];
  const key=p=>p.map(x=>x.toFixed(6)).join(",");
  function model(payload){
    const atoms=[], sites=[], bonds=[], positions=new Map();
    let cell=null;
    const traces=payload.figure.data;
    for(const trace of traces){
      if(payload.showCell!==false && trace.meta?.mv_role==="unit_cell")cell=[7,4,1].map(i=>point(trace,i));
      if(trace.meta?.mv_role!=="atom")continue;
      trace.customdata.forEach((row,i)=>{
        const position=point(trace,i), index=row[7];
        const color=trace.marker.color[i], opacity=trace.marker.opacity??1;
        positions.set(key(position),atoms.length);
        atoms.push([...position,color,row[3],row[2]]);
        sites.push({element:row[3],index,opacity,x:position[0],y:position[1],z:position[2],unit:"Å"});
      });
    }
    for(const t of traces){
      if(t.meta?.mv_role!=="bond")continue;
      for(let j=0;j<t.x.length;j+=3){
        const a=point(t,j), b=point(t,j+1);
        const i=positions.get(key(a)), k=positions.get(key(b));
        bonds.push({a,b,opacity:t.opacity??1,i,k});
      }
    }
    const camera=payload.camera;
    const initial=basis(sub(vec(camera.eye),vec(camera.center)),vec(camera.up));
    const bounds=atoms.map(a=>a.slice(0,3));
    if(cell)for(let i=0;i<8;i++)bounds.push(cell.reduce((s,v,j)=>i&(1<<j)?add(s,v):s,[0,0,0]));
    const range=axis=>{
      let lo=Infinity, hi=-Infinity;
      for(const p of bounds){
        const u=dot(axis,p);
        lo=Math.min(lo,u);hi=Math.max(hi,u);
      }
      return [(hi+lo)/2,hi-lo+1.1];
    };
    const size=initial.map(range);
    const center=initial.reduce((s,v,i)=>add(s,mul(v,size[i][0])),[0,0,0]);
    const radius=bounds.reduce((r,p)=>Math.max(r,Math.hypot(...sub(p,center))+0.55),1);
    return {atoms,sites,bonds,cell,camera,initial,center,radius,width:size[0][1],height:size[1][1]};
  }
  function gpu(canvas,m){
    const gl=canvas.getContext("webgl2",{antialias:true,alpha:false});
    if(!gl)throw Error("WebGL 2 unavailable");
    const program=shaderProgram(gl);
    gl.useProgram(program);gl.enable(gl.DEPTH_TEST);gl.clearColor(1,1,1,1);
    const shapes=[false,true].map(t=>{
      const data=mesh(t), index=gl.createBuffer();
      gl.bindBuffer(gl.ELEMENT_ARRAY_BUFFER,index);
      gl.bufferData(gl.ELEMENT_ARRAY_BUFFER,data.indices,gl.STATIC_DRAW);
      return {buffer:upload(gl,data.vertices),index,count:data.indices.length};
    });
    const uniform=name=>gl.getUniformLocation(program,name);
    const groups=new Map();
    function group(alpha){
      if(!groups.has(alpha))groups.set(alpha,{atoms:[],bonds:[],alpha});
      return groups.get(alpha);
    }
    m.atoms.forEach((a,i)=>group(m.sites[i].opacity).atoms.push(a));
    for(const {a,b,i,k,opacity} of m.bonds)group(opacity).bonds.push([...a,...b,i,k]);
    function batch(atoms,bonds,cell=null){
      return prepare(gl,shapes,{atoms,bonds,cell,box:!!cell,hydrogen:true,camera:m.camera});
    }
    const main=batch(m.atoms,groups.get(1)?.bonds.filter(b=>b[6]!=null&&b[7]!=null)||[],m.cell);
    const passes=[];
    for(const g of [...groups.values()].sort((a,b)=>b.alpha-a.alpha)){
      if(!g.alpha)continue;
      const balls=g.atoms.length===m.atoms.length?main:g.atoms.length?batch(g.atoms,[]):null;
      const links=g.bonds.filter(b=>g.alpha!==1 || b[6]==null || b[7]==null);
      let extra;
      if(links.length){
        const ends=[],pairs=[];
        for(const link of links){
          const i=ends.length;
          for(const j of [0,1])ends.push([...link.slice(3*j,3*j+3),m.atoms[link[6+j]]?.[3]||"#87939c","X"]);
          pairs.push([...link.slice(0,6),i,i+1]);
        }
        extra=batch(ends,pairs);
      }
      passes.push({alpha:g.alpha,balls,extra});
    }
    return {
      draw(view,scale,pan){
        const w=canvas.width,h=canvas.height;
        gl.viewport(0,0,w,h);gl.clear(gl.COLOR_BUFFER_BIT|gl.DEPTH_BUFFER_BIT);
        const [a,b,c]=view;
        gl.uniformMatrix3fv(uniform("view"),false,[a[0],b[0],c[0],a[1],b[1],c[1],a[2],b[2],c[2]]);
        gl.uniform3fv(uniform("center"),m.center);
        gl.uniform2f(uniform("scale"),2*scale/w,2*scale/h);
        gl.uniform2f(uniform("pan"),2*pan[0]/w,-2*pan[1]/h);
        gl.uniform1f(uniform("depth"),.8/m.radius);
        gl.uniform1f(uniform("perspective"),0);
        main.cell();
        for(const pass of passes){
          if(pass.alpha<1){
            gl.enable(gl.BLEND);gl.enable(gl.CULL_FACE);
            gl.blendColor(0,0,0,pass.alpha);
            gl.blendFunc(gl.CONSTANT_ALPHA,gl.ONE_MINUS_CONSTANT_ALPHA);
          }
          if(pass.alpha===1)for(const g of main.groups)g.sticks();
          if(pass.extra)for(const g of pass.extra.groups)g.sticks();
          if(pass.balls)for(const g of pass.balls.groups)g.balls();
        }
        gl.disable(gl.BLEND);gl.disable(gl.CULL_FACE);
      },
      release(){gl.getExtension("WEBGL_lose_context")?.loseContext();}
    };
  }
  function mount(container,payload,select){
    const m=model(payload);
    const parent=container.closest(".wb-grid")||container;
    if(!cohorts.has(parent))cohorts.set(parent,{members:new Set(),zoom:1});
    const group=cohorts.get(parent);
    const el=(tag,cls)=>{const n=document.createElement(tag);n.className=cls;return n;};
    const toolbar=el("div","df-gl-tools"), scaleText=el("output","df-gl-scale");
    const stage=el("div","df-gl-stage"),tip=el("output","df-gl-tip"),ring=el("span","df-gl-ring");
    stage.append(ring,tip);ring.hidden=tip.hidden=true;
    container.replaceChildren(stage,toolbar);
    let canvas,renderer,visible=false,active=-1,view=m.initial,pan=[0,0],scale=1,drag,disposed=false,frame;
    function projected(i){
      const pos=sub(m.atoms[i],m.center);
      return [stage.clientWidth/2+pan[0]+scale*dot(view[0],pos),stage.clientHeight/2+pan[1]-scale*dot(view[1],pos),dot(view[2],pos)];
    }
    function hit(x,y){
      let best=-1,front=-Infinity;
      m.sites.forEach((site,i)=>{
        if(!site.opacity)return;
        const [u,v,z]=projected(i),r=(/^(H|D)$/.test(site.element)?.21:site.element==="Cl"?.47:.36)*scale;
        const d=Math.hypot(x-u,y-v);
        const depth=z+Math.sqrt(Math.max(0,r*r-d*d))/scale;
        if(d<=Math.max(3,r)&&depth>front){best=i;front=depth;}
      });
      return best;
    }
    function highlight(){
      ring.hidden=active<0;
      if(active<0)return;
      const [x,y]=projected(active);
      const d=Math.max(13,scale*1.1+4);
      Object.assign(ring.style,{left:x+"px",top:y+"px",width:d+"px",height:d+"px"});
    }
    const member={fit:()=>stage.clientWidth&&stage.clientHeight?
      .94*Math.min(stage.clientWidth/m.width,stage.clientHeight/m.height):Infinity,
      schedule,reset(){pan=[0,0];view=m.initial;active=-1;},rescale(f){pan=pan.map(x=>x*f);}};
    group.members.add(member);
    function draw(){
      frame=null;
      if(!visible || !canvas || disposed || !stage.clientWidth||!stage.clientHeight)return;
      const ratio=Math.min(window.devicePixelRatio||1,2);
      const w=Math.round(stage.clientWidth*ratio),h=Math.round(stage.clientHeight*ratio);
      if(w!==canvas.width||h!==canvas.height){canvas.width=w;canvas.height=h;}
      scale=Math.min(...Array.from(group.members,t=>t.fit()))*group.zoom;
      container.dataset.pxPerAngstrom=scale.toFixed(4);
      scaleText.textContent=scale.toFixed(1)+" px/Å";
      renderer.draw(view,scale*ratio,pan.map(x=>x*ratio));highlight();
    }
    function schedule(){if(visible&&!frame)frame=requestAnimationFrame(draw);}
    function refresh(){for(const other of group.members)other.schedule();}
    function zoom(factor,x=0,y=0){
      const last=group.zoom;
      group.zoom=Math.max(.2,Math.min(40,last*factor));
      const f=group.zoom/last;
      for(const other of group.members)other.rescale(f);
      pan[0]+=x*(1-f);pan[1]+=y*(1-f);
      refresh();
    }
    function reset(){group.zoom=1;for(const other of group.members)other.reset();refresh();}
    function button(text,title,fn){
      const b=el("button","");b.type="button";b.title=title;b.textContent=text;
      b.setAttribute("aria-label",title);b.onclick=fn;toolbar.append(b);
    }
    toolbar.append(scaleText);
    button("−","Zoom out",()=>zoom(.8));button("+","Zoom in",()=>zoom(1.25));
    button("Reset","Reset view",reset);
    button("⛶","Full screen",()=>document.fullscreenElement?document.exitFullscreen():container.requestFullscreen());
    function show(){
      if(visible||disposed)return;
      canvas=el("canvas","df-crystal-gl");
      canvas.setAttribute("aria-label","Structure · drag to rotate, shift-drag to pan, wheel to zoom");
      stage.prepend(canvas);
      try{renderer=gpu(canvas,m);}
      catch(err){
        canvas.remove();tip.textContent="WebGL 2 unavailable. Use a graphics-enabled browser.";tip.hidden=false;
        return;
      }
      visible=true;
      canvas.onpointerdown=e=>{
        canvas.setPointerCapture(e.pointerId);
        drag={id:e.pointerId,x:e.clientX,y:e.clientY,d:0,pan:e.shiftKey||e.button!==0};
      };
      canvas.onpointermove=e=>{
        if(!drag){
          const i=hit(e.offsetX,e.offsetY);
          tip.hidden=i<0;
          if(i>=0)tip.textContent=m.atoms[i][5]+" · "+m.sites[i].element;
          return;
        }
        if(e.pointerId!==drag.id)return;
        tip.hidden=true;
        const dx=e.clientX-drag.x,dy=e.clientY-drag.y;
        drag.d+=Math.hypot(dx,dy);drag.x=e.clientX;drag.y=e.clientY;
        if(drag.pan){pan[0]+=dx;pan[1]+=dy;}
        else{
          const [a,b,c]=view;
          const horizontal=add(mul(c,Math.cos(dx*.008)),mul(a,-Math.sin(dx*.008)));
          view=basis(add(mul(horizontal,Math.cos(dy*.008)),mul(b,Math.sin(dy*.008))),b);
        }
        schedule();
      };
      canvas.onpointerup=e=>{
        if(drag?.id!==e.pointerId)return;
        if(drag.d<4&&!drag.pan){
          active=hit(e.offsetX,e.offsetY);highlight();
          if(active>=0){const site=m.sites[active];select("atom["+site.index+"]",site);}
        }
        drag=null;
      };
      canvas.onpointerleave=()=>{tip.hidden=true;};
      canvas.onlostpointercapture=()=>{drag=null;};
      canvas.oncontextmenu=e=>e.preventDefault();
      canvas.onwheel=e=>{
        e.preventDefault();
        zoom(Math.exp(-.0014*e.deltaY*(e.deltaMode?16:1)),e.offsetX-stage.clientWidth/2,e.offsetY-stage.clientHeight/2);
      };
      canvas.ondblclick=reset;
      refresh();
    }
    function release(){
      visible=false;renderer?.release();renderer=null;canvas?.remove();canvas=null;drag=null;tip.hidden=true;
    }
    const resize=new ResizeObserver(refresh);resize.observe(stage);
    const observer=new IntersectionObserver(entries=>entries.forEach(e=>e.isIntersecting?show():release()),{rootMargin:"100px"});
    observer.observe(container);
    return {zoom,reset,resize:refresh,dispose(){
      disposed=true;observer.disconnect();resize.disconnect();group.members.delete(member);
      if(frame)cancelAnimationFrame(frame);
      release();container.replaceChildren();refresh();
    }};
  }
  host.DocForgeScene={mount};
})(window);
