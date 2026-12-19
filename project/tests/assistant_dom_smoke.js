// Exercise the shipped assistant script offline. No local secrets, network or browser.
const assert = require('node:assert/strict');
const fs = require('node:fs');
const path = require('node:path');
const vm = require('node:vm');

const read = file => fs.readFileSync(path.join(__dirname, '../app/web', file), 'utf8');
const html = read('index.html');
const script = read('assistant.js');

class NodeStub {
  constructor(tag) {
    this.tag = tag;
    this.dataset = {};
    this.children = [];
    this.handlers = {};
    this.value = '';
    this.textContent = '';
    this.validity = {valid:true};
  }
  append(...nodes) {
    for (const node of nodes) { this.children.push(node); node.parent = this; }
  }
  replaceChildren(...nodes) { this.children = []; this.append(...nodes); }
  remove() { this.parent.children = this.parent.children.filter(child => child !== this); }
  setAttribute(name,value) { this[name] = value; }
  addEventListener(type,fn) { this.handlers[type] = fn; }
  emit(type) { return this.handlers[type]({preventDefault() {}}); }
  querySelector(selector) { return this.options.find(opt => selector === '[value="' + opt.value + '"]'); }
  closest(tag) { assert.equal(tag,'label'); return this.label ||= new NodeStub('label'); }
  showModal() { this.open = true; }
  close() { this.open = false; }
  focus() {}
  scrollIntoView() {}
}

function setup(local) {
  const ids = new Map();
  for (const [,tag,id] of html.matchAll(/<([\w-]+)\b[^>]*?\sid="([^"]+)"/g)) {
    assert.ok(!ids.has(id), 'duplicate ID ' + id);
    ids.set(id, new NodeStub(tag));
  }
  const get = id => ids.get('assistant-' + id);
  get('version').options = [{value:'1214'},{value:'1017'}];
  get('provider').options = [{value:'local'},{value:'official'},{value:'custom'}];
  get('scope').value = 'auto';
  const document = {
    getElementById(id) { assert.ok(ids.has(id), 'missing element ' + id); return ids.get(id); },
    createElement:tag => new NodeStub(tag),
    querySelector() { return null; },
    querySelectorAll() { return Array.from(html.matchAll(/href="(#[^"]+)"/g), ([,hash]) => ({hash})); },
  };
  const state = {calls:[], changes:[], reads:[], admin:ids.get('admin-token'), get};
  const NmsAuth = {local,available:local,ready:Promise.resolve(),prepare:async options => {
    if (local) options.headers = {'Content-Type':'application/json', 'X-NMS-Local-Auth':'1'};
    return options;
  }};
  const fetch = async (url,options) => {
    assert.match(url,/^\/api\/v1\/assistant\/(?:status|test|ask)$/);
    assert.equal(options.method,'POST');
    assert.equal(options.redirect,'error');
    assert.equal(options.mode,'same-origin');
    assert.equal(options.headers[local ? 'X-NMS-Local-Auth' : 'X-Admin-Token'],local ? '1' : 'dashboard-admin');
    const body = JSON.parse(options.body);
    state.calls.push(body);
    assert.ok(!options.body.includes('dashboard-admin'));
    const data = url.endsWith('/status')
      ? {local_profile:local,models:{'1017':true,'1214':true},parallel:2,busy:0}
      : url.endsWith('/test') ? {connected:true,model:'fixture'}
      : {answer:'<img src=x onerror=oops>',model:'fixture',
        evidence:[{href:'#security/scans',title:'监测'},{href:'https://bad.invalid/',title:'恶意外链'}],
        actions:state.actions || []};
    return {ok:true,status:200,json:async () => ({status:'ok',data})};
  };
  const api = async (url,options) => {
    if (options?.method === 'POST') {
      state.changes.push(url);
      return {state:'acknowledged'};
    }
    state.reads.push(url);
    return state.record;
  };
  const context = {document,window:new NodeStub('window'),NmsAuth,location:{hash:'#security/scans'},
    localTime:String, fetch, api, refresh:async () => {}, setTimeout,clearTimeout,AbortController,TextEncoder};
  vm.runInNewContext(script,context);
  state.ask = text => { get('question').value = text; return get('form').emit('submit'); };
  state.pick = (field, value, event='change') => { get(field).value = value; return get(field).emit(event); };
  state.find = className => {
    const visit = node => [node,...node.children.flatMap(visit)];
    return visit(get('messages')).filter(n => n.className === 'assistant-' + className);
  };
  return state;
}

