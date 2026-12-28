const assert = require('node:assert/strict');
const {calculate, monthBounds,scenario,scenarios,tariffPreset} = require('../app/web/pricing-model.js');
const DAY=86400, GB=1e9;
const prices = result => Object.fromEntries(result.plans.map(p=>[p.id,p.cost]));
const close = (a,b)=>assert.ok(Math.abs(a-b)<1e-8, String(a)+' != '+String(b));
const data = {
  bytes:2*GB, covered_s:3600, duration_s:3600, overhead_bytes:1e8,
  from:'2024-01-31T15:30:00Z', to:'2024-01-31T16:30:00Z',
  samples:[...Array.from({length:19},()=>({bps:4e6,seconds:180})),{bps:12e6,seconds:180}]
};
const settings = {peak:10,p95:8,unit:2,free:1,tier:.5,first:1,extra:3,budget:100};

// Exclusive midnight belongs to the preceding Beijing calendar month.
assert.equal(monthBounds('2024-01-31T16:00:00Z').days,31);
assert.equal(monthBounds('2024-02-01T00:00:01+08:00').days,29);
assert.equal(monthBounds('2025-03-01T00:00:00+08:00').days,28);
assert.equal(monthBounds('2027-01-01T00:00:00+08:00').year,2026);

// No monthly profile. Use the hourly average, and carry the sample rate
// distribution forward without multiplying the Mbps tariff by hours.
const result = calculate(data,settings);
assert.equal(result.sampleGB,2);
assert.equal(result.observedGB,null);
assert.equal(result.volumeGB,2*24*29);
assert.deepEqual(prices(result),{flat:50,usage:2782,tiered:4172,peak:120,p95:32});
assert.deepEqual(result.cheapest,['p95']);
assert.equal(result.forecast,prices(result).usage);
assert.equal(result.exhausted,'第 2 天');
close(result.spikeGB,.18*24*29);
close(result.spikeCost,.36*24*29);
assert.equal(result.overheadCost,0);
const scaled = calculate(data,{...settings,scale:2});
assert.equal(scaled.volumeGB,4*24*29);
assert.equal(scaled.peakMbps,24);
assert.equal(scaled.p95Mbps,8);
close(scaled.spikeGB,result.spikeGB*2);
assert.equal(scaled.overheadCost,0);
assert.equal(calculate({...data,overhead_bytes:3e9},settings).overheadCost,4);
assert.equal(calculate({...data,bytes:null,overhead_bytes:3e9},settings).overheadCost,4);
assert.equal(calculate({...data,bytes:0,overhead_bytes:3e9},{...settings,scale:2}).overheadCost,4);
assert.equal(calculate(data,{free:1500}).spikeCost,0);

// 100 GB measured in 20 days, a 2 GB/day sample, ten missing days.
// Monthly quotas, tier thresholds and budget must not reset on individual days.
const profile = {
  month_bytes:'100000000000',month_covered_s:20*DAY, peak_bps:9e6,p95_bps:5e6,excess_bytes:1e9,
  days:Array.from({length:30},(_,i)=>i<20?{bytes:String(5*GB),covered_s:DAY}:{bytes:'0',covered_s:0})
};
const june={...data,from:'2026-06-01T16:00:00Z',to:'2026-06-02T16:00:00Z',duration_s:DAY,covered_s:DAY,profile};
const partial=calculate(june,{budget:102});
assert.equal(partial.observedGB,100);
assert.equal(partial.estimatedGB,20);
assert.equal(partial.volumeGB,120);
assert.equal(partial.exhausted,'第 21 天');
assert.deepEqual(prices(partial),{flat:50,usage:120,tiered:69,peak:1890,p95:1500});
assert.equal(partial.spikeGB,1);
assert.equal(partial.spikeCost,1);
assert.equal(calculate(june,{budget:5}).exhausted,'第 1 天');
assert.equal(calculate(june,{budget:5,free:5}).exhausted,'第 2 天');
assert.equal(calculate(june,{budget:120}).exhausted,'第 30 天');
assert.equal(calculate(june,{budget:121}).exhausted,null);
assert.equal(calculate(june,{budget:0}).exhausted,null);
assert.equal(calculate(june,{free:119.5}).spikeCost,.5);
assert.deepEqual(prices(calculate(june,{free:100,tier:12,first:.5,extra:2})),
  {flat:50,usage:20,tiered:22,peak:1890,p95:1500});
assert.deepEqual(prices(calculate(june,{scale:2,flat:123})),
  {flat:123,usage:240,tiered:129,peak:3780,p95:3000});
assert.deepEqual(calculate(june,{flat:40,p95:8}).cheapest,['flat','p95']);
assert.equal(calculate(june,{flat:0}).forecast,120);
assert.equal(calculate(june,{unit:0}).exhausted,null);
const complete={...june,profile:{...profile,month_covered_s:30*DAY,
  days:profile.days.map(day=>({...day,covered_s:DAY}))}};
assert.equal(calculate(complete).volumeGB,100);
assert.equal(calculate(complete).estimatedGB,0);
assert.equal(calculate({...complete,bytes:10*GB}).volumeGB,100);
assert.equal(calculate({...june,bytes:0}).volumeGB,100);
assert.equal(calculate({...june,profile:null}).volumeGB,60);

