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
  set textContent(text) { this.text = text; this.children = []; }
  get textContent() { return this.text + this.children.map(node => node.textContent).join(''); }
  appendData(data) { assert.equal(this.tag,'#text'); this.text += data; }
  prepend(node) { this.children.unshift(node); node.parent = this; }
  after(node) { this.parent.children.splice(this.parent.children.indexOf(this) + 1,0,node); node.parent = this.parent; }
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
  scrollIntoView() { assert.fail('The assistant should not force the page to scroll'); }
}

function setup(local, streaming = true) {
  const ids = new Map();
  for (const [,tag,id] of html.matchAll(/<([\w-]+)\b[^>]*?\sid="([^"]+)"/g)) {
    assert.ok(!ids.has(id), 'duplicate ID ' + id);
    ids.set(id, new NodeStub(tag));
  }
  const get = id => ids.get('assistant-' + id);
  get('version').options = [{value:'1214'},{value:'1017'}];
  get('provider').options = [{value:'local'},{value:'official'},{value:'custom'}];
  get('scope').value = 'auto';
  get('form').append(get('send'));
  const document = {
    getElementById(id) { assert.ok(ids.has(id), 'missing element ' + id); return ids.get(id); },
    createElement:tag => new NodeStub(tag),
    createTextNode(text) { const node = new NodeStub('#text'); node.textContent = text; return node; },
    querySelector() { return null; },
    querySelectorAll() { return Array.from(html.matchAll(/href="(#[^"]+)"/g), ([,hash]) => ({hash})); },
  };
  const state = {calls:[], changes:[], reads:[], admin:ids.get('admin-token'), get, ids, location:{hash:'#security/scans'}};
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
    assert.equal(options.headers.Accept,streaming && !url.endsWith('/status') ? 'application/x-ndjson' : undefined);
    if (state.reply && !url.endsWith('/status')) return state.reply(options);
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
  let ms = 0;
  const timers = new Set();
  state.tick = seconds => { ms += seconds * 1000; timers.forEach(callback => callback()); };
  state.timers = timers;
  const context = {document,window:new NodeStub('window'),NmsAuth,location:state.location,
    named:value => ({live:'真实采集',sample:'演示样例',up:'开启',down:'关闭',sample_gap:'采样间隔过长'})[value] || value || '未知',
    performance:{now:() => ms}, setInterval:fn => { timers.add(fn); return fn; }, clearInterval:fn => timers.delete(fn),
    requestAnimationFrame:setImmediate, cancelAnimationFrame:clearImmediate,
    ReadableStream:streaming ? ReadableStream : undefined, TextDecoder,
    localTime:String, fetch, api, refresh:async () => {}, setTimeout,clearTimeout,AbortController,TextEncoder};
  vm.runInNewContext(script,context);
  state.ask = text => { get('question').value = text; return get('form').emit('submit'); };
  state.pick = (field, value, event='change') => { get(field).value = value; return get(field).emit(event); };
  const active = () => {
    const visit = node => [node,...node.children.flatMap(visit)];
    return [...visit(get('messages')), ...visit(get('form'))];
  };
  state.find = className => active().filter(n => n.className === 'assistant-' + className);
  state.live = id => active().find(n => n.id === 'assistant-' + id);
  return state;
}

const flush = () => new Promise(resolve => setImmediate(resolve));
function mockStream(state) {
  let stream;
  const body = new ReadableStream({start(controller) { stream = controller; }});
  state.reply = ({signal}) => {
    state.signal = signal;
    return {ok:true,status:200,body,headers:{get:() => 'application/x-ndjson; charset=utf-8'}};
  };
  return {
    async push(...events) {
      const bytes = new TextEncoder().encode(events.map(e => JSON.stringify(e) + '\r\n').join(''));
      // Deliberately split Chinese text inside UTF-8 sequences and JSON tokens.
      for (let i=0; i<bytes.length; i+=5) stream.enqueue(bytes.slice(i,i+5));
      await flush();
    },
    end(final) {
      if (final) stream.enqueue(new TextEncoder().encode(JSON.stringify(final)));
      stream.close();
    }
  };
}

