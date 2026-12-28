const assert = require('node:assert/strict');
const {calculate} = require('../app/web/pricing-model.js');
const data = {
  bytes:2e9, covered_s:3600, duration_s:3600, overhead_bytes:1e8,
  from:'2024-01-31T15:30:00Z', to:'2024-01-31T16:30:00Z',
  samples:[...Array.from({length:19},()=>({bps:4e6,seconds:180})),{bps:12e6,seconds:180}]
};
const settings = {unit:2,free:1,tier:.5,first:1,extra:3,budget:100};
const prices = result => Object.fromEntries(result.plans.map(p=>[p.id,p.cost]));
const measured = calculate(data,settings);
assert.deepEqual(prices(measured),{flat:50,usage:2,tiered:2,peak:120,p95:32});
assert.deepEqual(measured.cheapest,['usage','tiered']);
assert.equal(measured.spikeGB,.18);
assert.equal(measured.spikeCost,.36);
assert.equal(measured.overheadCost,0);
assert.equal(measured.forecast,(48*29-1)*2);
assert.equal(measured.exhausted,'第 2 天');
const scaled = calculate(data,{...settings,scale:2});
assert.equal(scaled.volumeGB,4);
assert.equal(scaled.peakMbps,24);
assert.equal(scaled.p95Mbps,8);
assert.equal(scaled.spikeGB,.36);
assert.equal(scaled.overheadCost,0);
assert.equal(calculate({...data,overhead_bytes:3e9},settings).overheadCost,4);
assert.equal(calculate({...data,bytes:null,overhead_bytes:3e9},settings).overheadCost,4);
assert.equal(calculate({...data,bytes:0,overhead_bytes:3e9},{...settings,scale:2}).overheadCost,10);
const free = calculate(data,{free:3});
assert.equal(free.spikeCost,0);
assert.equal(free.overheadCost,0);
const rates = data.samples.map(r=>({...r}));
rates[0].seconds--;
rates[19].seconds++;
assert.equal(calculate({...data,samples:rates}).p95Mbps,12);
rates[0].bps=null;
assert.equal(calculate({...data,samples:rates}).p95Mbps,null);
assert.equal(calculate({...data,samples:[]}).peakMbps,null);
assert.equal(calculate({...data,covered_s:3599}).forecast,null);
assert.equal(calculate({...data,duration_s:7200,from:'2024-01-31T14:30:00Z'}).forecast,null);
assert.equal(calculate({...data,overhead_bytes:null}).overheadCost,null);
assert.equal(calculate(data,{budget:1e6}).exhausted,null);
assert.equal(calculate(data,{unit:0}).exhausted,null);
assert.equal(calculate(data,{unit:NaN}).forecast,null);
for(const invalid of [null,'2',-1,Infinity,NaN]){
  assert.deepEqual(calculate({...data,bytes:invalid}).cheapest,[]);
  assert.deepEqual(calculate(data,{scale:invalid}).cheapest,[]);
}
assert.deepEqual(calculate({...data,covered_s:0}).cheapest,[]);
assert.equal(calculate({...data,bytes:0,samples:[]}).forecast,0);
console.log('计价模型通过时长加权、阶梯单价、缺测、北京时间月份与预算检查。');
