// Scenario estimates in decimal GB and Mbps. No API calls or persisted state.
(() => {
  'use strict';
  const GB = 1e9, DAY = 86400;
  const defaults = {scale:1, free:0, unit:1, flat:50, tier:10, first:1, extra:1.5, peak:10, p95:8, budget:100};
  const valid = x => Number.isFinite(x) && x >= 0;
  const known = x => valid(x) ? x : null;

  function calculate(data, settings) {
    const s = {...defaults, ...settings};
    const {bytes, covered_s:covered, duration_s:duration, overhead_bytes:overhead} = data;
    const measured = valid(bytes) && valid(covered) && covered > 0 && valid(duration) &&
      covered <= duration && valid(s.scale);
    const volumeGB = measured ? known(bytes / GB * s.scale) : null;
    const metered = volumeGB !== null && valid(s.free);
    const usage = gb => valid(s.free) && valid(s.unit) && valid(gb) ? known(Math.max(0, gb - s.free) * s.unit) : null;
    const charge = usage(volumeGB);
    const used = metered ? Math.max(0, volumeGB - s.free) : null;
    const tiered = metered && valid(s.tier) && valid(s.first) && valid(s.extra)
      ? known(Math.min(s.tier,used) * s.first + Math.max(0,used - s.tier) * s.extra) : null;
    // Savings if the indicated component disappeared, including any free quota.
    function incremental(component) {
      if (charge === null || !valid(component) || component > volumeGB) return null;
      return Math.min(charge,component * s.unit);
    }
    // SNMP inventory covers the whole network and gets its own allowance.
    const overheadCost = valid(overhead) && valid(s.scale) ? usage(overhead / GB * s.scale) : null;

    const samples = (measured && Array.isArray(data.samples) ? data.samples : [])
      .filter(r => valid(r?.bps) && valid(r.seconds) && r.seconds > 0)
      .sort((a,b) => a.bps - b.bps);
    const seconds = samples.reduce((sum,r) => sum + r.seconds,0);
    let peakMbps = null, p95Mbps = null, spikeGB = null;
    if (samples.length && seconds <= covered + 1e-6) {
      peakMbps = known(samples[samples.length - 1].bps / 1e6 * s.scale);
      if (samples.length >= 20) {
        // Weighted nearest rank. At exactly 95%, keep the lower rate.
        let elapsed = 0;
        const threshold = samples.find(r => (elapsed += r.seconds) >= .95 * seconds).bps;
        p95Mbps = known(threshold / 1e6 * s.scale);
        const excessBits = samples.reduce((sum,r) => sum + Math.max(0,r.bps - threshold) * r.seconds,0);
        spikeGB = known(excessBits / 8 / GB * s.scale);
      }
    }
    const bandwidth = (mbps, price) => valid(mbps) && valid(price) ? known(mbps * price) : null;
    const plans = [
      {id:'flat',name:'固定费用',cost:volumeGB === null ? null : known(s.flat)},
      {id:'usage',name:'按流量',cost:charge},
      {id:'tiered',name:'阶梯计费',cost:tiered},
      {id:'peak',name:'峰值带宽',cost:bandwidth(peakMbps,s.peak)},
      {id:'p95',name:'95 分位带宽',cost:bandwidth(p95Mbps,s.p95)}
    ];
    const minimum = Math.min(...plans.map(p => p.cost ?? Infinity));
    const cheapest = plans.filter(p => p.cost !== null &&
      Math.abs(p.cost - minimum) <= 4 * Number.EPSILON * Math.max(p.cost,minimum)).map(p => p.id);

    let forecast = null, exhausted = null;
    const begin = Date.parse(data.from), end = Date.parse(data.to);
    if (charge !== null && covered >= 3600 && covered / duration >= .8 &&
        end > begin && Math.abs((end - begin) / 1000 - duration) < .001) {
      const local = new Date(end + 8 * 3600000);
      const days = new Date(Date.UTC(local.getUTCFullYear(),local.getUTCMonth()+1,0)).getUTCDate();
      const dailyGB = volumeGB * DAY / covered;
      forecast = usage(dailyGB * days);
      if (valid(s.budget) && s.budget > 0 && forecast >= s.budget && s.unit > 0 && dailyGB > 0) {
        const day = Math.ceil((s.free + s.budget / s.unit) / dailyGB);
        exhausted = '第 ' + Math.min(days,day) + ' 天';
      }
    }
    return {plans,cheapest,volumeGB,peakMbps,p95Mbps,spikeGB,spikeCost:incremental(spikeGB),
      overheadCost,forecast,exhausted};
  }
  if (typeof window !== 'undefined') window.NmsPricing = {calculate};
  if (typeof module !== 'undefined' && module.exports) module.exports = {calculate};
})();
