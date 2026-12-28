"""Read-only assistant tools. Never forward API rows, free text or addresses to a provider."""
from __future__ import annotations

import math
import re
from collections import Counter, defaultdict
from datetime import datetime, timedelta, timezone
from typing import Callable
from urllib.parse import urlencode
from uuid import UUID

from app.core.network_inventory import NODES

tool_names = {
    "overview": "全网机器、连线可用性、已核实故障、观察记录和未解除风险总数",
    "topology": "机器和子网连线的可用性、相邻机器、观测时间。连线不证明实际流量或物理接线",
    "faults": "活动事件、确认状态与诊断线索。只有 confirmed 且 live 是当前故障，诊断按登记对象计，同一机器可登记多次",
    "performance": "时延、丢包和速率。设备查 ping，接口查速率，按有效时段分析缺测",
    "speedtests": "最近十条任务中的 iperf3 测速状态、收发速率和重传。仅查看记录，短时限速结果不代表最大容量",
    "security": "未解除风险、知悉状态和持续探测线索。知悉不代表解除",
    "scans": "全局被动监听覆盖、心跳、命中窗口和来源范围。不能据此认定入侵",
    "config": "接口和路由数量，给设备代号时比较该设备最近两份快照",
    "traffic": "近15分钟成功测速的网元对字节数，给接口代号时查出入字节和覆盖率",
    "operations": "实时采集开关、轮询间隔与最近五轮采集结果",
}

_DEVICES = {n["device_id"] for n in NODES} | {a for n in NODES for a in n["aliases"]}
_DEVICES.update(("sample-host-1", "sample-host-2", "sample-router"))
_MACHINE = {n["node_id"]: n["device_id"] for n in NODES}
_NODE = {device: n["node_id"] for n in NODES for device in [n["device_id"], *n["aliases"]]}
_SOURCE = ("live", "sample", "mixed", "none", "document", "inventory")
_STATES = ("healthy", "warning", "critical", "unknown")
_FAULTS = ("ping_unreachable", "interface_oper_down")
_TASK_STATES = ("pending", "running", "succeeded", "failed", "cancelled")
_COLLECTION_STATES = ("ok", "partial", "error", "timeout", "unavailable")
_GAP = 300  # display segments match app/web/app.js, not the rate calculation threshold
_COUNT_KEYS = ("machines", "devices", "interfaces", "routes", "confirmed_alarms",
               "observation_events", "open_risks", "unresolved_risks", "default_snmp_risks",
               "scan_observations", "sample_unresolved_risks")
_SAMPLE_ROUTES = {
    "ping": ("/ping-samples", "sample_id", "device_id", "Ping"),
    "metric": ("/metrics", "metric_id", "interface_id", "速率"),
    "counter": ("/counter-samples", "sample_id", "interface_id", "计数器"),
    "status": ("/interface-status-samples", "sample_id", "interface_id", "接口状态"),
}
_INVALID_REASONS = ("first_or_previous_invalid_sample", "sample_gap", "query_failed", "source_changed",
                    "non_increasing_time", "agent_restarted", "counter_discontinuity", "counter_reset_or_wrap")
_BEIJING = timezone(timedelta(hours=8))


def validate_target(target: str) -> str:
    """Only inventory aliases and positive numeric interface indices can enter a query."""
    if target == "":
        return ""
    if not isinstance(target, str) or not target.isascii() or len(target) > 40:
        raise ValueError("无效的设备或接口代号")
    name, sep, index = target.partition(":")
    device = _MACHINE.get(name.upper(), name.lower())
    if device not in _DEVICES or (sep and not re.fullmatch(r"[1-9][0-9]{0,8}", index)):
        raise ValueError("请使用已登记的设备或接口代号")
    return device + sep + index


def _id(value, interface=False):
    if not isinstance(value, str):
        return None
    if not interface:
        return value if value in _DEVICES else None
    device, _, index = value.partition(":")
    return value if device in _DEVICES and re.fullmatch(r"[1-9][0-9]{0,8}", index) else None


def _choice(value, options):
    return value if isinstance(value, str) and value in options else "unknown"


def _source(row):
    return _choice(row.get("data_source"), _SOURCE)


def _number(value, upper=1e30):
    if type(value) in (int, float) and 0 <= value <= upper and math.isfinite(value):
        return value
    return None


def _int(value):
    return value if type(value) is int and 0 <= value < 2**63 else None


def _bytes(value):
    if isinstance(value, str) and re.fullmatch(r"[0-9]{1,30}", value):
        return int(value)
    return _int(value)


def _date(value):
    if not isinstance(value, str) or not re.fullmatch(r"[0-9T:.+Z-]{19,35}", value):
        return None
    try:
        dt = datetime.fromisoformat(value.replace("Z", "+00:00"))
        return dt.astimezone(timezone.utc) if dt.tzinfo else None
    except (ValueError, OverflowError):
        return None


def _stamp(dt):
    return dt.isoformat(timespec="seconds").replace("+00:00", "Z") if dt else None


def _items(data):
    rows = data["items"]
    if not isinstance(rows, list) or not all(isinstance(row, dict) for row in rows):
        raise ValueError("样本不可用")
    return rows


def _counts(values):
    return dict(Counter(values))


def _run(row):
    return {"run_id": _int(row["run_id"]), "state": _choice(row.get("state"),
            ("running", "partial", "failed", "succeeded")),
            "started_at": _stamp(_date(row.get("started_at"))),
            "finished_at": _stamp(_date(row.get("finished_at"))),
            "results": _counts(_choice(d.get("status"), _COLLECTION_STATES) for d in row.get("details", []))}


def read_run(read, run_id) -> dict:
    """Return only the requested live collection, never a nearby run from an unfiltered list."""
    if not _int(run_id):
        raise ValueError("采集轮次编号须为正整数")
    try:
        page = read(f"/collector-runs?run_id={run_id}&limit=1")
        row, = _items(page)
        result = _run(row)
        if (result["run_id"] != run_id or result["state"] == "unknown" or _int(page.get("total", 1)) != 1
                or page.get("data_source", "live") != "live" or row.get("data_source", page.get("data_source")) != "live"):
            raise ValueError
        details = []
        for entry in row["details"]:
            device = _id(entry.get("device_id"))
            if not device or device.startswith("sample-"):
                continue
            if entry.get("data_source", "live") != "live":
                raise ValueError
            detail = {"device_id": device, "status": _choice(entry.get("status"), _COLLECTION_STATES)}
            # Routers store reachability under ping, hosts may also carry the ID at the top level.
            ping = entry.get("ping") or {}
            direct = entry.get("ping_sample_id")
            nested = ping.get("ping_sample_id")
            number = _int(nested if direct is None else direct)
            if number and nested in (None, number) and ping.get("data_source", "live") == "live":
                detail["ping_sample_id"] = number
            details.append(detail)
            if len(details) == 20:
                break
        return {**result, "details": details, "data_source": "live"}
    except Exception:
        return {"unavailable": ["collector-runs"]}


