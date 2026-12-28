// Derive pricing inputs from the exact intervals counted by the interface report.
(() => {
  'use strict';
  const limit = 4096;
  function count(value) {
    if (typeof value === 'string' && /^\d{1,32}$/.test(value)) return BigInt(value);
    return Number.isSafeInteger(value) && value >= 0 ? BigInt(value) : null;
  }
  function volume(inbound, outbound, direction) {
    const a = count(inbound), b = count(outbound);
    if (direction === 'in') return a;
    if (direction === 'out') return b;
    return direction === 'both' && a !== null && b !== null ? a + b : null;
  }

  async function samples(report, window, direction, total) {
    const ids = report.metric_sample_ids;
    if (!Array.isArray(ids) || !ids.length || ids.length > limit || total === null ||
        !ids.every(id => Number.isSafeInteger(id) && id > 0)) return [];
    const wanted = new Set(ids);
    if (wanted.size !== ids.length) return [];
    // /metrics uses [from,to), but /traffic includes ends in (from,to].
    // Both endpoints store timestamps at whole-second resolution.
    const start = Date.parse(window.from), end = Date.parse(window.to);
    const shift = time => new Date(time + 1000).toISOString();
    const query = new URLSearchParams({interface_id: window.interface_id, from: shift(start), to: shift(end)});
    const found = new Map();
    let offset = 0;
    while (offset < limit && found.size < wanted.size) {
      const size = Math.min(500, limit - offset);
      query.set('limit', size);
      query.set('offset', offset);
      const page = await api('/metrics?' + query);
      if (!Array.isArray(page.items) || !page.items.length || page.items.length > size) return [];
      for (const row of page.items) {
        if (!wanted.has(row.metric_id)) continue;
        if (found.has(row.metric_id) || !row.valid || row.invalid_reason ||
            row.interface_id !== window.interface_id || row.data_source !== report.data_source) return [];
        found.set(row.metric_id, row);
      }
      offset += page.items.length;
      if (offset >= page.total || (page.total == null && page.items.length < size)) break;
    }
    if (found.size !== ids.length) return [];
    let previous = start, bytes = 0n, covered = 0;
    const values = [];
    for (const id of ids) {
      const row = found.get(id);
      const a = Date.parse(row.interval_start), b = Date.parse(row.sampled_at);
      const seconds = (b - a) / 1000;
      const delta = volume(row.in_delta_bytes, row.out_delta_bytes, direction);
      if (delta === null || !(seconds > 0 && seconds <= 60) || a < previous || b > end) return [];
      values.push({bps: Number(delta * 8n) / seconds, seconds});
      previous = b;
      covered += seconds;
      bytes += delta;
    }
    return covered === window.covered_s && bytes === total ? values : [];
  }

  async function overhead({from, to}) {
    const query = new URLSearchParams({from, to, source: 'live', kind: 'inventory'});
    const data = await api('/traffic/matrix?' + query);
    if (data.kind !== 'inventory' || data.source !== 'live' || !data.items?.length ||
        Date.parse(data.from) !== Date.parse(from) || Date.parse(data.to) !== Date.parse(to)) return null;
    let sum = null;
    for (const row of data.items) {
      // No validated reply: there is no corresponding response volume to add.
      if (row.bytes == null && row.samples === 0) continue;
      const value = count(row.bytes);
      if (value === null) return null;
      sum = (sum ?? 0n) + value;
    }
    return sum === null ? null : Number(sum);
  }

  // The traffic report and monthly profile are separate read-only snapshots.
  // Join only if scope, sample totals and the sum of the daily buckets agree.
  async function monthly(report, sample, direction, total) {
    if (total === null || !['live','sample'].includes(report.data_source)) return null;
    const {interface_id, from, to} = sample;
    const month = window.NmsPricing.monthBounds(to);
    const query = new URLSearchParams({interface_id, from, to, direction});
    const p = await api('/traffic/monthly-profile?' + query);
    const nonnegative = x => Number.isFinite(x) && x >= 0;
    if (!p || p.interface_id !== interface_id || p.direction !== direction ||
        p.data_source !== report.data_source ||
        Date.parse(p.from) !== Date.parse(from) || Date.parse(p.to) !== Date.parse(to) ||
        p.sample_covered_s !== sample.covered_s || count(p.sample_bytes) !== total ||
        p.sample_intervals !== report.metric_sample_ids?.length ||
        Date.parse(p.month_from) !== month.start || Date.parse(p.month_to) !== month.stop ||
        !Number.isSafeInteger(p.month_intervals) || p.month_intervals < 0 ||
        !nonnegative(p.month_covered_s) || p.month_covered_s > month.seconds ||
        (p.month_intervals === 0) !== (p.month_covered_s === 0) ||
        !Array.isArray(p.days) || p.days.length !== month.days ||
        !nonnegative(p.peak_bps) || !(p.p95_bps === null && p.excess_bytes === null ||
          nonnegative(p.p95_bps) && p.p95_bps <= p.peak_bps && nonnegative(p.excess_bytes))) return null;
    let bytes = 0n, seconds = 0;
    for (const day of p.days) {
      const amount = count(day.bytes);
      if (amount === null || !nonnegative(day.covered_s) || day.covered_s > 86400 ||
          (day.covered_s === 0 && amount !== 0n)) return null;
      bytes += amount;
      seconds += day.covered_s;
    }
    if (Date.parse(from) >= month.start && (seconds < sample.covered_s || bytes < total ||
        p.month_intervals < p.sample_intervals)) return null;
    return bytes === count(p.month_bytes) && Math.abs(seconds-p.month_covered_s) < 1e-6 ? p : null;
  }

  async function load(report, params) {
    const from = report.from || params.get('from'), to = report.to || params.get('to');
    const direction = params.get('direction') || report.direction || 'both';
    const duration = (Date.parse(to) - Date.parse(from)) / 1000;
    const covered = report.covered_s;
    const usable = Number.isFinite(covered) && covered > 0 && covered <= duration &&
      ['live','sample'].includes(report.data_source);
    const total = usable ? volume(report.in_bytes, report.out_bytes, direction) : null;
    const sample = {interface_id:report.interface_id || params.get('interface_id'), from, to,
      direction, data_source:report.data_source, duration_s:duration > 0 ? duration : 0,
      covered_s:usable ? covered : 0, bytes:total === null ? null : Number(total)};
    const [rates, inventory] = await Promise.all([
      monthly(report,sample,direction,total).catch(() => null).then(async profile =>
        profile ? {profile} : {profile:null, samples:await samples(report,sample,direction,total).catch(() => [])}),
      report.data_source === 'live' && duration > 0 ? overhead(sample).catch(() => null) : null,
    ]);
    return {...sample, ...rates, overhead_bytes: inventory};
  }
  window.NmsPricingData = {load};
})();