async function verifyProgress() {
  const state = setup(true);
  const {get,find,live} = state;
  await get('open').emit('click');
  const stream = mockStream(state);
  const done = state.ask('查看全网概览');
  assert.equal(live('stage').textContent,'正在发送');
  assert.equal(get('send').hidden,true);
  state.tick(2);
  assert.equal(live('elapsed').textContent,'已用 2 秒');
  const query = {type:'progress',stage:'reading',message:'正在读取',tool:'overview',title:'全网概览'};
  await stream.push({type:'progress',stage:'accepted',message:'已收到请求'},query,{type:'heartbeat'});
  assert.equal(find('tool')[0].dataset.state,'reading');
  assert.equal(live('stage').textContent,'正在读取');
  await stream.push({...query,stage:'evidence',message:'读取结束',summary:'11 台逻辑机器',partial:true});
  assert.equal(find('tool').length,1);
  assert.equal(find('tool')[0].dataset.state,'evidence');
  assert.equal(find('tool')[0].dataset.partial,'true');
  assert.equal(find('tool')[0].children[1].textContent,'数据缺失');
  assert.equal(find('tool')[0].children[2].textContent,'11 台逻辑机器');
  await stream.push({type:'progress',stage:'followup',message:'正在根据现有结果补查'});
  assert.equal(live('stage').textContent,'正在根据现有结果补查');
  await stream.push(query);
  assert.equal(find('tool').length,2);
  assert.equal(find('tool')[0].dataset.state,'evidence');
  assert.equal(find('tool')[1].dataset.state,'reading');
  Object.assign(get('body'),{scrollHeight:900,clientHeight:360,scrollTop:12});
  await stream.push({type:'progress',stage:'generating',message:'正在等待模型回答'}, {type:'delta',text:''});
  assert.equal(live('stage').textContent,'正在等待模型回答');
  await stream.push({type:'delta',text:'待核实'});
  assert.equal(live('stage').textContent,'正在生成回答');
  await stream.push({type:'progress',stage:'retry',message:'稍后重试'});
  assert.equal(live('draft').textContent,'');
  await stream.push({type:'delta',text:'网络🟢'}, {type:'delta',text:'<img>'},
    {type:'reasoning',text:'never show'}, {type:'heartbeat'});
  assert.equal(live('draft').textContent,'网络🟢<img>');
  assert.deepEqual(live('draft').children.map(node => node.tag),['#text']);
  assert.equal(find('answer').length,0);
  state.tick(3);
  stream.end({type:'done',data:{answer:'完整回答',model:'fixture',evidence:[{href:'#overview',title:'全网概览'}]}});
  await done;
  assert.equal(get('body').scrollTop,12);
  assert.equal(find('answer')[0].textContent,'完整回答');
  assert.equal(find('evidence')[0].href,'#overview');
  assert.equal(find('trace')[0].tag,'details');
  assert.match(find('trace')[0].children[0].textContent,/5\.0 秒/);
  assert.equal(find('trace')[0].textContent.match(/首字/g)?.length,1);
  assert.match(find('trace')[0].textContent,/2\.0 秒收到首字/);
  assert.equal(live('progress'),undefined);
  assert.equal(live('stop'),undefined);
  assert.equal(get('send').hidden,false);
  assert.equal(state.timers.size,0);

  for (const failure of ['eof','error','stop']) {
    const next = mockStream(state);
    const pending = state.ask('追问' + failure);
    await next.push({type:'delta',text:'半条回答'});
    assert.deepEqual(state.calls.at(-1).history.map(item => item.content),['查看全网概览','完整回答']);
    if (failure === 'stop') {
      live('stop').emit('click');
      assert.equal(state.signal.aborted,true);
    } else if (failure === 'error') next.end({type:'error',message:'模型服务暂不可用'});
    else next.end();
    await pending;
    assert.match(get('status').textContent,{eof:/中断/,error:/模型服务暂不可用/,stop:/停止等待.*占用/}[failure]);
    assert.equal(get('question').value,'追问' + failure);
    assert.equal(live('draft'),undefined);
    assert.equal(find('user').length,1);
    assert.equal(find('answer').length,1);
    assert.equal(state.timers.size,0);
  }
  const testStream = mockStream(state);
  const testDone = get('test').emit('click');
  await testStream.push({type:'progress',stage:'testing',message:'正在验证模型'});
  assert.equal(live('stage').textContent,'正在验证模型');
  testStream.end({type:'done',data:{connected:true,model:'fixture'}});
  await testDone;
  assert.match(get('status').textContent,/连接成功.*用时/);
  assert.equal(live('progress'),undefined);
  assert.equal(state.timers.size,0);

  const legacy = setup(true,false);
  await legacy.get('open').emit('click');
  const fallback = legacy.ask('旧版浏览器提问');
  legacy.tick(6);
  assert.equal(legacy.live('elapsed').textContent,'已用 6 秒');
  await fallback;
  assert.equal(legacy.find('answer').length,1);
  assert.equal(legacy.timers.size,0);
}