def read_task(read, task_id) -> dict:
    """Resolve one canonical UUID4 to a live iperf3 record without forwarding its raw result or error."""
    if not isinstance(task_id, str) or len(task_id) != 36:
        raise ValueError("无效的测速任务编号")
    try:
        identifier = UUID(task_id)
    except ValueError:
        raise ValueError("无效的测速任务编号") from None
    if identifier.version != 4 or str(identifier) != task_id:
        raise ValueError("无效的测速任务编号")
    try:
        row = read("/tasks/" + task_id)
        state = _choice(row.get("task_state"), _TASK_STATES)
        client, server = _id(row.get("client_device_id")), _id(row.get("server_device_id"))
        if (row.get("task_id") != task_id or row.get("type") != "iperf3" or _source(row) != "live"
                or state == "unknown" or not client or not server or client == server
                or client.startswith("sample-") or server.startswith("sample-")):
            raise ValueError
        params = row.get("params") or {}
        raw = (row.get("result") or {}) if state == "succeeded" else {}
        if (raw.get("client_device_id", client) != client or raw.get("server_device_id", server) != server
                or raw.get("data_source", "live") != "live"):
            raise ValueError
        return {"task_id": task_id, "type": "iperf3", "client_device_id": client, "server_device_id": server,
                "task_state": state, "created_at": _stamp(_date(row.get("created_at"))),
                "started_at": _stamp(_date(row.get("started_at"))), "finished_at": _stamp(_date(row.get("finished_at"))),
                "params": {"duration_s": _int(params.get("duration_s")), "target_bps": _int(params.get("target_bps"))},
                "result": {"sent_bytes": _bytes(raw.get("sent_bytes")), "received_bytes": _bytes(raw.get("received_bytes")),
                           "sent_bps": _number(raw.get("sent_bps")), "received_bps": _number(raw.get("received_bps")),
                           "retransmits": _int(raw.get("retransmits"))}, "data_source": "live"}
    except Exception:
        return {"unavailable": ["tasks"]}


def _graph_time(graph):
    # freshness_seconds is a validity threshold for individual observations,
    # not the age of this graph. Use its generation timestamp directly.
    timestamp = _date(graph["generated_at"])
    if timestamp:
        return timestamp.astimezone(timezone(timedelta(hours=8))).isoformat(timespec="seconds")
    return None


def _availability(data):
    graph = data["machine_graph"]
    return {"snapshot_at_beijing": _graph_time(graph),
            "machine_states": _counts(_choice(n["health"]["state"], _STATES) for n in graph["nodes"]),
            "link_states": _counts(_choice(e["health"]["state"], _STATES) for e in graph["edges"])}


def _topology(data, device):
    graph = data["machine_graph"]
    nodes, edges = graph["nodes"], graph["edges"]
    aliases = {member: node["node_id"] for node in nodes for member in node["member_ids"]
               if _id(member) and (node["node_id"] in _MACHINE or _id(node["node_id"]))}
    known = set(aliases.values())
    states = {_choice(node["node_id"], known):
              _choice(node["health"]["state"], _STATES) for node in nodes}
    label = aliases.get(device)
    if device and not label:
        raise ValueError("未找到节点")
    # Bus IDs contain subnet addresses. Only expose ordinal labels for these nodes.
    buses = {b["bus_id"]: f"共享子网{i}" for i, b in enumerate(graph.get("buses", []), 1)}

    def endpoint(value):
        return value if value in states else buses.get(value, "unknown")

    links = [[endpoint(e["source"]), endpoint(e["target"]), _choice(e["health"]["state"], _STATES)]
             for e in edges if not device or label in (e["source"], e["target"])]
    return {"snapshot_at_beijing": _graph_time(graph),
            "node_states": {label: states[label]} if device else states,
            "device_aliases": {key: value for key, value in aliases.items() if not device or value == label},
            "link_states": _counts(link[2] for link in links), "logical_links": links[:32],
            "physical_links_verified": False}


def _event(row):
    number, device = _int(row["event_id"]), _id(row.get("device_id"))
    confirmed = row.get("alarm_state") == "confirmed" and _source(row) == "live"
    acknowledged = bool(row.get("acknowledged_at"))
    kind = _choice(row.get("type"), _FAULTS)
    return {"event_id": number, "device_id": device, "interface_id": _id(row.get("interface_id"), True),
            "state": "active", "alarm_state": "confirmed" if confirmed else "observation",
            "type": kind, "data_source": _source(row), "last_seen": _stamp(_date(row.get("last_seen"))),
            "acknowledged": acknowledged, "can_ack": bool(number and device and confirmed
                and kind in _FAULTS and row.get("acknowledged_at", False) is None)}


def _events(data):
    rows = [_event(r) for r in _items(data) if r.get("state") == "active"]
    rows.sort(key=lambda row: row["alarm_state"] != "confirmed")
    return {"active": rows[:24], "active_total": _int(data.get("total")), "loaded": len(rows),
            "loaded_by_status": _counts(row["alarm_state"] for row in rows)}


def _diagnostics(data):
    result = []
    for row in _items(data):
        findings = row["findings"]
        ping_id = next((_int(f["ping_sample_id"]) for f in findings if "ping_sample_id" in f), None)
        result.append({"device_id": _id(row.get("device_id")), "sampled_at": _stamp(_date(row.get("sampled_at"))),
                       "stale": row.get("stale") is not False, "data_source": _source(row), "ping_sample_id": ping_id,
                       "findings": _counts(_choice(f.get("code"), (*_FAULTS, "ping_replied", "measurement_unknown"))
                                           for f in findings)})
    return {"diagnostics": result[:20], "root_cause_confirmed": False}


