// One Beijing calendar month, five mutually exclusive plans. No price is sent to DEV.
(() => {
  'use strict';
  const GB = 1e9, DAY = 86400, BEIJING = 8 * 3600000;
  const defaults = Object.freeze({scale:1, free:0, unit:1, flat:50, tier:10, first:1, extra:1.5, peak:10, p95:8, budget:100});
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

  function calculate(data, settings) {
    const s = {...defaults, ...settings};
    const {bytes, covered_s:covered, duration_s:duration, overhead_bytes:overhead} = data;
    const month = monthBounds(data.to);
    const usable = !!month && valid(bytes) && valid(covered) && covered > 0 &&
      valid(duration) && covered <= duration && valid(s.scale) &&
      Math.abs((Date.parse(data.to)-Date.parse(data.from))/1000-duration) < .001;
    const profile = usable ? data.profile : null;
    const sampleGB = usable ? bytes / GB : null;
    const observedSeconds = profile?.month_covered_s ?? 0;
    const missingSeconds = usable ? month.seconds - observedSeconds : null;
    // The observed sum already contains the sample wherever they overlap.
    const observedGB = profile ? Number(profile.month_bytes) / GB : null;
    const estimatedGB = usable ? known(sampleGB * (missingSeconds/covered)) : null;
    const volumeGB = estimatedGB === null ? null : known(((observedGB ?? 0) + estimatedGB) * s.scale);
    const usage = gb => valid(s.free) && valid(s.unit) && valid(gb)
      ? known(Math.max(0,gb-s.free)*s.unit) : null;
    const charge = usage(volumeGB);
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
    const overheadCost = usage(scaled(overhead,GB));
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

    // Apply the allowance once to the cumulative monthly total, including daily gaps.
    let exhausted = null;
    if (charge !== null && valid(s.budget) && s.budget > 0 && charge >= s.budget) {
      let bytesSoFar = 0, coveredSoFar = 0;
      for (let i = 0; i < month.days; i++) {
        const day = profile?.days[i];
        bytesSoFar += Number(day?.bytes ?? 0);
        coveredSoFar += day?.covered_s ?? 0;
        const gaps = (i+1)*DAY - coveredSoFar;
        const cost = usage((bytesSoFar/GB + sampleGB*(gaps/covered))*s.scale);
        if (cost >= s.budget || i+1 === month.days) {
          exhausted = '第 ' + (i+1) + ' 天';
          break;
        }
      }
    }
    return {month, sampleGB, observedGB, observedSeconds, estimatedGB, missingSeconds,
      volumeGB, peakMbps, p95Mbps, spikeGB, spikeCost, overheadCost, plans, cheapest,
      minimum:known(minimum), forecast:charge, exhausted};
  }
  const model = {calculate, monthBounds, defaults};
  if (typeof window !== 'undefined') window.NmsPricing = model;
  if (typeof module !== 'undefined' && module.exports) module.exports = model;
})();
