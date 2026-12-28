"""On-demand analytics over existing observations. Never starts a collection."""
from __future__ import annotations

from collections import Counter
from datetime import datetime, timezone
from math import ceil
from statistics import median
import sqlite3
from sys import float_info
import threading
import time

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


class _Coverage:
    """Share occupied seconds across buckets of one interface, in any SQL order."""
    def __init__(self, prior, occupied):
        self.prior = prior
        self.occupied = occupied
        self.seconds = 0

    def step(self, begin, end):
        a, b = begin - self.prior, end - self.prior
        if (self.seconds is None or not 0 <= a < b <= len(self.occupied)
                or self.occupied.find(1, a, b) >= 0):
            self.seconds = None
            return
        self.occupied[a:b] = b"\x01" * (b - a)
        self.seconds += b - a

    def finalize(self):
        return self.seconds


def _coverage_factory(params):
    prior = epoch(params["prior"])
    occupied = None

    def bucket():
        nonlocal occupied
        if occupied is None:
            # Only for interfaces with valid samples. Both periods span at most 62 days.
            occupied = bytearray(2 * (params["origin"] - prior))
        return _Coverage(prior, occupied)

    return bucket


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
# Rate intervals are (start,end], so a counter read exactly at the end
# belongs to the preceding segment, as in the single-interface report.
# LIMIT -1 keeps all rows but prevents SQLite from flattening the subquery
# and repeating the same delta checks for every aggregate.
_RATE_BUCKET = _BUCKET.replace("sampled_at <", "sampled_at <=").replace("-:origin", "-:origin-1")
_RATES = f"""SELECT {_RATE_BUCKET}, count(*) n, sum(ok) good, max(sampled_at) last,
    count(CASE WHEN ok THEN coalesce(in_util_pct,out_util_pct) END) util_count,
    avg(CASE WHEN ok THEN in_rate_bps END) rx, avg(CASE WHEN ok THEN out_rate_bps END) tx,
    avg(CASE WHEN ok THEN max(coalesce(in_util_pct,out_util_pct),coalesce(out_util_pct,in_util_pct)) END) util,
    coverage(cast(strftime('%s',interval_start) as integer),
             cast(strftime('%s',sampled_at) as integer)) FILTER (WHERE ok) covered,
    byte_sum(in_delta_bytes) FILTER (WHERE ok) inbound,
    byte_sum(out_delta_bytes) FILTER (WHERE ok) outbound
  FROM (SELECT sampled_at,interval_start,in_delta_bytes,out_delta_bytes,in_rate_bps,out_rate_bps,
       CASE WHEN in_util_pct BETWEEN 0 AND :max_float THEN in_util_pct END in_util_pct,
       CASE WHEN out_util_pct BETWEEN 0 AND :max_float THEN out_util_pct END out_util_pct,
       CASE WHEN valid=1 AND coalesce(invalid_reason,'')='' AND interval_start >=
       CASE WHEN sampled_at<=:start THEN :prior ELSE :start END
       AND interval_start<sampled_at
       AND (strftime('%s',sampled_at)-strftime('%s',interval_start)) BETWEEN 1 AND :max_gap
       AND valid_deltas(in_delta_bytes,out_delta_bytes)
       AND in_rate_bps BETWEEN 0 AND :max_float AND out_rate_bps BETWEEN 0 AND :max_float
       THEN 1 ELSE 0 END ok
    FROM metric_samples WHERE interface_id=:id AND data_source=:source
      AND sampled_at>:prior AND sampled_at<=:end LIMIT -1)
  GROUP BY slot ORDER BY slot"""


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
        for key in ("rx", "tx", "util"):
            result[key] = _mean(rows, key, "util_count" if key == "util" else "good")
        result["rate"] = result["rx"] + result["tx"] if result["good"] else None
    return result


