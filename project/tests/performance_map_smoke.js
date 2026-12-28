// Standalone interaction checks. No browser packages, network or dashboard credentials.
const assert = require('node:assert/strict');
const fs = require('node:fs');
const vm = require('node:vm');

class Element {
  constructor(tag) {
    this.tag=tag; this.dataset={}; this.attributes={}; this.children=[]; this.text='';
    this.classList={toggle(){}};
  }
  set textContent(v){this.children=[];this.text=v;}
  get textContent(){return this.text+this.children.map(x=>x.textContent).join('');}
  replaceChildren(...values){this.children=[];this.append(...values);}
  append(...values){for(const n of values){n.parentElement=this;this.children.push(n);}}
  setAttribute(k,v){
    this.attributes[k]=v;
    if(k==='class')this.className=v;
    if(k==='data-node-id')this.dataset.nodeId=v;
    if(k==='data-edge-id')this.dataset.edgeId=v;
  }
  querySelectorAll(q){
    const test=n=>q.startsWith('.')?n.className===q.slice(1):
      q.startsWith('[')?Object.hasOwn(n.attributes,q.slice(1,-1)):n.tag===q;
    return this.children.flatMap(c=>[...(test(c)?[c]:[]),...c.querySelectorAll(q)]);
  }
  querySelector(s){return this.querySelectorAll(s)[0];}
  contains(n){return !!n && (n===this || this.children.some(c=>c.contains(n)));}
  addEventListener(k,fn){this[k]=fn;}
  dispatchEvent(e){this.changes=(this.changes||0)+1;this[e.type](e);}
  getTotalLength(){return 100;}
  getPointAtLength(n){return {x:n,y:0};}
}

const root=new Element('section'),ping=new Element('select'),speed=new Element('select');
const window=new Element('window'),location={hash:'#performance/latency'};
function select(item,...values){
  item.parentElement=new Element('label');
  item.options=values.map(value=>({value,textContent:value}));
  item.value=values[0];
}
select(ping,'router','alias','host');
select(speed,'router:3','host:4','host:7');
const client=new Element('select'),server=new Element('select');
select(client,'alias','host','excluded');
select(server,'host','alias','excluded');
client.options[2].disabled=server.options[2].disabled=true;
const ids={'iperf-client':client,'iperf-server':server,'performance-map':root,'ping-trend-device':ping,'metric-trend-interface':speed};
const document={getElementById:id=>ids[id],createElement:t=>new Element(t),createElementNS:(_,t)=>new Element(t)};
const context={window,location,document,matchMedia:()=>({matches:false}),Event:class{constructor(t){this.type=t;}},
  chartTimestamp:{format:()=> '09:00:01'},trendValue:(r,s)=>r[s],formatRate:v=>v+' bit/s'};
vm.runInNewContext(fs.readFileSync('app/web/performance-map.js','utf8'),context);
const map=window.NmsPerfMap;
const devices=['router','alias','host'].map((device_id,i)=>({device_id,address:'192.0.2.'+(i+1)}));
const ports=speed.options.map(o=>({device_id:o.value.split(':')[0],interface_id:o.value,data_source:'live'}));
const data={nodes:[{node_id:'R1',label:'R1',test_roles:['alias'],member_ids:['router','alias'],address:'192.0.2.1'},
  {node_id:'R2',label:'R2',test_roles:['host'],member_ids:['host'],address:'192.0.2.3'},
  {node_id:'R3',label:'R3',test_roles:['excluded'],member_ids:['excluded'],address:'192.0.2.4'}],buses:[],edges:[
  {edge_id:'test',source:'R1',target:'R2',network:'192.0.2.0/24',endpoints:[
    {node_id:'R1',interface_id:'router:3'},{node_id:'R2',interface_id:'host:4'}]}]};
