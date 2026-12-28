from __future__ import annotations

from contextlib import nullcontext
from datetime import datetime

from app.core.db import Database, decode, encode
from app.modules.capacity import for_counter
from app.modules.discovery import traffic_attribution


UINT64_MAX = 2**64 - 1
MAX_GAP_S = 60.0


def _seconds(start: str, end: str) -> float:
    return (datetime.fromisoformat(end.replace("Z", "+00:00")) -
            datetime.fromisoformat(start.replace("Z", "+00:00"))).total_seconds()


def record_counter(
    database: Database, interface_id: str, in_octets: int | None,
    out_octets: int | None, sampled_at: str, sys_uptime_ticks: int | None,
    discontinuity_ticks: int | None = None, data_source: str = "live",
    query_status: str = "ok", reference_speed_bps: int | None = None,
) -> dict:
    """Store raw uint64 counters and derive a rate only from two sound samples."""
    for value in (in_octets, out_octets, sys_uptime_ticks, discontinuity_ticks):
        if value is not None and (type(value) is not int or not 0 <= value <= UINT64_MAX):
            raise ValueError("counter must be an unsigned 64-bit integer")
    with database.connect() as db:
        previous = db.execute(
            """SELECT * FROM counter_samples WHERE interface_id=?
               ORDER BY sampled_at DESC, sample_id DESC LIMIT 1""", (interface_id,),
        ).fetchone()
        cursor = db.execute(
            """INSERT INTO counter_samples
               (interface_id,sampled_at,in_octets,out_octets,sys_uptime_ticks,
                discontinuity_ticks,query_status,invalid_reason,data_source)
               VALUES (?,?,?,?,?,?,?,?,?)""",
            (interface_id, sampled_at, str(in_octets) if in_octets is not None else None,
             str(out_octets) if out_octets is not None else None,
             str(sys_uptime_ticks) if sys_uptime_ticks is not None else None,
             str(discontinuity_ticks) if discontinuity_ticks is not None else None,
             query_status, None if query_status == "ok" else "query_failed", data_source),
        )
        sample_id = cursor.lastrowid
        reason = None
        seconds = _seconds(previous["sampled_at"], sampled_at) if previous else 0.0
        if query_status != "ok" or in_octets is None or out_octets is None:
            reason = "query_failed"
        elif (previous is None or previous["query_status"] != "ok" or previous["invalid_reason"] is not None
              or byte_count(previous["in_octets"]) is None or byte_count(previous["out_octets"]) is None
              or any(previous[k] is not None and byte_count(previous[k]) is None
                     for k in ("sys_uptime_ticks", "discontinuity_ticks"))):
            reason = "first_or_previous_invalid_sample"
        elif previous["data_source"] != data_source:
            reason = "source_changed"
        elif seconds <= 0:
            reason = "non_increasing_time"
        elif seconds > MAX_GAP_S:
            reason = "sample_gap"
        elif (sys_uptime_ticks is not None and previous["sys_uptime_ticks"] is not None
              and sys_uptime_ticks < int(previous["sys_uptime_ticks"])):
            reason = "agent_restarted"
        elif (discontinuity_ticks is not None and previous["discontinuity_ticks"] is not None
              and discontinuity_ticks != int(previous["discontinuity_ticks"])):
            reason = "counter_discontinuity"
        elif in_octets < int(previous["in_octets"]) or out_octets < int(previous["out_octets"]):
            reason = "counter_reset_or_wrap"
        in_delta = in_octets - int(previous["in_octets"]) if reason is None else None
        out_delta = out_octets - int(previous["out_octets"]) if reason is None else None
        in_rate = 8 * in_delta / seconds if in_delta is not None else None
        out_rate = 8 * out_delta / seconds if out_delta is not None else None
        speed, source = for_counter(db, interface_id, data_source, reference_speed_bps)
        evidence = [previous["sample_id"], sample_id] if previous else [sample_id]
        cursor = db.execute(
            """INSERT INTO metric_samples
               (interface_id,sampled_at,interval_start,in_delta_bytes,out_delta_bytes,
                in_rate_bps,out_rate_bps,in_util_pct,out_util_pct,valid,
                invalid_reason,source_sample_ids,data_source)
               VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?)""",
            (interface_id, sampled_at, previous["sampled_at"] if previous else None,
             str(in_delta) if in_delta is not None else None,
             str(out_delta) if out_delta is not None else None,
             in_rate, out_rate, 100 * in_rate / speed if speed and in_rate is not None else None,
             100 * out_rate / speed if speed and out_rate is not None else None,
             int(reason is None), reason, encode(evidence), data_source),
        )
        if reason is None and speed is not None:
            db.execute("INSERT INTO metric_references(metric_id,speed_bps,source) VALUES(?,?,?)",
                       (cursor.lastrowid, speed, source))
        return {"sample_id": sample_id, "metric_id": cursor.lastrowid,
                "valid": reason is None, "invalid_reason": reason,
                "in_rate_bps": in_rate, "out_rate_bps": out_rate}