def _risk(row):
    number, device = _int(row["risk_id"]), _id(row.get("device_id"))
    rule = row.get("rule_id", "")
    kind = next((name for name in ("tcp_port_scan", "snmp_common_default_read_access",
                 "unexpected_open_tcp", "expected_closed_tcp", "high_utilization",
                 "possible_telnet_service_tcp_23") if rule == name or rule.startswith(name + "_")), "other")
    state = _choice(row.get("state"), ("open", "acknowledged"))
    item = {"risk_id": number, "device_id": device, "state": state, "rule": kind,
            "data_source": _source(row), "last_seen": _stamp(_date(row.get("last_seen"))),
            "acknowledged": state == "acknowledged",
            "can_ack": bool(number and device and _source(row) == "live" and state == "open")}
    evidence = row.get("evidence") or {}
    if kind == "tcp_port_scan":
        item.update(scope=_choice(evidence.get("source_scope"), ("internal", "external")),
                    sustained=evidence.get("sustained") if type(evidence.get("sustained")) is bool else None,
                    distinct_ports=_int(evidence.get("distinct_ports")))
    if kind == "snmp_common_default_read_access":
        item["default_read_verified"] = _source(row) == "live" and evidence.get("common_default_credential") is True
    return item


def _scans(data):
    def sensor(row):
        config = row.get("config") or {}
        return {"device_id": _id(row.get("device_id")), "data_source": _source(row),
                "state": _choice(row["effective_state"], ("running", "starting", "stale", "stopped", "degraded", "error")),
                "last_reported_state": _choice(row.get("state"), ("running", "starting", "stopped", "degraded", "error")),
                "heartbeat_age_s": _number(row.get("heartbeat_age_s")),
                "thresholds": {key: _int(config.get(key)) for key in (
                    "fast_window_seconds", "fast_port_threshold", "slow_window_seconds",
                    "slow_port_threshold", "slow_active_minutes", "quiet_seconds")}}
    return {"sensors": [sensor(row) for row in _items(data)[:10]],
            "coverage": "仅监听点入站 TCP SYN，外部指配置网段外。命中不证明入侵，无命中不证明安全。"}


def _windows(data):
    rows = _items(data)
    live = [r for r in rows if _source(r) == "live" and r.get("matched") == 1]
    return {"matched_windows_retained": _int(data.get("total")), "loaded": len(rows),
            "loaded_live_by_scope": _counts(_choice(r.get("source_scope"), ("internal", "external")) for r in live),
            "last_live_match": _stamp(_date(live[0].get("last_seen"))) if live else None}


def _values(row, rate):
    if rate:
        if row.get("valid") is not True:
            return None, None
        return _number(row.get("in_rate_bps")), _number(row.get("out_rate_bps"))
    if row.get("query_status") != "ok":
        return None, None
    loss = _number(row.get("loss_pct"), 100)
    rtt = None if loss == 100 or row.get("packets_received") == 0 else _number(row.get("rtt_ms"))
    return rtt, loss


def _sample_time(value):
    # The backend accepts paired [from, to) bounds in UTC seconds only.
    dt = _date(value)
    if dt is None or not re.fullmatch(
        r"\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}(?:\.\d{1,6})?(?:Z|[+-]\d\d:[0-5]\d)", value
    ):
        raise ValueError("样本时间须为带时区的 ISO 时间")
    return dt


def _uint_text(value):
    # Keep counter precision across JSON and JavaScript, including legitimate zeros.
    if type(value) is int and 0 <= value < 2**64:
        return str(value)
    if isinstance(value, str) and re.fullmatch(r"[0-9]{1,20}", value) and int(value) < 2**64:
        return value
    return None


def _sample_fields(kind, row):
    if kind == "metric":
        ids = row.get("source_sample_ids")
        values = {"valid": row.get("valid") if type(row.get("valid")) is bool else None,
                  "interval_start": _stamp(_date(row.get("interval_start"))),
                  "source_sample_ids": ids if isinstance(ids, list) and len(ids) <= 2 and all(_int(i) for i in ids)
                  else None}
        measurement = row if values["valid"] else {}
        for key in ("in_delta_bytes", "out_delta_bytes"):
            values[key] = _uint_text(measurement.get(key))
        for key in ("in_rate_bps", "out_rate_bps", "in_util_pct", "out_util_pct"):
            values[key] = _number(measurement.get(key))
    else:
        values = {"query_status": _choice(row.get("query_status"), ("ok", "error", "timeout", "unavailable"))}
        measurement = row if values["query_status"] == "ok" else {}
        if kind == "ping":
            values["rtt_ms"], values["loss_pct"] = _values(row, False)
            for key in ("packets_sent", "packets_received"):
                values[key] = _int(measurement.get(key))
        elif kind == "status":
            for key in ("admin_status", "oper_status"):
                value = measurement.get(key)
                values[key] = _choice(value, ("up", "down", "testing")) if value is not None else None
        else:
            for key in ("in_octets", "out_octets", "sys_uptime_ticks", "discontinuity_ticks"):
                values[key] = _uint_text(measurement.get(key))
    if kind in ("metric", "counter"):
        reason = row.get("invalid_reason")
        values["invalid_reason"] = _choice(reason, _INVALID_REASONS) if reason is not None else None
    return values


def _usable(kind, fields):
    if kind in ("ping", "metric"):
        return _values(fields, kind == "metric") != (None, None)
    if fields["query_status"] != "ok":
        return False
    if kind == "status":
        return all(fields[key] not in (None, "unknown") for key in ("admin_status", "oper_status"))
    return all(fields[k] is not None for k in ("in_octets", "out_octets")) and fields["invalid_reason"] is None