// Missing seconds are not assumed idle. Short windows remain explicitly estimable.
assert.equal(calculate({...june,covered_s:DAY/2}).volumeGB,140);
const brief={...data,from:'2024-01-31T16:15:00Z',duration_s:900,covered_s:800,bytes:.1*GB,samples:[]};
close(calculate(brief).volumeGB,.1*29*DAY/800);
assert.equal(calculate(brief).peakMbps,null);
const rates = data.samples.map(r=>({...r}));
rates[0].seconds--;
rates[19].seconds++;
assert.equal(calculate({...data,samples:rates}).p95Mbps,12);
rates[0].bps=null;
assert.equal(calculate({...data,samples:rates}).p95Mbps,null);
assert.equal(calculate({...data,samples:[{bps:5,seconds:3600}]}).p95Mbps,null);
assert.equal(calculate({...data,covered_s:3599}).peakMbps,null);
assert.equal(calculate({...data,overhead_bytes:null}).overheadCost,null);
assert.equal(calculate(data,{unit:NaN}).forecast,null);
for(const invalid of [null,'2',-1,Infinity,NaN]){
  assert.deepEqual(calculate({...data,bytes:invalid}).cheapest,[]);
  assert.deepEqual(calculate(data,{scale:invalid}).cheapest,[]);
}
for(const invalid of [{covered_s:0},{from:null},{to:'invalid'},{duration_s:7200}]){
  assert.deepEqual(calculate({...data,...invalid}).cheapest,[]);
}
assert.equal(calculate({...data,bytes:0,samples:[]}).forecast,0);
// Each demonstration is a complete trace, never a set of pre-selected prices.
assert.deepEqual(tariffPreset(),{price:'1',free:'0',limit:'',extra:'',budget:'100'});
assert.deepEqual(tariffPreset(true),{price:'1.4',free:'0',limit:'10',extra:'0.5',budget:'100'});
const winners = {light:'usage',steady:'peak',burst:'p95',day:'tiered',heavy:'flat'};
for (const to of ['2025-02-15','2024-02-15','2026-06-15','2026-12-15']){
  for (const key of Object.keys(scenarios)){
    const simulated = scenario({...june,to},key);
    assert.equal(simulated.profile,undefined);
    const r = calculate(simulated);
    assert.equal(r.overheadCost,null);
    assert.deepEqual(r.cheapest,[winners[key]]);
    assert.equal(calculate(simulated,{flat:0}).cheapest[0],'flat');
  }
}
close(calculate(scenario({to:'2026-12-10'},'heavy')).volumeGB,334.8);
assert.equal(scenario(data,''),data);
assert.throws(()=>scenario(data,'__proto__'));
// Six days (30 GB) known only by counters, four days projected at 2 GB/day.
const repaired={...june,profile:{...profile,recovered_bytes:'30000000000',recovered_s:6*DAY,
  days:profile.days.map((d,i)=>i>=20&&i<26?{...d,recovered_s:DAY,recovered_bytes:String(5*GB)}:d)}};
const r=calculate(repaired,{budget:107});
assert.equal(r.observedSeconds,20*DAY);
assert.equal(r.missingSeconds,4*DAY);
assert.equal(r.recoveredGB,30);
assert.equal(r.estimatedGB,8);
assert.equal(r.volumeGB,138);
assert.equal(r.peakMbps,9);
assert.equal(r.p95Mbps,5);
assert.equal(r.exhausted,'第 22 天');
assert.equal(calculate(repaired,{scale:2}).volumeGB,276);
assert.equal(calculate(repaired,{budget:106,free:30}).exhausted,'第 29 天');
assert.equal(calculate(repaired,{scale:4}).overheadCost,r.overheadCost);

// Use exact decimal thresholds for the cumulative total, even on a plateau.
const monthly = (days, tariff = {}, sample = {}) => {
  const entries = Array.from({length:30}, (_, i) => ({
    covered_s:DAY, bytes:String(days[i] ?? 0), ...sample[i]
  }));
  const total = key => entries.reduce((sum,d)=>sum+Number(d[key]||0),0);
  return calculate({...june, profile:{...profile, month_bytes:String(total('bytes')),
    recovered_bytes:String(total('recovered_bytes')), recovered_s:total('recovered_s'),
    month_covered_s:total('covered_s'), days:entries}}, {unit:2.3,budget:230,...tariff});
};
assert.equal(monthly([2*GB,98*GB]).exhausted,'第 2 天');
assert.equal(monthly([2*GB,98*GB]).forecast,230);
assert.equal(calculate({...june,covered_s:0.5,bytes:500,profile:null},{unit:2.3,budget:0.19872}).exhausted,'第 1 天');
assert.equal(monthly([2*GB,98*GB-1],{}, {1:{covered_s:DAY-0.000001}}).exhausted,null);
assert.equal(monthly([2*GB,98*GB-1],{}, {1:{covered_s:DAY-0.000044}}).exhausted,'第 2 天');
assert.equal(monthly([2*GB,98*GB,2*GB]).exhausted,'第 2 天');
assert.equal(monthly([2*GB,98*GB-1]).exhausted,null);
assert.equal(monthly([2*GB,98*GB-1,1]).exhausted,'第 3 天');
assert.equal(monthly([2*GB,98*GB],{budget:230.000001}).exhausted,null);
assert.equal(monthly([2*GB,49*GB],{free:2,scale:2}).exhausted,'第 2 天');
assert.equal(monthly([2*GB,97*GB],{}, {1:{recovered_s:60,covered_s:DAY-60,recovered_bytes:'1000000000'}}).exhausted,'第 2 天');
assert.equal(monthly([2*GB,96*GB],{}, {29:{covered_s:0}}).exhausted,'第 30 天');
assert.equal(monthly([2*GB,98*GB],{unit:2.3e-8,budget:2.3e-6}).exhausted,'第 2 天');
console.log('月费试算通过五种独立月费、按日预算、月界、实测优先、缺测补估、纯样本外推与 P95 检查。');
