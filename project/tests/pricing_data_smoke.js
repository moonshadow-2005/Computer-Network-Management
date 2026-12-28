// Offline checks of the actual loader. No DEV connection or collector required.
const assert = require('node:assert/strict');
const fs = require('node:fs');
const vm = require('node:vm');
const pricing = require('../app/web/pricing-model.js');
const loader = fs.readFileSync(require.resolve('../app/web/pricing-data.js'), 'utf8');

const seconds = 31*86400;
const month_from = '2026-11-30T16:00:00Z', month_to = '2026-12-31T16:00:00Z';
const time = t => new Date(Date.parse(month_from) + (86400+t)*1000).toISOString();
const scope = {interface_id:'r-0-1:6', from:time(0), to:time(20), direction:'both'};
const report = {...scope, data_source:'live', covered_s:20, in_bytes:'128', out_bytes:'82',
  metric_sample_ids:Array.from({length:20}, (_,i) => i+1)};
// First day has 40 bytes over ten seconds. The second day contains the whole
// sample: nineteen seconds at 10 B/s followed by one second at 20 B/s.
const days = Array.from({length:31},()=>({bytes:'0', covered_s:0}));
days[0] = {bytes:'40', covered_s:10};
days[1] = {bytes:'210', covered_s:20};
const profile = {...scope, data_source:'live', sample_bytes:'210', sample_covered_s:20,
  sample_intervals:20, month_from, month_to, month_bytes:'250', month_covered_s:30,
  month_intervals:21, days, peak_bps:160, p95_bps:80, excess_bytes:10 + (seconds-30)/2};
const inventory = {kind:'inventory', source:'live', from:scope.from, to:scope.to,
  items:[{bytes:'2000',samples:2},{bytes:'75',samples:1},{bytes:null,samples:0}]};
const metrics = report.metric_sample_ids.map(id => ({
  metric_id:id, interface_id:scope.interface_id, interval_start:time(id-1), sampled_at:time(id),
  in_delta_bytes:id===20?'14':'6', out_delta_bytes:id===20?'6':'4', valid:true, data_source:'live'
}));
const monthly = '/traffic/monthly-profile', matrix = '/traffic/matrix', rates = '/metrics';

async function run({sample=report, response=profile, overhead=inventory, rows=metrics}={}) {
  const calls = [];
  const window = {NmsPricing:pricing};
  async function api(url) {
    const [path, search] = url.split('?');
    const params = Object.fromEntries(new URLSearchParams(search));
    calls.push({path,params});
    if (path===rates) {
      // Simulate a paginated, newest-first response with unrelated records.
      const newest = rows.slice().reverse();
      return {items:newest.slice(+params.offset, +params.offset+12), total:newest.length};
    }
    const result = path===monthly ? response : path===matrix ? overhead : null;
    if (result instanceof Error) throw result;
    return result;
  }
  vm.runInNewContext(loader,{window,api,URLSearchParams});
  const data = await window.NmsPricingData.load(sample,new URLSearchParams({direction:sample.direction}));
  return {data, calls, result:pricing.calculate(data)};
}