def read_samples(kind, read, target="", *, record_id=None, at=None, before=None, limit=1, valid_only=False) -> dict:
    """Read one bounded page and recheck identity, target and time before projecting any sample."""
    if not isinstance(kind, str) or kind not in _SAMPLE_ROUTES:
        raise ValueError("未知样本类别")
    if type(limit) is not int or not 1 <= limit <= 10 or type(valid_only) is not bool:
        raise ValueError("每次查询 1 到 10 条样本，有效筛选须为布尔值")
    if record_id is not None and not _int(record_id):
        raise ValueError("样本编号须为正整数")
    if at is not None and before is not None:
        raise ValueError("指定时刻和早于时刻不可同时使用")
    target = validate_target(target)
    if target and (":" in target) != (kind != "ping"):
        raise ValueError("Ping 样本按设备查询，其余样本按接口查询")
    path, primary, entity, _ = _SAMPLE_ROUTES[kind]
    params = {}
    if target:
        params[entity] = target
    if record_id is not None:
        params[primary] = record_id
    start = end = None
    try:
        if at is not None:
            start = _sample_time(at).replace(microsecond=0)
            end = start + timedelta(seconds=1)
        elif before is not None:
            end = _sample_time(before)
            start = datetime.min.replace(tzinfo=timezone.utc)
            if end <= start:
                raise ValueError("超出可查询的样本时间范围")
        if end:
            # Round the API upper bound up, then enforce the exact cutoff locally.
            params["from"] = _stamp(start)
            params["to"] = _stamp(end + timedelta(seconds=1) if end.microsecond else end)
    except OverflowError:
        raise ValueError("超出可查询的样本时间范围") from None
    search_limit = 1 if record_id else 120 if valid_only else limit
    params["limit"] = search_limit
    result = {"kind": kind, "target": target, "rows": [], "limit": limit, "valid_only": valid_only,
              "search_limit": search_limit}
    try:
        data = read(path + "?" + urlencode(params))
        page = _items(data)
        total = _int(data.get("total"))
        candidates = []
        rejected = 0
        for row in page[:120]:
            number = _int(row.get(primary))
            owner = _id(row.get(entity), kind != "ping")
            dt = _date(row.get("sampled_at"))
            if (not number or (record_id and number != record_id) or not owner or (target and owner != target)
                    or not dt or (start and not start <= dt < end)):
                rejected += 1
                continue
            fields = _sample_fields(kind, row)
            if valid_only and not _usable(kind, fields):
                continue
            fields.update({primary: number, entity: owner, "sampled_at": _stamp(dt),
                           "sampled_at_beijing": dt.astimezone(_BEIJING).isoformat(timespec="seconds"),
                           "data_source": _source(row)})
            candidates.append((dt, number, fields))
        candidates.sort(key=lambda row: (row[0], row[1]), reverse=True)
        requested = 1 if record_id else limit
        scanned = min(120, len(page))
        result.update(rows=[row[2] for row in candidates[:requested]], scanned=scanned,
                      truncated=total > scanned if total is not None else scanned >= search_limit,
                      insufficient=len(candidates) < requested, rejected=rejected)
        if rejected and not candidates:
            result["unavailable"] = [kind]
    except Exception:
        result["unavailable"] = [kind]
    return result


def _rate_text(bps: float) -> str:
    """Mirror the dashboard's decimal units without changing the underlying evidence."""
    if 0 < bps < 0.01:
        return "<0.01 bit/s"
    for unit in ("bit/s", "kbps", "Mbps", "Gbps", "Tbps"):
        if bps < 999.995 or unit == "Tbps":
            break
        bps /= 1000
    return f"{bps:.2f}".rstrip("0").rstrip(".") + " " + unit


def sample_summary(result: dict) -> str:
    """Describe the newest matching sample without interpolating missing measurements."""
    if result.get("unavailable"):
        return "样本不可用，状态未知"
    _, primary, entity, label = _SAMPLE_ROUTES[result["kind"]]
    rows = result["rows"]
    parts = []
    if rows:
        row = rows[0]
        parts.append(f"{label} #{row[primary]} · {row[entity]}")
        parts.append(row["sampled_at_beijing"][:19].replace("T", " ") + " 北京时间")
        if result["kind"] == "ping":
            if row["query_status"] == "ok":
                if row["loss_pct"] is not None:
                    parts.append(f"丢包 {row['loss_pct']}%")
                if row["rtt_ms"] is not None and row["loss_pct"] != 100:
                    parts.append(f"时延 {row['rtt_ms']} ms")
        elif result["kind"] == "metric" and row["valid"] is not True:
            parts.append("无效样本" if row["valid"] is False else "有效性未知")
        elif result["kind"] == "status":
            states = {"up": "开启", "down": "关闭", "testing": "测试中"}
            parts.append("管理 / 运行 " + " / ".join(states.get(row[k], "未知") for k in ("admin_status", "oper_status")))
        else:
            for direction, text in (("in", "入"), ("out", "出")):
                suffix, unit = ("rate_bps", "bit/s") if result["kind"] == "metric" else ("octets", "字节")
                value = row[direction + "_" + suffix]
                if value is not None:
                    caption = _rate_text(value) if unit == "bit/s" else f"{value} {unit}"
                    parts.append(f"{text} {caption}")
        if row.get("query_status", "ok") != "ok":
            parts.append("采集未成功")
        parts.append({"live": "实测", "sample": "样例数据"}.get(row["data_source"], "来源待核实"))
        if len(rows) > 1:
            parts.append(f"共返回 {len(rows)} 条，以上为最新一条")
    else:
        parts.append(f"未找到匹配的{label}样本")
    if result["valid_only"] and result["insufficient"]:
        parts.append(f"已检索 {result['scanned']} 条，有效样本不足")
    return " · ".join(parts)


def _trend(rows, rate):
    # A 100% loss result can be valid even though the RTT is unavailable.
    points = []
    for row in rows:
        dt, values = _date(row.get("sampled_at")), _values(row, rate)
        if dt and values != (None, None):
            record_id = _int(row.get("metric_id" if rate else "sample_id")) or None
            points.append((dt, _source(row), values, record_id))
    points.sort(key=lambda p: (p[0], p[3] or 0))
    result = {"loaded": len(rows), "invalid": len(rows) - len(points),
              "last_valid_id": points[-1][3] if points else None}
    if rate:
        result["invalid_reasons"] = _counts(_choice(r.get("invalid_reason"), _INVALID_REASONS)
                                            for r in rows if r.get("valid") is not True)
    if not points:
        return result
    start, segments = 0, 1
    for i, point in enumerate(points[1:], 1):
        previous = points[i - 1]
        if point[1] != previous[1] or (point[0] - previous[0]).total_seconds() > _GAP:
            start, segments = i, segments + 1
    latest = points[start:]
    result.update(segments=segments, latest_segment_valid=len(latest), data_source=latest[-1][1],
                  start=_stamp(latest[0][0]), end=_stamp(latest[-1][0]),
                  last_row_at=_stamp(max((dt for r in rows if (dt := _date(r.get("sampled_at")))), default=None)))
    for column, key in enumerate(("in_bps", "out_bps") if rate else ("rtt_ms", "loss_pct")):
        values = [p[2][column] for p in latest if p[2][column] is not None]
        result[key] = {"valid": len(values), "mean": round(sum(values) / len(values), 3),
                       "max": max(values), "last": latest[-1][2][column]} if values else None
    return result


