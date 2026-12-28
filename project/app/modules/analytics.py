"""On-demand analytics over existing observations. Never starts a collection."""
from __future__ import annotations

from collections import Counter, deque
from datetime import datetime, timezone
from math import ceil
from statistics import median
import shutil
import sqlite3
from sys import float_info
import threading
import time

from app.core.network_inventory import registered_nodes
from app.modules.fault_config import diff_snapshots
from app.modules.perf_accounting import MAX_GAP_S, byte_count
from app.modules.topology_history import build_replay


def epoch(value):
    return int(datetime.fromisoformat(value.replace("Z", "+00:00")).timestamp())


def stamp(value):
    return datetime.fromtimestamp(value, timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


class ByteSum:
    """Keep integer precision beyond both JS and SQLite's integer range."""
    def __init__(self):
        self.total = 0

    def step(self, value):
        self.total += int(value)

    def finalize(self):
        return str(self.total)


# One row per bucket. Previous window is one aggregate per target.
_BUCKET = """CASE WHEN sampled_at < :start THEN -1 ELSE
    (cast(strftime('%s',sampled_at) as integer)-:origin)/:step END AS slot"""
# Match Number.isSafeInteger in the raw chart. Only RTT requires a reply.
_PING = f"""SELECT {_BUCKET}, count(*) n, sum(ok) good, max(sampled_at) last,
    avg(measured_rtt) FILTER (WHERE ok) rtt,
    count(measured_rtt) FILTER (WHERE ok) replies,
    sum(CASE WHEN ok THEN packets_sent END) sent,
    sum(CASE WHEN ok THEN packets_received END) received
  FROM (SELECT sampled_at,packets_sent,packets_received,
    CASE WHEN query_status='ok' AND typeof(packets_sent)='integer' AND typeof(packets_received)='integer'
    AND packets_sent BETWEEN 1 AND 9007199254740991 AND packets_received BETWEEN 0 AND packets_sent
    THEN 1 ELSE 0 END ok,
    CASE WHEN packets_received>0 AND rtt_ms BETWEEN 0 AND :max_float THEN rtt_ms END measured_rtt
    FROM ping_samples WHERE device_id=:id AND data_source=:source
      AND sampled_at>=:prior AND sampled_at<:end LIMIT -1)
  GROUP BY slot ORDER BY slot"""
# Ordered by the existing (interface_id, sampled_at) index. Stream both periods
# once so even a single broad chart bucket retains short, timed observations.
_RATES = """SELECT metric_id, sampled_at,
    cast(strftime('%s',interval_start) AS integer), cast(strftime('%s',sampled_at) AS integer),
    in_delta_bytes, out_delta_bytes,
    CASE WHEN in_util_pct BETWEEN 0 AND :max_float THEN in_util_pct END,
    CASE WHEN out_util_pct BETWEEN 0 AND :max_float THEN out_util_pct END,
    valid=1 AND coalesce(invalid_reason,'')='' AND in_rate_bps BETWEEN 0 AND :max_float
            AND out_rate_bps BETWEEN 0 AND :max_float
    FROM metric_samples WHERE interface_id=:id AND data_source=:source
      AND sampled_at>:prior AND sampled_at<=:end ORDER BY sampled_at,metric_id"""


def _set_rates(r):
    seconds = r["covered"]
    for key, field in (("rx", "inbound"), ("tx", "outbound")):
        r[key] = 8 * int(r[field]) / seconds if seconds else None
    r["rate"] = 8 * (int(r["inbound"]) + int(r["outbound"])) / seconds if seconds else None


def _flag(key, slot, value, base, margin, count, run, basis):
    score = (value - base) / margin
    return dict(metric=key, slot=slot, value=value, baseline=base, threshold=base+margin,
                consecutive=run, basis=basis, history_count=count,
                severity="high" if score >= 4 else "medium" if score >= 2 else "low")


_RATE_KEYS = ("rx", "tx", "rate")
_RATE_FLOOR = 2_000


class _RateHistory:
    """One interface, bounded memory. Keep the strongest excursion per slot and metric."""
    def __init__(self):
        self.recent = [deque(maxlen=24) for _ in _RATE_KEYS]
        self.runs = [0, 0, 0]
        self.peaks = {}
        self.last = None

    def add(self, slot, ident, begin, end, inbound, outbound, interrupted):
        if self.last != begin or interrupted:
            self.runs = [0, 0, 0]
            if self.last is not None and begin - self.last > 900:
                for trail in self.recent:
                    trail.clear()
        self.last = end
        seconds = end - begin
        values = (8*inbound/seconds, 8*outbound/seconds, 8*(inbound+outbound)/seconds)
        for i, value in enumerate(values):
            trail = self.recent[i]
            if slot >= 0 and len(trail) >= 8 and value > _RATE_FLOOR:
                # Even-sized windows keep alternating low/high polling cycles
                # balanced through warm-up instead of giving them a zero MAD.
                reference = list(trail)[1:] if len(trail)%2 else trail
                base = median(reference)
                # Skip computing the MAD when even the minimum margin cannot be reached.
                if value > base + max(_RATE_FLOOR, 0.5*base):
                    margin = max(_RATE_FLOOR, 0.5*base, 6*median(abs(x-base) for x in reference))
                    if value > base + margin:
                        self.runs[i] += 1
                        key = _RATE_KEYS[i]
                        old = self.peaks.get((slot, key))
                        if not old or value > old["value"]:
                            item = _flag(key, slot, value, base, margin, len(reference), self.runs[i], "interval")
                            item.update(metric_id=ident, interval_start=stamp(begin), sampled_at=stamp(end),
                                        inbound=str(inbound), outbound=str(outbound))
                            self.peaks[slot, key] = item
                        trail.append(value)
                        continue
            self.runs[i] = 0
            trail.append(value)


def _rate_rows(db, params):
    buckets = {}
    history = _RateHistory()
    origin, step = params["origin"], params["step"]
    prior = epoch(params["prior"])
    previous, interrupted = prior, False
    missing = [0] * params["slots"]

    def gap(stop):
        # Unlike byte deltas (assigned by endpoint), gaps can be split exactly at
        # chart boundaries, even if a valid interval spans several narrow slots.
        left = max(previous, origin)
        while left < stop:
            i = (left-origin)//step
            right = min(stop, origin+(i+1)*step)
            missing[i] += right-left
            left = right
    for ident, finish, begin, end, incoming, outgoing, u, v, ok in db.execute(_RATES, params):
        if end is None:
            continue
        # Right-closed interval. An end exactly at a boundary belongs to the earlier slot.
        slot = -1 if end <= origin else (end-origin-1)//step
        r = buckets.get(slot)
        if r is None:
            r = buckets[slot] = dict(slot=slot, n=0, good=0, util_count=0, util=0,
                                     covered=0, inbound=0, outbound=0)
        r["n"] += 1
        r["last"] = finish
        inbound, outbound = byte_count(incoming), byte_count(outgoing)
        if (not ok or begin is None or begin < (prior if slot < 0 else origin)
                or not 0 < end-begin <= MAX_GAP_S or inbound is None or outbound is None):
            interrupted = True
            continue
        if begin < previous:
            raise TimeoutError("计数区间重叠或时间异常，请先核对接口原始样本。")
        if slot >= 0 and begin > max(previous, origin):
            gap(begin)
            r["break_before"] = True
        previous = end
        r["good"] += 1
        r["covered"] += end-begin
        r["inbound"] += inbound
        r["outbound"] += outbound
        util = u if v is None else v if u is None else max(u, v)
        if util is not None:
            r["util"] += util
            r["util_count"] += 1
        history.add(slot, ident, begin, end, inbound, outbound, interrupted)
        interrupted = False
    for r in buckets.values():
        r["util"] = r["util"] / r["util_count"] if r["util_count"] else None
        for key in ("inbound", "outbound"):
            r[key] = str(r[key]) if r["good"] else None
        _set_rates(r)
    gap(epoch(params["end"]))
    return list(buckets.values()), history.peaks, missing


def _mean(rows, name, weight="good"):
    values = [(r[name], r[weight]) for r in rows if r[name] is not None and r[weight]]
    if values:
        return sum(x*w for x, w in values)/sum(w for _, w in values)


def _summary(rows, ping):
    result = dict(n=sum(r["n"] for r in rows), good=sum(r["good"] for r in rows),
                  last=rows[-1]["last"] if rows else None)
    if ping:
        sent = sum(r["sent"] or 0 for r in rows)
        received = sum(r["received"] or 0 for r in rows)
        result.update(replies=sum(r["replies"] for r in rows), rtt=_mean(rows, "rtt", "replies"),
                      loss=100*(sent-received)/sent if sent else None,
                      sent=sent, received=received)
    else:
        result["covered"] = sum(r["covered"] or 0 for r in rows)
        result["util_count"] = sum(r["util_count"] for r in rows)
        for key in ("inbound", "outbound"):
            result[key] = str(sum(int(r[key] or 0) for r in rows)) if result["good"] else None
        result["util"] = _mean(rows, "util", "util_count")
        _set_rates(result)
    return result


def deviations(points, ping, peaks=None):
    """Complete buckets for RTT/loss/utilization; prefer interval evidence for rates."""
    limits = {"rtt": 2, "loss": 5} if ping else {"util": 10}
    if not ping and peaks is None:
        # Support already segmented records when raw intervals are unavailable.
        limits.update(dict.fromkeys(_RATE_KEYS, _RATE_FLOOR))
    flags = {} if peaks is None else dict(peaks)
    for key, floor in limits.items():
        count = {"rtt": "replies", "util": "util_count"}.get(key, "good")
        history = []
        run = 0
        for p in points:
            value = p.get(key)
            if key == "util" and p.get("break_before"):
                run = 0
            if (value is None or p.get(count, p["good"]) != p["n"]
                    or (key == "util" and p.get("gap_s"))):
                run = 0
                continue
            if len(history) >= 8:
                base = median(history)
                factor = 6 if key in _RATE_KEYS else 4
                margin = max(floor, 0.5*base, factor*median(abs(x-base) for x in history))
                if value > base + margin:
                    run += 1
                    flags[p["slot"], key] = _flag(key, p["slot"], value, base, margin, len(history), run, "bucket")
                    continue
            run = 0
            history = (history+[value])[-24:]
    # If the same interval is also the combined peak, keep its directional
    # explanation and attach the combined flag for the combined-rate chart.
    for (slot, key), item in flags.items():
        if key == "rate":
            directions = [flags.get((slot, k)) for k in ("rx", "tx")]
            duplicate = next((d for d in directions if d and d.get("metric_id") == item.get("metric_id")), None)
            if duplicate:
                duplicate["combined"] = {k: item[k] for k in ("value", "baseline", "threshold", "severity", "consecutive")}
                continue
        yield item


def _series(db, params, obj, ping):
    args = {**params, "id": obj["id"], "max_float": float_info.max}
    if ping:
        rows, peaks = [dict(r) for r in db.execute(_PING, args)], None
    else:
        rows, peaks, missing = _rate_rows(db, args)
    old = rows[:1] if rows and rows[0]["slot"] == -1 else []
    rows = rows[len(old):]
    by_slot = {r["slot"]: r for r in rows}
    points = []
    for i in range(params["slots"]):
        row = by_slot.get(i)
        if not row:
            empty = {"slot": i, "good": 0, "n": 0}
            empty["replies" if ping else "util_count"] = 0
            points.append(empty)
            continue
        if ping:
            row["loss"] = 100*(row["sent"]-row["received"])/row["sent"] if row["sent"] else None
        points.append(row)
    if not ping:
        for point, seconds in zip(points, missing):
            point["gap_s"] = seconds
    return {**obj, "now": _summary(rows, ping), "previous": _summary(old, ping),
            "points": points, "observations": list(deviations(points, ping, peaks))}


def _changes(database, db, device, params):
    # Snapshots are stored only on change. Include the last preceding one.
    query = """SELECT snapshot_id,sampled_at FROM config_snapshots
       WHERE device_id=:device AND data_source=:source AND sampled_at<:end"""
    args = dict(params, device=device)
    before = db.execute(query+" AND sampled_at<:start ORDER BY snapshot_id DESC LIMIT 1", args).fetchone()
    rows = db.execute(query+" AND sampled_at>=:start ORDER BY snapshot_id LIMIT 21", args).fetchall()
    diffs = []
    for after in rows[:20]:
        if before:
            delta = diff_snapshots(database, before[0], after[0])
            counts = Counter(c["kind"]+"."+c["change"] for c in delta["changes"])
            diffs.append(dict(at=after[1], before=before[0], after=after[0],
                              counts=dict(counts), incomplete=delta["incomplete_sections"]))
        before = after
    return dict(device=device, diffs=diffs, truncated=len(rows)>20)


def _query(database, params, replay=False):
    with database.transaction(read_only=True) as db:
        # Keep each interface's working set bounded, even on multi-million row archives.
        db.execute("PRAGMA cache_size=-32768")
        deadline = time.monotonic()+52
        db.set_progress_handler(lambda: int(time.monotonic()>deadline), 25000)
        devices = db.execute("""SELECT device_id, label, address FROM devices WHERE (data_source=:source OR (:source='live' AND data_source IN ('document','inventory')))
            ORDER BY device_id LIMIT 128""", params).fetchall()
        interfaces = db.execute("""SELECT interface_id id, device_id device, description FROM interfaces
            WHERE data_source=:source ORDER BY interface_id LIMIT 256""", params).fetchall()
        addresses = db.execute("""SELECT DISTINCT a.interface_id,a.network FROM devices d
          CROSS JOIN interface_addresses a ON a.discovery_id=(
             SELECT n.discovery_id FROM network_discoveries n
             WHERE n.device_id=d.device_id AND n.data_source=:source AND n.sampled_at<:end
             ORDER BY n.sampled_at DESC,n.discovery_id DESC LIMIT 1)
          WHERE a.data_source=:source AND a.device_id=d.device_id""", params)
        networks = {}
        for iface, network in addresses:
            networks.setdefault(iface, []).append(network)
        names = {ident: node["label"] for node in registered_nodes(devices) for ident in node["member_ids"]}
        pings = [_series(db, params, dict(id=d["device_id"], label=names.get(d["device_id"])), True)
                 for d in devices]
        rates = [_series(db, params, {**r, "label": names.get(r["device"]),
                         "networks": networks.get(r["id"], [])}, False) for r in interfaces]
        events = [dict(e) for e in db.execute("""SELECT event_id,device_id,interface_id,type,state,
            first_seen,last_seen,acknowledged_at,recovered_at FROM events WHERE data_source=:source
            AND first_seen<:end AND (recovered_at IS NULL OR recovered_at>=:start)
            ORDER BY first_seen DESC LIMIT 101""", params)]
        configs = [_changes(database, db, d["device_id"], params) for d in devices]
        result = {**params, "pings": pings, "rates": rates, "events": events[:100],
                "truncated": len(events)>100 or len(devices)==128 or len(interfaces)==256,
                "configs": configs, "network_total_available": False}
        if replay:
            result["replay"] = build_replay(db, result)
        return result


class Analysis:
    """Serialize expensive history reads per app. No background jobs."""
    def __init__(self, database):
        self.database = database
        self.lock = threading.Lock()
        self.cache = {}

    def read(self, start, end, source, slots, *, replay=False):
        origin = epoch(start)
        duration = epoch(end)-origin
        if not 0 < duration <= 31*86400 or source not in ("live", "sample"):
            raise ValueError("请选择不超过 31 天的时间段和有效数据来源。")
        step = ceil(duration/slots)
        key = (start, end, source, slots, replay)
        if not self.lock.acquire(timeout=5):
            raise TimeoutError("历史分析正在运行，请稍后重试。")
        try:
            if key in self.cache and time.monotonic()-self.cache[key][0] < 45:
                return self.cache[key][1]
            result = _query(self.database, dict(start=start, end=end, prior=stamp(origin-duration),
                            origin=origin, source=source, slots=ceil(duration/step), step=step), replay)
            if len(self.cache) >= 4:
                self.cache.pop(next(iter(self.cache)))
            self.cache[key] = (time.monotonic(), result)
            return result
        except sqlite3.OperationalError as exc:
            if "interrupted" in str(exc):
                raise TimeoutError("分析超时，请缩短查询时段。") from exc
            raise
        finally:
            self.lock.release()


def _storage(path, size, reusable):
    """Metadata only. The advisory reserves space for one backup and one rollback copy."""
    try:
        free = shutil.disk_usage(path.parent).free
    except OSError:
        free = None
    try:
        wal = path.with_name(path.name + "-wal").stat().st_size
    except FileNotFoundError:
        wal = 0
    except OSError:
        wal = None
    reserve = 2 * size + wal if wal is not None else None
    state = "unknown" if None in (free, reserve) else "low" if free < reserve else "ok"
    return dict(wal_bytes=wal, reusable_bytes=reusable, free_bytes=free, reserve_bytes=reserve, state=state)


def monitoring(database, interval):
    with database.connect(read_only=True) as db:
        page_size = db.execute("PRAGMA page_size").fetchone()[0]
        size = db.execute("PRAGMA page_count").fetchone()[0] * page_size
        storage = _storage(database.path, size, db.execute("PRAGMA freelist_count").fetchone()[0] * page_size)
        runs = db.execute("""SELECT started_at,finished_at,state FROM collector_runs
            WHERE finished_at IS NOT NULL ORDER BY run_id DESC LIMIT 100""").fetchall()
        times = [epoch(r[1])-epoch(r[0]) for r in runs]
        devices = []
        now = int(time.time())
        for device, in db.execute("SELECT device_id FROM devices WHERE data_source!='sample' ORDER BY device_id"):
            row = db.execute("""SELECT sampled_at,query_status,packets_received FROM ping_samples
                WHERE device_id=? AND data_source='live' ORDER BY sampled_at DESC,sample_id DESC LIMIT 1""",
                (device,)).fetchone()
            reason = ("未采样" if not row else "采样过期" if now-epoch(row[0])>max(180,interval*3)
                      else "查询失败" if row[1]!="ok" else "未收到响应" if not row[2] else "有响应")
            devices.append(dict(device=device, last=row[0] if row else None, status=reason))
        return dict(database_bytes=size, storage=storage, runs=len(runs), successes=sum(r[2]=="succeeded" for r in runs),
                    last_finished=runs[0][1] if runs else None, states=dict(Counter(r[2] for r in runs)),
                    mean_seconds=sum(times)/len(times) if times else None, devices=devices)
