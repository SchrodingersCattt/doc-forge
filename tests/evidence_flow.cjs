const assert=require('node:assert/strict');
class El {
 constructor(tag){this.tag=tag;this.children=[];this.textContent='';}
 appendChild(n){this.children.push(n);return n;}
 addEventListener(name,f){this[name]=f;}
 setAttribute(k,v){this[k]=v;}
 replaceChildren(){this.children=[];}
 removeChild(n){this.children.splice(this.children.indexOf(n),1);}
 get firstChild(){return this.children[0];}
 all(){return [this,...this.children.flatMap(n=>n.all())];}
}
global.document={createElement:t=>new El(t)};
global.window={};
require('../src/docforge/html/static/provenance.js');
require('../src/docforge/html/static/source-links.js');
const root=new El('div');
const source={title:'Input',kind:'entity',stage:'Raw file'};
const action={title:'clean.py',kind:'activity',summary:'Drop empty records'};
const result={title:'Report',kind:'occurrence',flow:[{stage:'Read',title:'Input'}],
  links:[{label:'code',url:'https://example.org/source'},{label:'blocked',url:'javascript:void(0)'}]};
let args;
const inspector=new window.ProvenanceInspector(root,{nodes:{a:source,b:action,c:result},edges:[
 {source:'a',target:'b',relation:'used'},{source:'b',target:'c',relation:'generated'}]},(...a)=>{args=a;});
function labels(){
 return root.all().filter(n=>n.className==='df-node' || n.className?.startsWith('df-node ')).map(n=>n.children[1].textContent);
}
inspector.onReferences=window.DocForgeSourceLinks;
inspector.inspect('c');
assert.deepEqual(labels(),['Input','clean.py','Report']);
assert.deepEqual(root.all().filter(n=>n.tag==='a').map(n=>n.textContent),['code']);
assert(root.all().some(n=>n.textContent==='Drop empty records'));
assert(root.all().some(n=>n.textContent.includes('produces')));
root.all().find(n=>n.className==='df-edge' && n.textContent==='Input').click();
assert.deepEqual(args,['a',['b','a'],false]);
inspector.inspect('a',true);
assert.deepEqual(labels(),['Input','clean.py','Report']);
console.log('Flow direction, action detail, safe source links and intermediate traversal OK');