def _window_metrics(db, interface_id, start, end):
    """An interval ending exactly at start belongs to the preceding window."""
    yield from db.execute("""
        SELECT metric_id, interval_start, sampled_at, valid, invalid_reason,
               in_delta_bytes, out_delta_bytes, source_sample_ids, data_source
        FROM metric_samples
        WHERE interface_id=? AND sampled_at>? AND sampled_at<=?
        ORDER BY sampled_at, metric_id""", (interface_id, start, end))
    # The first subsequent reading can close a gap or an interval spanning
    # either or both boundaries. Explain it, but never prorate its bytes.
    following = db.execute("""
        SELECT metric_id, interval_start, sampled_at, invalid_reason
        FROM metric_samples WHERE interface_id=? AND sampled_at>?
        ORDER BY sampled_at, metric_id LIMIT 1""", (interface_id, end)).fetchone()
    if following and following["interval_start"] and following["interval_start"] < end:
        yield following


def byte_count(value) -> int | None:
    """Accept uint64 integers and their decimal SQLite/JSON representation."""
    if type(value) is int:
        return value if 0 <= value <= UINT64_MAX else None
    if isinstance(value, str) and 1 <= len(value) <= 20 and value.isascii() and value.isdecimal():
        count = int(value)
        if count <= UINT64_MAX:
            return count
    return None


class OverlappingIntervals(ValueError):
    """Two usable deltas on one interface claim the same time."""


def check_interval(row, start: str, end: str, previous_end: str) -> tuple[int, int, float] | str:
    """Common admission rules for whole intervals, independent of pricing or direction."""
    begin, finish = row["interval_start"], row["sampled_at"]
    if row["invalid_reason"]:
        return row["invalid_reason"]
    if finish > end or (begin and begin < start):
        return "crosses_window_boundary"
    if row["valid"] != 1 or not begin or begin >= finish:
        return "invalid_interval"
    inbound, outbound = byte_count(row["in_delta_bytes"]), byte_count(row["out_delta_bytes"])
    if inbound is None or outbound is None:
        return "invalid_delta"
    duration = _seconds(begin, finish)
    if not 0 < duration <= MAX_GAP_S:
        return "sample_gap"
    if begin < previous_end:
        # Summing overlapping durations could mask an unrelated gap.
        raise OverlappingIntervals("计数区间重叠，请核对接口原始样本。")
    return inbound, outbound, duration


