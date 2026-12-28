"""Read-only evidence for ordinary speed tests. Interface totals are never flows."""
from __future__ import annotations

import math
from datetime import datetime, timedelta
from itertools import permutations

from app.core.db import Database, decode
from app.core.network_inventory import registered_nodes
from app.modules.iperf_tasks import is_course_host
from app.modules.perf_accounting import MAX_GAP_S, UINT64_MAX, byte_count, transfer_bytes


def _object(value):
    try:
        obj = decode(value)
    except ValueError:
        return {}
    return obj if isinstance(obj, dict) else {}


def _rate(value):
    if type(value) in (int, float) and 0 < value <= UINT64_MAX and math.isfinite(value):
        return value


def _instant(value):
    if not isinstance(value, str) or len(value) != 20 or not value.endswith("Z"):
        return None
    try:
        return datetime.strptime(value, "%Y-%m-%dT%H:%M:%SZ")
    except ValueError:
        return None


def _task(row):
    task = {name: row[name] for name in (
        "task_id", "task_state", "client_device_id", "server_device_id", "data_source",
        "created_at", "started_at", "finished_at")}
    params = _object(row["params"])
    result = _object(row["result"]) if row["task_state"] == "succeeded" else {}
    sent, server = byte_count(result.get("sent_bytes")), byte_count(result.get("server_bytes"))
    received = None
    bps = _rate(result.get("received_bps"))
    start, end = _instant(row["started_at"]), _instant(row["finished_at"])
    # SSH setup/teardown are inside these timestamps. Bound the indexed reads
    # even for a damaged or manually imported record.
    if row["task_state"] != "succeeded":
        reason = "not_succeeded"
    elif not start or not end or not 0 < (end - start).total_seconds() <= 120:
        reason = "invalid_window"
    else:
        received, reason = transfer_bytes(row)
        if reason is None and (not received or not bps):
            reason = "invalid_result"
    task.update(block_bytes=byte_count(params.get("block_bytes")),
                duration_s=byte_count(params.get("duration_s")), target_bps=_rate(params.get("target_bps")),
                reason=reason, received_bps=bps if not reason else None,
                sent_bps=_rate(result.get("sent_bps")) if not reason else None,
                received_bytes=str(received) if not reason else None,
                sent_bytes=str(sent) if not reason and sent is not None else None,
                server_bytes=str(server) if not reason and server is not None else None,
                retransmits=byte_count(result.get("retransmits")) if not reason else None)
    return task


def _hosts(devices, source):
    if source == "live":
        return sorted(d["device_id"] for d in devices if d["role"] == "test-host" and d["data_source"] != "sample")
    return sorted(d["device_id"] for d in devices if d["data_source"] == "sample"
                  and d["device_id"].startswith("sample-host-"))


def coverage(database: Database, settings, source: str) -> dict:
    """Count retained history, independent of the current test allowlist."""
    with database.transaction(read_only=True) as db:
        devices = [dict(d) for d in db.execute("SELECT * FROM devices")]
        aliases = {key: node["node_id"] for node in registered_nodes(devices) for key in node["member_ids"]}
        hosts = _hosts(devices, source)
        allowed = set()
        if source == "live" and settings.enable_live and settings.enable_iperf3:
            allowed = {d["device_id"] for d in devices
                       if d["device_id"] in settings.iperf_allowed_devices and is_course_host(d)}
        pairs = {(a, b): dict(client_device_id=a, server_device_id=b, client_node=aliases[a],
                              server_node=aliases[b], enabled={a, b} <= allowed,
                              succeeded=0, failed=0, cancelled=0, unfinished=0, unverified=0,
                              latest_success=None, latest_attempt=None)
                 for a, b in permutations(hosts, 2)}
        excluded = 0
        for row in db.execute("""SELECT * FROM tasks WHERE type='iperf3' AND data_source=?
                                 ORDER BY created_at DESC, task_id DESC""", (source,)):
            pair = pairs.get((row["client_device_id"], row["server_device_id"]))
            if pair is None:
                excluded += 1
                continue
            task = _task(row)
            state = task["task_state"]
            if pair["latest_attempt"] is None:
                pair["latest_attempt"] = task
            if not task["reason"]:
                if pair["latest_success"] is None:
                    pair["latest_success"] = task
            elif state in ("pending", "running"):
                state = "unfinished"
            elif state not in ("failed", "cancelled"):
                state = "unverified"
            pair[state] += 1
    return dict(data_source=source, items=list(pairs.values()), excluded=excluded,
                covered=sum(p["succeeded"] > 0 for p in pairs.values()), total=len(pairs))