def deviations(points, ping):
    """Robust rolling reference, per metric. Never changes the alarm state."""
    limits = {"rtt": 2, "loss": 5} if ping else {"util": 10, "rate": 1000000}
    for key, floor in limits.items():
        count = {"rtt": "replies", "util": "util_count"}.get(key, "good")
        history = []
        run = 0
        for p in points:
            value = p.get(key)
            if value is None or p.get(count, p["good"]) != p["n"]:
                run = 0
                continue
            if len(history) >= 8:
                base = median(history)
                margin = max(floor, 0.5*base, 4*median(abs(x-base) for x in history))
                if value > base+margin:
                    run += 1
                    yield dict(metric=key, slot=p["slot"], value=value, baseline=base,
                               threshold=base+margin, consecutive=run)
                    continue
            run = 0
            history = (history+[value])[-24:]


def _series(db, params, obj, ping):
    args = {**params, "id": obj["id"], "max_gap": MAX_GAP_S, "max_float": float_info.max}
    if not ping:
        db.create_aggregate("coverage", 2, _coverage_factory(params))
    rows = [dict(r) for r in db.execute(_PING if ping else _RATES, args)]
    if not ping and any(r["good"] and r["covered"] is None for r in rows):
        raise TimeoutError("计数区间重叠或时间异常，请先核对接口原始样本。")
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
        else:
            row["rate"] = row["rx"]+row["tx"] if row["good"] else None
        points.append(row)
    return {**obj, "now": _summary(rows, ping), "previous": _summary(old, ping),
            "points": points, "observations": list(deviations(points, ping))}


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
    with database.connect(read_only=True) as db:
        db.create_aggregate("byte_sum", 1, ByteSum)
        db.create_function("valid_deltas", 2, lambda rx, tx: byte_count(rx) is not None and byte_count(tx) is not None)
        # Keep each interface's working set bounded, even on multi-million row archives.
        db.execute("PRAGMA cache_size=-32768")
        deadline = time.monotonic()+52
        db.set_progress_handler(lambda: int(time.monotonic()>deadline), 25000)
        db.execute("BEGIN")
        devices = db.execute("""SELECT device_id id FROM devices WHERE (data_source=:source OR (:source='live' AND data_source IN ('document','inventory')))
            ORDER BY device_id LIMIT 128""", params).fetchall()
        interfaces = db.execute("""SELECT interface_id id, device_id device FROM interfaces
            WHERE data_source=:source ORDER BY interface_id LIMIT 256""", params).fetchall()
        addresses = db.execute("""SELECT DISTINCT a.interface_id,a.network FROM interface_addresses a
          JOIN (SELECT device_id,max(discovery_id) did FROM network_discoveries
             WHERE data_source=:source AND sampled_at<:end GROUP BY device_id) d
          ON a.discovery_id=d.did WHERE a.data_source=:source""", params)
        networks = {}
        for iface, network in addresses:
            networks.setdefault(iface, []).append(network)
        pings = [_series(db, params, dict(d), True) for d in devices]
        rates = [_series(db, params, {**r, "networks": networks.get(r["id"], [])}, False) for r in interfaces]
        events = [dict(e) for e in db.execute("""SELECT event_id,device_id,interface_id,type,state,
            first_seen,last_seen,acknowledged_at,recovered_at FROM events WHERE data_source=:source
            AND first_seen<:end AND (recovered_at IS NULL OR recovered_at>=:start)
            ORDER BY first_seen DESC LIMIT 101""", params)]
        configs = [_changes(database, db, d["id"], params) for d in devices]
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


def monitoring(database, interval):
    with database.connect(read_only=True) as db:
        size = db.execute("PRAGMA page_count").fetchone()[0]*db.execute("PRAGMA page_size").fetchone()[0]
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
        return dict(database_bytes=size, runs=len(runs), successes=sum(r[2]=="succeeded" for r in runs),
                    last_finished=runs[0][1] if runs else None, states=dict(Counter(r[2] for r in runs)),
                    mean_seconds=sum(times)/len(times) if times else None, devices=devices)
