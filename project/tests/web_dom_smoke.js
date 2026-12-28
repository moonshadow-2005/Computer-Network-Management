const assert = require('node:assert/strict');
const fs = require('node:fs');
const vm = require('node:vm');

class ElementStub {
  constructor(tag = 'div') {
    this.tag = tag;
    this.children = [];
    this.attributes = {};
    this.handlers = {};
    this._text = '';
    this.value = '';
    this.style = {setProperty() {}};
  }

  append(...children) { this.children.push(...children); }
  before(node) { this.previousElementSibling = node; }
  get selectedIndex() { return this.children.findIndex(option => option.value === this.value); }
  replaceChildren(...children) { this.children = [...children]; this._text = ''; }
  setAttribute(name, value) { this.attributes[name] = String(value); }
  addEventListener(name, handler) { this.handlers[name] = handler; }
  showModal() { this.open = true; }
  close() { this.open = false; }
  set textContent(value) { this._text = String(value); this.children = []; }
  get textContent() { return this._text + this.children.map(child => child.textContent || '').join(''); }
}

function countNodes(root, tag) {
  let count = 0;
  const visit = node => {
    if (node.tag === tag) count += 1;
    for (const child of node.children || []) visit(child);
  };
  visit(root);
  return count;
}

function findNodes(root, tag) {
  const found = [];
  const visit = node => {
    if (node.tag === tag) found.push(node);
    for (const child of node.children || []) visit(child);
  };
  visit(root);
  return found;
}

async function checkMetricEvidence(context, state, metrics) {
  const get = id => context.document.getElementById(id);
  const select = get('metric-trend-interface'), dialog = get('metric-evidence');
  const content = () => get('metric-evidence-body').textContent;
  const first = {...metrics[0], valid:false, invalid_reason:'first_or_previous_invalid_sample',
    interval_start:null, source_sample_ids:[41], in_rate_bps:null, out_rate_bps:null};
  const measured = {...metrics[1], interval_start:first.sampled_at, source_sample_ids:[41,55],
    in_util_pct:0.0001, out_util_pct:0,
    in_delta_bytes:'125', out_delta_bytes:'250', in_rate_bps:100, out_rate_bps:200};
  const counters = [
    {sample_id:41, sampled_at:first.sampled_at, in_octets:'9007199254740993', out_octets:'18446744073709551365'},
    {sample_id:55, sampled_at:measured.sampled_at, in_octets:'9007199254741118', out_octets:'18446744073709551615'}
  ].map(row => ({...row, interface_id:measured.interface_id, query_status:'ok', data_source:'sample',
    sys_uptime_ticks:'1000', discontinuity_ticks:'0'}));
  const requests = [];
  state.counterQuery = async query => {
    assert.equal(query.get('interface_id'), measured.interface_id);
    const id = Number(query.get('sample_id'));
    requests.push(id);
    return counters.filter(row => row.sample_id === id);
  };
  async function buttons(...items) {
    state.metricRows = items;
    await select.handlers.change({target:select});
    return findNodes(get('metrics'),'button');
  }
  const [latest, initial] = await buttons(first, measured);
  const utilization = findNodes(get('metrics'),'span').find(node => node.title === '0.0001% / 0%');
  assert.equal(utilization.textContent, '<0.01% / 0.00%');
  assert.deepEqual(requests, [], 'loading trends must not fetch raw counters');
  assert.equal(latest.attributes['aria-haspopup'],'dialog');
  await latest.handlers.click();
  assert.ok(dialog.open);
  assert.deepEqual(requests,[41,55]);
  assert.match(content(),/一致/);
  assert.match(content(),/125 B × 8 ÷ 10 s = 100 bit\/s/);
  assert.match(content(),/250 B × 8 ÷ 10 s = 200 bit\/s/);
  assert.match(content(),/18446744073709551615/);
  assert.match(content(),/入 \/ 出利用率（记录值）.*0\.0001% \/ 0%/);
  dialog.close();
  await initial.handlers.click();
  assert.deepEqual(requests,[41,55,41]);
  assert.match(content(),/首次或前值无效/);
  assert.doesNotMatch(content(),/bit\/s/);

  async function inspect(fields = {}) {
    dialog.close();
    const [button] = await buttons({...measured, ...fields});
    await button.handlers.click();
    return content();
  }
  for (const ids of [null, [], [41,41], [55,41], [41,55,66], [41,2**53]]) {
    assert.match(await inspect({source_sample_ids:ids}), /编号/);
  }
  assert.deepEqual(requests,[41,55,41], 'bad references fail before fetching');
  assert.match(await inspect({data_source:'unknown'}), /来源不明确/);
  assert.deepEqual(requests,[41,55,41], 'unknown sources fail before fetching');
  assert.match(await inspect({in_util_pct:null,out_util_pct:null}), /记录值.*未知 \/ 未知/);
  assert.match(await inspect({out_delta_bytes:'1'}), /不符/);
  assert.match(await inspect({in_rate_bps:99}), /不符/);
  assert.doesNotMatch(await inspect({valid:false,invalid_reason:'sample_gap'}), /bit\/s/);
  const original = state.counterQuery;
  state.counterQuery = async query => (await original(query)).map(row => ({...row,
    sys_uptime_ticks:null, discontinuity_ticks:null, in_octets:counters[0].in_octets}));
  assert.match(await inspect({in_delta_bytes:'0',in_rate_bps:0}), /记录一致.*0 B × 8 ÷ 10 s = 0 bit\/s/);
  state.counterQuery = async query => (await original(query)).map(row => row.sample_id === 41 ? {...row,data_source:'live'} : row);
  assert.match(await inspect({valid:false,invalid_reason:'source_changed'}), /来源改变.*真实采集.*演示样例/);
  for (const change of [{interface_id:'other'}, {data_source:'live'}, {sample_id:999},
    {sampled_at:first.sampled_at}, {in_octets:'18446744073709551616'}, {out_octets:null},
    {in_octets:'1'}, {query_status:'timeout'}, {invalid_reason:'query_failed'},
    {discontinuity_ticks:'1'}, {sys_uptime_ticks:'0'}]) {
    state.counterQuery = async query => (await original(query)).map(row => row.sample_id===55 ? {...row,...change} : row);
    assert.doesNotMatch(await inspect(), /bit\/s|记录一致/, JSON.stringify(change));
  }
  state.counterQuery = async () => [];
  assert.match(await inspect(), /缺失/);
  state.counterQuery = async () => { throw new Error('sample error'); };
  assert.match(await inspect(), /读取失败/);

  // An old request may still finish after the dialog is closed and reopened.
  let release;
  const gate = new Promise(resolve => { release = resolve; });
  state.counterQuery = async query => { await gate; return original(query); };
  dialog.close();
  const pending = latest.handlers.click();
  dialog.close();
  state.counterQuery = original;
  await initial.handlers.click();
  release();
  await pending;
  assert.match(content(),/首次或前值无效/);
  assert.doesNotMatch(content(),/bit\/s/);
  select.value = 'dev:3';
  await select.handlers.change({target:select});
  assert.equal(dialog.open, false, 'changing interface must close the previous evidence');
  select.value = measured.interface_id;
  delete state.counterQuery;
  delete state.metricRows;
}

async function checkHistoryCounts() {
  const start = '2026-10-13T09:00:00Z', window = new ElementStub(), reply = new ElementStub();
  const row = {id:'host-1', observations:[], previous:{}, now:{n:5,good:5,replies:2,rtt:1.35,loss:60},
    points:[{n:3,good:3,replies:2,rtt:1.35,loss:100/3}, {n:2,good:2,replies:0,rtt:null,loss:100}]};
  const rate = {id:'r-0-1:2', device:'r-0-1', observations:[], previous:{},
    now:{n:3, good:3, util_count:1, util:0.0002, covered:10},
    points:[{n:2,good:2,util_count:1,util:0.0002}, {n:1,good:1,util_count:0,util:null}]};
  const data = {start, end:'2026-10-13T09:00:10Z', origin:Date.parse(start)/1000, slots:2, step:5,
    source:'sample', pings:[row], rates:[rate], events:[], configs:[]};
  let download;
  function create(tag) {
    const node = new ElementStub(tag);
    node.classList = {contains:cls => node.className?.split(' ').includes(cls)};
    if (tag === 'a') node.click = () => { download = node.href; };
    return node;
  }
  vm.runInNewContext(fs.readFileSync('app/web/analytics.js', 'utf8'), {
    window, location:{hash:''}, Node:ElementStub, URLSearchParams, Blob:require('node:buffer').Blob,
    URL:{createObjectURL:blob => blob}, setTimeout(){},
    document:{getElementById:create,createElement:create,createElementNS:(_,tag)=>create(tag)},
    fetch:async () => ({ok:true, json:async () => ({data})}),
  });
  const render = () => window.NmsAnalytics.inline(reply,{href:'#performance/history',metric:'rtt'});
  const save = text => {
    findNodes(reply,'button').find(node => node.textContent === text).handlers.click();
    return download.text();
  };
  await render();
  assert.match(findNodes(reply,'title')[0].textContent,/有效 2\/3/);
  assert.match(findNodes(reply,'table')[0].textContent,/2\/5/);
  assert.match(await save('导出分段 CSV'), /"往返时延","","0","2"/);
  assert.match(await save('导出 Markdown 报告'), /host-1 \| 5 \/ 5 \| 2 \| 1\.35 ms \| 60%/);
  const metric = findNodes(reply,'select')[0];
  metric.value = 'loss';
  metric.onchange();
  assert.match(findNodes(reply,'table')[0].textContent,/5\/5/);
  assert.match(await save('导出分段 CSV'), /"丢包率","100","2","2"/);
  metric.value = 'util';
  metric.onchange();
  assert.match(findNodes(reply,'title')[0].textContent,/<0\.001%.*有效 1\/2/);
  assert.match(findNodes(reply,'table')[0].textContent,/1\/3.*100%/);
  const utilization = await save('导出分段 CSV');
  assert.match(utilization, /"利用率","0\.0002","1","2"/);
  assert.match(utilization, /"利用率","","0","1"/);
  delete row.now.replies;
  delete rate.now.util_count;
  reply.replaceChildren();
  await render();
  assert.match(findNodes(reply,'table')[0].textContent,/2\/5/, 'old summary uses per-bucket reply counts');
  const oldMetric = findNodes(reply,'select')[0];
  oldMetric.value = 'util';
  oldMetric.onchange();
  assert.match(findNodes(reply,'table')[0].textContent,/1\/3/);
}