def _performance(data, rate, target):
    rows = _items(data)
    if target:
        field = "interface_id" if rate else "device_id"
        selected = [row for row in rows if row.get(field) == target]
        return {"target": target, "trend": _trend(selected, rate)}
    if rate:
        valid = [r for r in rows if _date(r.get("sampled_at")) and _values(r, True) != (None, None)]
        interfaces = sorted({_id(r.get("interface_id"), True) for r in valid} - {None})
        return {"rate_sample_count": len(rows), "valid_rate_samples": len(valid), "sampled_interfaces": interfaces[:12]}
    by_device = defaultdict(list)
    for row in rows:
        if key := _id(row.get("device_id")):
            by_device[key].append(row)
    summaries = {}
    for device, group in by_device.items():
        trend = _trend(group, False)
        summaries[device] = {
            "valid": trend.get("latest_segment_valid", 0), "invalid": trend["invalid"],
            "last_valid_id": trend["last_valid_id"],
            "last_valid_at": trend.get("end"), "source": trend.get("data_source"),
            "last_loss_pct": (trend.get("loss_pct") or {}).get("last"),
            "mean_rtt_ms": (trend.get("rtt_ms") or {}).get("mean"),
        }
    return {"recent_ping_latest_segments": summaries}


def _speedtests(data, device):
    # Older servers ignore the type filter, so only take iperf3 rows from the returned page.
    tests = []
    for row in _items(data)[:10]:
        if row.get("type") != "iperf3":
            continue
        client, server = _id(row.get("client_device_id")), _id(row.get("server_device_id"))
        if device and device not in (client, server):
            continue
        params = row.get("params") or {}
        state = _choice(row.get("task_state"), _TASK_STATES)
        task = {"client": client, "server": server, "state": state, "data_source": _source(row),
                "created_at": _stamp(_date(row.get("created_at"))),
                "finished_at": _stamp(_date(row.get("finished_at"))),
                "duration_s": _int(params.get("duration_s")), "target_bps": _int(params.get("target_bps"))}
        if state == "succeeded":
            result = row.get("result") or {}
            task.update(sent_bps=_number(result.get("sent_bps")), received_bps=_number(result.get("received_bps")),
                        received_bytes=_bytes(result.get("received_bytes")), retransmits=_int(result.get("retransmits")))
        tests.append(task)
    return {"recent": tests, "by_state": _counts(task["state"] for task in tests),
            "scope": "仅最近十条任务内的短时限速测试，不能据此推断链路最大容量。"}


def _diff(data):
    kinds = ("interfaces", "routes", "addresses")
    changes = _counts((_choice(row["kind"], kinds) + "_" + _choice(row["change"], ("added", "removed", "changed")))
                      for row in data["changes"])
    return {"changes": changes, "incomplete": [_choice(k, kinds) for k in data["incomplete_sections"]]}


def _interfaces(data, target):
    rows = [row for row in _items(data) if not target or row.get("interface_id") == target]
    return {"interfaces": _int(data.get("total")) if not target else len(rows),
            "loaded_oper_state": _counts(_choice(r.get("oper_status"), ("up", "down")) for r in rows),
            "loaded_sources": _counts(_source(r) for r in rows)}


def _traffic(data):
    return {"in_bytes": _bytes(data.get("in_bytes")), "out_bytes": _bytes(data.get("out_bytes")),
            "data_source": _source(data), "coverage_pct": _number(data.get("coverage_pct"), 100),
            "invalid_intervals": len(data["invalid_intervals"]),
            "complete": data.get("complete") is True, "extrapolated": False}


def _pairs(data, device):
    rows = []
    for row in _items(data):
        ends = [_id(row.get(k)) for k in ("client_device_id", "server_device_id")]
        if device and device not in ends:
            continue
        rows.append({"endpoints": ends, "tasks": _int(row.get("task_count")),
                     "data_source": _source(row), "received_bytes": _bytes(row.get("received_bytes"))})
    return {"successful_iperf3_only": rows[:20], "network_total_available": False}


def matrix_evidence(data, query, targets):
    """Return only validated IDs and counters from the requested matrix.

    A browser's imported file and tariff fields are never available here.
    Do not forward flow labels, network addresses or free-form metadata.
    """
    if not isinstance(data, dict) or any(data.get(k) != query[k] for k in ("source", "kind", "from", "to")):
        raise ValueError("矩阵来源、口径或时段不匹配")
    kind = query["kind"]
    allowed = set(_MACHINE) if query["source"] == "live" else {d for d in _DEVICES if d.startswith("sample-")}
    devices = {t.partition(":")[0] for t in targets}
    devices = {_NODE.get(d, d) for d in devices}
    ports = {t for t in targets if ":" in t}
    result = {**query, "network_total_available": False, "requested": sorted(devices)}
    if kind == "flows":
        if type(data.get("configured")) is not bool:
            raise ValueError("未返回服务端流记录接入状态")
        result["configured"] = data["configured"]
        if not result["configured"]:
            return result
        counts = data.get("counts")
        if isinstance(counts, dict):
            result["window_counts"] = {k: _int(counts.get(k)) for k in
                                       ("used", "invalid", "outside", "unknown", "duplicate", "internal")}
    if kind == "links" and isinstance(data.get("shared_networks"), list):
        result["excluded_shared_networks"] = len(data["shared_networks"])
    if kind != "interfaces" and len(devices) < len(targets):
        return dict(result, matching=0, rows=[], truncated=False, same_logical_node=True)
    rows = []
    for row in _items(data):
        names = ("device",) if kind == "interfaces" else ("src", "dst")
        ends = {k: row.get(k) for k in names}
        if any(not isinstance(v, str) or v not in allowed for v in ends.values()):
            continue
        if kind == "interfaces" and devices and ends["device"] not in devices:
            continue
        if kind != "interfaces" and devices and not devices.issubset(ends.values()):
            continue
        item = {**ends, "samples": _int(row.get("samples"))}
        if kind in ("links", "interfaces"):
            item.update(interface=_id(row.get("interface"), True), coverage_pct=_number(row.get("coverage_pct"), 100))
            if kind == "links":
                item["peer_interface"] = _id(row.get("peer_interface"), True)
            if ports and kind == "interfaces" and item["interface"] not in ports:
                continue
            if kind == "links" and not ports.issubset({item["interface"], item["peer_interface"]}):
                continue
        if kind == "interfaces":
            item.update(inbound=_bytes(row.get("inbound")), outbound=_bytes(row.get("outbound")))
        else:
            item["bytes"] = _bytes(row.get("bytes"))
        rows.append(item)
    rows.sort(key=lambda r: (r.get("bytes") or 0) + (r.get("inbound") or 0) + (r.get("outbound") or 0),
              reverse=True)
    return dict(result, matching=len(rows), rows=rows[:24], truncated=len(rows) > 24)