const node=i=>root.querySelectorAll('[data-node-id]')[i];
const edge=()=>root.querySelector('[data-edge-id]');
map.render(data,ports,devices);
assert.ok(ping.parentElement.hidden && speed.parentElement.hidden);
root.querySelectorAll('button').find(x=>x.dataset.value==='alias').onclick();
assert.equal(ping.value,'alias');
assert.equal(node(0).querySelector('.pm-ip').textContent,'192.0.2.2');
assert.equal(node(0).attributes['aria-label'],'R1 · 192.0.2.2');
assert.equal(node(0).querySelector('title').textContent,'R1 · 192.0.2.2');
node(1).keydown({key:'Enter',preventDefault(){}});
assert.equal(ping.value,'host');
assert.equal(node(0).attributes['aria-label'],'R1 · 192.0.2.1');
assert.equal(node(0).querySelector('title').textContent,'R1 · 192.0.2.1');
map.readings('ping',{sampled_at:'2026-12-28T01:00:01Z',rtt:null,loss:100},['rtt','loss']);
assert.match(root.querySelector('.pm-reading').textContent,/—.*100%/);
map.loading('ping');
assert.equal(root.querySelector('.pm-reading').textContent,'正在读取样本…');
map.readings('ping',null,['rtt','loss']);
assert.equal(root.querySelector('.pm-reading').textContent,'所选时段暂无记录');
location.hash='#performance/rates';window.hashchange();
edge().click();edge().click();
assert.equal(speed.value,'host:4');
assert.equal(edge().attributes['aria-pressed'],'true');
assert.equal(speed.changes,1);
map.readings('metric',{sampled_at:'2026-12-28T01:00:01Z',incoming:0,outgoing:2},['incoming','outgoing']);
assert.match(root.querySelector('.pm-reading').textContent,/0 bit\/s.*2 bit\/s/);
map.loading('metric');
assert.equal(root.querySelector('.pm-reading').textContent,'正在读取样本…');
root.querySelectorAll('button').find(x=>x.dataset.value==='host:7').onclick();
assert.equal(speed.value,'host:7');
assert.equal(edge().attributes['aria-pressed'],'false');
assert.doesNotMatch(root.querySelector('.pm-reading').textContent,/bit\/s/);
map.render(data,ports,devices);
assert.equal(speed.value,'host:7');
location.hash='#performance/iperf';window.hashchange();
assert.ok(!root.hidden && client.parentElement.hidden && server.parentElement.hidden);
assert.equal(node(2).attributes['aria-disabled'],'true');
assert.match(node(2).attributes['aria-label'],/未获测速授权/);
assert.match(root.textContent,/仅 R1 和 R2 获准测速/);
assert.equal(node(0).querySelector('.pm-ip').textContent,'192.0.2.2');
for(const field of [client,server]){
  field.disabled=true;
  field.options.forEach(o=>o.disabled=true);
}
map.permissionsChanged();
assert.equal(node(0).attributes['aria-disabled'],'true');
assert.match(node(0).attributes['aria-label'],/无法确认测速授权/);
assert.doesNotMatch(root.textContent,/获准测速/);
for(const field of [client,server]){
  field.disabled=false;
  field.options.forEach(o=>o.disabled=o.value==='excluded');
}
map.permissionsChanged();
assert.equal(node(0).attributes['aria-disabled'],'false');
node(1).click();
assert.deepEqual([client.value,server.value],['host','alias']);
root.querySelector('.pm-swap').onclick();
assert.deepEqual([client.value,server.value],['alias','host']);
// An additional authorized endpoint must work in both roles without a page reload.
client.options[2].disabled=server.options[2].disabled=false;
map.render(data,ports,devices);
assert.equal(node(2).attributes['aria-disabled'],'false');
assert.doesNotMatch(root.textContent,/仅 R1 和 R2/);
root.querySelectorAll('button').find(x=>x.dataset.slot==='发送端').onclick();
node(2).click();
assert.deepEqual([client.value,server.value],['excluded','host']);
root.querySelector('.pm-swap').onclick();
assert.deepEqual([client.value,server.value],['host','excluded']);
location.hash='#performance/history';window.hashchange();assert.equal(root.hidden,true);
location.hash='#performance/latency';window.hashchange();assert.equal(node(1).attributes['aria-pressed'],'true');
map.clear();
assert.ok(root.hidden && !ping.parentElement.hidden && !speed.parentElement.hidden);
assert.ok(!client.parentElement.hidden && !server.parentElement.hidden);
console.log('性能拓扑通过设备别名、键盘、链路两端、独立接口、缺测、刷新与降级检查。');
