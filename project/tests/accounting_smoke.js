// Run directly in Node. No DEV, rate changes or network traffic.
const assert=require('node:assert/strict');
const {estimate,tariff,money,directions,localFlows,period,billingWindow}=require('../app/web/accounting.js');
assert.equal(estimate(514593003n,'1'),'¥0.5146');
assert.equal(estimate(14n,''),'未计价');
assert.equal(estimate(1n,'1.12345'),'单价无效');
assert.equal(estimate(9007199254740993000n,'1'),'¥9007199254.7410');
const calc=tariff({price:'1',free:'0.1',limit:'0.5',extra:'2',budget:'1.0'});
assert.deepEqual(calc(100000000n),{first:0n,second:0n,free:100000000n,charge:0n,over:false});
assert.equal(money(calc(850000000n).charge),'¥1.0000');
assert.equal(calc(850000000n).over,false);
assert.equal(calc(900000000n).over,true);
for (const q of [{price:'-1'},{price:'0.001',limit:'0',extra:'0'},{price:'3',limit:'1'},{price:'NaN'},{price:'1',extra:'1'},{price:'1',free:'1e9'}])
  assert.throws(()=>tariff(q));
const d=Date.parse('2024-03-03T16:03:31Z');
const fmt=t=>new Date(t).toISOString().slice(0,19)+'Z';
assert.deepEqual(period('lastMonth',d).map(fmt),['2024-01-31T16:00:00Z','2024-02-29T16:00:00Z']);
assert.deepEqual(period('lastWeek',d).map(fmt),['2024-02-25T16:00:00Z','2024-03-03T16:00:00Z']);
assert.deepEqual(billingWindow('2024-02-29T00:00','2024-03-31T00:00:00'),
  {from:'2024-02-28T16:00:00Z',to:'2024-03-30T16:00:00Z'});
assert.deepEqual(billingWindow('2026-10-13T17:00','2026-10-13T17:00:01'),
  {from:'2026-10-13T09:00:00Z',to:'2026-10-13T09:00:01Z'});
assert.throws(()=>billingWindow('2024-02-29T00:00','2024-03-31T00:00:01'),/31 天/);
for(const invalid of ['', '2026-02-29T17:00', '2026-10-13T17:00:00.6', '10000-01-01T00:00']){
  assert.throws(()=>billingWindow(invalid,'2026-10-13T18:00'),/整秒/);
  assert.throws(()=>billingWindow('2026-10-13T16:00',invalid),/整秒/);
}
assert.throws(()=>billingWindow('2026-10-13T17:00:00','2026-10-13T17:00'),/晚于/);
const [from,to]=period('1',d).map(fmt);
const header='start,end,src,dst,bytes,flow_id\n';
const record=from+','+to+',a,b,9007199254740993,abc\n';
const parsed=localFlows(header+record+record+from+','+to+',b,a,0,def\n'+from+','+to+',b,c,-1,ghi\n'+to+','+to+',a,b,9,jkl',from,to);
assert.deepEqual(parsed.counts,{used:2,internal:0,invalid:1,outside:1,duplicate:1});
assert.equal(parsed.items[0].bytes,9007199254740993n);
for(const wrong of ['2024-02-30T15:30:00Z','2024-03-03T24:00:00Z','2024-03-03T15:30:00']){
  assert.equal(localFlows(header+record.replace(from,wrong),from,to).counts.invalid,1);
}
assert.throws(()=>localFlows(header+record+record.replace('993','994'),from,to));
assert.throws(()=>localFlows('start,end,dst,bytes',from,to));
const start='2026-10-13T09:00:00Z',end='2026-10-13T09:01:00Z';
const first=start+','+end+',R1,R6,17,a\n';
const second=end+',2026-10-13T09:02:00Z,R1,R6,108,a\n';
const later='2026-10-13T09:02:00Z';
for(const body of [first+second,second+first])
  for(const [begin,finish] of [[start,end],[end,later],[later,'2026-10-13T09:03:00Z']])
    assert.throws(()=>localFlows(header+body,begin,finish),/flow_id/);
const repeated=localFlows(header+first.repeat(2)+second.replace(',a',',b').repeat(2),start,end);
assert.equal(repeated.items[0].bytes,17n);
assert.deepEqual(repeated.counts,{invalid:0,outside:2,duplicate:1,internal:0,used:1});
const millis=Date.parse(start)+120;
const fractions=localFlows(header+`${start},2026-10-13T09:01:00.000100Z,R1,R6,100,a
${start},2026-10-13T09:01:00.000000001Z,R1,R6,100,b
${start},2026-10-13T09:01:00.000000000Z,R1,R6,1,c
2026-10-13T17:00+08,2026-10-13T17:00:59.999999999+0800,R1,R6,2,d
2026-10-13 17:00:00.1200+08:00,${millis},R1,R6,4,e
2026-10-13T09:00:00.120000001Z,${millis},R1,R6,100,f
2026-10-13T10:00:00+00:60,${end},R1,R6,100,g`,start,end);
assert.deepEqual(fractions.items,[{src:'R1',dst:'R6',bytes:7n,samples:3}]);
assert.deepEqual(fractions.counts,{invalid:2,outside:2,duplicate:0,internal:0,used:3});
const pairs=directions([...parsed.items,{src:'a',dst:'b',bytes:'10'},{src:'a',dst:'c',bytes:null}]);
assert.equal(pairs.length,2);assert.equal(pairs[0].bytes,9007199254741003n);assert.equal(pairs[1].bytes,0n);
console.log('计费检查通过，覆盖精确金额、阶梯与预算、北京时间账期、CSV 归属、去重和缺测。');
const {matchPair,comparison}=require('../app/web/accounting.js');
const traffic=[{src:'DEV',dst:'R1'},{src:'R1',dst:'DEV'},{src:'DEV',dst:'R2'}];
assert.deepEqual(matchPair(traffic,'R1','DEV'),traffic.slice(0,2));
assert.deepEqual(matchPair(traffic,'DEV',''),traffic);
assert.deepEqual(matchPair(traffic,'R1','R2'),[]);
assert.match(comparison({comparison:'aligned',difference_bytes:'-10'}),/-10 B/);
assert.doesNotMatch(comparison({comparison:'unaligned',difference_bytes:'72'}),/72/);