async function main() {
  const ok = await run();
  assert.deepEqual(ok.calls,[
    {path:monthly,params:scope},
    {path:matrix,params:{from:scope.from,to:scope.to,source:'live',kind:'inventory'}}
  ]);
  assert.equal(ok.data.profile.month_bytes,'250');
  assert.equal(ok.data.bytes,210);
  assert.equal(ok.data.overhead_bytes,2075);
  assert.equal(ok.result.overheadCost,2075/1e9);
  assert.equal(ok.result.observedSeconds,30);
  assert.equal(ok.result.missingSeconds,seconds-30);
  assert.ok(Math.abs(ok.result.volumeGB-(250+210*(seconds-30)/20)/1e9)<1e-12);
  assert.equal(ok.result.spikeGB,profile.excess_bytes/1e9);

  const gap = {interval_start:time(30),sampled_at:time(130),seconds:100,bytes:'350',
    in_bytes:'300',out_bytes:'50',source_sample_ids:[25,31],uptime_ticks:[8000,18000],discontinuity_ticks:[0,0]};
  const recovered = {...profile,recovered_bytes:'350',recovered_s:100,recovered_intervals:1,
    recovery_evidence:[gap],recovery_rejections:{counter_discontinuity:1},
    days:days.map((d,i)=>({...d,recovered_bytes:i===1?'350':'0',recovered_s:i===1?100:0}))};
  const fixed = await run({response:recovered});
  assert.equal(fixed.result.observedSeconds,30);
  assert.equal(fixed.result.recoveredSeconds,100);
  assert.equal(fixed.result.missingSeconds,seconds-130);
  assert.equal(fixed.result.recoveredGB,350/1e9);
  assert.ok(Math.abs(fixed.result.volumeGB-(600+210*(seconds-130)/20)/1e9)<1e-12);
  for(const changes of [
    {recovered_bytes:'400'}, {recovered_s:0}, {recovered_s:seconds}, {recovered_intervals:2},
    {days:recovered.days.map((d,i)=>({...d,recovered_bytes:i===0?'350':'0',recovered_s:i===0?100:0}))},
    {days}, {recovery_evidence:[]}, {recovery_evidence:null}, {recovery_rejections:{bad:-1}},
    ...[{uptime_ticks:[1,2]}, {uptime_ticks:[2**32,2**32+10000]}, {bytes:'349'}, {in_bytes:'301'},
      {out_bytes:'50.2'}, {source_sample_ids:[31,31]}, {discontinuity_ticks:[1,2]},
      {discontinuity_ticks:[9000,9000]}, {seconds:10}, {sampled_at:time(141)}]
      .map(edit=>({recovery_evidence:[{...gap,...edit}]}))
  ]){
    const rejected=await run({response:{...recovered,...changes}});
    assert.equal(rejected.data.profile,null,JSON.stringify(changes));
    assert.equal(rejected.result.recoveredGB,0);
  }

  // A measured zero is valid evidence. An exact midnight end still belongs
  // to December, even though its UTC date and Beijing date differ.
  const zero = {...report,from:'2026-12-31T15:59:50Z',to:month_to,covered_s:10,
    in_bytes:'0',out_bytes:null,direction:'in',metric_sample_ids:[1]};
  const quiet = await run({sample:zero,response:{...profile,from:zero.from,to:zero.to,
    direction:'in',sample_intervals:1,sample_bytes:'0',sample_covered_s:10,month_intervals:1,
    month_bytes:'0',month_covered_s:10,peak_bps:0,p95_bps:null,excess_bytes:null,
    days:days.map((_,i)=>({bytes:'0',covered_s:i===30?10:0}))}});
  assert.equal(quiet.data.profile.month_intervals,1);
  assert.equal(quiet.result.peakMbps,0);
  assert.equal(quiet.result.p95Mbps,null);
  assert.equal(quiet.result.volumeGB,0);
  assert.equal(quiet.data.overhead_bytes,null,'inventory from another window is excluded');

  // More sample IDs than the 4096-row legacy path allows. Use the profile directly.
  const long = {...report,to:time(5000),direction:'out',data_source:'sample',in_bytes:null,
    out_bytes:'50000',covered_s:5000,metric_sample_ids:Array.from({length:5000},(_,i)=>i+1)};
  const large = {...profile,to:long.to,direction:'out',data_source:'sample',
    sample_bytes:'50000',sample_covered_s:5000,sample_intervals:5000,
    month_bytes:'50040',month_covered_s:5010,month_intervals:5001,
    days:days.map((d,i)=>i===1?{bytes:'50000',covered_s:5000}:d),
    peak_bps:80,p95_bps:80,excess_bytes:0};
  const direct = await run({sample:long,response:large});
  assert.deepEqual(direct.calls.map(c=>c.path),[monthly]);
  assert.equal(direct.data.profile.month_intervals,5001);
  assert.equal(direct.data.overhead_bytes,null);
  assert.equal(direct.result.p95Mbps,80/1e6);
  const unavailable = await run({sample:long,response:new Error('offline')});
  assert.deepEqual(unavailable.calls.map(c=>c.path),[monthly]);
  assert.equal(unavailable.result.peakMbps,null);
  assert.equal(unavailable.result.observedGB,null);
  assert.ok(Math.abs(unavailable.result.volumeGB-10*seconds/1e9)<1e-12);

  for (const source of ['mixed','none','other']) {
    const mixed = await run({sample:{...report,data_source:source}});
    assert.deepEqual(mixed.calls,[]);
    assert.equal(mixed.data.bytes,null);
    assert.equal(mixed.result.volumeGB,null);
  }
  // A valid response for a different snapshot or scope cannot replace the sample.
  for (const change of [
    {interface_id:'r-0-1:3'}, {direction:'in'}, {data_source:'sample'}, {from:time(-1)}, {to:time(21)},
    {sample_bytes:'211'}, {sample_covered_s:19}, {sample_intervals:19}, {month_intervals:-1},
    {month_from:time(1)}, {month_to:time(2)}, {month_bytes:'251'}, {month_covered_s:31},
    {peak_bps:-1}, {p95_bps:161}, {p95_bps:null}, {excess_bytes:NaN}, {days:days.slice(1)},
    {days:[{bytes:'40',covered_s:0},...days.slice(1)],month_covered_s:20},
    {days:[{bytes:'-1',covered_s:10},...days.slice(1)]},
    {days:[{bytes:'40',covered_s:86401},...days.slice(1)],month_covered_s:86421},
    {days:[{bytes:'40',covered_s:10},{bytes:'1',covered_s:20},...days.slice(2)],month_bytes:'41'}
  ]) {
    const wrong = await run({response:{...profile,...change}});
    assert.equal(wrong.data.profile,null,JSON.stringify(change));
    assert.equal(wrong.data.samples.length,20);
    assert.equal(wrong.data.overhead_bytes,2075);
  }
  // A one-byte mismatch at this magnitude disappears if converted to Number first.
  const huge = await run({sample:{...report,in_bytes:'9007199254740993',out_bytes:'0'},
    response:{...profile,sample_bytes:'9007199254740992',month_bytes:'9007199254741032',
      days:days.map((d,i)=>i===1?{bytes:'9007199254740992',covered_s:20}:d)}});
  assert.equal(huge.data.profile,null);
  assert.equal(huge.data.sample_bytes,'9007199254740993');
  assert.equal(huge.data.samples.length,0);

  const failed = new Error('monthly profile unavailable');
  const fallback = await run({response:failed,rows:[...metrics,{metric_id:99}]});
  assert.equal(fallback.data.overhead_bytes,2075);
  assert.deepEqual(fallback.calls.filter(c=>c.path===rates).map(c=>c.params),['0','12'].map(offset=>({
    interface_id:scope.interface_id,from:time(1),to:time(21),limit:'500',offset
  })));
  assert.deepEqual(Array.from(fallback.data.samples,r=>r.bps),Array(19).fill(80).concat(160));
  assert.equal(fallback.result.observedGB,null);
  assert.equal(fallback.result.peakMbps,160/1e6);
  assert.equal(fallback.result.p95Mbps,80/1e6);
  assert.ok(Math.abs(fallback.result.volumeGB-210/20*seconds/1e9)<1e-12);
  assert.equal(fallback.result.spikeGB,seconds/2/1e9);

  for (const bad of [
    metrics.slice(1), [...metrics,metrics[19]], ...[
      {data_source:'sample'}, {interface_id:'other'}, {valid:false}, {invalid_reason:'counter_reset'},
      {in_delta_bytes:'7'}, {out_delta_bytes:null}, {interval_start:time(-1)},
      {sampled_at:time(2)}, {sampled_at:time(0)}
    ].map(change=>[{...metrics[0],...change},...metrics.slice(1)])
  ]) {
    const rejected = await run({response:failed,rows:bad});
    assert.equal(rejected.data.samples.length,0);
    assert.equal(rejected.result.peakMbps,null);
    assert.equal(rejected.result.p95Mbps,null);
    assert.equal(rejected.result.volumeGB,fallback.result.volumeGB);
  }
  for (const overhead of [failed, ...[{kind:'links'},{source:'sample'},{to:time(19)},
    {items:[]},{items:[{samples:1,bytes:null}]}].map(change=>({...inventory,...change}))]) {
    const independent = await run({overhead});
    assert.equal(independent.data.overhead_bytes,null);
    assert.equal(independent.result.volumeGB,ok.result.volumeGB);
    assert.equal(independent.data.profile.month_bytes,'250');
  }
  console.log('月度计费数据核对通过，覆盖月度汇总、每日分桶、数据来源、分页回退与独立盘点费用。');
}
main().catch(error=>{console.error(error);process.exitCode=1;});
