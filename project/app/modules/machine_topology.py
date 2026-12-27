"""Machine-level view with explicit identity, freshness and interface evidence."""
from __future__ import annotations

import ipaddress
from datetime import datetime

from app.core.network_inventory import INVENTORY_AT
from app.modules.alarm_status import AlarmSnapshot, FRESH_SECONDS, course_network, fresh

COLORS = {"healthy": "#15803d", "warning": "#b77905", "critical": "#dc2626", "unknown": "#64748b"}
LABELS = {"healthy": "正常", "warning": "告警", "critical": "故障", "unknown": "未知"}


def status(state, reasons, **evidence):
    return {"state": state, "label": LABELS[state], "color": COLORS[state], "reasons": reasons, **evidence}


RATE_FRESH_S = 60
RATE_EXPIRE_S = 150


def _flow_evidence(db, iface, now):
    """An older point is a display hint only, never a replacement metric."""
    rows = db.execute("""SELECT sampled_at,data_source,valid,invalid_reason,in_rate_bps,out_rate_bps
        FROM metric_samples WHERE interface_id=? ORDER BY sampled_at DESC,metric_id DESC LIMIT 8""",
        (iface,)).fetchall()
    for i, row in enumerate(rows):
        if not fresh(dict(row), now):
            break
        age = (now - datetime.fromisoformat(row["sampled_at"].replace("Z", "+00:00"))).total_seconds()
        if age >= RATE_EXPIRE_S:
            break
        if row["valid"]:
            delayed = i > 0 or age > RATE_FRESH_S
            return {"flow": None if delayed else dict(row), "last_flow": dict(row) if delayed else None,
                    "flow_reason": rows[0]["invalid_reason"] or ("stale" if delayed else None)}
        # A reset, device restart or source change breaks continuity immediately.
        if row["invalid_reason"] not in ("sample_gap", "query_failed", "first_or_previous_invalid_sample"):
            break
    return {"flow": None, "last_flow": None, "flow_reason": "missing"}