async function verifySamples() {
  const state = setup(true);
  const {get,find,calls} = state;
  state.location.hash = '#performance/latency';
  state.ids.get('ping-trend-device').value = 'dev';
  await get('open').emit('click');
  const prompt = get('prompts').children.find(p => p.textContent.includes('最新一条'));
  prompt.emit('click');
  assert.match(get('question').value,/dev.*最新一条原始采样.*Ping/);
  const sampled_at = '2026-12-20T22:13:07Z';
  const sample = {sample_id:103,device_id:'dev',sampled_at,data_source:'live',query_status:'ok',
    packets_sent:3,packets_received:0,loss_pct:100,rtt_ms:0,private_field:'must not be rendered'};
  const group = (kind,...rows) => ({title:'采样明细',href:'#performance/latency',summary:'记录',
    samples:{kind,target:'',rows}});
  function reply(...evidence) {
    state.reply = async () => ({ok:true,status:200,json:async () => ({
      status:'ok',data:{answer:'请核对采样记录',model:'fixture',evidence}
    })});
  }
  reply(group('ping',sample));
  await state.ask(get('question').value);
  assert.equal(calls.at(-1).sample_ref,undefined);
  assert.equal(calls.at(-1).selected,'dev');
  assert.equal(find('evidence')[0].tag,'div','sample cards must not open an unrelated device');
  assert.equal(find('samples')[0].open,true);
  assert.match(find('sample')[0].textContent,/dev.*Ping #103.*真实采集.*北京时间.*2026-12-21 06:13:07/);
  assert.match(find('sample')[0].textContent,/发包3 个.*收包0 个.*平均往返时间未知.*丢包率100%/);
  assert.doesNotMatch(find('sample')[0].textContent,/must not be rendered/);
  get('scope').value = 'security';
  find('follow')[0].emit('click');
  assert.equal(calls.length,2);
  assert.equal(get('scope').value,'auto');
  assert.equal(get('question').value,'查 dev 在北京时间 2026-12-21 06:13:07 前一条 Ping 样本');
  reply(group('ping',{...sample,sample_id:102,packets_received:3,loss_pct:0},
    {...sample,sample_id:101,packets_received:3,loss_pct:0,rtt_ms:0.031}));
  await state.ask(get('question').value);
  assert.deepEqual(calls.at(-1).sample_ref,{kind:'ping',target:'dev',id:103,at:sampled_at});
  assert.equal(find('samples').at(-1).open,false);
  assert.match(find('sample')[1].textContent,/平均往返时间0 ms.*丢包率0%/);
  assert.match(find('sample')[2].textContent,/平均往返时间0\.031 ms/);

  const metric = {metric_id:31,interface_id:'dev:2',sampled_at,data_source:'sample',
    valid:false,in_rate_bps:0,out_rate_bps:100,source_sample_ids:[4,5,'bad'],invalid_reason:'sample_gap'};
  reply(group('metric',metric));
  await state.ask('查接口速率 #31');
  assert.equal(calls.at(-1).sample_ref.id,102);
  assert.match(find('sample').at(-1).textContent,/dev:2.*速率 #31.*演示样例.*入速率未知.*出速率未知.*采样间隔过长/);
  const counters = find('follow').filter(btn => btn.textContent.includes('计数器'));
  assert.deepEqual(counters.map(btn => btn.textContent),['查计数器 #4','查计数器 #5']);
  counters[1].emit('click');
  assert.equal(get('question').value,'查 dev:2 的原始计数器 #5');
  const row = {sample_id:5,interface_id:'dev:2',sampled_at,query_status:'ok',data_source:'live'};
  reply(group('counter',{...row,in_octets:'18446744073709551615',out_octets:'0'}));
  await state.ask(get('question').value);
  assert.deepEqual(calls.at(-1).sample_ref,{kind:'metric',target:'dev:2',id:31,at:sampled_at});
  assert.match(find('sample').at(-1).textContent,/18446744073709551615 字节.*出流量0 字节/);
  reply(group('status',{...row,admin_status:'up',oper_status:'down'}));
  await state.ask('查看接口状态');
  assert.equal(calls.at(-1).sample_ref.kind,'counter');
  assert.match(find('sample').at(-1).textContent,/管理状态开启.*运行状态关闭/);
  reply();
  await state.ask('请比较上一条记录');
  assert.equal(calls.at(-1).sample_ref.kind,'status');
  get('clear').emit('click');
  await state.ask('全网概览');
  assert.equal(calls.at(-1).sample_ref,undefined);
  assert.deepEqual(calls.at(-1).history,[]);
  reply(group('ping',sample));
  await state.ask('查 dev 最新的 Ping 样本');
  state.pick('provider','official');
  state.pick('key','fixture-key','input');
  await state.ask('采集情况');
  assert.equal(calls.at(-1).sample_ref,undefined);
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
  await verifyProgress();
  await verifySamples();
  console.log('助手 DOM 检查通过，覆盖授权、连接、历史、样本追溯、证据、受控确认、分片流、计时、停止等待、断连与 JSON 兼容。');
}
main().catch(error => { console.error(error); process.exitCode = 1; });
