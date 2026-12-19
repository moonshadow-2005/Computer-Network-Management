"""Read-only assistant tools. Never forward API rows, free text or addresses to a provider."""
from __future__ import annotations

import math
import re
from collections import Counter, defaultdict
from datetime import datetime, timedelta, timezone
from typing import Callable
from urllib.parse import urlencode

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
_SOURCE = ("live", "sample", "mixed", "none", "document", "inventory")
_STATES = ("healthy", "warning", "critical", "unknown")
_FAULTS = ("ping_unreachable", "interface_oper_down")
_GAP = 300  # display segments match app/web/app.js, not the rate calculation threshold
_COUNT_KEYS = ("machines", "devices", "interfaces", "routes", "confirmed_alarms",
               "observation_events", "open_risks", "unresolved_risks", "default_snmp_risks",
               "scan_observations", "sample_unresolved_risks")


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
            "results": _counts(_choice(d.get("status"), ("ok", "partial", "error", "timeout", "unavailable"))
                               for d in row.get("details", []))}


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
        result.append({"device_id": _id(row.get("device_id")), "sampled_at": _stamp(_date(row.get("sampled_at"))),
                       "stale": row.get("stale") is not False, "data_source": _source(row),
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
    return _number(row.get("rtt_ms")) if loss != 100 else None, loss


def _trend(rows, rate):
    # A 100% loss result can be valid even though the RTT is unavailable.
    points = []
    for row in rows:
        dt, values = _date(row.get("sampled_at")), _values(row, rate)
        if dt and values != (None, None):
            points.append((dt, _source(row), values))
    points.sort(key=lambda p: p[0])
    result = {"loaded": len(rows), "invalid": len(rows) - len(points)}
    if rate:
        reasons = ("first_or_previous_invalid_sample", "sample_gap", "query_failed", "source_changed",
                   "non_increasing_time", "agent_restarted", "counter_discontinuity", "counter_reset_or_wrap")
        result["invalid_reasons"] = _counts(_choice(r.get("invalid_reason"), reasons)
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
        state = _choice(row.get("task_state"), ("pending", "running", "succeeded", "failed", "cancelled"))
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
            parts.append(f"{label} {number}{unit}")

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