def _interval(db, row, source):
    item = dict(metric_id=row["metric_id"], start=row["interval_start"], end=row["sampled_at"],
                reason=None, source_sample_ids=[], in_bytes=None, out_bytes=None)
    if row["data_source"] != source:
        return dict(item, reason="source_changed")
    if row["valid"] != 1 or row["invalid_reason"]:
        return dict(item, reason=row["invalid_reason"] or "invalid_interval")
    start, end = _instant(item["start"]), _instant(item["end"])
    if not start or not end or not 0 < (end - start).total_seconds() <= MAX_GAP_S:
        return dict(item, reason="invalid_interval")
    try:
        ids = decode(row["source_sample_ids"])
    except ValueError:
        ids = None
    if not isinstance(ids, list) or len(ids) != 2 or not all(
            type(i) is int and 0 < i < 2**63 for i in ids):
        return dict(item, reason="missing_counters")
    item["source_sample_ids"] = ids
    samples = db.execute("""SELECT * FROM counter_samples WHERE sample_id IN (?,?)
        AND interface_id=? AND data_source=? AND query_status='ok' AND invalid_reason IS NULL ORDER BY sampled_at""",
                         (*ids, row["interface_id"], source)).fetchall()
    if [(r["sample_id"], r["sampled_at"]) for r in samples] != list(zip(ids, (item["start"], item["end"]))):
        return dict(item, reason="missing_counters")
    for field in ("sys_uptime_ticks", "discontinuity_ticks"):
        x, y = (r[field] for r in samples)
        if x is None or y is None:
            continue
        x, y = byte_count(x), byte_count(y)
        if x is None or y is None:
            return dict(item, reason="counter_mismatch")
        if field == "sys_uptime_ticks" and y < x:
            return dict(item, reason="agent_restarted")
        if field == "discontinuity_ticks" and y != x:
            return dict(item, reason="counter_discontinuity")
    deltas = {}
    for direction in ("in", "out"):
        x, y = (byte_count(r[direction + "_octets"]) for r in samples)
        if x is None or y is None or y < x or y - x != byte_count(row[direction + "_delta_bytes"]):
            return dict(item, reason="counter_mismatch")
        deltas[direction + "_bytes"] = str(y - x)
    return dict(item, **deltas)


def _adjacent(db, interface_id, source, edge, before):
    """Only the immediate adjoining interval can be a local reference."""
    if before:
        row = db.execute("""SELECT * FROM metric_samples WHERE interface_id=? AND sampled_at=?
                            ORDER BY metric_id DESC LIMIT 1""", (interface_id, edge["start"])).fetchone()
    else:
        row = db.execute("""SELECT * FROM metric_samples WHERE interface_id=? AND sampled_at>?
                            ORDER BY sampled_at,metric_id LIMIT 1""", (interface_id, edge["end"])).fetchone()
    if not row:
        return None
    adjacent = _interval(db, row, source)
    left, right = (adjacent, edge) if before else (edge, adjacent)
    if (adjacent["reason"] or left["end"] != right["start"]
            or left["source_sample_ids"][1] != right["source_sample_ids"][0]):
        return None
    return adjacent