async function checkTrendFilters(context, state, pings, metrics) {
  const get = id => context.document.getElementById(id);
  const rtt = get('ping-rtt-chart'), loss = get('ping-loss-chart'), rates = get('metric-rate-chart');
  const points = chart => findNodes(chart, 'circle');
  const ping = () => get('ping-trend-device').handlers.change({target:get('ping-trend-device')});
  const metric = () => get('metric-trend-interface').handlers.change({target:get('metric-trend-interface')});
  const selected = get('metric-trend-interface');
  assert.equal(selected.value, 'r-0-1:2', 'skip the operational interface without samples');
  selected.value = 'dev:3';
  await metric();
  await context.refresh(true);
  assert.equal(selected.value, 'dev:3', 'do not override an explicit choice with no samples');
  assert.equal(points(rates).length, 0);
  selected.value = 'r-0-1:2';
  await metric();
  // A 12-day collection gap can occur with no failed query in between. Neither
  // the older valid point nor the invalid bookends should stretch the X axis.
  state.pingRows = [
    {...pings[2], sampled_at:'2026-10-13T10:04:00Z'},
    pings[1], pings[0],
    {...pings[2], sampled_at:'2026-10-13T09:56:00Z'},
    {...pings[0], sampled_at:'2026-10-01T10:00:00Z', rtt_ms:9876},
  ];
  await ping();
  for (const chart of [rtt, loss]) {
    const xs = points(chart).map(point => Number(point.attributes.cx));
    const width = Number(findNodes(chart, 'svg')[0].attributes.viewBox.split(' ')[2]);
    assert.equal(xs.length, 2);
    assert.ok(xs[1] - xs[0] > width * .6, 'valid points must fill the chart');
  }
  assert.doesNotMatch(rtt.textContent, /9876|999/);
  assert.match(get('ping-trend-history').textContent, /超时/);

  const segments = get('ping-trend-segments');
  assert.equal(segments.children.length, 2);
  segments.value = '1';
  const updates = [];
  context.NmsPerfMap = {
    loading:prefix => updates.push(prefix),
    readings:(_,row) => updates.push(row?.rtt_ms),
  };
  const pending = segments.handlers.change();
  assert.deepEqual(updates, ['ping'], 'clear the previous window before waiting for the same device');
  await pending;
  assert.deepEqual(updates, ['ping', 9876]);
  delete context.NmsPerfMap;
  assert.equal(points(rtt).length, 1);
  assert.match(rtt.textContent, /9876/);
  assert.equal(Date.parse(state.trendQueries.ping.get('to')), Date.parse('2026-10-01T10:00:01Z'));
  await get('ping-trend-auto').handlers.click();
  assert.equal(points(rtt).length, 2);
  state.pingRows = [pings[0], {...pings[1], sampled_at:'2026-10-13T10:05:00Z'}];
  await ping();
  assert.equal(countNodes(rtt,'polyline'), 1, 'five minutes exactly stays together');
  state.pingRows[1].data_source = 'live';
  await ping();
  assert.equal(points(rtt).length, 1, 'never join a live reading to demo data');

  // A measured total loss has no RTT, while zero delay/loss remain valid.
  state.pingRows = [
    {...pings[0], rtt_ms:0, loss_pct:0},
    {...pings[1], packets_received:0, rtt_ms:null, loss_pct:100},
    {...pings[3], packets_received:-1, rtt_ms:-1, loss_pct:101},
  ];
  await ping();
  assert.equal(points(rtt).length, 1);
  assert.equal(countNodes(rtt, 'polyline'), 0);
  assert.equal(points(loss).length, 2);
  assert.match(loss.textContent, /100(?:\.0+)?\s*%/);
  assert.doesNotMatch(loss.textContent, /108(?:\.0+)?\s*%/);
  // Ignore stale derived fields and never let bad counts create points.
  state.pingRows = [
    {...pings[0], packets_received:0, rtt_ms:999, loss_pct:0},
    {...pings[1], packets_received:5, rtt_ms:0, loss_pct:100},
    {...pings[3], packets_received:10, rtt_ms:null, loss_pct:null},
  ];
  await ping();
  assert.equal(points(rtt).length, 1);
  assert.equal(points(loss).length, 3);
  assert.match(get('ping-trend-history').textContent, /0 ms50%（按收发包数复算）.*未知100%/);
  assert.doesNotMatch(rtt.textContent, /999/);
  for (const fields of [{packets_sent:0}, {packets_sent:1.5}, {packets_received:null},
    {packets_received:11}, {packets_received:0.5}, {packets_received:false}]) {
    state.pingRows = [{...pings[0], ...fields}];
    await ping();
    assert.equal(points(rtt).length + points(loss).length, 0, JSON.stringify(fields));
  }
  state.pingRows = [{...pings[0],data_source:'live',sampled_at:'2020-01-01T00:00:00Z'}];
  await ping();
  assert.match(get('ping-trend-summary').textContent, /超过 5 分钟.*历史值/);
  state.pingRows = [pings[2], {...pings[3], sampled_at:'bad-timestamp'}];
  await ping();
  assert.equal(countNodes(rtt, 'svg') + countNodes(loss, 'svg'), 0);

  // A series of invalid rows can conceal a long gap between two valid rates.
  state.metricRows = [metrics[0], ...[2, 4].map(minute => ({
    ...metrics[2], sampled_at:`2026-10-13T10:0${minute}:00Z`,
  })), {...metrics[3], sampled_at:'2026-10-13T10:06:00Z', in_rate_bps:0, out_rate_bps:0}];
  await metric();
  assert.equal(points(rates).length, 2);
  assert.equal(countNodes(rates, 'polyline'), 0);
  assert.match(get('metrics').textContent, /采样间隔过长/);
  const candidates = ['empty', 'failed', 'measured'].map(interface_id =>
    ({interface_id, description:'ens3', data_source:'live', oper_status:'up'}));
  state.metricRows = [{...metrics[0],in_rate_bps:9932465,out_rate_bps:1600}];
  await metric();
  assert.match(get('metrics').textContent,/9\.93 Mbps.*1\.6 kbps/);
  assert.match(rates.textContent,/9\.93 Mbps（9932465 bit\/s）/);
  const invalid = {...metrics[2],interface_id:'failed'};
  const zero = {...metrics[0],interface_id:'measured',in_rate_bps:0,out_rate_bps:0};
  assert.equal(context.preferredRateInterface(candidates, [invalid, zero]), 'measured');
  assert.equal(context.preferredRateInterface(candidates, [invalid]), 'failed');
  assert.equal(context.preferredRateInterface(candidates, []), 'empty');
  state.metricRows = [metrics[2], {...metrics[3], in_rate_bps:-1, out_rate_bps:Infinity}];
  await metric();
  assert.equal(countNodes(rates, 'svg'), 0);
  delete state.pingRows;
  delete state.metricRows;

  for (const prefix of ['ping', 'metric']) {
    const control = key => get(`${prefix}-trend-${key}`);
    const submit = () => control('form').handlers.submit({preventDefault() {}});
    await control('manual').handlers.click();
    assert.equal(control('form').hidden, false);
    control('from').value = '2026-10-13T18:00:00';
    control('to').value = '2026-10-13T17:59:59';
    const before = state.trendQueries[prefix];
    await submit();
    assert.ok(control('error').textContent);
    assert.equal(state.trendQueries[prefix], before, 'reject reversed ranges before fetching');
    control('to').value = '2026-10-13T18:00:11';
    await submit();
    const query = state.trendQueries[prefix];
    assert.equal(query.get('limit'), '500');
    assert.equal(Date.parse(query.get('from')), Date.parse('2026-10-13T10:00:00Z'));
    assert.equal(Date.parse(query.get('to')), Date.parse('2026-10-13T10:00:11Z'));
    control('from').value = '2026-10-13T17:30:00';
    await context.refresh(true);
    assert.equal(control('from').value, '2026-10-13T17:30:00');
    assert.equal(state.trendQueries[prefix].toString(), query.toString());
    assert.equal(points(prefix === 'ping' ? rtt : rates).length, prefix === 'ping' ? 2 : 4);
    await control('auto').handlers.click();
    assert.equal(control('form').hidden, true);
    const automatic = state.trendQueries[prefix];
    assert.equal(automatic.get('limit'), '120');
    assert.ok(!automatic.has('from') && !automatic.has('to'));
  }
}

