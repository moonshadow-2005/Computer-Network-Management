// One Beijing calendar month, five mutually exclusive plans. No price is sent to DEV.
(() => {
  'use strict';
  const GB = 1e9, DAY = 86400, BEIJING = 8 * 3600000;
  const defaults = Object.freeze({scale:1, free:0, unit:1, flat:50, tier:10, first:1.4, extra:.5, peak:210, p95:300, budget:100});
  // Illustrative duty cycles, in bit/s. No simulated values enter the traffic report.
  const scenarios = Object.freeze({
    light:  {name:'轻量间歇', low:3000,   high:80000,   active:10},
    steady: {name:'平稳传输', low:100000, high:100000,  active:100},
    burst:  {name:'短时突发', low:10000,  high:1000000, active:4},
    day:    {name:'日间业务', low:5000,   high:240000,  active:50},
    heavy:  {name:'持续高负载', low:1000000, high:1000000, active:100}
  });
  function scenario(data, key) {
    if (!key) return data;
    const spec = scenarios[key];
    if (!Object.hasOwn(scenarios,key)) throw Error('未知模拟场景');
    const samples = Array.from({length:100}, (_,i) =>
      ({bps:i < spec.active ? spec.high : spec.low, seconds:36}));
    return {scenario:spec, data_source:'simulation', to:data.to,
      from:new Date(Date.parse(data.to)-3600000).toISOString(), covered_s:3600, duration_s:3600,
      bytes:samples.reduce((sum,r)=>sum+r.bps*r.seconds/8,0), samples, overhead_bytes:null};
  }
  function tariffPreset(tiered = false) {
    const {unit, first, free, tier, extra, budget} = defaults;
    return {price:String(tiered ? first : unit),free:String(free),limit:tiered ? String(tier) : '',
      extra:tiered ? String(extra) : '',budget:String(budget)};
  }
  const valid = x => Number.isFinite(x) && x >= 0;
  const known = x => valid(x) ? x : null;

  function monthBounds(to) {
    const end = Date.parse(to);
    if (!Number.isFinite(end)) return null;
    // An interval ending at midnight on the first belongs to the preceding month.
    const local = new Date(end - 1 + BEIJING);
    const year = local.getUTCFullYear(), month = local.getUTCMonth();
    const start = Date.UTC(year, month, 1) - BEIJING;
    const stop = Date.UTC(year, month + 1, 1) - BEIJING;
    return {start, stop, year, month:month+1, days:(stop-start)/1000/DAY, seconds:(stop-start)/1000};
  }

  // Fallback when the monthly aggregate is unavailable. Repeating a trace changes
  // the integral above P95, never the Mbps values or the number of real observations.
  function sampleRates(data, seconds) {
    const rows = Array.isArray(data.samples) ? [...data.samples] : [];
    if (!rows.length || rows.some(r => !valid(r?.bps) || !valid(r.seconds) || !r.seconds) ||
        Math.abs(rows.reduce((s,r) => s+r.seconds,0) - data.covered_s) > 1e-6) return {};
    rows.sort((a,b) => a.bps - b.bps);
    const peak_bps = rows[rows.length-1].bps;
    if (rows.length < 20) return {peak_bps};
    let elapsed = 0;
    const p95_bps = rows.find(r => (elapsed += r.seconds) >= .95 * data.covered_s).bps;
    const above = rows.reduce((s,r) => s + Math.max(0, r.bps-p95_bps)*r.seconds, 0);
    return {peak_bps, p95_bps, excess_bytes:above/8 * (seconds/data.covered_s)};
  }

  // Compare decimal tariffs before rounding for display. In particular, 100 GB
  // at 2.30 must reach 230, while an actual shortfall of one byte must not.
  function fraction(value) {
    const [digits, exponent = '0'] = String(value).split('e');
    const [whole, decimals = ''] = digits.split('.');
    const places = decimals.length - Number(exponent);
    const n = BigInt(whole + decimals);
    return places < 0 ? [n * 10n ** BigInt(-places), 1n] : [n, 10n ** BigInt(places)];
  }

  // The monthly API splits coverage at midnight in integer microseconds.
  const ticks = seconds => BigInt(Math.round(seconds * 1e6));
  function usageProjection(data, month, settings, approximateCharge) {
    const {scale, free, unit, budget} = settings;
    const [b, bd] = fraction(valid(budget) ? budget : 0), [u, ud] = fraction(unit);
    const [f, fd] = fraction(free), [s, sd] = fraction(scale);
    const sample = BigInt(data.sample_bytes ?? data.bytes);
    const duration = ticks(data.covered_s);
    // Keep one common denominator for all days. Deduct the monthly allowance once.
    const gbDenominator = duration * BigInt(GB) * sd;
    const denominator = gbDenominator * fd * ud;
    let measured = 0n, covered = 0n, cost = 0n, exhausted = null;
    for (let i = 0; i < month.days; i++) {
      const day = data.profile?.days[i];
      measured += BigInt(day?.bytes ?? 0) + BigInt(day?.recovered_bytes ?? 0);
      covered += ticks(day?.covered_s ?? 0) + ticks(day?.recovered_s ?? 0);
      const missing = ticks((i+1)*DAY) - covered;
      const volume = (measured * duration + sample * missing) * s;
      const billable = volume * fd - f * gbDenominator;
      cost = billable > 0n ? billable * u : 0n;
      if (!exhausted && b > 0n && cost * bd >= b * denominator)
        exhausted = '第 ' + (i+1) + ' 天';
    }
    // Large decimal exponents can exceed Number's range before division.
    const charge = Number.isFinite(Number(denominator))
      ? Number(cost / denominator) + Number(cost % denominator) / Number(denominator) : approximateCharge;
    return {charge, exhausted};
  }

  function calculate(data, settings) {
    const s = {...defaults, ...settings};
    const {bytes, covered_s:covered, duration_s:duration, overhead_bytes:overhead} = data;
    const month = monthBounds(data.to);
    const usable = !!month && valid(bytes) && Number.isInteger(bytes) && valid(covered) && covered >= 1e-6 &&
      valid(duration) && covered <= duration && valid(s.scale) &&
      Math.abs((Date.parse(data.to)-Date.parse(data.from))/1000-duration) < .001;
    const profile = usable ? data.profile : null;
    const sampleGB = usable ? bytes / GB : null;
    const observedSeconds = profile?.month_covered_s ?? 0;
    const recoveredSeconds = profile?.recovered_s ?? 0;
    const recoveredGB = Number(profile?.recovered_bytes ?? 0) / GB;
    const missingSeconds = usable ? month.seconds - observedSeconds - recoveredSeconds : null;
    // The observed sum already contains the sample wherever they overlap.
    const observedGB = profile ? Number(profile.month_bytes) / GB : null;
    const estimatedGB = usable ? known(sampleGB * (missingSeconds/covered)) : null;
    const volumeGB = estimatedGB === null ? null : known(((observedGB ?? 0) + recoveredGB + estimatedGB) * s.scale);
    const usage = gb => valid(s.free) && valid(s.unit) && valid(gb)
      ? known(Math.max(0,gb-s.free)*s.unit) : null;
    const approximateCharge = usage(volumeGB);
    const {charge, exhausted} = approximateCharge === null ? {charge:null, exhausted:null}
      : usageProjection(data, month, s, approximateCharge);
    const used = volumeGB !== null && valid(s.free) ? Math.max(0, volumeGB-s.free) : null;
    const tiered = used !== null && valid(s.tier) && valid(s.first) && valid(s.extra)
      ? known(Math.min(s.tier,used)*s.first + Math.max(0,used-s.tier)*s.extra) : null;

    const rates = volumeGB === null ? {} : profile || sampleRates(data,month.seconds);
    const scaled = (value, divisor) => valid(value) ? known(value/divisor * s.scale) : null;
    const peakMbps = scaled(rates.peak_bps,1e6);
    const p95Mbps = scaled(rates.p95_bps,1e6);
    const spikeGB = scaled(rates.excess_bytes,GB);
    const spikeCost = charge !== null && valid(spikeGB) ? Math.min(charge, spikeGB*s.unit) : null;
    // Network-wide inventory is a separate sample-window estimate, never an interface charge.
    const overheadCost = valid(overhead) ? usage(overhead/GB) : null;
    const bandwidth = (mbps,price) => valid(mbps) && valid(price) ? known(mbps*price) : null;
    const plans = [
      {id:'flat',name:'固定包月',cost:volumeGB === null ? null : known(s.flat)},
      {id:'usage',name:'按流量',cost:charge},
      {id:'tiered',name:'阶梯计费',cost:tiered},
      {id:'peak',name:'峰值带宽',cost:bandwidth(peakMbps,s.peak)},
      {id:'p95',name:'95 分位带宽',cost:bandwidth(p95Mbps,s.p95)}
    ];
    const minimum = Math.min(...plans.map(p => p.cost ?? Infinity));
    const cheapest = plans.filter(p => p.cost !== null &&
      Math.abs(p.cost-minimum) <= 4*Number.EPSILON*Math.max(p.cost,minimum)).map(p => p.id);

    return {month, sampleGB, observedGB, observedSeconds, recoveredGB, recoveredSeconds, estimatedGB, missingSeconds,
      volumeGB, peakMbps, p95Mbps, spikeGB, spikeCost, overheadCost, plans, cheapest,
      minimum:known(minimum), forecast:charge, exhausted};
  }
  const model = {calculate, monthBounds, defaults, scenarios, scenario, tariffPreset};
  if (typeof window !== 'undefined') window.NmsPricing = model;
  if (typeof module !== 'undefined' && module.exports) module.exports = model;
})();
