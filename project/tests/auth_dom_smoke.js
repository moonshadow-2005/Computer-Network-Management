const assert = require('node:assert/strict');
const fs = require('node:fs');
const vm = require('node:vm');
const source = fs.readFileSync('app/web/auth.js', 'utf8');

async function check(authenticated, marker, unavailable = false) {
  const nodes = new Map();
  const get = id => {
    if (!nodes.has(id)) nodes.set(id, {textContent:'',label:{hidden:false},closest() {return this.label;}});
    return nodes.get(id);
  };
  get('admin-token').value = 'sk-proj-fixture';
  const requests = [];
  const context = {AbortController,setTimeout,clearTimeout,document:{getElementById:get}, fetch:async (path, options) => {
    requests.push({path, options});
    if (unavailable) throw new Error('unavailable');
    return {ok:authenticated, headers:{get:() => marker},
      json:async () => ({status:'ok',data:{authenticated}})};
  }};
  vm.runInNewContext(source, context);
  const expected = authenticated && marker === '1' && !unavailable;
  assert.equal(await context.NmsAuth.ready, expected);
  const available = marker === '1' && !unavailable;
  assert.equal(get('admin-token').label.hidden, available);
  assert.equal(get('detail-token').label.hidden, available);
  if (available) {
    assert.equal(get('admin-token').value,'');
    assert.equal(get('admin-token').disabled,true);
  } else {
    assert.equal(get('admin-token').value,'sk-proj-fixture');
    await assert.rejects(context.NmsAuth.prepare({method:'POST',headers:{'X-Admin-Token':'sk-proj-fixture'}}),/模型密钥/);
  }
  for (const path of ['/health', '/settings/write-limits/other', '/risks?next=/settings/write-limits']) {
    const ordinary = {};
    assert.equal(await context.NmsAuth.prepare(ordinary, path), ordinary);
  }
  for (const [method, path] of [['POST', undefined], ['DELETE', '/service-baselines/host-1/5201'],
      ['put', '/settings/write-limits'], [undefined, '/settings/write-limits'],
      ['GET', '/settings/write-limits?refresh=1'], ['GET', '/interfaces/reference-history?interface_id=sample%3A1']]) {
    const input = {method, headers:{'X-Admin-Token':'manual-value','X-NMS-Actor':'client-input',
      'Content-Type':'application/json'}};
    if (available && !expected) {
      await assert.rejects(context.NmsAuth.prepare(input,path),/本机授权暂不可用/);
      continue;
    }
    const options = await context.NmsAuth.prepare(input,path);
    if (expected) {
      assert.equal(options.headers['X-NMS-Local-Auth'],'1');
      assert.equal(options.headers['X-Admin-Token'],undefined);
      assert.equal(options.headers['X-NMS-Actor'],undefined);
      assert.equal(options.headers['Content-Type'],'application/json');
      assert.match(get('auth-status').textContent,/本机管理员已连接/);
    } else {
      assert.equal(options.headers['X-Admin-Token'],'manual-value');
      assert.equal(options.headers['X-NMS-Local-Auth'],undefined);
    }
  }
  assert.equal(requests.length,1);
  assert.equal(requests[0].options.headers['X-NMS-Local-Auth'],'1');
}
(async () => {
  await check(true,'1');
  await check(true,null);
  await check(false,null);
  await check(false,'1');
  await check(false,null,true);
  console.log('本机授权、限流读写、基线删除、普通查询与故障回退检查通过。');
})().catch(error => {console.error(error);process.exitCode=1;});
