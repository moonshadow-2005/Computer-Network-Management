// Offline DOM smoke test using the dashboard's real table, CSV and download helpers.
const assert = require('node:assert/strict');
const {Blob} = require('node:buffer');
const fs = require('node:fs');
const vm = require('node:vm');
const settle = () => new Promise(resolve => setImmediate(resolve));
const downloads = [];

class Element {
  constructor(tag) { this.tag = tag; this.children = []; this.text = ''; }
  append(...nodes) { this.children.push(...nodes); }
  prepend(...nodes) { this.children.unshift(...nodes); }
  replaceChildren(...nodes) { this.children = nodes; this.text = ''; }
  set textContent(value) { this.replaceChildren(); this.text = String(value); }
  get textContent() { return this.text + this.children.map(n => n.textContent).join(''); }
  setAttribute(key, value) { this[key] = value; }
  addEventListener(event, fn) { this['on' + event] = fn; }
  click() {
    if (this.tag === 'a') downloads.push({name:this.download, body:this.href});
    else return this.onclick();
  }
  focus() {}
  scrollIntoView() {}
  button(text) {
    if (this.tag === 'button' && this.text === text) return this;
    for (const child of this.children) {
      const found = child.button(text);
      if (found) return found;
    }
  }
}

async function main() {
  const nodes = new Map(), pending = [];
  function get(id) {
    if (!nodes.has(id)) nodes.set(id, new Element('div'));
    return nodes.get(id);
  }
  const source = get('iperf-source'), summary = get('iperf-coverage');
  const detail = get('iperf-evidence'), download = get('iperf-coverage-export');
  source.value = 'live';
  const context = vm.createContext({
    window:new Element('window'), location:{hash:'#performance/iperf'}, currentHealth:{},
    document:{getElementById:get, createElement:tag=>new Element(tag),
      createElementNS:(namespaceURI,tag)=>Object.assign(new Element(tag),{namespaceURI})},
    $:get, Node:Element, Blob, URL:{createObjectURL:blob=>blob}, setTimeout() {},
    rateLabel:String, formatRate:String, named:String,
    api:(path, options)=>new Promise((resolve,reject)=>pending.push({path,options,resolve,reject})),
  });
  for (const file of ['analytics', 'iperf-evidence']) {
    vm.runInContext(fs.readFileSync(__dirname+'/../app/web/'+file+'.js','utf8'), context);
  }
  function request(path) {
    const next = pending.shift();
    assert.equal(next?.path, path);
    assert.equal(next.options?.method ?? 'GET', 'GET');
    return next;
  }
  const task = {task_id:'demo-1', data_source:'sample', task_state:'succeeded',
    client_device_id:'sample-host-1', server_device_id:'sample-host-2',
    started_at:'2026-10-13T09:00:01Z', finished_at:'2026-10-13T09:00:07Z',
    received_bps:100, received_bytes:'9007199254740993'};
  const coverage = {data_source:'sample', covered:1, total:2, items:[
    {...task, client_node:'S1', server_node:'S2', succeeded:1, latest_success:task, latest_attempt:task},
    {client_node:'S2', server_node:'S1', succeeded:0},
  ]};
  const sample = '/iperf/coverage?source=sample', live = '/iperf/coverage?source=live';
  const path = '/tasks/demo-1/evidence';
  const view = context.window.NmsIperfEvidence;
  view.update([task]);
  assert.equal(source.value, 'sample');
  request(sample).resolve(coverage);
  await settle();
  view.update([task]);
  assert.equal(pending.length, 0, 'unchanged refresh must not refetch coverage');
  assert.match(summary.textContent, /1 \/ 2.*S1 → S2.*S2 → S1/);
  download.click();
  assert.match(await downloads.pop().body.text(), /"9007199254740993"/);

  const result = {task, overlapping_tasks:[{...task,task_id:'other-test'}], observations:[{role:'reference', interface_id:'sample-router:1',
    start:'2026-10-13T09:00:00Z', end:'2026-10-13T09:00:10Z',
    in_bytes:'0', out_bytes:'18446744073709551615', overlapping_task_ids:['other-test'], intervals:[
      {metric_id:2,source_sample_ids:[4,5]}, {metric_id:3,source_sample_ids:[5,6]},
    ]}]};
  const open = summary.button('核对数据').click();
  request(path).resolve(result);
  await open;
  assert.match(detail.textContent, /9,007,199,254,740,993 B.*样例参考点.*18,446,744,073,709,551,615 B/);
  assert.match(detail.textContent, /受控传输.*最大带宽.*重叠.*other-test.*重叠 1 项/);
  detail.button('导出接口 CSV').click();
  const csv = await downloads.pop().body.text();
  assert.match(csv, /"0","18446744073709551615","","2;3","4;5;6","1","other-test"$/);
  detail.button('导出核对 JSON').click();
  assert.deepEqual(JSON.parse(await downloads.pop().body.text()), result);

  const lookup=summary.button('按编号核对');
  const editor=summary.children.find(n=>n.className==='an-tools').children[0].children[0];
  for(const invalid of ['../events','sample-iperf-1?from=a','bad id','11111111-1111-1111-1111-111111111111']){
    editor.value=invalid;
    await lookup.click();
    assert.equal(pending.length,0);
  }
  editor.value='sample-iperf-1';
  const entry={...task,task_id:editor.value};
  const inspectPath='/tasks/'+entry.task_id+'/evidence';
  const mismatch=lookup.click();
  request(inspectPath).resolve({...result,task:{...entry,data_source:'live'}});
  await mismatch;
  assert.match(detail.textContent,/来源不匹配/);
  assert.doesNotMatch(detail.textContent,/重叠 1 项/);
  const correct=lookup.click();
  request(inspectPath).resolve({...result,task:entry});
  await correct;
  assert.match(detail.textContent,/sample-iperf-1/);
  const restore=summary.button('核对数据').click();
  request(path).resolve(result);
  await restore;

  // Old detail and summary requests may complete after the source changes.
  const oldDetail = detail.button('重新核对').click();
  const slow = request(path);
  source.value = 'live';
  const oldSummary = source.onchange();
  const delayed = request(live);
  assert.equal(download.hidden, true);
  assert.equal(download.onclick, null);
  assert.equal(detail.textContent, '');
  source.value = 'sample';
  const latest = source.onchange();
  request(sample).resolve(coverage);
  await latest;
  slow.resolve(result);
  delayed.resolve({data_source:'live', total:0, items:[]});
  await Promise.all([oldDetail,oldSummary]);
  assert.equal(detail.textContent, '');
  assert.match(summary.textContent, /sample.*1 \/ 2/);
  assert.equal(download.hidden, false);
  download.click();
  assert.match(downloads.pop().name, /sample\.csv$/);

  source.value = 'live';
  const failed = source.onchange();
  request(live).reject(new Error('offline'));
  await failed;
  assert.match(summary.textContent, /读取失败.*offline/);
  assert.equal(download.hidden, true);
  assert.equal(pending.length, 0);
  console.log('测速核对检查通过，覆盖样例直达、来源切换、过期响应及精确字节导出。');
}

main().catch(error => { console.error(error); process.exitCode = 1; });