def run_tool(name: str, read: Callable[[str], dict], target: str = "", *, record_id=None) -> dict:
    """Run one allowlisted tool. A failed read cannot overwrite another source's evidence."""
    if not isinstance(name, str) or name not in tool_names:
        raise ValueError("未知工具")
    target = validate_target(target)
    device, _, index = target.partition(":")
    result = {}

    def query(source, path, summarize, **params):
        query_string = urlencode({k: v for k, v in params.items() if v != ""})
        url = path + ("?" + query_string if query_string else "")
        try:
            data = read(url)
            if not isinstance(data, dict) or not data:
                raise ValueError("数据缺失")
            result.update(summarize(data))
        except Exception:
            # Never expose exception text, server output or a model-controlled URL.
            result.setdefault("unavailable", []).append(source)

    if record_id is not None:
        if name not in ("security", "faults") or type(record_id) is not int or not 1 <= record_id < 10**12:
            raise ValueError("无效的记录编号")

        def record(data):
            risk = name == "security"
            if data.get("risk_id" if risk else "event_id") != record_id:
                raise ValueError("记录编号不符")
            if risk:
                rows = [_risk(data)] if data.get("state") in ("open", "acknowledged") else []
                return {"unresolved": rows, "record_id": record_id}
            rows = [_event(data)] if data.get("state") == "active" else []
            return {"active": rows, "record_id": record_id}

        if name == "security":
            query("risk", f"/risks/{record_id}", record)
        else:
            query("event", f"/events/{record_id}", record, evidence_limit=0)
    elif name == "overview":
        query("overview", "/overview", lambda d: {"counts": {k: _int(d["counts"].get(k)) for k in _COUNT_KEYS},
              "latest_run": _run(d["latest_collector_run"]) if d.get("latest_collector_run") else None})
        query("topology", "/topology", _availability)
    elif name == "topology":
        query("topology", "/topology", lambda d: _topology(d, device))
    elif name == "faults":
        query("events", "/events", _events, state="active", device_id=device, evidence_limit=0, limit=500)
        query("diagnostics", "/diagnostics", _diagnostics, device_id=device)
    elif name == "performance":
        result["gap_seconds"] = _GAP
        if not index:
            query("ping", "/ping-samples", lambda d: _performance(d, False, target), device_id=device, limit=120)
        if index or not target:
            query("metrics", "/metrics", lambda d: _performance(d, True, target), interface_id=target,
                  limit=120 if index else 240)
    elif name == "speedtests":
        query("tasks", "/tasks", lambda d: _speedtests(d, device), type="iperf3", limit=10)
    elif name == "security":
        for state in ("open", "acknowledged"):
            query(state, "/risks", lambda d: {state + "_total": _int(d["total"]),
                  state: [_risk(row) for row in _items(d) if row.get("state") == state]},
                  state=state, device_id=device, limit=100)
        if "open" in result or "acknowledged" in result:
            risks = result.pop("open", []) + result.pop("acknowledged", [])
            result["unresolved"] = risks[:24]
            result["loaded_by_rule"] = _counts(row["rule"] for row in risks)
    elif name == "scans":
        query("sensors", "/security/scan-status", _scans)
        query("windows", "/security/scan-windows", _windows, matched="true", limit=30)
    elif name == "config":
        if device and not index:
            query("snapshots", "/config-snapshots", lambda d: {"total": _int(d["total"]), "snapshots": [
                {"id": _int(r["snapshot_id"]), "time": _stamp(_date(r.get("sampled_at"))), "source": _source(r)}
                for r in _items(d) if r.get("device_id") == device]}, device_id=device, summary="true", limit=2)
            snapshots = result.get("snapshots", [])
            if len(snapshots) == 2 and all(s["id"] for s in snapshots):
                query("diff", "/config-diff", _diff, before_id=snapshots[1]["id"], after_id=snapshots[0]["id"])
        else:
            query("interfaces", "/interfaces", lambda d: _interfaces(d, target), device_id=device, limit=500)
            query("routes", "/routes", lambda d: {"device_routes" if device else "routes": _int(d["total"])},
                  device_id=device, limit=1)
    elif name == "traffic":
        end = datetime.now(timezone.utc).replace(microsecond=0)
        window = {"from": _stamp(end - timedelta(minutes=15)), "to": _stamp(end)}
        result.update(window)
        if index:
            query("traffic", "/traffic", _traffic, interface_id=target, **window)
        else:
            query("pairs", "/traffic/pairs", lambda d: _pairs(d, device), **window)
    elif name == "operations":
        query("health", "/health", lambda d: {"database": _choice(d.get("database"), ("ok", "error")),
              "live_enabled": d.get("live_enabled") if type(d.get("live_enabled")) is bool else None,
              "poll_interval_s": _number(d.get("poll_interval_s"))})
        query("runs", "/collector-runs", lambda d: {"runs": [_run(r) for r in _items(d)]}, limit=5)
    return result