def machine_topology(database, discoveries, now=None):
    alarms = AlarmSnapshot(database, now, discoveries)
    now = alarms.now
    interfaces = alarms.interfaces
    risks = database.rows("SELECT risk_id,device_id,rule_id,state,last_seen,data_source FROM risks WHERE state IN ('open','acknowledged')")
    # Indexed lookups only. Never replace an invalid latest interval with an older one.
    flows, uptime = {}, {}
    with database.connect(read_only=True) as db:
        for iface, info in interfaces.items():
            if info["data_source"] != "live":
                continue
            flows[iface] = _flow_evidence(db, iface, now)
            device = info["device_id"]
            ticks = db.execute("""SELECT sampled_at,data_source,sys_uptime_ticks,query_status
                FROM counter_samples WHERE interface_id=? ORDER BY sampled_at DESC,sample_id DESC LIMIT 1""",
                (iface,)).fetchone()
            if (ticks and fresh(dict(ticks),now) and ticks["query_status"]=="ok"
                    and str(ticks["sys_uptime_ticks"]).isdigit() and
                    ticks["sampled_at"]>uptime.get(device, ("",))[0]):
                uptime[device] = (ticks["sampled_at"], int(ticks["sys_uptime_ticks"])/100)
    machine_nodes, memberships = [], {}
    for spec in alarms.nodes:
        members = spec["member_ids"]
        device_id = spec["device_id"]
        ping = next(iter(alarms.pings[device_id]), None)
        inv = alarms.discoveries.get(device_id)
        events = [e for e in alarms.events if e["device_id"] in members]
        confirmed = [e for e in events if e["alarm_state"] == "confirmed"]
        live_risks = [r for r in risks if r["device_id"] in members and r["data_source"] == "live"]
        reachable = alarms.replied(device_id)
        snmp_ok = alarms.inventory_ok(device_id)
        if confirmed:
            down = any(e["type"] == "ping_unreachable" for e in confirmed)
            state = "critical" if down else "warning"
            reasons = list(dict.fromkeys(e["alarm_reason"] for e in confirmed))
        elif reachable or snmp_ok:
            state = "healthy"
            if reachable:
                reasons = ["管理地址近期有响应，当前无已核实的故障。"]
                if ping["loss_pct"] > 0:
                    reasons.append("本次测量存在部分丢包，保留为观察。")
            else:
                reasons = ["能读取近期地址表，未取得有效 ping 响应，需单独核对 ICMP。"]
        else:
            state = "unknown"
            reasons = ["最近 180 秒内缺少有效的在线证据，尚未核实持续不可达。"]
        if len(events) > len(confirmed):
            reasons.append(f"另有 {len(events)-len(confirmed)} 条观察记录，未计入故障告警。")
        node = {**spec, "kind": "machine", "agent_uptime_s": uptime.get(device_id,(None,None))[1], "health": status(state, reasons,
                sampled_at=ping.get("sampled_at") if ping else None,
                ping=ping, discovery=inv, events=events, risks=live_risks),
                "data_source": "live" if reachable or snmp_ok or confirmed else "none"}
        machine_nodes.append(node)
        if inv and inv["query_status"] == "ok":
            rows = alarms.addresses[device_id]
        else:
            rows = [{**a, "interface_id": f"{device_id}:{a['if_index']}" if a["if_index"] else None,
                     "network": str(ipaddress.ip_network(a["address"]+'/'+a["mask"], strict=False)),
                     "sampled_at": INVENTORY_AT, "data_source": "inventory"} for a in spec["addresses"]]
        for row in rows:
            net = ipaddress.ip_network(row["network"])
            if not course_network(net):
                continue
            iface = interfaces.get(row["interface_id"])
            related = [e for e in events if e["interface_id"] and e["interface_id"] == row["interface_id"]]
            link_state, why = "unknown", ["历史身份清单或过期/不完整采集，只保留子网关系，不表示当前链路健康"]
            if snmp_ok and fresh(row, now) and fresh(iface, now) and iface["query_status"] == "ok":
                if iface["admin_status"] == "up" and iface["oper_status"] == "up":
                    link_state, why = "healthy", ["对应接口管理开启、运行开启；仅证明接口与子网观测正常"]
                elif iface["admin_status"] == "up" and iface["oper_status"] == "down":
                    confirmed_reasons = [e["alarm_reason"] for e in related if e["alarm_state"] == "confirmed"]
                    if confirmed_reasons:
                        link_state, why = "critical", confirmed_reasons
                    else:
                        why = ["接口运行关闭，持续异常证据不足，暂列为待核实。"]
                else:
                    why = ["接口管理关闭或状态未知；不能认定为链路故障"]
            memberships.setdefault(str(net), []).append({"node_id": spec["node_id"],
                "interface_id": row["interface_id"], "address": row["address"], "mask": row["mask"],
                "sampled_at": row["sampled_at"], "data_source": row["data_source"], "interface": iface,
                **(flows[row["interface_id"]] if link_state == "healthy" and row["interface_id"] in flows
                   else {"flow": None, "last_flow": None, "flow_reason": "unavailable"}),
                "health": status(link_state, why, events=related)})
    links, buses = [], []
    priority = {"critical": 3, "warning": 2, "unknown": 1, "healthy": 0}
    for network, ends in sorted(memberships.items()):
        # One branch per machine/interface. Multiple interfaces on one machine
        # remain evidence on that branch, never become duplicate machine dots.
        unique_nodes = sorted({e["node_id"] for e in ends})
        if len(unique_nodes) == 2:
            state = max((e["health"]["state"] for e in ends), key=priority.get)
            links.append({"edge_id": network, "source": unique_nodes[0], "target": unique_nodes[1],
                          "network": network, "kind": "shared_subnet", "endpoints": ends,
                          "health": status(state, [f"{e['node_id']}：{r}" for e in ends for r in e['health']['reasons']]),
                          "physical_link_confirmed": False})
        else:
            bus_id = 'subnet:'+network
            buses.append({"bus_id": bus_id, "label": network, "members": unique_nodes})
            for node_id in unique_nodes:
                members = [e for e in ends if e["node_id"] == node_id]
                state = max((e["health"]["state"] for e in members), key=priority.get)
                links.append({"edge_id": network+':'+node_id, "source": node_id, "target": bus_id,
                              "network": network, "kind": "subnet_attachment", "endpoints": members,
                              "health": status(state, [r for e in members for r in e["health"]["reasons"]]),
                              "physical_link_confirmed": False})
    counts = {state: sum(n["health"]["state"] == state for n in machine_nodes) for state in COLORS}
    return {"nodes": machine_nodes, "edges": links, "buses": buses, "counts": counts,
            "generated_at": now.isoformat(), "freshness_seconds": FRESH_SECONDS,
            "rate_fresh_s": RATE_FRESH_S, "rate_expire_s": RATE_EXPIRE_S,
            "registered_address_count": len(alarms.devices), "machine_count": len(machine_nodes),
            "note": "圆点代表归并后的逻辑机器；线表示接口子网关系，不是已验证物理线缆。灰色表示缺少有效观测；红色表示观测到持续故障，不代表硬件损坏。"}
