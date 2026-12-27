const assert=require('node:assert/strict'),fs=require('node:fs'),vm=require('node:vm');
class El{constructor(tag='div'){this.tag=tag;this.children=[];this.attributes={};this.handlers={};this.style={};this.value='';this.checked=false;this._text='';}append(...nodes){this.children.push(...nodes);}replaceChildren(...nodes){this.children=nodes;this._text='';}setAttribute(k,v){this.attributes[k]=String(v);}addEventListener(k,v){this.handlers[k]=v;}set textContent(v){this._text=String(v);this.children=[];}get textContent(){return this._text+this.children.map(n=>n.textContent).join('');}}
const els=new Map(),hooks={};const document={getElementById(id){if(!els.has(id))els.set(id,new El());return els.get(id);},createElement:t=>new El(t),createElementNS:(_,t)=>new El(t),addEventListener:(n,f)=>hooks[n]=f};
const window={};vm.runInNewContext(fs.readFileSync('app/web/topology.js','utf8'),{document,window,Date,Set,Map,Math,Object,String});hooks.DOMContentLoaded();
const h=(state)=>({state,label:state,reasons:['<script>alert(1)</script>'],events:[],risks:[]});
const graph={machine_count:2,registered_address_count:3,counts:{healthy:1,warning:1,critical:0,unknown:0},nodes:[{node_id:'R1',label:'R1',address:'192.168.0.1',member_ids:['r-0-1','host-1'],test_roles:['host-1'],addresses:[],health:h('warning')},{node_id:'R2',label:'R2',address:'192.168.0.2',member_ids:['r-0-2'],test_roles:[],addresses:[],health:h('healthy')}],buses:[],edges:[{edge_id:'pair',source:'R1',target:'R2',network:'192.168.0.0/24',health:h('critical'),endpoints:[{node_id:'R1',interface_id:'r-0-1:3',address:'192.168.0.1',mask:'255.255.255.0',health:h('critical')}]}]};
const all=(root)=>[root,...root.children.flatMap(all)];
const find=(attr,value)=>all(els.get('machine-topology')).find(n=>n.attributes[attr]===value);
window.NmsTopology.render(graph);
assert.equal(all(els.get('machine-topology')).filter(n=>n.attributes['data-node-id']).length,2);
find('data-node-id','R1').handlers.keydown({key:'Enter',preventDefault(){}});
assert(els.get('machine-detail').textContent.includes('host-1'));
assert(!all(els.get('machine-detail')).some(n=>n.tag==='script'));
graph.nodes[0].health=h('critical');window.NmsTopology.render(graph);
assert.equal(window.NmsTopology.getSelection().id,'R1');assert.equal(find('data-node-id','R1').attributes['data-state'],'critical');
find('data-edge-id','pair').handlers.click();assert(els.get('machine-detail').textContent.includes('r-0-1:3'));
els.get('topology-search').value='192.168.0.2';els.get('topology-search').handlers.input();assert.equal(find('data-node-id','R1').attributes.opacity,'0.2');
els.get('topology-zoom-in').handlers.click();assert.equal(els.get('machine-topology').children[0].style.width,'125%');
// Reachability is independent from warnings, and sample/stale data cannot say online.
graph.generated_at='2026-11-17T08:00:00Z';graph.freshness_seconds=180;
graph.nodes[0].health=h('warning');graph.nodes[0].health.risks=[{risk_id:1,rule_id:'snmp_common_default_read_access'}];
graph.nodes[0].health.ping={data_source:'live',query_status:'ok',sampled_at:'2026-11-17T07:59:30Z',loss_pct:0};
graph.nodes[1].health=h('unknown');
els.get('topology-search-clear').handlers.click();window.NmsTopology.render(graph);
assert.equal(els.get('online-count').textContent,'1');
assert(els.get('network-next-step').textContent.includes('1 台机器可达性待确认'));
els.get('topology-view-list').handlers.click();assert.equal(els.get('machine-topology').hidden,true);assert.equal(els.get('machine-list').hidden,false);
assert.equal(els.get('machine-list').children[0].attributes['data-node-id'],'R1');
els.get('topology-search').value='host-1';els.get('topology-search').handlers.input();
assert.equal(els.get('machine-list').children.length,1);els.get('machine-list').children[0].handlers.click();
assert.equal(window.NmsTopology.getSelection().id,'R1');assert(els.get('machine-detail').textContent.includes('有响应'));
els.get('topology-search').value='no-such-device';els.get('topology-search').handlers.input();
assert(els.get('topology-search-note').textContent.includes('匹配 0 / 2'));assert(els.get('machine-list').textContent.includes('没有匹配'));
els.get('topology-search-clear').handlers.click();assert.equal(els.get('machine-list').children.length,2);
for(const update of [{data_source:'sample'},{sampled_at:'2026-11-17T07:00:00Z'},{sampled_at:'2026-11-17T09:00:00Z'},{query_status:'error'},{loss_pct:null}]){
 const original={...graph.nodes[0].health.ping};Object.assign(graph.nodes[0].health.ping,update);window.NmsTopology.render(graph);
 assert.equal(els.get('online-count').textContent,'0');graph.nodes[0].health.ping=original;
}
graph.nodes[0].health.ping.loss_pct=100;graph.nodes[0].health.discovery={data_source:'live',query_status:'ok',sampled_at:'2026-11-17T07:59:30Z'};
window.NmsTopology.render(graph);assert.equal(els.get('online-count').textContent,'1');assert(els.get('machine-detail').textContent.includes('地址采集有响应'));
els.get('topology-fit').handlers.click();assert.equal(els.get('machine-topology').hidden,false);assert.equal(els.get('machine-topology').children[0].style.minWidth,'0');
// Sample names must remain legible against the white canvas outside the circle.
const extra={...graph.nodes[1],node_id:'sample-host-1',label:'构造示例：测试主机 A'};
window.NmsTopology.render({...graph,nodes:[...graph.nodes,extra],machine_count:3});
const sample=find('data-node-id',extra.node_id);
assert.equal(sample.children.find(c=>c.attributes.class==='topology-node-name').textContent,extra.label);
assert.equal(sample.children.find(c=>c.attributes.class==='node-name').textContent,'N3');
// Both traffic directions must follow the same curved link, never the chord.
const end=graph.edges[0].endpoints[0];
end.flow={sampled_at:graph.generated_at,in_rate_bps:24000,out_rate_bps:1500};
const motions=()=>all(find('data-edge-id','pair')).filter(n=>n.tag==='animateMotion');
window.NmsTopology.render(graph);
assert.equal(motions().length,2);
for(const {attributes:m} of motions()){
  assert.match(m.path,/ C/);assert(!m.path.includes('NaN'));
  assert.equal(m.rotate,'auto');assert.equal(m.repeatCount,'indefinite');
}
assert.notEqual(motions()[0].attributes.path,motions()[1].attributes.path);
assert.equal(find('data-edge-id','pair').children[1].attributes.d,find('data-edge-id','pair').children.at(-1).attributes.d);
end.last_flow=end.flow;end.flow=null;window.NmsTopology.render(graph);
assert.equal(all(find('data-edge-id','pair')).filter(n=>n.attributes.class?.includes('flow-delayed')).length,2);
const history={pings:[],rates:[],replay:{frames:[{layout:0,observed:{}}],layouts:[[]],
  nodes:[{device:'host-2',node:'R6',label:'R6'}]}};
assert.equal(window.NmsTopology.replay('history-map',history,0),true);
assert.equal(all(els.get('history-map')).find(n=>n.attributes['data-node-id']).attributes['data-node-id'],'R6');
assert(!all(els.get('history-map')).some(n=>n.attributes['data-edge-id']));
assert(!all(els.get('history-map')).some(n=>n.tag==='animateMotion'));
els.get('flow-switch').handlers.click();assert.equal(motions().length,0);
els.get('flow-switch').handlers.click();assert.equal(motions().length,2);
graph.generated_at='2026-11-17T08:02:30Z';window.NmsTopology.render(graph);
assert.equal(motions().length,0);
window.NmsTopology.clear();assert.equal(els.get('machine-topology').children.length,0);assert(els.get('machine-summary').textContent.includes('状态未知'));
assert.equal(els.get('online-count').textContent,'—');assert.equal(els.get('node-meter').children.length,0);assert.equal(els.get('machine-list').children.length,0);
console.log('机器拓扑检查通过：可达性与风险分离、过期/样例/未来/失败观测、列表排序/筛选/空状态/选中、适应全图、一机一点、颜色状态、点击/键盘详情、刷新保留选择、搜索缩放、文本安全与失败清空。');