def evidence_summary(name: str, result: dict) -> str:
    """Render a short factual caption independent of the model's answer."""
    parts = []

    def add(label, number, unit=""):
        if _number(number) is not None:
            caption = _rate_text(number) if unit == " bit/s" else f"{number}{unit}"
            parts.append(f"{label} {caption}")

    def health(label, states):
        if states:
            unknown = states.get("unknown", 0)
            qualifier = f"（未知 {unknown}）" if unknown else ""
            parts.append(f"{label} {states.get('healthy', 0)}/{sum(states.values())}{qualifier}")

    if result.get("record_id"):
        risk = name == "security"
        rows = result["unresolved" if risk else "active"]
        label = "风险" if risk else "告警"
        state = "可核对并确认知悉" if rows and rows[0]["can_ack"] else "当前不可确认"
        if rows and rows[0]["data_source"] == "sample":
            state += "（样例数据）"
        return f"{label} #{result['record_id']} · {state}"
    if name in ("overview", "topology"):
        states = result.get("machine_states") if name == "overview" else _counts(result.get("node_states", {}).values())
        health("正常机器", states)
        health("正常连线", result.get("link_states"))
        counts = result.get("counts", {})
        add("确认故障", counts.get("confirmed_alarms"))
        add("未解除风险", counts.get("unresolved_risks"))
        if counts.get("sample_unresolved_risks"):
            add("其中样例", counts["sample_unresolved_risks"], " 条")
        if result.get("snapshot_at_beijing"):
            parts.append("快照 " + result["snapshot_at_beijing"][11:19] + "（北京时间）")
    elif name == "faults":
        if "loaded_by_status" in result:
            if (result.get("active_total") or 0) > result["loaded"]:
                parts.append(f"仅统计已读 {result['loaded']} 条")
            counts = result["loaded_by_status"]
            add("确认故障", counts.get("confirmed", 0))
            add("观察记录", counts.get("observation", 0))
        if "diagnostics" in result:
            add("近期诊断", sum(not d["stale"] for d in result["diagnostics"]), " 个登记对象")
    elif name == "security":
        add("待核实", result.get("open_total"))
        add("已知悉未解除", result.get("acknowledged_total"))
        if result.get("unresolved") and all(row["data_source"] == "sample" for row in result["unresolved"]):
            parts.append("样例记录")
    elif name == "scans":
        if "sensors" in result:
            live = [s for s in result["sensors"] if s["data_source"] == "live"]
            states = _counts(s["state"] for s in live)
            if not live:
                parts.append("未接入真实监听")
            elif states.get("running"):
                parts.append(f"监听运行 {states['running']}/{len(live)}")
            for state, label in (("stale", "心跳过期，运行状态待核实"), ("degraded", "监听存在采集缺口"),
                                 ("stopped", "监听已停止"), ("error", "监听报错"),
                                 ("starting", "监听启动中"), ("unknown", "监听状态未知")):
                if states.get(state):
                    parts.append(label if len(live) == 1 else f"{label} {states[state]} 个")
            if len(live) == 1:
                add("上次心跳距查询", live[0].get("heartbeat_age_s"), " 秒")
        add("留存命中窗口", result.get("matched_windows_retained"))
    elif name == "performance":
        if "trend" in result:
            trend = result["trend"]
            add("本段有效", trend.get("latest_segment_valid", 0), " 条")
            for key, label, unit in (("rtt_ms", "平均时延", " ms"), ("loss_pct", "平均丢包", "%"),
                                     ("in_bps", "平均入", " bit/s"), ("out_bps", "平均出", " bit/s")):
                add(label, (trend.get(key) or {}).get("mean"), unit)
            if trend.get("data_source") == "sample":
                parts.append("样例数据")
        if "recent_ping_latest_segments" in result:
            add("读取时延与丢包", len(result["recent_ping_latest_segments"]), " 个登记对象")
        if "rate_sample_count" in result:
            parts.append(f"有效速率样本 {result['valid_rate_samples']}/{result['rate_sample_count']}")
    elif name == "speedtests" and "recent" in result:
        tests = result["recent"]
        if tests:
            parts.append(f"近期测速成功 {result['by_state'].get('succeeded', 0)}/{len(tests)}")
            latest = tests[0]
            parts.append("最近一次" + {"succeeded": "成功", "pending": "等待中", "running": "进行中",
                                      "failed": "失败", "cancelled": "已取消"}.get(latest["state"], "状态未知"))
            add("接收", latest.get("received_bps"), " bit/s")
            if latest["data_source"] == "sample":
                parts.append("样例数据")
        else:
            parts.append("最近十条任务中无匹配测速记录")
    elif name == "config":
        add("接口", result.get("interfaces"))
        add("路由", result.get("routes", result.get("device_routes")))
        add("快照", result.get("total"))
        if "changes" in result:
            add("最近两份差异", sum(result["changes"].values()), " 处")
            if result["incomplete"]:
                parts.append("存在未比对项")
    elif name == "traffic":
        if "successful_iperf3_only" in result:
            add("近 15 分钟测速网元对", len(result["successful_iperf3_only"]), " 组")
        add("入", result.get("in_bytes"), " 字节")
        add("出", result.get("out_bytes"), " 字节")
        add("覆盖率", result.get("coverage_pct"), "%")
    elif name == "operations":
        if result.get("live_enabled") is not None:
            parts.append("已启用实时采集" if result["live_enabled"] else "实时采集关闭")
        if result.get("runs"):
            state = result["runs"][0]["state"]
            parts.append("最近一轮" + {"succeeded": "成功", "partial": "部分完成", "running": "进行中",
                                        "failed": "失败"}.get(state, "状态未知"))
        elif "runs" in result:
            parts.append("暂无采集记录")
    if not parts:
        return "证据不可用，状态未知"
    if result.get("unavailable"):
        parts.append("部分数据未知")
    return " · ".join(parts)


def history_evidence(data, query, targets, event_id=None):
    """Project only typed values. Addresses, snapshot content and arbitrary labels stay local."""
    if any(data.get(k) != query[q] for k, q in (("start","from"),("end","to"),("source","source"))):
        raise ValueError("window mismatch")
    result = {**query, "truncated": data.get("truncated") is True,
              "slots":_int(data["slots"]), "step_seconds":_int(data["step"])}
    devices = set(t.partition(":")[0] for t in targets)
    for node in NODES:
        if devices.intersection(node["aliases"]):
            devices.add(node["device_id"])
    def summary(row):
        return {k: (_bytes(row.get(k)) if k in ("inbound", "outbound") else _number(row.get(k)))
                for k in ("good","n","rtt","loss","rx","tx","util","inbound","outbound","covered") if k in row}
    for kind in ("pings","rates"):
        rows = []
        for r in data[kind]:
            ident = _id(r["id"], kind=="rates")
            if not ident or (devices and ident.split(":")[0] not in devices):
                continue
            if kind=="rates" and any(":" in t for t in targets) and ident not in targets:
                continue
            now = summary(r["now"])
            peak = max(r["observations"], key=lambda x: _int(x.get("consecutive")) or 0, default={})
            obs = {}
            if peak:
                obs = {k:_number(peak.get(k)) for k in ("baseline","threshold","value","consecutive")}
                obs["metric"] = _choice(peak.get("metric"), ("loss","rtt","util","rate","rx","tx"))
                obs["at"] = _stamp(_date(peak["sampled_at"]) if peak.get("sampled_at") else
                                   _date(data["start"]) + timedelta(seconds=_int(peak["slot"])*_int(data["step"])))
            # Bound the time series sent to the provider. The browser fetches all points.
            keys = ("rtt","loss") if kind=="pings" else ("rate","util")
            peaks = {}
            for key in keys:
                highest = max((p for p in r["points"] if _number(p.get(key)) is not None),
                              key=lambda p:p[key], default=None)
                if highest:
                    peaks[key] = {"value":highest[key], "slot":_int(highest["slot"])}
            rows.append(dict(id=ident, now=now, previous=summary(r["previous"]), peak=obs,
                             maxima=peaks, empty_slots=sum(not p["good"] for p in r["points"]),
                             last=_stamp(_date(r["now"].get("last")))))
        if kind=="rates":
            rows.sort(key=lambda r: (r["now"].get("inbound") or 0)+(r["now"].get("outbound") or 0), reverse=True)
        result[kind] = rows[:16]
        result[kind+"_count"] = len(rows)
    result["events"] = [dict(id=_int(e.get("event_id")), device=_id(e["device_id"]),
        kind=_choice(e.get("type"), _FAULTS),
        **{key:_stamp(_date(e.get(key))) for key in ("first_seen","acknowledged_at","recovered_at")})
        for e in data["events"] if _id(e["device_id"]) and (not devices or e["device_id"] in devices)
        and (event_id is None or event_id==e.get("event_id"))][:10]
    result["changes"] = [dict(device=_id(c["device"]), at=_stamp(_date(d["at"])),
        before=_int(d["before"]), after=_int(d["after"]), partial=bool(d["incomplete"]),
        counts={k:_int(v) for k,v in d["counts"].items() if re.fullmatch(
            r"(interfaces|routes|addresses)\.(added|removed|changed)", k)})
        for c in data["configs"] if _id(c["device"]) and (not devices or c["device"] in devices)
        for d in c["diffs"]][:12]
    return result


