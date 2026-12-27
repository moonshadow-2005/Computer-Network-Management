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
  dispatchEvent(event) { this.handlers[event.type]?.(event); }
  scrollTo() {}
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
  get('openai-model').value = html.match(/<select id="assistant-openai-model">\s*<option value="([^"]+)" selected>/)[1];
  get('provider').options = [{value:'openai'},{value:'local'},{value:'official'},{value:'custom'}];
  get('scope').value = 'auto';
  get('form').append(get('send'));
  const document = {
    getElementById(id) { assert.ok(ids.has(id), 'missing element ' + id); return ids.get(id); },
    createElement:tag => new NodeStub(tag),
    createTextNode(text) { const node = new NodeStub('#text'); node.textContent = text; return node; },
    querySelector() { return null; },
    querySelectorAll() {
      return [...html.matchAll(/<nav\b[^>]*>([\s\S]*?)<\/nav>/g)].flatMap(([,nav]) =>
        Array.from(nav.matchAll(/<a href="(#[^"]+)"[^>]*>(.*?)<\/a>/g),
          ([,hash,label]) => ({hash,textContent:label.replace(/<[^>]*>/g,'')})));
    },
  };
  const state = {calls:[], changes:[], reads:[], admin:ids.get('admin-token'), get, ids, location:{hash:'#security/scans'},window:new NodeStub('window')};
  const NmsAuth = {local,available:local,ready:Promise.resolve(),prepare:async options => {
    if (local) options.headers = {'Content-Type':'application/json', 'X-NMS-Local-Auth':'1'};
    return options;
  }};
  const fetch = async (url,options) => {
    assert.match(url,/^\/api\/v1\/assistant\/(?:status|test|ask|openai-key)$/);
    assert.equal(options.method,'POST');
    assert.equal(options.redirect,'error');
    assert.equal(options.mode,'same-origin');
    assert.equal(options.headers[local ? 'X-NMS-Local-Auth' : 'X-Admin-Token'],local ? '1' : 'dashboard-admin');
    const body = JSON.parse(options.body);
    state.calls.push(body);
    assert.ok(!options.body.includes('dashboard-admin'));
    assert.equal(options.headers.Accept,streaming && !url.endsWith('/status') && !url.endsWith('/openai-key') ? 'application/x-ndjson' : undefined);
    if (url.endsWith('/openai-key')) {
      assert(local);
      state.source = body.action === 'save' ? 'saved' : 'none';
      return {ok:true,status:200,json:async () => ({status:'ok',data:{openai_key_source:state.source}})};
    }
    if (state.reply && !url.endsWith('/status')) return state.reply(options);
    const data = url.endsWith('/status')
      ? {local_profile:local,openai_key_source:state.source,models:{'1017':true,'1214':true},parallel:2,busy:0}
      : url.endsWith('/test') ? {connected:true,model:'fixture'}
      : {answer:'<img src=x onerror=oops>',model:state.model || 'fixture',
        evidence:[{href:'#security/scans',title:'监测'},{href:'https://bad.invalid/',title:'恶意外链'}],
        actions:state.actions || []};
    return {ok:true,status:200,json:async () => ({status:'ok',data})};
  };
  const api = async (url,options) => {
    if (state.handleApi) return state.handleApi(url,options);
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
  const scheduled = new Map();
  state.fire = delay => {
    const next = [...scheduled].find(([,value]) => value === delay);
    assert.ok(next,'missing scheduled callback: ' + delay);
    scheduled.delete(next[0]);
    return next[0]();
  };
  const context = {document,Node:NodeStub,window:state.window,NmsAuth,location:state.location,Event,
    named:value => ({live:'真实采集',sample:'演示样例',up:'开启',down:'关闭',sample_gap:'采样间隔过长'})[value] || value || '未知',
    performance:{now:() => ms}, setInterval:fn => { timers.add(fn); return fn; }, clearInterval:fn => timers.delete(fn),
    requestAnimationFrame:setImmediate, cancelAnimationFrame:clearImmediate,
    ReadableStream:streaming ? ReadableStream : undefined, TextDecoder,
    localTime:String, fetch, api, refresh:async () => {},
    setTimeout(fn,delay) { scheduled.set(fn,delay); return fn; },
    clearTimeout(fn) { scheduled.delete(fn); }, AbortController,TextEncoder};
  const app = read('app.js');
  vm.runInNewContext(app.slice(app.indexOf('function formatRate('),app.indexOf('function formatAxisValue(')),context);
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

async function verifyTables() {
  const state = setup(true);
  await state.get('open').emit('click');
  const stream = mockStream(state);
  const answer = [
    '| 主机 | 平均往返时延 | 最高分段平均时延（分段起点） |',
    '|---|---:|---|',
    '| host-1 | 0.594 ms | 0.795 ms（21 日 19:02:54） |',
    '| host-2 | 1.537 ms | 1.605 ms（21 日 19:02:54） |',
    '| host-3 | 1.735 ms | 1.840 ms（22 日 00:38:54） |'
  ].join('\r\n');
  const pending = state.ask('对比三个主机');
  for (let i=0; i<answer.length; i+=9) await stream.push({type:'delta',text:answer.slice(i,i+9)});
  const table = () => state.find('table')[0].children[0];
  function checkRows() {
    assert.equal(state.find('table').length,1);
    const [head,body] = table().children;
    assert.equal(table().tag,'table');
    assert.equal(head.children[0].children[1].dataset.align,'right');
    assert.equal(head.children[0].children[2].scope,'col');
    assert.equal(body.children.length,3);
    assert.deepEqual(body.children[0].children.map(c => c.textContent),['host-1','0.594 ms','0.795 ms（21 日 19:02:54）']);
    assert.equal(body.children[2].children[2].textContent,'1.840 ms（22 日 00:38:54）');
    assert.doesNotMatch(table().textContent,/\||---/);
  }
  checkRows();
  stream.end({type:'done',data:{answer,model:'fixture'}});
  await pending;
  checkRows();
  const other = [
    '**对比结果**','对象 | 说明',':---: | ---:', '`A|B` | **正常**', 'C\\|D | <img src=x onerror=oops>',
    '说明中的 a / b 保持原样。','', '~~~','| a | b |','|---|---|','~~~',
    '不完整 | 的表格','---|---|---','正文'
  ].join('\n');
  state.reply = async () => ({ok:true,json:async()=>({status:'ok',data:{answer:other,model:'fixture'}})});
  await state.ask('换一组');
  assert.equal(state.calls.at(-1).history[1].content,answer);
  assert.equal(state.find('table').length,2);
  const second = state.find('table')[1].children[0];
  const [a,b] = second.children[1].children;
  assert.equal(a.children[0].dataset.align,'center');
  assert.equal(a.children[0].textContent,'A|B');
  assert.equal(a.children[1].children[1].tag,'strong');
  assert.equal(b.children[0].textContent,'C|D');
  assert.equal(b.children[1].children.length,0);
  assert.equal(b.children[1].textContent,'<img src=x onerror=oops>');
  assert.match(state.find('answer')[1].textContent,/\|---\|---\|/);
  assert.match(state.find('answer')[1].textContent,/正文$/);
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
  assert.equal(get('test').textContent,'测试中…');
  assert.equal(get('connection').textContent,'正在测试连接…');
  await testStream.push({type:'progress',stage:'testing',message:'正在验证模型'});
  assert.equal(live('stage').textContent,'正在验证模型');
  testStream.end({type:'done',data:{connected:true,model:'fixture'}});
  await testDone;
  assert.equal(get('test').textContent,'测试连接');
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
  reply(group('metric',{...metric,valid:true,in_rate_bps:9932465,out_rate_bps:0,invalid_reason:null}));
  await state.ask('查接口速率 #31');
  assert.match(find('sample').at(-1).textContent,/入速率9\.93 Mbps.*出速率0 bit\/s/);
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

async function verifyOperations() {
  const state = setup(true);
  state.model = '站内操作';
  const {get,find,ask} = state;
  const latest = name => find(name).at(-1);
  const click = name => latest(name).emit('click');
  const note = () => latest('operation-note').textContent;
  const speed = {kind:'iperf3',client_device_id:'host-1',server_device_id:'host-2',duration_s:2,target_bps:10000000};
  const collect = {kind:'collect',device_id:'dev'};
  const id = 'ae2cab03-4585-49bd-a548-027eb5d4a1f8';
  const requests = [], writes = [];
  let allowed = ['host-1','host-2'], live = true, enabled = true, running = false, conflict = false;
  let task, taskState = 'running', brokenId = false;
  const measurement = {sent_bps:4810000,received_bps:1600,sent_bytes:12345,received_bytes:12000,retransmits:0};
  state.handleApi = async (path,options) => {
    requests.push(path);
    if (path === '/health') return {live_enabled:live,iperf3_enabled:enabled,iperf3_allowed_devices:allowed};
    if (path === '/collector-runs?limit=1') return {items:[{state:running ? 'running' : 'succeeded'}]};
    if (path === '/tasks/' + id) {
      assert.ok(!options.method);
      return {...task,task_state:taskState,result:taskState === 'succeeded' ? measurement : null};
    }
    assert.equal(options.mode,'same-origin');
    assert.equal(options.redirect,'error');
    assert.equal(options.method,'POST');
    const body = JSON.parse(options.body);
    writes.push({path,body});
    if (conflict) throw Object.assign(new Error('busy'),{status:409});
    if (path === '/collect') return {run_id:87,state:'partial',details:[{status:'ok'},{status:'error'}]};
    if (path === '/tasks/' + id + '/cancel') return {...task,task_state:'cancelled'};
    assert.equal(path,'/tasks/iperf3');
    task = {type:'iperf3',task_id:brokenId ? '../other' : id,data_source:'live',task_state:'pending',
      client_device_id:body.client_device_id,server_device_id:body.server_device_id,
      params:{duration_s:body.duration_s,target_bps:body.target_bps}};
    return task;
  };
  async function propose(action) {
    state.actions = [action];
    const count = writes.length;
    await ask('建议操作');
    assert.equal(writes.length,count);
    await click('preview');
    assert.equal(writes.length,count);
  }
  await get('open').emit('click');
  assert.match(get('prompts').textContent,/发起一次测速.*执行一轮采集/);
  state.actions = [{...speed,client_device_id:'host-7'},{...speed,server_device_id:'host-1'},
    {...speed,target_bps:10500000},{...speed,duration_s:4},{...speed,target_bps:1500000},
    {...collect,device_id:'../dev'},{...collect,url:'/tasks/iperf3'},{kind:'collect'}];
  await ask('不合规参数');
  assert.equal(find('operation').length,0);
  assert.notEqual(get('connection').dataset.state,'connected');
  assert.equal(requests.length,0);
  await propose({...speed,label:'untrusted label',detail:'untrusted detail'});
  assert.doesNotMatch(latest('operation').textContent,/untrusted/);
  assert.doesNotMatch(latest('direction').textContent,/host-3/);
  await click('decline');
  assert.equal(writes.length,0);
  await propose(speed);
  enabled = false;
  await click('execute');
  assert.match(note(),/未提交/);
  assert.equal(writes.length,0);
  enabled = true;
  await propose(speed);
  allowed = ['host-1','host-3'];
  await click('execute');
  assert.match(note(),/未提交/);
  assert.equal(writes.length,0);
  allowed = ['host-1','host-2','host-3'];
  await propose(speed);
  latest('direction').value = 'host-3/host-1';
  latest('duration').value = '1';
  latest('bandwidth').value = '5';
  const execute = latest('execute');
  await Promise.all([execute.emit('click'),execute.emit('click')]);
  assert.deepEqual(writes,[{path:'/tasks/iperf3',body:{
    client_device_id:'host-3',server_device_id:'host-1',duration_s:1,target_bps:5000000
  }}]);
  await state.fire(1200);
  assert.match(latest('operation-result').textContent,/running/);
  taskState = 'succeeded';
  await state.fire(1200);
  assert.match(latest('operation-result').textContent,/4\.81 Mbps.*1\.6 kbps.*12345 字节.*12000 字节.*重传0 次/);
  assert.equal(writes.length,1);
  click('interpret');
  assert.equal(get('question').value,'解读测速任务 ' + id);
  await propose(speed);
  assert.deepEqual(state.calls.at(-1).action_ref,{kind:'iperf3',id});
  await click('execute');
  const cancel = latest('task-cancel');
  await Promise.all([cancel.emit('click'),cancel.emit('click')]);
  assert.equal(writes.filter(w => w.path.endsWith('/cancel')).length,1);
  assert.match(note(),/已取消/);
  await propose(speed);
  brokenId = true;
  await click('execute');
  assert.match(note(),/无法确定提交结果/);
  assert.ok(requests.every(path => !path.includes('..')));
  const before = writes.length;
  live = false;
  await propose(collect);
  assert.match(note(),/未提交/);
  live = true;
  running = true;
  await propose(collect);
  const waiting = click('execute');
  await flush();
  assert.match(note(),/正在采集/);
  click('queue-cancel');
  await waiting;
  assert.match(note(),/已取消等待/);
  assert.equal(writes.length,before);
  await propose(collect);
  const timeout = click('execute');
  await flush();
  state.fire(60000);
  await timeout;
  assert.match(note(),/等待已超时/);
  assert.equal(writes.length,before);
  await propose(collect);
  const collection = click('execute');
  await flush();
  running = false;
  state.fire(2000);
  await collection;
  assert.deepEqual(writes.at(-1),{path:'/collect',body:{device_id:'dev'}});
  assert.match(note(),/采集轮次 #87/);
  assert.match(latest('operation-result').textContent,/结果数2 条.*成功1 条.*需核实1 条/);
  click('interpret');
  assert.equal(get('question').value,'解读采集轮次 #87');
  conflict = true;
  await propose({kind:'collect',device_id:null});
  assert.deepEqual(state.calls.at(-1).action_ref,{kind:'collect',id:87});
  await click('execute');
  assert.match(note(),/DEV 正在采集/);
  assert.deepEqual(writes.at(-1),{path:'/collect',body:{}});
  assert.equal(writes.length,before+2);
  get('clear').emit('click');
  await ask('刚才的结果');
  assert.equal(state.calls.at(-1).action_ref,undefined);
}

async function verifyMatrixWindow() {
  const s = setup(true), {get,ask} = s;
  const range = {from:'2026-12-25T16:00:00Z',to:'2026-12-26T16:00:00Z',source:'live',kind:'flows'};
  s.location.hash = '#accounting/matrix';
  s.window.NmsAccounting = {range:() => ({...range, rates:'private-price', rows:['private-label']})};
  await get('open').emit('click');
  await ask('分析当前时段的流量矩阵');
  assert.deepEqual(s.calls.at(-1).history_window,range);
  assert.ok(!JSON.stringify(s.calls).includes('private-'));
  s.window.NmsAccounting.range = () => null;
  await ask('分析浏览器本地文件');
  assert.equal(s.calls.at(-1).history_window,undefined);
  s.location.hash = '#accounting/bills';
  s.window.NmsAccounting.range = () => { throw Error('Bill settings must stay local'); };
  await ask('核对模拟账单');
  assert.equal(s.calls.at(-1).history_window,undefined);
  assert.equal(s.calls.at(-1).page,'#accounting/bills');
}

async function verifyNavigation() {
  const s = setup(true);
  const {get,ask,find,ids} = s;
  const rates = {href:'#performance/rates',target:'r-0-1:2',label:'<img src=x onerror=bad>'};
  const iperf = {href:'#performance/iperf',target:'',label:'性能 → 网络测速'};
  const latency = {href:'#performance/latency',target:'dev',label:'性能 → 时延与丢包'};
  const selected = [];
  for (const [id,values] of [['metric-trend-interface',['dev:1','r-0-1:2']],['ping-trend-device',['host-1','dev']],
                           ['traffic-interface',['dev:1','r-0-1:2']]]) {
    const select = ids.get(id);
    select.value = values[0];
    select.options = values.map(value => ({value}));
    select.addEventListener('change', () => selected.push([id,select.value]));
  }
  function reply(navigation,model='站内导航',open_page=true) {
    s.reply = async () => ({ok:true,status:200,json:async () => ({status:'ok',data:{
      answer:'[点击](https://bad.invalid/) <a href="#operations">伪造</a>',model,navigation,open_page
    }})});
  }
  const visit = () => s.window.emit('hashchange');
  await get('open').emit('click');
  reply([{href:'https://bad.invalid/#operations'},{href:'#performance/iperf?key=leak'},{href:'#operations/missing'}]);
  await ask('打开网络测速');
  assert.equal(find('destination').length,0);
  assert.equal(find('new-window').length,0);
  assert.equal(find('answer')[0].children.length,0);
  assert.equal(get('dialog').open,true);
  reply([rates],'fixture');
  await ask('打开接口速率');
  assert.equal(get('dialog').open,true,'a model response cannot auto-open pages');
  const shortcut = find('destination')[0], link = find('new-window')[0];
  assert.equal(shortcut.textContent,'性能 → 接口速率 · r-0-1:2');
  assert.equal(link.href,'/#performance/rates');
  assert.equal(link.target,'_blank');
  assert.equal(link.rel,'noopener noreferrer');
  get('dialog').handlers.click({target:{closest:()=>link}});
  assert.equal(get('dialog').open,true);
  shortcut.emit('click');
  visit();
  assert.equal(s.location.hash,rates.href);
  assert.equal(get('dialog').open,false);
  assert.deepEqual(selected,[['metric-trend-interface',rates.target]]);
  await get('open').emit('click');
  reply([iperf], '站内导航',false);
  await ask('打开网络测速');
  assert.equal(get('dialog').open,true);
  assert.deepEqual(s.calls.at(-1).page_ref,{href:rates.href,target:rates.target});
  assert.equal(s.calls.at(-1).history.length,4);
  reply([iperf]);
  for (const text of ['不要打开测速','哪里看网络测速？','打开新窗口看网络测速','打开测速还是接口速率？']) {
    await ask(text);
    assert.equal(get('dialog').open,true);
    assert.equal(s.location.hash,rates.href);
  }
  reply([latency,iperf]);
  await ask('打开性能页面');
  assert.equal(get('dialog').open,true);
  assert.equal(find('destination').at(-2).dataset.href,latency.href);
  assert.deepEqual(find('new-window').slice(-2).map(link => link.href),['/#performance/latency','/#performance/iperf']);
  reply([latency]);
  await ask('请打开 DEV 的时延页面');
  assert.equal(s.calls.at(-1).page_ref,undefined,'ambiguous destinations must not carry the previous page forward');
  visit();
  assert.equal(get('dialog').open,false);
  assert.equal(s.location.hash,latency.href);
  assert.deepEqual(selected.at(-1),['ping-trend-device','dev']);
  await get('open').emit('click');
  reply([iperf]);
  await ask('请打开网络测速');
  visit();
  assert.equal(get('dialog').open,false);
  assert.equal(s.location.hash,iperf.href);
  await get('open').emit('click');
  await ask('打开对应窗口');
  assert.deepEqual(s.calls.at(-1).page_ref,{href:iperf.href,target:''});
  assert.equal(get('dialog').open,false);
  assert.equal(s.changes.length,0);
  assert.equal(s.reads.length,0);
  await get('open').emit('click');
  reply([{href:'#accounting/interfaces',target:rates.target}]);
  await ask('跳转到接口流量');
  visit();
  assert.deepEqual(selected.at(-1),['traffic-interface',rates.target]);
  assert.equal(ids.get('traffic-csv').hidden,true);
  assert.match(ids.get('traffic-result').textContent,/统计流量/);
  await get('open').emit('click');
  get('clear').emit('click');
  reply([{...latency,target:'host-3'}]);
  await ask('打开时延页面');
  assert.equal(s.calls.at(-1).page_ref,undefined);
  assert.equal(get('dialog').open,true);
  assert.equal(s.location.hash,'#accounting/interfaces');
  assert.match(get('status').textContent,/没有 host-3.*保留当前页面/);
  assert.equal(ids.get('ping-trend-device').value,'dev','unknown target must not select a guessed device');
  assert.equal(selected.length,3);
  assert.equal(s.changes.length,0);
}

async function main() {
  assert.doesNotMatch(script,/innerHTML|localStorage|sessionStorage|document\.cookie/);
  const localGPT = setup(true);
  localGPT.source = 'none';
  await localGPT.get('open').emit('click');
  await localGPT.pick('provider','openai');
  assert.equal(localGPT.get('local-keys').hidden,false);
  await localGPT.pick('key','sk-proj-fixture-personal','input');
  await localGPT.get('save-key').emit('click');
  assert.deepEqual(localGPT.calls.at(-1),{action:'save',api_key:'sk-proj-fixture-personal'});
  assert.equal(localGPT.get('key').value,'');
  assert.equal(localGPT.get('key').closest('label').hidden,true);
  const fresh = setup(true);
  fresh.source = localGPT.source;
  await fresh.get('open').emit('click');
  assert.equal(fresh.get('provider').value,'openai');
  assert.equal(fresh.get('key').closest('label').hidden,true);
  await fresh.pick('openai-model','gpt-6.2-sol');
  await fresh.get('test').emit('click');
  assert.deepEqual(fresh.calls.at(-1),{provider:'openai',model:'gpt-6.2-sol',use_local_key:true});
  await fresh.ask('查看拓扑');
  assert.equal(fresh.calls.at(-1).use_local_key,true);
  assert(!('api_key' in fresh.calls.at(-1)));
  await fresh.get('switch-key').emit('click');
  await fresh.pick('key','sk-proj-override-fixture','input');
  await fresh.get('test').emit('click');
  assert.equal(fresh.calls.at(-1).api_key,'sk-proj-override-fixture');
  await fresh.pick('provider','local');
  await fresh.get('test').emit('click');
  assert.deepEqual(fresh.calls.at(-1),{provider:'local',version:'1214'});
  await fresh.pick('provider','openai');
  fresh.window.confirm = () => true;
  await fresh.get('remove-key').emit('click');
  assert.deepEqual(fresh.calls.at(-1),{action:'remove'});
  assert.equal(fresh.get('key').closest('label').hidden,false);
  const gpt = setup(true);
  await gpt.get('open').emit('click');
  await gpt.pick('provider','openai');
  assert.equal(gpt.get('version').closest('label').hidden,true);
  assert.equal(gpt.get('base-url').closest('label').hidden,true);
  assert.equal(gpt.get('openai-model').closest('label').hidden,false);
  const before = gpt.calls.length;
  await gpt.pick('key','nms2_fixture','input');
  await gpt.get('test').emit('click');
  assert.equal(gpt.calls.length,before);
  assert.equal(gpt.get('connection').textContent,'未发送');
  assert.match(gpt.get('key-error').textContent,/nms2_.*网页管理令牌/);
  assert.equal(gpt.get('key').value,'');
  // Password managers may autofill a hidden, unused field on the local gateway.
  gpt.admin.value = 'sk-proj-fixture';
  await gpt.pick('key','sk-proj-fixture','input');
  assert.equal(gpt.get('key-error').textContent,'');
  await gpt.get('test').emit('click');
  assert.deepEqual(gpt.calls.at(-1),{provider:'openai',api_key:'sk-proj-fixture',model:'gpt-6-luna'});
  for (const model of ['gpt-6.2-sol','gpt-6.1-sol','gpt-5.4','gpt-5.4-mini','gpt-6-luna']) {
    await gpt.pick('openai-model',model);
    await gpt.ask('刚才发生了什么');
    assert.equal(gpt.calls.at(-1).model,model);
    assert.equal(gpt.calls.at(-1).api_key,'sk-proj-fixture');
    assert(!Object.hasOwn(gpt.calls.at(-1),'version'));
    assert.equal(gpt.get('connection').textContent,'已连接 · ' + model);
  }
  const calls = gpt.calls.length;
  await gpt.pick('provider','official');
  await gpt.get('test').emit('click');
  await gpt.pick('key','sk-proj-fixture','input');
  await gpt.get('test').emit('click');
  assert.equal(gpt.calls.length,calls);
  assert.equal(gpt.get('key').value,'');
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
  assert.match(manual.get('key-error').textContent,/两个输入框内容相同/);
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
  await verifyTables();
  await verifyProgress();
  await verifySamples();
  await verifyOperations();
  await verifyMatrixWindow();
  await verifyNavigation();
  console.log('助手 DOM 检查通过，覆盖授权、连接、历史、样本追溯、导航、测速、采集等待、受控确认、分片流、计时、断连与 JSON 兼容。');
}
main().catch(error => { console.error(error); process.exitCode = 1; });
