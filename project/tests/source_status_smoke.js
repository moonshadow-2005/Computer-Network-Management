// Read-only source states must distinguish missing configuration, empty data and failures.
const assert = require('node:assert/strict');
const fs = require('node:fs');
const vm = require('node:vm');

class Element {
  constructor(tag, text = '', cls = '') { this.tag = tag; this.textContent = text; this.className = cls; this.children = []; }
  append(...items) { this.children.push(...items); }
  get text() { return this.textContent + this.children.map(i => i.text).join(''); }
}
const el = (...args) => new Element(...args);
const note = el('p');
const context = vm.createContext({
  $: () => ({querySelector: () => note}), document:{createElement:el},
  div:cls => el('div','',cls), el, note:text=>el('p',text),
});
function extract(file, start, end, name) {
  const code = fs.readFileSync(__dirname + '/../app/web/' + file + '.js','utf8');
  const first = code.indexOf(start), last = code.indexOf(end,first);
  assert.ok(first >= 0 && last > first);
  return vm.runInContext('(() => {' + code.slice(first,last) + '\nreturn ' + name + '})()',context);
}
const identities = extract('app','function describeRegistrations','function renderResource','describeRegistrations');
const items = Array.from({length:11},(_,i)=>({node_id:i?'R'+i:'DEV',device_id:i?'r-0-'+i:'dev'}));
items.push({node_id:'R1',device_id:'host-1'});
identities({items,total:12});
assert.match(note.textContent,/12 个登记标识.*11 个逻辑节点.*r-0-1、host-1 归入 R1/);
identities({items,total:15});
assert.doesNotMatch(note.textContent,/12 个登记标识/);

const witness = extract('reliability','const peer=','function card(','witnessPanel');
const heartbeat = {state:'ok',nodes:{R1:{},R2:{}}};
const panel = witness({heartbeat,witness:'unconfigured'},true);
assert.match(panel.text,/第二观测点.*尚未接入.*单点观测.*NMS_WITNESS_FILE/);
assert.ok(panel.children.find(e=>e.tag==='details').open);
for (const code of ['unavailable','invalid','same_site','no_overlap','stale']) {
  const p = witness({heartbeat,witness:code});
  assert.doesNotMatch(p.text,/已对照|尚未接入/);
  assert.equal(p.children[0].className,'badge partial');
}
const ready = {heartbeat,witness:'ready',peers:{R1:{state:'reply'}}};
assert.match(witness(ready).text,/已对照 1 \/ 2/);
heartbeat.state = 'stale';
assert.match(witness(ready).text,/暂停对照/);

const flow = extract('accounting','function flowStatus','function archiveInfo','flowStatus');
assert.match(flow({configured:false}).text,/NetFlow \/ IPFIX.*未接入.*NMS_FLOW_ARCHIVE.*NMS_FLOW_CSV/);
assert.match(flow({}).text,/状态未知/);
assert.match(flow({configured:true,items:[]}).text,/CSV.*本期无可用记录/);
assert.match(flow({configured:true,archive:{},items:[{}]}).text,/实网流归档.*本期有记录/);
console.log('登记归并、第二观测点与授权流记录接入状态检查通过。');