def _nodes(values):
    return [value for value in values[:11] if isinstance(value, str) and value in _MACHINE]


_SIGNALS = ("address_conflict", "service_closed", "snmp_uptime_reset", "snmp_unreachable",
            "route_change", "sustained_latency", "sustained_jitter")


def _cause(evidence):
    """Bounded structural facts. No interface addresses, notes or free-form reasoning."""
    return dict(kind=_choice(evidence.get("kind"), (
        "observer", "path_disagreement", "boundary_port", "shared_path", "contradiction",
        "observation", "simultaneous", "single")),
        reference=evidence.get("reference") is True, root_cause_confirmed=False,
        boundary=_nodes(evidence.get("boundary", [])),
        candidates=[dict(node=_choice(c["node"], _MACHINE), affected=_nodes(c["affected"]),
                         responding=_nodes(c["responding"])) for c in evidence.get("candidates", [])[:4]],
        conflicts=[dict(node=_choice(c["node"], _MACHINE), responding=_nodes(c["responding"]))
                   for c in evidence.get("conflicts", [])[:4]],
        ports=[dict(event=_int(p["event"]), interface=_id(p["interface"], True),
                    peer=_choice(p["peer"], _MACHINE)) for p in evidence.get("ports", [])[:6]])


def incident_evidence(data, target):
    h = data["heartbeat"]
    node = _NODE.get(target.partition(":")[0])
    result = dict(state=_choice(h["state"], ("ok", "partial", "disabled", "starting", "stale", "write_error")),
                  at=_stamp(_date(h.get("at"))), measured=_int(h.get("measured")), expected=_int(h.get("expected")),
                  inventory_late=h.get("inventory_late") is True,
                  witness=_choice(data.get("witness"), ("ready", "unconfigured", "same_site", "stale",
                                                         "invalid", "unavailable", "no_overlap")), groups=[])
    if result["state"] not in ("ok", "partial"):
        return result
    events = {e["event_id"]: e for e in data["events"]}
    for g in data["groups"][:11]:
        if node and node not in g["nodes"]:
            continue
        members = []
        for event_id in g["event_ids"][:11]:
            e = events[event_id]
            online = e.get("online", {})
            members.append(dict(node=_choice(e["node"], _MACHINE), event=_int(event_id),
                                state=_choice(e["alarm_state"], ("confirmed", "observation")),
                                last=_stamp(_date(e["last_seen"])), first_loss=_stamp(_date(e["first_failure"])),
                                online=_choice(online.get("channel"), ("ping", "inventory", "interface")),
                                online_at=_stamp(_date(online.get("at"))),
                                timing=_choice(online.get("timing"), ("before", "since"))))
        signals = [dict(node=_choice(s["node"], _MACHINE), kind=_choice(s["kind"], _SIGNALS),
                        number=_int(s["number"]), at=_stamp(_date(s["at"]))) for s in g.get("signals", [])[:12]]
        result["groups"].append(dict(signals=signals, basis=_choice(g["basis"], ("single_site", "different_paths", "both_loss")),
                                     members=members, diagnosis=_cause(g["diagnosis"])))
    return result


def replay_evidence(data, targets):
    replay = data["replay"]
    nodes = {_NODE.get(t.partition(":")[0]) for t in targets}
    changes, moments = [], []
    previous = None
    for i, frame in enumerate(replay["frames"]):
        if i and frame["layout"] != replay["frames"][i-1]["layout"]:
            changes.append(i)
        lost = _nodes(frame["lost"])
        signature = (lost, frame["diagnosis"], frame["missing"])
        if lost and (not nodes or nodes.intersection(lost)) and signature != previous:
            moments.append(dict(slot=i, end=_stamp(_date(frame["stop"])), full_loss=lost,
                                missing=_nodes(frame["missing"]),
                                diagnosis=_cause(frame["diagnosis"]) if frame["diagnosis"] else None))
        previous = signature
    steps = ("starting", "baseline", "retrying", "gap", "restoring", "restored", "detected", "preview",
             "applying", "verifying", "rolling_back", "rolled_back", "rollback_failed", "interrupted",
             "superseded", "cancelled", "expired", "succeeded", "failed", "inconclusive")
    marks = []
    for m in replay["markers"]:
        if m["kind"] in ("collector", "exercise", "gap", "loss", "confirmed",
                         "risk_created", "risk_resolved", "risk_acknowledged"):
            marks.append(dict(at=_stamp(_date(m["at"])), kind=m["kind"], device=_id(m["device"]),
                              number=_int(m["number"]), status=_choice(m["status"], steps + _SIGNALS),
                              seconds=_int(m["status"]) if m["kind"] == "gap" else None))
    return dict(layout_change_slots=changes[:12], loss_transitions=moments[:8], timeline=marks[:24],
                incomplete_frames=sum(bool(f["missing"]) for f in replay["frames"]),
                truncated=replay["truncated"] is True or len(moments)>8 or len(marks)>24 or len(changes)>12)