async function main() {
  await checkHistoryCounts();
  const elements = new Map();
  const document = {
    getElementById(id) {
      if (!elements.has(id)) elements.set(id, new ElementStub(id));
      return elements.get(id);
    },
    createElement(tag) { return new ElementStub(tag); },
    createElementNS(_namespace, tag) { return new ElementStub(tag); },
    createTextNode(text) { const node = new ElementStub('#text'); node.textContent = text; return node; },
  };
  const devices = [
    {device_id:'r-0-1', node_id:'R1', address:'192.168.0.1', role:'router-candidate', data_source:'document'},
    {device_id:'host-1', address:'192.168.1.1', role:'test-host', data_source:'document'},
    {device_id:'sample-router', address:'192.0.2.10', role:'sample', data_source:'sample'},
    {device_id:'sample-host-1', address:'192.0.2.11', role:'sample', data_source:'sample'},
  ];
  const pings = [0, 1, 2, 3].map(index => ({
    sample_id:index+1, device_id:'host-1', target:'192.168.1.1',
    sampled_at:`2026-10-13T10:00:${String(index*10).padStart(2, '0')}Z`,
    query_status:index === 2 ? 'timeout' : 'ok', rtt_ms:index === 2 ? 999 : index+1,
    packets_sent:10, packets_received:10-index,
    loss_pct:index === 2 ? 0 : index*10, data_source:'sample',
  }));
  const metrics = [0, 1, 2, 3].map(index => ({
    metric_id:index+1, interface_id:'r-0-1:2',
    sampled_at:`2026-10-13T10:00:${String(index*10).padStart(2, '0')}Z`,
    in_rate_bps:index === 2 ? 999 : 100+index*10,
    out_rate_bps:index === 2 ? 999 : 200+index*10,
    in_util_pct:null, out_util_pct:null, valid:index !== 2,
    invalid_reason:index === 2 ? 'sample_gap' : null, data_source:'sample',
  }));
  const taskId = 'task-live-12345678';
  const state = {failPing:false, failMetrics:false, failConfigDiff:false, failTaskCancel:true, failCollect:false,
    failHealth:false, failAuth:false, failScan:false, scanSensors:[],
    health:{live_enabled:true,service_probe_enabled:true,iperf3_enabled:true,
      iperf3_allowed_devices:['host-1','host-2']},
    baselineItems:[{device_id:'host-1',port:22,protocol:'tcp',allowed:true,note:'course SSH service',data_source:'configured'}],
    failRoutes:false, deferNextRoutes:false, routeDeferredStarted:false, routeGate:null, trafficRequest:null,
    configDiffRequests:[], faultFilters:[], faultAcks:[], securityRequests:[], performanceRequests:[], taskCancelRequests:[],
    collectRequests:[], riskQueries:[], trendQueries:{},
    taskItems:[{task_id:taskId,type:'iperf3',task_state:'running',client_device_id:'host-1',server_device_id:'host-2',
      result:null,finished_at:null,error:null,data_source:'live'},
      {task_id:'task-past-1',type:'iperf3',task_state:'succeeded',client_device_id:'host-1',server_device_id:'host-2',
       result:{received_bps:9932465},finished_at:'2026-10-13T10:00:30Z',data_source:'live'}], faultAcked:false,
    writeLimitRequests:[]};
  state.writeLimits = {global_enabled:true, updated_at:null, updated_by:null,
    persistence:'配置保存在数据库 metadata 表。',
    scopes:['events_ack','risks_ack','baselines','probe','iperf','collect','settings'].map(scope => ({
      scope,label:scope,note:`${scope} note`,enabled:true,limit:30,window_s:60,
      default_limit:30,default_window_s:60}))};
  const faultEvent = {event_id:42,device_id:'host-1',type:'ping_unreachable',state:'active',alarm_state:'confirmed',alarm_reason:'连续三次丢包',
    first_seen:'2026-10-13T10:00:00Z',last_seen:'2026-10-13T10:00:20Z',recovered_at:null,
    evidence_sample_ids:Array.from({length:5000}, (_, index) => index + 1),data_source:'live'};
  const reply = data => ({ok:true, status:200, json:async () => ({status:'ok', data})});
  function trendReply(prefix, query, rows) {
    state.trendQueries[prefix] = query;
    const items = query.has('from') ? rows.filter(row =>
      Date.parse(row.sampled_at) >= Date.parse(query.get('from')) &&
      Date.parse(row.sampled_at) < Date.parse(query.get('to'))) : rows;
    return reply({items, total:items.length});
  }
  const empty = {items:[], total:0};
  const fetch = async (url, options = {}) => {
    const path = new URL(url, 'http://local').pathname;
    if (path.endsWith('/health')) {
      if (state.failHealth) throw new Error('fixture health failure');
      return reply(state.health);
    }
    if (path.endsWith('/security/scan-status')) {
      if (state.failScan) throw new Error('fixture scan failure');
      return reply({items:state.scanSensors,note:'没有告警也不等于没有扫描。'});
    }
    if (path.endsWith('/security/scan-windows')) return reply({items:[{
      source_ip:'198.51.100.20',source_scope:'external',target_ip:'192.168.0.100',
      window_start:'2026-11-15T01:00:00Z',window_seconds:60,port_count:8,ports:[20,21,22,23,24,25,26,27],
      ports_truncated:false,syn_packets:8,active_minutes:1,last_seen:'2026-11-15T01:00:05Z',data_source:'sample'}],
      total:1,note:'构造的扫描窗口，非现场攻击。'});
    if (options.method === 'POST' && state.failAuth) {
      return {ok:false, status:401, json:async () => ({status:'error', error:{message:'invalid admin token'}})};
    }
    if (path.endsWith('/security/policy')) return reply({
      risk_level:'warning',risk_level_note:'本项目只输出警告级线索。',
      scan:{source_note:'采用传感器实际配置。',fast_window_seconds:60,fast_port_threshold:12,slow_window_seconds:900,slow_port_threshold:20,
        slow_active_minutes:3,quiet_seconds:300,coverage:'仅本机地址',limitations:'不覆盖 UDP 与无 SYN 扫描'},
      service_probe:{protocols:['tcp'],timeout_s:1.0,requires_baseline:true,
        writes_history:['service_checks','service_changes']},
      utilization:{threshold_pct:80,consecutive_samples:3,basis:'不归属攻击来源'},
      actors:['token','local-gateway','system'],actor_note:'技术写入方，不是经过验证的操作人身份。'});
    if (path.endsWith('/security/service-changes')) return reply({items:[{
      change_id:2,device_id:'host-1',port:22,protocol:'tcp',change_type:'opened',from_state:'closed',
      to_state:'open',observed_at:'2026-10-13T10:01:00Z',data_source:'live'},{
      change_id:1,device_id:'host-2',port:80,protocol:'tcp',change_type:'closed',from_state:'unavailable',
      to_state:'closed',observed_at:'2026-10-13T10:00:00Z',data_source:'live'}],total:2,
      note:'只记录已登记基线端口的状态变化。'});
    if (options.method === 'DELETE' && path.startsWith('/api/v1/service-baselines/')) {
      const [, , , , device, port] = path.split('/');
      state.securityRequests.push({path, method:options.method, token:options.headers?.['X-Admin-Token']});
      state.baselineItems = state.baselineItems.filter(item =>
        !(item.device_id === decodeURIComponent(device) && item.port === Number(port)));
      return reply({deleted:true, note:'只删除期望配置；历史检查和风险记录保留。'});
    }
    if (path.endsWith('/overview')) return reply({
      counts:{devices:2, machines:2, interfaces:1, active_events:2, confirmed_alarms:1, observation_events:1, open_risks:1, unresolved_risks:1, sample_unresolved_risks:1},
      recent_alarms:[faultEvent],
      recent_unresolved_risks:[{risk_id:5,device_id:'host-1',rule_id:'sample-rule',level:'warning',
        state:'open',last_seen:'2026-10-13T10:01:00Z',data_source:'sample'}]});
    if (path.endsWith('/devices')) return reply({items:devices});
    if (path.endsWith('/interfaces')) return reply({items:[{
      interface_id:'dev:3', device_id:'dev', description:'ens4', admin_status:'up', oper_status:'up',
      reference_speed_bps:null, sampled_at:'2026-10-13T10:00:30Z', query_status:'ok', data_source:'sample',
    }, {
      interface_id:'r-0-1:2', device_id:'r-0-1', description:'eth0', admin_status:'up', oper_status:'up',
      reference_speed_bps:1000000, sampled_at:'2026-10-13T10:00:30Z', query_status:'ok', data_source:'sample',
    }]});
    if (path.endsWith('/routes')) {
      if (state.deferNextRoutes) {
        state.deferNextRoutes = false;
        state.routeDeferredStarted = true;
        return state.routeGate;
      }
      if (state.failRoutes) return {ok:false, status:503, json:async () => ({status:'error', error:{message:'fixture route failure'}})};
      return reply({items:[]});
    }
    if (path.endsWith('/topology')) return reply({nodes:[
      {node_id:'r-0-1',address:'192.168.0.1',role:'router-candidate'},
      {node_id:'subnet-1',label:'192.168.1.0/24',role:'subnet'}],
      edges:[{source:'r-0-1',target:'subnet-1',kind:'ip_subnet',interface_id:'r-0-1:2',address:'192.168.1.254',
        mask:'255.255.255.0',basis:'SNMP address table',sampled_at:'2026-10-13T10:00:00Z',data_source:'sample'}],
      identity_candidates:[],note:'sample'});
    if (path.endsWith('/interface-addresses')) return reply({items:[{interface_id:'r-0-1:2',
      address:'192.168.1.254',mask:'255.255.255.0',network:'192.168.1.0/24',sampled_at:'2026-10-13T10:00:00Z',data_source:'sample'}]});
    if (path.endsWith('/diagnostics')) return reply({items:[{device_id:'host-1',stale:false,data_source:'sample',
      findings:[{summary:'本次收到 ICMP 响应',next_steps:['检查历史与来源'],data_source:'sample',sampled_at:'2020-01-01T00:00:00Z'},
        {summary:'异常接口',alarm_state:'confirmed',next_steps:['核对对端'],data_source:'live',
          related_down_interfaces:[{interface_id:'host-1:3',address_id:91}]}]},
      {device_id:'host-2',stale:false,data_source:'sample',findings:[]}]});
    if (path.endsWith('/collector-runs')) return reply({items:[{
      run_id:882, started_at:'2026-12-22T00:00:00Z', finished_at:'2026-12-22T00:01:13Z', state:'partial',
      details:[{device_id:'host-1',status:'ok'}, {device_id:'host-2',status:'error',reason:'fixture timeout'}]
    }],total:1});
    if (path.endsWith('/traffic/pairs')) return reply({items:[{client_device_id:'host-1',server_device_id:'host-2',
      received_bytes:'2300000',task_count:1,task_ids:['sample-task'],data_source:'sample'}],note:'仅统计成功 iperf3 测试'});
    if (path.endsWith('/config-snapshots')) {
      const deviceId = new URL(url, 'http://local').searchParams.get('device_id');
      const items = [
        {snapshot_id:1, device_id:'r-0-1', sampled_at:'2026-10-13T10:00:00Z',
          content:{interfaces:{'r-0-1:2':{description:'eth0-old'}}, routes:{}}, data_source:'sample'},
        {snapshot_id:2, device_id:'r-0-1', sampled_at:'2026-10-13T10:01:00Z',
          content:{interfaces:{'r-0-1:2':{description:'eth0'}}, routes:{}}, data_source:'sample'},
        {snapshot_id:3, device_id:'sample-router', sampled_at:'2026-10-13T10:02:00Z',
          content:{interfaces:{'sample-router:1':{description:'sample-old'}}, routes:{}}, data_source:'sample'},
        {snapshot_id:4, device_id:'sample-router', sampled_at:'2026-10-13T10:03:00Z',
          content:{interfaces:{'sample-router:1':{description:'sample-new'}},
            routes:{'sample-route-1':{destination:'192.0.2.0'}}}, data_source:'sample'},
      ];
      return reply({items:deviceId ? items.filter(item => item.device_id === deviceId) : items});
    }
    if (path.endsWith('/config-diff')) {
      const query = new URL(url, 'http://local').searchParams;
      const request = {before_id:query.get('before_id'), after_id:query.get('after_id')};
      state.configDiffRequests.push(request);
      if (state.deferDiff) await new Promise(resolve => {state.releaseDiff = resolve;});
      if (state.partialDiff) return reply({device_id:'r-0-1',before_id:1,after_id:2,data_source:'live',
        incomplete_sections:['addresses'],changes:[]});
      if (state.failConfigDiff) {
        return {ok:false, status:503, json:async () => ({status:'error', error:{message:'fixture diff failure'}})};
      }
      const isSample = request.before_id === '3';
      const changes = isSample ? [
        {kind:'interfaces', id:'sample-router:1', change:'changed',
          before:{description:'sample-old'}, after:{description:'sample-new'}},
        {kind:'routes', id:'sample-route-1', change:'added', before:null, after:{destination:'192.0.2.0'}},
      ] : [{kind:'interfaces', id:'r-0-1:2', change:'changed',
        before:{description:'eth0-old'}, after:{description:'eth0'}}];
      return reply({device_id:isSample ? 'sample-router' : 'r-0-1', before_id:Number(request.before_id), after_id:Number(request.after_id),
        data_source:'sample', changes});
    }
    if (path.endsWith('/service-baselines')) {
      if (options.method === 'POST') {
        const request = {path, method:options.method, token:options.headers?.['X-Admin-Token'], body:JSON.parse(options.body)};
        state.securityRequests.push(request);
        state.baselineItems = state.baselineItems.filter(item => item.device_id !== request.body.device_id || item.port !== request.body.port);
        state.baselineItems.push({...request.body,data_source:'configured'});
        return reply({...request.body, data_source:'configured'});
      }
      return reply({items:state.baselineItems,total:state.baselineItems.length});
    }
    if (path.endsWith('/security/probe')) {
      const request = {path, method:options.method, token:options.headers?.['X-Admin-Token'], body:JSON.parse(options.body)};
      state.securityRequests.push(request);
      return reply({state:'unavailable', error:'fixture timeout'});
    }
    if (path.endsWith('/tasks/iperf3')) {
      const request = {path, method:options.method, token:options.headers?.['X-Admin-Token'], body:JSON.parse(options.body)};
      state.performanceRequests.push(request);
      return reply({task_id:'task-sample', task_state:'queued'});
    }
    if (path.endsWith('/collect')) {
      state.collectRequests.push({path, method:options.method, token:options.headers?.['X-Admin-Token'], body:options.body});
      if (state.deferCollect) await new Promise(resolve => {state.releaseCollect = resolve;});
      if (state.failCollect) {
        state.failCollect = false;
        return {ok:false, status:503, json:async () => ({status:'error', error:{message:'fixture collect failure'}})};
      }
      return reply({run_id:7, state:'completed'});
    }
    if (path.startsWith('/api/v1/tasks/') && path.endsWith('/cancel')) {
      state.taskCancelRequests.push({path, method:options.method, token:options.headers?.['X-Admin-Token']});
      if (state.failTaskCancel) {
        state.failTaskCancel = false;
        return {ok:false, status:503, json:async () => ({status:'error', error:{message:'fixture cancel failure'}})};
      }
      state.taskItems = state.taskItems.map(task => task.task_id === taskId ? {...task, task_state:'cancelled'} : task);
      return reply(state.taskItems[0]);
    }
    if (path === '/api/v1/tasks') return reply({items:state.taskItems, total:state.taskItems.length});
    if (path.startsWith('/api/v1/risks/') && path.endsWith('/acknowledge')) {
      state.securityRequests.push({path, method:options.method, token:options.headers?.['X-Admin-Token']});
      return reply({risk_id:5, state:'acknowledged'});
    }
    if (path.endsWith('/service-checks')) return reply({items:[
      {check_id:2, device_id:'host-1', port:22, observed_at:'2026-10-13T10:01:00Z',
        state:'open', error:null, data_source:'live'},
      {check_id:1, device_id:'host-1', port:22, observed_at:'2026-10-13T10:00:00Z',
        state:'unavailable', error:'TCP connect did not confirm port state', data_source:'sample'},
    ]});
    if (path.endsWith('/ping-samples')) {
      const query = new URL(url, 'http://local').searchParams;
      state.faultFilters.push({kind:'ping', device_id:query.get('device_id')});
      if (state.failPing && query.has('device_id')) {
        return {ok:false, status:503, json:async () => ({status:'error', error:{message:'fixture failure'}})};
      }
      if (query.get('limit') === '30') return reply({items:pings}); // Fault history
      return trendReply('ping', query, state.pingRows || pings);
    }
    if (path.startsWith('/api/v1/events/') && path.endsWith('/acknowledge')) {
      state.faultAcks.push({path, method:options.method, token:options.headers?.['X-Admin-Token']});
      state.faultAcked = true;
      return reply({...faultEvent, acknowledged_at:'2026-10-13T10:01:00Z'});
    }
    if (path.endsWith('/events')) {
      const query = new URL(url, 'http://local').searchParams;
      state.faultFilters.push({kind:'events', device_id:query.get('device_id')});
      if (query.get('state')==='recovered') return reply({items:[{...faultEvent,event_id:11,state:'recovered',alarm_state:'recovered'}], total:1});
      if (state.bridgeEvents) return reply({items:state.bridgeEvents,total:state.bridgeEvents.length});
      return reply({items:[{...faultEvent,event_id:31,alarm_state:'observation',alarm_reason:'不属于课程网络'}, {...faultEvent,
        evidence_sample_ids:faultEvent.evidence_sample_ids.slice(0, Number(query.get('evidence_limit') || 5000)),
        evidence_count:5000,
        acknowledged_at:state.faultAcked ? '2026-10-13T10:01:00Z' : null}], total:2});
    }
    if (path.endsWith('/risks')) {
      state.riskQueries.push(new URL(url, 'http://local').search);
      if (new URL(url,'http://local').searchParams.get('state') === 'resolved') return reply(empty);
      return reply({items:[{risk_id:5,device_id:'host-1',rule_id:'sample-rule',
        level:'warning',state:'open',last_seen:'2026-10-13T10:01:00Z',data_source:'sample',
        evidence:{summary:'证据摘要'.repeat(100),basis:'不应在主页完整展开的原始字段'}}],total:1});
    }
    if (path.endsWith('/counter-samples')) {
      assert.equal(options.method || 'GET', 'GET');
      const items = await state.counterQuery(new URL(url, 'http://local').searchParams);
      return reply({items,total:items.length});
    }
    if (path.endsWith('/metrics')) {
      if (state.failMetrics) return {ok:false, status:503, json:async () => ({status:'error', error:{message:'fixture failure'}})};
      if (new URL(url,'http://local').searchParams.get('interface_id') === 'dev:3') return reply(empty);
      return trendReply('metric', new URL(url, 'http://local').searchParams, state.metricRows || metrics);
    }
    if (path.endsWith('/traffic')) {
      const query = new URL(url, 'http://local').searchParams;
      state.trafficRequest = Object.fromEntries(query.entries());
      if (state.deferTraffic) {
        state.deferTraffic = false;
        await new Promise(resolve => {state.releaseTraffic = resolve;});
      }
      return reply({interface_id:'r-0-1:2', observation_point:'r-0-1:2', from:query.get('from'), to:query.get('to'),
        direction:query.get('direction'), in_bytes:null, out_bytes:'400', coverage_pct:100, complete:true,
        metric_sample_ids:[3], invalid_intervals:[], covered_s:10, uncovered_s:0, out_avg_bps:320, data_source:'sample', note:'sample fixture'});
    }
    if (path.endsWith('/settings/write-limits')) {
      if (options.method === 'PUT') {
        const body = JSON.parse(options.body);
        state.writeLimitRequests.push({path, method:'PUT', token:options.headers?.['X-Admin-Token'], body});
        Object.assign(state.writeLimits, {global_enabled:body.global_enabled,
          updated_at:'2026-10-13T10:00:00Z', updated_by:'fixture-actor',
          scopes:state.writeLimits.scopes.map(scope => body.scopes?.[scope.scope]
            ? {...scope, ...body.scopes[scope.scope]} : scope)});
      }
      if (state.deferLimitRead && options.method !== 'PUT') {
        const previous = JSON.parse(JSON.stringify(state.writeLimits));
        await new Promise(resolve => {state.finishLimitRead = resolve;});
        return reply(previous);
      }
      return reply(state.writeLimits);
    }
    return reply(empty);
  };

  const context = {document, Node:ElementStub, fetch, URL, URLSearchParams,
    NmsRequest:async (url,options) => {const response=await fetch(url,options);return {response,body:await response.json()};}};
  vm.runInNewContext(fs.readFileSync('app/web/app.js', 'utf8'), context);
  await new Promise(resolve => setTimeout(resolve, 20));
  for (const [bps,expected] of [[0,'0 bit/s'],[0.001,'<0.01 bit/s'],[999,'999 bit/s'],
      [1000,'1 kbps'],[999999,'1 Mbps'],[9932465,'9.93 Mbps'],[1e9,'1 Gbps'],[1e12,'1 Tbps'],
      [null,'未知'],[NaN,'未知'],[Infinity,'未知'],[-1,'未知']]) {
    assert.equal(context.formatRate(bps),expected);
  }
  assert.match(elements.get('interfaces').textContent,/1 Mbps/);
  const received = findNodes(elements.get('tasks'),'span').find(n => n.textContent === '9.93 Mbps');
  assert.equal(received.title,'9932465 bit/s');
  assert.match(elements.get('scan-summary').textContent,/尚未接入.*无法判断/);
  assert.match(elements.get('dash-status').textContent,/实时采集已启用/);
  assert.match(elements.get('dash-events').textContent,/主机连续不可达/);
  assert.equal(elements.get('count-events').textContent,'1');
  assert.equal(elements.get('confirmed-total').textContent,'1');
  assert.equal(elements.get('observation-total').textContent,'1');
  assert.equal(elements.get('history-total').textContent,'1');
  assert.match(elements.get('event-observations').textContent,/不属于课程网络/);
  assert.doesNotMatch(elements.get('events').textContent,/不属于课程网络/);
  assert.match(elements.get('dash-risks').textContent,/待处理/);
  assert.match(elements.get('risk-summary').textContent,/1 条演示/);
  assert.match(elements.get('risk-groups').textContent,/其他待核实 · 0/);
  assert.match(elements.get('runs').textContent,/#882.*73 秒.*1 \/ 2 项正常.*host-2.*fixture timeout.*host-1/);
  assert.match(elements.get('scan-windows').textContent,/198\.51\.100\.20.*配置网段外.*演示样例/);
  assert.match(elements.get('write-limit-note').textContent,/7 类写操作.*尚未保存过修改/);
  assert.equal(findNodes(elements.get('write-limit-rows'), 'tr').length, 8);
  assert.equal(findNodes(elements.get('write-limit-rows'), 'input').length, 21);
  assert.equal(elements.get('save-write-limits').disabled, false);
  assert.equal(elements.get('reset-write-limits').disabled, false);
  assert.match(elements.get('write-limit-rows').textContent,/events_ack/);
  const bridge = {...faultEvent,type:'interface_oper_down',interface_id:'r-0-2:12',
    interface_context:{description:'virbr0',data_source:'live'},alarm_state:'observation'};
  state.bridgeEvents = [bridge,{...bridge,event_id:51,alarm_state:'confirmed'},
    {...bridge,event_id:52,data_source:'sample'},{...bridge,event_id:53,interface_context:null}];
  await context.loadFaultHistory('');
  assert.equal(elements.get('confirmed-total').textContent,'1');
  assert.equal(elements.get('observation-total').textContent,'3');
  assert.match(elements.get('fault-filter-summary').textContent,/virbr0 虚拟桥 1 条，其他 2 条/);
  assert.match(elements.get('event-observations').textContent,/虚拟桥观察/);
  assert.match(elements.get('events').textContent,/virbr0.*故障告警/);
  assert.doesNotMatch(elements.get('events').textContent,/虚拟桥观察/);
  state.bridgeEvents = null;
  state.scanSensors = [{sensor_id:'demo-sensor',device_id:'dev',data_source:'sample',effective_state:'running',
    config:{target_addresses:['192.168.0.100'],internal_networks:[],fast_port_threshold:8,slow_port_threshold:20,slow_active_minutes:3},
    counters:{syn_packets:8,kernel_drops:0,capacity_drops:0,clock_gaps:0},updated_at:'2026-11-15T01:00:06Z',last_packet_at:null}];
  await elements.get('refresh').handlers.click();
  assert.match(elements.get('scan-summary').textContent,/尚未接入.*无法判断.*演示样例不代表现场观测/);
  state.scanSensors[0].data_source='live';state.scanSensors[0].effective_state='stale';
  await elements.get('refresh').handlers.click();
  assert.match(elements.get('scan-sensors').textContent,/心跳过期/);
  assert.match(elements.get('scan-summary').textContent,/真实监听 0\/1/);
  assert.match(elements.get('scan-summary').textContent,/无法排除外部扫描/);
  assert.match(elements.get('scan-summary').textContent,/仅 DEV 入站 TCP SYN.*0\/1 个目标地址/);
  state.scanSensors.push({...state.scanSensors[0],sensor_id:'second',effective_state:'running'});
  await elements.get('refresh').handlers.click();
  assert.match(elements.get('scan-summary').textContent,/真实监听 1\/2.*1\/1 个目标地址正常监听.*UDP/);
  assert.match(elements.get('dash-status').textContent,/仅 DEV 入站 TCP SYN/);
  state.scanSensors.push({...state.scanSensors[1],device_id:'host-2',config:{target_addresses:['192.0.2.10']}});
  await elements.get('refresh').handlers.click();
  assert.match(elements.get('scan-summary').textContent,/仅 监听主机 入站 TCP SYN.*2\/2 个目标地址/);
  state.failScan=true;
  await elements.get('refresh').handlers.click();
  assert.match(elements.get('scan-summary').textContent,/状态未知.*不能据此判断没有扫描/);
  assert.equal(elements.get('scan-sensors').textContent,'');
  state.failScan=false;state.scanSensors=[];
  await elements.get('refresh').handlers.click();

  assert.equal(context.preferredObservation([
    {interface_id:'lo',description:'lo',data_source:'live',oper_status:'up'},
    {interface_id:'bridge',description:'virbr0',data_source:'live',oper_status:'up'},
    {interface_id:'normal',description:'ens3',data_source:'live',oper_status:'up'},
  ]), 'normal');
  const success = {
    pingLines:countNodes(elements.get('ping-rtt-chart'), 'polyline') + countNodes(elements.get('ping-loss-chart'), 'polyline'),
    pingPoints:countNodes(elements.get('ping-rtt-chart'), 'circle') + countNodes(elements.get('ping-loss-chart'), 'circle'),
    rateLines:countNodes(elements.get('metric-rate-chart'), 'polyline'),
    ratePoints:countNodes(elements.get('metric-rate-chart'), 'circle'),
  };
  assert.deepEqual(success, {pingLines:2, pingPoints:6, rateLines:2, ratePoints:6});
  assert.match(elements.get('metric-trend-summary').textContent, /无效 1 条/);
  assert.match(elements.get('ping-trend-summary').textContent, /来源 演示样例/);
  assert.ok(elements.get('ping-trend-device').children.some(option => option.value === 'sample-host-1'));
  assert.ok(!elements.get('ping-trend-device').children.some(option => option.value === 'sample-router'));
  await checkTrendFilters(context, state, pings, metrics);
  await checkMetricEvidence(context, state, metrics);
  assert.match(elements.get('baselines').textContent, /host-1.*22.*是.*course SSH service.*手动配置/);
  assert.match(elements.get('service-checks').textContent, /开放/);
  assert.match(elements.get('service-checks').textContent, /真实采集/);
  assert.match(elements.get('service-checks').textContent, /未知（未能确认）/);
  assert.match(elements.get('service-checks').textContent, /TCP connect did not confirm port state/);
  assert.match(elements.get('security-policy').textContent, /本项目只输出警告级线索/);
  assert.match(elements.get('security-policy').textContent, /采用传感器实际配置。60 秒内 ≥12 个 TCP 端口/);
  assert.match(elements.get('security-policy').textContent, /不是经过验证的操作人身份/);
  assert.match(elements.get('service-changes').textContent, /host-2.*80.*tcp.*由未知转为关闭/);
  assert.match(elements.get('service-changes').textContent, /host-1.*22.*tcp.*由关闭转为开放/);
  assert.match(elements.get('service-changes').textContent, /关闭（连接被拒绝） → 开放/);
  assert.match(elements.get('interface-addresses').textContent, /192.168.1.254.*255.255.255.0.*演示样例/);
  assert.equal(countNodes(elements.get('topology-diagram'),'svg'),1);
  assert.match(elements.get('topology-summary').textContent,/1 条采样子网关系/);
  assert.match(elements.get('diagnostics').textContent,/历史样本.*ICMP/);
  assert.match(elements.get('diagnostics').textContent,/已核实 · 异常接口.*host-1:3（地址记录 #91）.*历史样本/);
  assert.doesNotMatch(elements.get('diagnostics').textContent,/\[object Object\]/);
  assert.ok(!elements.get('diagnostics').textContent.includes('未取得诊断样本'));
  assert.equal(elements.get('diagnostics-no-sample').hidden,false);
  assert.match(elements.get('diagnostics-no-sample-summary').textContent,/其余 1 台未取得诊断样本/);
  assert.match(elements.get('diagnostics-no-sample-list').textContent,/host-2/);

  const filterBar = elements.get('interfaces').previousElementSibling;
  const interfaceFilter = findNodes(filterBar,'select')[0];
  assert.match(interfaceFilter.textContent,/R1 · r-0-1/);
  assert.equal(filterBar.hidden, false);
  interfaceFilter.value = 'r-0-1';
  interfaceFilter.handlers.change();
  assert.match(filterBar.textContent,/1 \/ 2/);
  assert.doesNotMatch(elements.get('interfaces').textContent,/ens4/);
  assert.match(elements.get('interfaces').textContent,/eth0/);
  await context.refresh(true);
  assert.equal(interfaceFilter.value,'r-0-1','local filter survives background refresh');
  assert.equal(elements.get('metric-trend-interface').children.length,2);
  interfaceFilter.value = '';
  interfaceFilter.handlers.change();
  assert.match(elements.get('interfaces').textContent,/ens4/);

  document.getElementById('config-diff-summary').textContent = '保留比较结果';
  await context.refresh(true);
  assert.equal(elements.get('config-diff-summary').textContent, '保留比较结果');
  const beforeSnapshot = document.getElementById('config-diff-before');
  const afterSnapshot = document.getElementById('config-diff-after');
  const diffSubmit = document.getElementById('config-diff-submit');
  document.getElementById('config-diff-device').value = 'r-0-1';
  assert.equal(beforeSnapshot.disabled, false);
  assert.equal(afterSnapshot.disabled, false);
  assert.equal(diffSubmit.disabled, false);
  await elements.get('config-diff-form').handlers.submit({preventDefault() {}});
  assert.deepEqual(state.configDiffRequests, [{before_id:'1', after_id:'2'}]);
  assert.match(elements.get('config-diff-summary').textContent, /r-0-1：快照 #1 → #2，1 处变化；来源 演示样例/);
  assert.match(elements.get('config-diff-changes').textContent, /接口[\s\S]*变化[\s\S]*eth0-old[\s\S]*eth0/);
  const portChange = {change:'changed',
    before:{description:'eth2',oper_status:'up',reference_speed_bps:10000000},
    after:{description:'eth2',oper_status:'down',reference_speed_bps:100000000}};
  assert.equal(context.describeSnapshotFields(portChange,'before'),'运行状态 开启 · 参考速率 10 Mbps');
  assert.equal(context.describeSnapshotFields(portChange,'after'),'运行状态 关闭 · 参考速率 100 Mbps');

  const configDevice = elements.get('config-diff-device');
  assert.ok(configDevice.children.some(option => option.value === 'sample-router'));
  configDevice.value = 'sample-router';
  await configDevice.handlers.change({target:{value:'sample-router'}});
  assert.equal(elements.get('config-diff-submit').disabled, false);
  await elements.get('config-diff-form').handlers.submit({preventDefault() {}});
  assert.deepEqual(state.configDiffRequests[1], {before_id:'3', after_id:'4'});
  assert.match(elements.get('config-diff-summary').textContent, /sample-router：快照 #3 → #4，2 处变化；来源 演示样例/);
  assert.match(elements.get('config-diff-changes').textContent, /接口[\s\S]*路由/);

  configDevice.value = 'r-0-1';
  await configDevice.handlers.change({target:{value:'r-0-1'}});
  await new Promise(resolve => setTimeout(resolve, 20));
  assert.equal(elements.get('config-diff-submit').disabled, false);

  beforeSnapshot.value = '2';
  elements.get('config-diff-before').handlers.change({target:{value:'2'}});
  assert.equal(beforeSnapshot.value, '1');
  assert.equal(afterSnapshot.value, '2');
  assert.equal(diffSubmit.disabled, false);
  afterSnapshot.value = '2';
  beforeSnapshot.value = '2';
  await elements.get('config-diff-form').handlers.submit({preventDefault() {}});
  assert.match(elements.get('config-diff-note').textContent, /请选择两个不同的快照/);
  assert.equal(state.configDiffRequests.length, 2);

  beforeSnapshot.value = '1';
  elements.get('config-diff-before').handlers.change({target:{value:'1'}});
  afterSnapshot.value = '2';
  elements.get('config-diff-after').handlers.change({target:{value:'2'}});
  state.failConfigDiff = true;
  await elements.get('config-diff-form').handlers.submit({preventDefault() {}});
  assert.match(elements.get('config-diff-summary').textContent, /比较失败：fixture diff failure/);
  assert.match(elements.get('config-diff-changes').textContent, /暂无记录/);
  assert.equal(diffSubmit.disabled, false);
  state.failConfigDiff = false;
  state.partialDiff = true;
  await elements.get('config-diff-form').handlers.submit({preventDefault() {}});
  assert.match(elements.get('config-diff-summary').textContent,/已比较项目未发现变化.*IP\/掩码.*未比较/);
  state.partialDiff = false;
  state.deferDiff = true;
  const staleDiff = elements.get('config-diff-form').handlers.submit({preventDefault() {}});
  await new Promise(resolve => setImmediate(resolve));
  configDevice.value = 'sample-router';
  await configDevice.handlers.change({target:configDevice});
  state.deferDiff = false;
  await elements.get('config-diff-form').handlers.submit({preventDefault() {}});
  state.releaseDiff();
  await staleDiff;
  assert.match(elements.get('config-diff-summary').textContent,/sample-router：快照 #3 → #4/);
  beforeSnapshot.value='4'; afterSnapshot.value='3';
  beforeSnapshot.handlers.change();
  assert.equal(diffSubmit.disabled,true);
  assert.equal(elements.get('config-diff-summary').textContent,'');
  assert.match(elements.get('config-diff-note').textContent,/时间先后/);

  document.getElementById('fault-device').value = 'host-1';
  elements.get('fault-device').handlers.change({target:{value:'host-1'}});
  await new Promise(resolve => setTimeout(resolve, 20));
  assert.ok(state.faultFilters.some(item => item.kind === 'events' && item.device_id === 'host-1'));
  assert.ok(state.faultFilters.some(item => item.kind === 'ping' && item.device_id === 'host-1'));
  assert.match(elements.get('events').textContent, /共 5000 条；编号 1、2、3…/);
  assert.doesNotMatch(elements.get('events').textContent, /4999/);
  assert.equal(findNodes(elements.get('events'), 'a')[0].href, '/events/42');
  assert.equal(findNodes(elements.get('risks'), 'a')[0].href, '/risks/5');
  assert.doesNotMatch(elements.get('risks').textContent, /不应在主页完整展开/);
  assert.ok(findNodes(elements.get('risks'), 'span').some(node => node.className === 'alert-summary' && node.textContent.length <= 90));
  const initialAckButton = findNodes(elements.get('events'), 'button').find(node => node.textContent === '确认知悉');
  assert.ok(initialAckButton);
  await initialAckButton.handlers.click();
  assert.equal(state.faultAcks.length, 0);
  assert.match(elements.get('fault-filter-summary').textContent, /导航.*管理令牌/);
  assert.equal(initialAckButton.disabled, false);
  document.getElementById('admin-token').value = 'test-token';
  await initialAckButton.handlers.click();
  assert.deepEqual(state.faultAcks, [{path:'/api/v1/events/42/acknowledge',method:'POST',token:'test-token'}]);
  const acknowledgedButton = findNodes(elements.get('events'), 'button').find(node => node.textContent === '已知悉');
  assert.ok(acknowledgedButton && acknowledgedButton.disabled);

  const limitInputs = findNodes(elements.get('write-limit-rows'), 'input');
  limitInputs[0].value = '1.5';
  await elements.get('save-write-limits').handlers.click();
  assert.match(elements.get('write-limit-note').textContent,/未保存.*整数/);
  assert.equal(state.writeLimitRequests.length,0);
  limitInputs[0].value='30';
  state.deferLimitRead = true;
  const pendingRead = context.refresh(true);
  for (let i=0; i<50 && !state.finishLimitRead; i++) await new Promise(resolve => setTimeout(resolve,2));
  assert.ok(state.finishLimitRead);
  limitInputs[0].value = '5';
  await elements.get('save-write-limits').handlers.click();
  state.deferLimitRead = false;
  state.finishLimitRead();
  await pendingRead;
  assert.equal(findNodes(elements.get('write-limit-rows'), 'input')[0].value, '5');
  assert.equal(state.writeLimitRequests.length, 1);
  assert.equal(state.writeLimitRequests[0].token, 'test-token');
  assert.deepEqual(state.writeLimitRequests[0].body.scopes.events_ack,
    {enabled:true, limit:5, window_s:60});
  assert.equal(Object.keys(state.writeLimitRequests[0].body.scopes).length, 7);
  assert.match(elements.get('write-limit-note').textContent,/限流配置已保存/);
  await elements.get('reset-write-limits').handlers.click();
  assert.equal(findNodes(elements.get('write-limit-rows'), 'input')[0].value, '30');
  assert.match(elements.get('write-limit-note').textContent,/已填入默认值/);
  const draft = findNodes(elements.get('write-limit-rows'), 'input')[0];
  draft.value = '17';
  await context.refresh(true);
  assert.equal(findNodes(elements.get('write-limit-rows'), 'input')[0].value,'17');

  document.getElementById('traffic-interface').value = 'r-0-1:2';
  document.getElementById('traffic-direction').value = 'out';
  document.getElementById('traffic-from').value = '2026-10-13T18:00';
  document.getElementById('traffic-to').value = '2026-10-13T18:00:10';
  await elements.get('traffic-form').handlers.submit({preventDefault() {}});
  assert.equal(state.trafficRequest.direction, 'out');
  assert.match(elements.get('traffic-csv').href, /direction=out/);
  assert.equal(elements.get('traffic-evidence').hidden, false);
  assert.equal(elements.get('traffic-evidence').href, elements.get('traffic-csv').href.replace('export.csv','evidence.zip'));
  assert.equal(new URL(elements.get('traffic-csv').href, 'http://local').searchParams.get('from'), '2026-10-13T10:00:00.000Z');
  assert.match(elements.get('traffic-result').textContent, /观测接口：r-0-1:2[\s\S]*方向：仅出方向[\s\S]*400 byte/);
  assert.match(elements.get('traffic-result').textContent,/已覆盖 10 秒，未覆盖 0 秒.*\n有效时段平均速率　出 320 bit\/s/);
  assert.match(elements.get('pair-traffic').textContent,/host-1 → host-2.*2300000.*演示样例/);
  assert.match(elements.get('pair-traffic-csv').href,/traffic\/pairs\/export.csv/);
  // A slow prior window must not overwrite a newer report or its CSV links.
  state.deferTraffic = true;
  const oldReport = elements.get('traffic-form').handlers.submit({preventDefault() {}});
  await new Promise(resolve => setImmediate(resolve));
  assert.equal(elements.get('pair-traffic').textContent,'');
  assert.match(elements.get('pair-traffic-note').textContent,/正在查询/);
  document.getElementById('traffic-from').value = '2026-10-13T18:00:01';
  await elements.get('traffic-form').handlers.submit({preventDefault() {}});
  const currentReport = elements.get('traffic-result').textContent;
  const currentCsv = elements.get('traffic-csv').href;
  const currentPairCsv = elements.get('pair-traffic-csv').href;
  state.releaseTraffic(); await oldReport;
  assert.equal(elements.get('traffic-result').textContent,currentReport);
  assert.equal(elements.get('traffic-csv').href,currentCsv);
  assert.equal(elements.get('pair-traffic-csv').href,currentPairCsv);
  // Switching port during a pending report must keep the independent pair result.
  state.deferTraffic = true;
  const changingPort = elements.get('traffic-form').handlers.submit({preventDefault() {}});
  await new Promise(resolve => setImmediate(resolve));
  elements.get('traffic-interface').handlers.change();
  state.releaseTraffic(); await changingPort;
  assert.equal(elements.get('traffic-csv').hidden,true);
  assert.equal(elements.get('traffic-evidence').hidden,true);
  assert.doesNotMatch(elements.get('pair-traffic-note').textContent,/正在查询/);
  assert.match(elements.get('pair-traffic').textContent,/host-1 → host-2/);
  elements.get('traffic-from').handlers.input();
  assert.equal(elements.get('pair-traffic-csv').hidden,true);
  assert.equal(elements.get('pair-traffic').textContent,'');
  // The pair report only requires a time range, even with no usable interface.
  elements.get('traffic-interface').disabled = true;
  state.trafficRequest = null;
  await elements.get('traffic-form').handlers.submit({preventDefault() {}});
  assert.equal(state.trafficRequest, null);
  assert.equal(elements.get('traffic-csv').hidden, true);
  assert.equal(elements.get('pair-traffic-csv').hidden, false);
  assert.match(elements.get('pair-traffic').textContent, /host-1 → host-2/);
  elements.get('traffic-interface').disabled = false;
  document.getElementById('traffic-from').value = 'invalid';
  await elements.get('traffic-form').handlers.submit({preventDefault() {}});
  assert.match(elements.get('traffic-result').textContent, /请填写有效/);
  assert.equal(elements.get('traffic-csv').hidden,true);
  assert.equal(elements.get('pair-traffic-csv').hidden,true);
  assert.equal(elements.get('traffic-evidence').hidden,true);

  document.getElementById('baseline-device').value = 'host-1';
  document.getElementById('baseline-port').value = '22';
  elements.get('baseline-port').handlers.change();
  assert.equal(elements.get('baseline-allowed').value, 'true');
  assert.equal(elements.get('baseline-note').value, 'course SSH service');
  assert.match(elements.get('baseline-current').textContent, /已载入 host-1:22 的基线/);
  document.getElementById('baseline-port').value = '5201';
  elements.get('baseline-port').handlers.change();
  assert.equal(elements.get('baseline-allowed').value, 'false');
  assert.equal(elements.get('baseline-note').value, '');
  await elements.get('probe-service').handlers.click();
  assert.equal(state.securityRequests.length,0);
  assert.match(elements.get('security-result').textContent,/请先核对并保存/);
  document.getElementById('baseline-note').value = 'planned test service';
  document.getElementById('baseline-allowed').value = 'false';
  await elements.get('baseline-form').handlers.submit({preventDefault() {}});
  assert.deepEqual(state.securityRequests[0], {path:'/api/v1/service-baselines', method:'POST', token:'test-token',
    body:{device_id:'host-1', port:5201, allowed:false, note:'planned test service'}});
  assert.match(elements.get('security-result').textContent, /基线已保存/);
  assert.match(elements.get('baseline-current').textContent, /已载入 host-1:5201 的基线/);
  assert.equal(elements.get('baseline-note').value, 'planned test service');
  const deleteBaseline = findNodes(elements.get('baselines'), 'button').find(node => node.textContent === '删除基线');
  assert.ok(deleteBaseline);
  await deleteBaseline.handlers.click();
  assert.deepEqual(state.securityRequests[1], {path:'/api/v1/service-baselines/host-1/22', method:'DELETE', token:'test-token'});
  assert.match(elements.get('security-result').textContent, /只删除期望配置；历史检查和风险记录保留/);
  assert.doesNotMatch(elements.get('baselines').textContent, /course SSH service/);
  assert.match(elements.get('baselines').textContent, /host-1.*5201.*tcp.*否.*planned test service/);
  assert.match(elements.get('baseline-current').textContent, /已载入 host-1:5201 的基线/);

  await elements.get('probe-service').handlers.click();
  assert.deepEqual(state.securityRequests[2], {path:'/api/v1/security/probe', method:'POST', token:'test-token',
    body:{device_id:'host-1', port:5201}});
  assert.match(elements.get('security-result').textContent, /未知（连接未能确认端口状态）/);
  assert.match(elements.get('security-result').textContent, /不可达不表示端口已关闭/);

  const filter = elements.get('risk-filter-apply');
  document.getElementById('risk-filter-device').value = 'host-1';
  await context.refresh(true);
  assert.equal(elements.get('risk-filter-device').value,'host-1');
  assert.equal(state.riskQueries.at(-1),'','do not apply filter drafts during refresh');
  elements.get('risk-filter-device').value = '';
  document.getElementById('risk-filter-state').value = 'resolved';
  await filter.handlers.click();
  assert.match(elements.get('dash-risks').textContent, /待处理/);
  assert.doesNotMatch(elements.get('risks').textContent, /sample-rule/);
  const beforeTimeFilter = state.riskQueries.length;
  document.getElementById('risk-filter-from').value = '2026-12-01T18:00';
  await filter.handlers.click();
  assert.equal(state.riskQueries.length, beforeTimeFilter);
  assert.match(elements.get('risk-filter-note').textContent, /同时填写/);
  document.getElementById('risk-filter-to').value = '2026-12-01T19:00';
  await filter.handlers.click();
  const filterParams = new URLSearchParams(state.riskQueries.at(-1));
  assert.equal(filterParams.get('from'),'2026-12-01T10:00:00.000Z');
  assert.equal(filterParams.get('to'),'2026-12-01T11:00:00.000Z');
  document.getElementById('risk-filter-from').value = '';
  document.getElementById('risk-filter-to').value = '';
  document.getElementById('risk-filter-state').value = 'open';
  document.getElementById('risk-filter-device').value = 'host-1';
  await elements.get('risk-filter-apply').handlers.click();
  await new Promise(resolve => setTimeout(resolve, 20));
  assert.equal(state.riskQueries.at(-1), '?state=open&device_id=host-1');
  assert.match(elements.get('risk-filter-note').textContent, /当前筛选：状态 待处理；设备 host-1/);
  await elements.get('risk-filter-reset').handlers.click();
  await new Promise(resolve => setTimeout(resolve, 20));
  assert.equal(state.riskQueries.at(-1), '');
  assert.match(elements.get('risk-filter-note').textContent, /默认显示最近记录/);

  document.getElementById('risk-id').value = '0';
  await elements.get('ack-risk').handlers.click();
  assert.match(elements.get('risk-ack-result').textContent, /请填写有效的风险编号/);
  assert.equal(state.securityRequests.length, 3);
  document.getElementById('risk-id').value = '5';
  await elements.get('ack-risk').handlers.click();
  assert.deepEqual(state.securityRequests[3], {path:'/api/v1/risks/5/acknowledge', method:'POST', token:'test-token'});
  assert.match(elements.get('risk-ack-result').textContent, /风险 #5：已确认/);

  document.getElementById('iperf-client').value = 'host-1';
  document.getElementById('iperf-server').value = 'host-1';
  await elements.get('iperf-form').handlers.submit({preventDefault() {}});
  assert.equal(state.performanceRequests.length,0);
  assert.match(elements.get('iperf-result').textContent,/两台不同/);
  document.getElementById('iperf-server').value = 'host-2';
  const submitIperf = () => elements.get('iperf-form').handlers.submit({preventDefault() {}});
  await Promise.all([submitIperf(), submitIperf()]);
  assert.deepEqual(state.performanceRequests, [{path:'/api/v1/tasks/iperf3', method:'POST', token:'test-token',
    body:{client_device_id:'host-1', server_device_id:'host-2', duration_s:2, target_bps:10000000}}]);
  assert.match(elements.get('iperf-result').textContent, /任务 task-sample：queued/);

  elements.get('iperf-duration').value = '1';
  elements.get('iperf-target').value = '2';
  elements.get('iperf-target').handlers.change();
  assert.match(elements.get('iperf-start').textContent, /1 秒 \/ 2 Mbps/);
  await submitIperf();
  assert.deepEqual(state.performanceRequests[1].body, {
    client_device_id:'host-1', server_device_id:'host-2', duration_s:1, target_bps:2000000,
  });

  const cancelTaskButton = findNodes(elements.get('tasks'), 'button').find(node => node.textContent === '取消任务');
  assert.ok(cancelTaskButton);
  await cancelTaskButton.handlers.click();
  assert.match(elements.get('iperf-result').textContent, /取消任务失败：fixture cancel failure/);
  assert.equal(cancelTaskButton.disabled, false);
  await cancelTaskButton.handlers.click();
  assert.deepEqual(state.taskCancelRequests, [
    {path:`/api/v1/tasks/${taskId}/cancel`, method:'POST', token:'test-token'},
    {path:`/api/v1/tasks/${taskId}/cancel`, method:'POST', token:'test-token'},
  ]);
  assert.match(elements.get('iperf-result').textContent, /任务 task-liv 返回状态：已取消/);
  assert.equal(findNodes(elements.get('tasks'), 'button').filter(node => node.textContent === '取消任务').length, 0);

  const collectButton = elements.get('collect');
  state.failCollect = true;
  await collectButton.handlers.click();
  assert.deepEqual(state.collectRequests[0], {path:'/api/v1/collect', method:'POST', token:'test-token', body:'{}'});
  assert.match(elements.get('operation-result').textContent, /采集失败：fixture collect failure/);
  assert.equal(collectButton.disabled, false);
  await collectButton.handlers.click();
  assert.deepEqual(state.collectRequests[1], {path:'/api/v1/collect', method:'POST', token:'test-token', body:'{}'});
  assert.match(elements.get('operation-result').textContent, /采集 #7：completed/);
  assert.equal(collectButton.disabled, false);
  state.deferCollect = true;
  const ongoing = collectButton.handlers.click();
  await context.refresh(true);
  assert.equal(collectButton.disabled,true);
  await collectButton.handlers.click();
  assert.equal(state.collectRequests.length,3);
  state.deferCollect = false;
  state.releaseCollect();
  await ongoing;
  assert.equal(collectButton.disabled,false);

  state.failPing = true;
  state.failMetrics = true;
  elements.get('ping-trend-device').handlers.change({target:{value:'host-1'}});
  elements.get('metric-trend-interface').handlers.change({target:{value:'r-0-1:2'}});
  await new Promise(resolve => setTimeout(resolve, 20));
  assert.match(elements.get('ping-trend-summary').textContent, /ping 历史读取失败/);
  assert.match(elements.get('metric-trend-summary').textContent, /接口速率历史读取失败/);

  state.failRoutes = true;
  await elements.get('refresh').handlers.click();
  assert.match(elements.get('routes').textContent, /读取失败：fixture route failure/);
  assert.match(elements.get('devices').textContent, /192\.168\.0\.1/);
  assert.match(elements.get('interfaces').textContent, /r-0-1:2/);
  assert.match(elements.get('notice').textContent, /部分数据读取失败：路由/);
  assert.equal(elements.get('refresh').disabled, false);

  let resolveDelayedRoutes;
  state.failRoutes = false;
  state.deferNextRoutes = true;
  state.routeGate = new Promise(resolve => { resolveDelayedRoutes = resolve; });
  const delayedRefresh = elements.get('refresh').handlers.click();
  await new Promise(resolve => setTimeout(resolve, 0)); // Wait for the priority overview batch.
  assert.equal(state.routeDeferredStarted, true);
  state.failRoutes = true;
  await elements.get('refresh').handlers.click();
  assert.match(elements.get('routes').textContent, /读取失败：fixture route failure/);
  resolveDelayedRoutes(reply({items:[{device_id:'stale', destination:'198.51.100.0', mask:'255.255.255.0',
    next_hop:'198.51.100.1', interface_id:'r-0-1:2', sampled_at:'2026-10-13T10:02:00Z', data_source:'sample'}]}));
  await delayedRefresh;
  assert.match(elements.get('routes').textContent, /读取失败：fixture route failure/);
  assert.match(elements.get('notice').textContent, /部分数据读取失败：路由/);
  assert.equal(elements.get('refresh').disabled, false);
  state.failRoutes = false;
  state.failAuth = true;
  await elements.get('baseline-form').handlers.submit({preventDefault() {}});
  assert.match(elements.get('security-result').textContent, /管理令牌不正确.*NMS_API_TOKEN/);
  state.failAuth = false;

  // Each feature follows its own server-side switch.
  const endpoints = ['iperf-client','iperf-server'].map(id => elements.get(id));
  for (const field of endpoints) field.replaceChildren(...['host-1','host-2','host-3'].map(value =>
    Object.assign(new ElementStub('option'), {value})));
  context.updateNetworkControls({live_enabled:true,iperf3_enabled:true});
  assert.ok(elements.get('iperf-start').disabled);
  assert.ok(endpoints.every(field => field.disabled && field.children.every(option => option.disabled)));
  state.health = {live_enabled:true,service_probe_enabled:true,iperf3_enabled:true,
    iperf3_allowed_devices:['host-2','host-3']};
  await context.refresh(true);
  assert.ok(endpoints.every(field => !field.disabled && field.children[0].disabled && !field.children[1].disabled));
  assert.equal(elements.get('iperf-client').value,'host-2');
  assert.equal(elements.get('iperf-server').value,'host-3');
  state.health.iperf3_allowed_devices=['host-2'];
  await context.refresh(true);
  assert.equal(elements.get('iperf-start').disabled,true);
  assert.match(elements.get('iperf-availability').textContent,/至少需要两台/);
  state.health = {live_enabled:true,service_probe_enabled:false,iperf3_enabled:false};
  await elements.get('refresh').handlers.click();
  assert.equal(elements.get('collect').disabled, false);
  assert.equal(elements.get('iperf-start').disabled, true);
  assert.equal(elements.get('probe-service').disabled, true);

  // Local mode must explain and block real network actions, including form submits.
  state.health = {live_enabled:false,service_probe_enabled:false,iperf3_enabled:false};
  await elements.get('refresh').handlers.click();
  assert.equal(elements.get('collect').disabled, true);
  assert.match(elements.get('iperf-availability').textContent, /未启用.*iperf3.*预置样例/);
  const beforeBlocked = [state.collectRequests.length, state.performanceRequests.length, state.securityRequests.length];
  await elements.get('collect').handlers.click();
  await elements.get('iperf-form').handlers.submit({preventDefault() {}});
  await elements.get('probe-service').handlers.click();
  assert.deepEqual([state.collectRequests.length, state.performanceRequests.length, state.securityRequests.length], beforeBlocked);
  assert.match(elements.get('iperf-result').textContent, /当前未启用/);

  state.failHealth = true;
  await elements.get('refresh').handlers.click();
  assert.ok(endpoints.every(field => field.disabled && field.children.every(option => option.disabled)));
  assert.equal(elements.get('iperf-start').disabled, true);
  assert.equal(elements.get('collect').disabled, true);
  assert.equal(elements.get('probe-service').disabled, true);
  assert.match(elements.get('iperf-availability').textContent, /无法确认.*刷新数据/);
  context.renderDashboard({health:null, scan:null, devices:[], events:[],
    overview:{counts:{default_snmp_risks:10,scan_observations:1}},
    risks:Array.from({length:5}, (_,i)=>({rule_id:'snmp_common_default_read_access',
      data_source:'live',risk_id:i,device_id:'r'+i,state:'open',last_seen:'2026-10-13T10:01:00Z'}))});
  assert.equal(findNodes(elements.get('dash-risks'),'a').length, 2);
  assert.match(elements.get('dash-risks').textContent, /入站探测 · 1 条.*默认 SNMP 配置可读 · 10 条/);
  context.NmsAuth = {ready:Promise.resolve(false),available:false};
  elements.get('admin-token').value = '';
  // New read-only session, independent of the unsaved edit exercised above.
  vm.runInContext('writeLimitConfig = null', context);
  await context.loadWriteLimits(() => true);
  assert.match(elements.get('write-limit-note').textContent, /浏览监测数据无需令牌/);
  assert.equal(elements.get('save-write-limits').disabled, true);
  console.log('前端 DOM 冒烟通过：管理交互、功能表单、分区错误处理与并发刷新保护均正确。');
}

main().catch(error => { console.error(error); process.exitCode = 1; });