def _observation(db, interface_id, role, task):
    start, end = task["started_at"], task["finished_at"]
    try:
        stop = (_instant(end) + timedelta(seconds=MAX_GAP_S)).isoformat() + "Z"
    except OverflowError:
        stop = "9999-12-31T23:59:59Z"
    rows = db.execute("""SELECT * FROM metric_samples WHERE interface_id=?
        AND sampled_at>? AND sampled_at<=? AND (interval_start<? OR
            (interval_start IS NULL AND sampled_at<=?))
        ORDER BY sampled_at, metric_id LIMIT 65""", (interface_id, start, stop, end, end)).fetchall()
    # The next sample can be much later than the maximum valid duration.
    # Preserve its explanation when a collection outage spans the test.
    if not rows or rows[-1]["sampled_at"] < end:
        following = db.execute("""SELECT * FROM metric_samples WHERE interface_id=? AND sampled_at>?
                                  ORDER BY sampled_at, metric_id LIMIT 1""", (interface_id, stop)).fetchone()
        if following and following["interval_start"] and following["interval_start"] < end:
            rows.append(following)
    obs = dict(interface_id=interface_id, role=role, intervals=[], reason=None,
               in_bytes=None, out_bytes=None, start=None, end=None, before=None, after=None)
    if len(rows) > 64:
        return dict(obs, reason="too_many_intervals")
    if not rows:
        return dict(obs, reason="no_samples")
    parts = [_interval(db, row, task["data_source"]) for row in rows]
    obs["intervals"] = parts
    for item in parts:
        if item["reason"]:
            return dict(obs, reason=item["reason"])
    if parts[0]["start"] > start or parts[-1]["end"] < end:
        return dict(obs, reason="incomplete")
    for left, right in zip(parts, parts[1:]):
        if left["end"] != right["start"]:
            return dict(obs, reason="overlap" if left["end"] > right["start"] else "incomplete")
        if left["source_sample_ids"][1] != right["source_sample_ids"][0]:
            return dict(obs, reason="counter_mismatch")
    return dict(obs, start=parts[0]["start"], end=parts[-1]["end"],
                before=_adjacent(db, interface_id, task["data_source"], parts[0], True),
                after=_adjacent(db, interface_id, task["data_source"], parts[-1], False),
                in_bytes=str(sum(int(p["in_bytes"]) for p in parts)),
                out_bytes=str(sum(int(p["out_bytes"]) for p in parts)))


def _mark_other_tests(db, task, observations, hosts):
    """Match retained transfers to the full counter intervals, not just the task clock."""
    usable = []
    for obs in observations:
        obs["overlapping_task_ids"] = None
        for interval in obs["intervals"]:
            interval["overlapping_task_ids"] = None
        if not obs["reason"]:
            usable.append(obs)
    if not usable:
        return []
    start = min(o["start"] for o in usable)
    end = max(o["end"] for o in usable)
    others = []
    for row in db.execute("""SELECT * FROM tasks WHERE type='iperf3' AND task_state='succeeded'
            AND data_source=? AND task_id<>? AND started_at<? AND finished_at>?
            ORDER BY started_at,task_id""", (task["data_source"], task["task_id"], end, start)):
        endpoints = {row["client_device_id"], row["server_device_id"]}
        if len(endpoints) != 2 or not endpoints.issubset(hosts) or _task(row)["reason"]:
            continue
        others.append({k: row[k] for k in ("task_id", "client_device_id", "server_device_id",
                                            "started_at", "finished_at")})
    for obs in usable:
        ids = {}
        for interval in obs["intervals"]:
            matches = [t["task_id"] for t in others
                       if t["started_at"] < interval["end"] and t["finished_at"] > interval["start"]]
            interval["overlapping_task_ids"] = matches
            ids.update(dict.fromkeys(matches))
        obs["overlapping_task_ids"] = list(ids)
    return others


def evidence(database: Database, task_id: str) -> dict | None:
    with database.transaction(read_only=True) as db:
        row = db.execute("""SELECT * FROM tasks WHERE task_id=? AND type='iperf3'
                            AND data_source IN ('sample','live')""", (task_id,)).fetchone()
        if not row:
            return None
        task = _task(row)
        devices = [dict(d) for d in db.execute("SELECT * FROM devices")]
        endpoints = {task["client_device_id"], task["server_device_id"]}
        hosts = set(_hosts(devices, task["data_source"]))
        if len(endpoints) != 2 or not endpoints.issubset(hosts):
            return None
        result = dict(task=task, observations=[], overlapping_tasks=[], network_total_available=False)
        if task["reason"]:
            return result
        nodes = registered_nodes(devices)
        roles = {}
        for role in ("client", "server"):
            endpoint = task[role + "_device_id"]
            for node in nodes:
                if endpoint in node["member_ids"]:
                    roles.update(dict.fromkeys(node["member_ids"], role))
        for interface in db.execute("""SELECT device_id,interface_id FROM interfaces
                                      WHERE data_source=? ORDER BY device_id,if_index""", (task["data_source"],)):
            role = roles.get(interface["device_id"])
            if not role and task["data_source"] == "sample" and interface["device_id"] == "sample-router":
                role = "reference"
            if role:
                result["observations"].append(_observation(db, interface["interface_id"], role, task))
        result["overlapping_tasks"] = _mark_other_tests(db, task, result["observations"], hosts)
        return result