def traffic_report(database: Database, interface_id: str, start: str, end: str, *, snapshot=None) -> dict:
    window_s = _seconds(start, end)
    if window_s <= 0:
        raise ValueError("from must precede to")
    invalid, metric_ids = [], []
    sample_ids = {}  # ordered set of raw evidence shared by adjacent intervals
    sources = set()
    received = sent = 0
    covered = 0.0
    previous_end = start
    continuous = True
    with (nullcontext(snapshot) if snapshot is not None else database.transaction(read_only=True)) as db:
        for row in _window_metrics(db, interface_id, start, end):
            begin, finish = row["interval_start"], row["sampled_at"]
            checked = check_interval(row, start, end, previous_end)
            if isinstance(checked, str):
                invalid.append({"metric_id": row["metric_id"], "reason": checked})
                continue
            inbound, outbound, duration = checked
            continuous &= begin == previous_end
            previous_end = finish
            covered += duration
            received += inbound
            sent += outbound
            metric_ids.append(row["metric_id"])
            sources.add(row["data_source"])
            ids = decode(row["source_sample_ids"], [])
            if isinstance(ids, list):
                for sample_id in ids:
                    if type(sample_id) is int and 0 < sample_id < 2**63:
                        sample_ids[sample_id] = None
        if not sources:
            interface = db.execute("SELECT data_source FROM interfaces WHERE interface_id=?",
                                   (interface_id,)).fetchone()
            if interface:
                sources.add(interface["data_source"])
        source = next(iter(sources)) if len(sources) == 1 else "mixed" if sources else "none"
        attribution = traffic_attribution(database, interface_id, start, end, source=source)
    return {
        "interface_id": interface_id, "observation_point": interface_id,
        "data_source": source, "from": start, "to": end,
        "in_bytes": str(received) if metric_ids else None,
        "out_bytes": str(sent) if metric_ids else None,
        "covered_s": covered, "uncovered_s": window_s - covered,
        "in_avg_bps": received * 8 / covered if covered else None,
        "out_avg_bps": sent * 8 / covered if covered else None,
        "coverage_pct": round(100.0 * covered / window_s, 2),
        "complete": continuous and previous_end == end and not invalid,
        "invalid_intervals": invalid,
        "source_sample_ids": list(sample_ids), "metric_sample_ids": metric_ids,
        "note": "仅合计完全位于窗口内的有效采样区间；缺口和边界不外推。",
        "attribution": attribution,
    }


def transfer_bytes(task) -> tuple[int | None, str | None]:
    """Old reports may only have a receiver total. Check other evidence when present."""
    if task["task_state"] != "succeeded":
        return None, "not_succeeded"
    if (not task["client_device_id"] or not task["server_device_id"]
            or task["client_device_id"] == task["server_device_id"] or not task["data_source"]):
        return None, "endpoints_unavailable"
    if not task["started_at"] or not task["finished_at"]:
        return None, "invalid_window"
    try:
        if _seconds(task["started_at"], task["finished_at"]) <= 0:
            return None, "invalid_window"
    except (TypeError, ValueError):
        return None, "invalid_window"
    try:
        result = decode(task["result"], {})
    except ValueError:
        result = {}
    received = byte_count(result.get("received_bytes")) if isinstance(result, dict) else None
    if received is None:
        return None, "received_bytes_unavailable"
    if any(result.get(key, task[key]) != task[key] for key in ("client_device_id", "server_device_id")):
        return None, "endpoint_mismatch"
    if result.get("server_bytes") is not None and byte_count(result["server_bytes"]) != received:
        return None, "receiver_mismatch"
    if result.get("sent_bytes") is not None:
        sent = byte_count(result["sent_bytes"])
        if sent is None or sent < received:
            return None, "invalid_result"
    return received, None


def pair_traffic_report(database: Database, start: str, end: str) -> dict:
    """Count known endpoint transfers; never relabel interface counters as flows."""
    if _seconds(start, end) <= 0:
        raise ValueError("from must precede to")
    tasks = database.rows("""SELECT * FROM tasks WHERE type='iperf3' AND task_state='succeeded'
        AND started_at<? AND finished_at>? ORDER BY started_at,task_id""", (end, start))
    groups, excluded = {}, []
    for task in tasks:
        if task["started_at"] < start or task["finished_at"] > end:
            excluded.append({"task_id": task["task_id"], "reason": "crosses_window_boundary"})
            continue
        value, reason = transfer_bytes(task)
        if reason:
            excluded.append({"task_id": task["task_id"], "reason": reason})
            continue
        key = (task["client_device_id"], task["server_device_id"], task["data_source"])
        item = groups.setdefault(key, {"client_device_id": key[0], "server_device_id": key[1],
            "data_source": key[2], "received_bytes": 0, "task_ids": [], "task_count": 0})
        item["received_bytes"] += value
        item["task_ids"].append(task["task_id"])
        item["task_count"] += 1
    items = [{**item, "received_bytes": str(item["received_bytes"])} for item in groups.values()]
    return {"from": start, "to": end, "items": items, "total": len(items),
            "excluded_tasks": excluded, "scope": "successful_iperf3_tasks_only",
            "network_total_available": False,
            "note": "仅统计完整落在窗口内的成功 iperf3 任务接收字节；sample 与 live 分列。"
                    "不含其他业务、协议开销或窗口外传输，不代表全部网元间流量。"}