async function main() {
  assert.doesNotMatch(script,/innerHTML|localStorage|sessionStorage|document\.cookie/);
  const manual = setup(false);
  await manual.get('open').emit('click');
  assert.equal(manual.calls.length,0);
  assert.equal(manual.get('auth').hidden,false);
  manual.admin.value = 'dashboard-admin';
  await manual.get('open').emit('click');
  assert.equal(manual.get('provider').value,'official');
  assert.equal(manual.get('settings').open,true);
  await manual.pick('key','dashboard-admin','input');
  await manual.get('test').emit('click');
  assert.equal(manual.calls.length,1);
  await manual.pick('key','personal-api-key','input');
  await manual.get('test').emit('click');
  assert.deepEqual(manual.calls.at(-1),{provider:'official',api_key:'personal-api-key'});
  assert.equal(manual.get('key').value,'');
  await manual.ask('近况如何？');
  await manual.ask('还有哪些风险？');
  assert.equal(manual.calls.at(-1).history.length,2);
  assert.equal(manual.calls.at(-1).page,'#security/scans');
  assert.equal(manual.find('answer')[0].textContent,'<img src=x onerror=oops>');
  assert.equal(manual.find('answer')[0].children.length,0);
  assert.deepEqual(manual.find('evidence').map(x=>x.href),['#security/scans',undefined,'#security/scans',undefined]);
  await manual.pick('provider','custom');
  await manual.pick('base-url','https://example.invalid/v1','input');
  const count = manual.calls.length;
  await manual.ask('查询概览');
  assert.equal(manual.calls.length,count,'changing provider must discard the key');
  await manual.pick('model','vendor/DeepSeek-V4.1-Flash-1017','input');
  await manual.pick('key','fixture-key','input');
  await manual.ask('查询概览');
  assert.equal(manual.calls.at(-1).version,'1017');
  assert.equal(manual.calls.at(-1).history.length,0);
  await manual.pick('base-url','https://second.invalid/v1','input');
  await manual.ask('查询概览');
  assert.equal(manual.calls.length,count+1,'changing endpoint must discard the key');

  const local = setup(true);
  await local.get('open').emit('click');
  assert.equal(local.get('provider').value,'local');
  await local.get('test').emit('click');
  assert.deepEqual(local.calls.at(-1),{provider:'local',version:'1214'});
  const record = {device_id:'host-1',last_seen:'2026-12-20T00:00:00Z'};
  local.actions = [{kind:'ack_risk',id:3,...record},{kind:'ack_event',id:'3/other',...record},{kind:'collect',id:1,...record}];
  local.record = {...record,risk_id:3,state:'open',data_source:'live'};
  await local.ask('确认风险 #3');
  assert.equal(local.find('action').length,1);
  assert.equal(local.changes.length,0);
  await local.find('action')[0].emit('click');
  assert.equal(local.changes.length,0);
  local.record.state = 'resolved';
  await local.find('confirm')[0].emit('click');
  assert.equal(local.changes.length,0,'stale suggestion must not write');
  local.record.state = 'open';
  await local.ask('确认风险 #3');
  await local.find('action')[0].emit('click');
  const confirm = local.find('confirm')[0];
  await Promise.all([confirm.emit('click'),confirm.emit('click')]);
  assert.deepEqual(local.reads, Array(4).fill('/risks/3'));
  assert.deepEqual(local.changes,['/risks/3/acknowledge']);
  await local.get('disconnect').emit('click');
  assert.equal(local.find('answer').length,0);
  console.log('助手 DOM 检查通过，覆盖授权、连接切换、历史、证据安全、建议复核与防重复提交。');
}
main().catch(error => { console.error(error); process.exitCode = 1; });
