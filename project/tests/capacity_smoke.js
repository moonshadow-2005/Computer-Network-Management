// Exercise the capacity controls without a browser, credentials or a network.
const assert = require('node:assert/strict');
const fs = require('node:fs');
const vm = require('node:vm');

class Element {
  constructor(tag) { this.tag = tag; this.children = []; this.text = ''; }
  setAttribute(name, value) { this[name] = value; }
  append(...nodes) { this.children.push(...nodes); }
  replaceChildren(...nodes) { this.children = nodes; this.text = ''; }
  set textContent(text) { this.text = text; }
  get textContent() { return this.text + this.children.map(c => c.textContent).join(''); }
  find(tag, text = '') {
    if (this.tag === tag && this.text.includes(text)) return this;
    return this.children.map(c => c.find(tag, text)).find(Boolean);
  }
}

async function main() {
  const root = new Element('section'), select = {value:'dev:3'};
  const nodes = {'interface-capacity':root, 'metric-trend-interface':select, 'admin-token':{value:'fixture'}};
  const rows = ['dev:3','r-0-1:3','r-0-1:1','unmapped:4'].map((interface_id,i) => ({
    interface_id, description:i===2?'lo':'ens4', data_source:'live',
    reference_speed_bps:i ? 1e6 : null, effective_reference_bps:i ? 1e6 : null,
    reference_source:i ? 'snmp' : 'unknown',
  }));
  const calls = [], history = [];
  const context = vm.createContext({
    document:{createElement:tag=>new Element(tag)}, $:id=>nodes[id], currentInterfaces:rows,
    NmsAnalytics:{openRate:(...args)=>history.push(args)},
    formatRate:value=>value/1e6 + ' Mbps', localTime:String, refresh:async()=>{},
    api:async(path,options)=>{
      if(path.startsWith('/interfaces/reference-history?')){
        assert.equal(options.headers['X-Admin-Token'],'fixture');
        assert.equal(path,'/interfaces/reference-history?interface_id=dev%3A3');
        return {interface_id:'dev:3',items:[{actor:'abc123',action:'set',old_bps:null,
          old_source:'unknown',new_bps:12500000,new_source:'configured',changed_at:'2027-01-01T00:00:00Z'}]};
      }
      const p = JSON.parse(options.body);
      assert.equal(path,'/interfaces/reference-speed');
      assert.equal(options.method,'PUT');
      assert.equal(options.headers['X-Admin-Token'],'fixture');
      calls.push(p);
      return {...rows[0], configured_reference_bps:p.mbps && p.mbps*1e6,
        effective_reference_bps:p.mbps && p.mbps*1e6,
        reference_source:p.mbps?'configured':'unknown',reference_updated_at:'2026-12-28T00:00:00Z'};
    },
  });
  const source = fs.readFileSync(__dirname + '/../app/web/app.js','utf8');
  const panel = vm.runInContext(source.slice(source.indexOf('const interfaceCapacity ='),
    source.indexOf('function formatAxisValue')) + '\ninterfaceCapacity;', context);
  const endpoint = ({interface_id})=>({interface_id});
  panel.inventory({edges:[{endpoints:rows.slice(0,3).map(endpoint)}, {endpoints:[endpoint(rows[0])]}]},rows);
  panel.show(select.value);
  assert.match(root.textContent,/未知.*1 \/ 2 已知.*1 未知/);
  root.find('button','历史').onclick();
  assert.deepEqual(history,[['dev:3','live']]);
  const submit = () => root.find('form').onsubmit({preventDefault(){}});
  root.find('input').value = '';
  await submit();
  assert.equal(calls.length,0);
  root.find('input').value = '12.5';
  panel.show(select.value);
  assert.equal(root.find('input').value,'12.5');
  await Promise.all([submit(),submit()]);
  assert.deepEqual(calls,[{interface_id:'dev:3',mbps:12.5}]);
  assert.match(root.textContent,/12.5 Mbps.*管理员设定.*2 \/ 2 已知/);
  assert.equal(panel.label({reference_source:'legacy'},true),'早期记录未存参考值');
  await root.find('button','查看变更记录').onclick();
  assert.match(root.textContent,/未知 → 12.5 Mbps（管理员设定） · 授权标识 abc123/);
  const stale = root.find('button','清除').onclick;
  panel.show(select.value='r-0-1:3');
  await stale();
  assert.equal(calls.length,1);
  panel.show(select.value='dev:3');
  await root.find('button','清除').onclick();
  assert.equal(calls[1].mbps,null);
  assert.match(root.textContent,/未知.*1 \/ 2 已知/);
  panel.show('');
  assert.ok(root.hidden);
  console.log('接口带宽检查通过，覆盖链路去重、未知值、历史分析、配置变更与过期操作。');
}
main().catch(e=>{console.error(e);process.exitCode=1;});
