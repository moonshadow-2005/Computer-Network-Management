"""Machine-level view with explicit identity, freshness and interface evidence."""
from __future__ import annotations

import ipaddress
from datetime import datetime, timezone

from app.core.network_inventory import INVENTORY_AT, registered_nodes, router_capable

FRESH_SECONDS = 180
COLORS = {"healthy": "#15803d", "warning": "#b77905", "critical": "#dc2626", "unknown": "#64748b"}
LABELS = {"healthy": "正常", "warning": "告警", "critical": "故障", "unknown": "未知"}


def fresh(row, now):
    if not row or row.get("data_source") != "live":
        return False
    try:
        age = (now - datetime.fromisoformat(row["sampled_at"].replace("Z", "+00:00"))).total_seconds()
        return 0 <= age <= FRESH_SECONDS
    except (KeyError, TypeError, ValueError):
        return False


def status(state, reasons, **evidence):
    return {"state": state, "label": LABELS[state], "color": COLORS[state], "reasons": reasons, **evidence}


def machine_topology(database, discoveries, now=None):
    now = now or datetime.now(timezone.utc)
    devices = database.rows("SELECT * FROM devices ORDER BY device_id")
    specs = registered_nodes(devices)
    by_device = {d["device_id"]: d for d in devices}
    inventories = {d["device_id"]: d for d in discoveries}
    interfaces = {i["interface_id"]: i for i in database.rows("SELECT * FROM interfaces")}
    events = database.rows("SELECT event_id,device_id,interface_id,type,last_seen,data_source FROM events WHERE state='active'")
    risks = database.rows("SELECT risk_id,device_id,rule_id,state,last_seen,data_source FROM risks WHERE state IN ('open','acknowledged')")
    machine_nodes, memberships = [], {}
    for spec in specs:
        members = spec["member_ids"]
        device_id = spec["device_id"]
        canonical = by_device[device_id]
        recent = database.rows("SELECT * FROM ping_samples WHERE device_id=? ORDER BY sampled_at DESC,sample_id DESC LIMIT 3", (device_id,))
        ping = recent[0] if recent else None
        inv = inventories.get(device_id)
        live_events = [e for e in events if e["device_id"] in members and e["data_source"] == "live"]
        live_risks = [r for r in risks if r["device_id"] in members and r["data_source"] == "live"]
        valid_ping = fresh(ping, now) and ping["query_status"] == "ok" and ping["loss_pct"] is not None
        snmp_ok = fresh(inv, now) and inv["query_status"] == "ok"
        reasons = []
        confirmed_down = (len(recent) == 3 and all(fresh(p, now) and p["query_status"] == "ok" and
            p["loss_pct"] == 100 for p in recent) and any(e["type"] == "ping_unreachable" and
            e["device_id"] == device_id for e in live_events))
        # A responding SNMP agent is inconsistent with declaring the machine down.
        if confirmed_down and not snmp_ok:
            state = "critical"; reasons.append("管理地址连续 3 次有效探测全部丢包，且当前没有完整的在线地址观测；表示从 DEV 不可达，不等于硬件损坏")
        elif not valid_ping and not snmp_ok:
            state = "unknown"; reasons.append("缺少 180 秒内有效真实观测；未采集、查询失败、过期或时钟异常不能当作正常")
        else:
            state = "healthy"
            if valid_ping and ping["loss_pct"] > 0:
                state = "warning"; reasons.append("管理地址有丢包；单次异常或 SNMP 仍有响应，不能判定整机宕机")
            if not valid_ping:
                state = "warning"; reasons.append("地址表仍可读，但连通性观测缺失或无效")
            if router_capable(canonical) and not snmp_ok:
                state = "warning"; reasons.append("连通性仍有观测，SNMP 地址表缺失、不完整或过期")
            if live_events:
                state = "warning"; reasons.append(f"有 {len(live_events)} 条未恢复故障事件；接口事件不等于整机故障")
            if live_risks:
                state = "warning"; reasons.append(f"有 {len(live_risks)} 条未解除安全风险（含已确认）")
            if not reasons:
                reasons.append("最近连通性及所需地址观测有效，未发现未恢复故障或未解除风险")
        node = {**spec, "kind": "machine", "health": status(state, reasons,
                sampled_at=ping.get("sampled_at") if ping else None,
                ping=ping, discovery=inv, events=live_events, risks=live_risks),
                "data_source": "live" if valid_ping or snmp_ok else "none"}
        machine_nodes.append(node)
        if inv and inv["query_status"] == "ok":
            rows = database.rows("SELECT * FROM interface_addresses WHERE discovery_id=?", (inv["discovery_id"],))
        else:
            rows = [{**a, "interface_id": f"{device_id}:{a['if_index']}" if a["if_index"] else None,
                     "network": str(ipaddress.ip_network(a["address"]+'/'+a["mask"], strict=False)),
                     "sampled_at": INVENTORY_AT, "data_source": "inventory"} for a in spec["addresses"]]
        for row in rows:
            net = ipaddress.ip_network(row["network"])
            if not any(net.subnet_of(ipaddress.ip_network(f"192.168.{n}.0/24")) for n in range(4)):
                continue
            iface = interfaces.get(row["interface_id"])
            related = [e for e in live_events if e["interface_id"] == row["interface_id"]]
            link_state, why = "unknown", ["历史身份清单或过期/不完整采集，只保留子网关系，不表示当前链路健康"]
            if snmp_ok and fresh(row, now) and fresh(iface, now) and iface["query_status"] == "ok":
                if iface["admin_status"] == "up" and iface["oper_status"] == "up":
                    link_state, why = "healthy", ["对应接口管理开启、运行开启；仅证明接口与子网观测正常"]
                elif iface["admin_status"] == "up" and iface["oper_status"] == "down":
                    samples = database.rows("SELECT * FROM interface_status_samples WHERE interface_id=? ORDER BY sampled_at DESC,sample_id DESC LIMIT 3", (row["interface_id"],))
                    failed = len(samples) == 3 and all(fresh(x, now) and x["query_status"] == "ok" and
                        x["admin_status"] == "up" and x["oper_status"] == "down" for x in samples)
                    link_state = "critical" if related and failed else "warning"
                    why = ["对应接口连续 3 次有效观测为运行关闭，已有活跃接口故障" if link_state == "critical" else "接口运行关闭，尚未达到持续故障确认条件"]
                else:
                    why = ["接口管理关闭或状态未知；不能认定为链路故障"]
            memberships.setdefault(str(net), []).append({"node_id": spec["node_id"],
                "interface_id": row["interface_id"], "address": row["address"], "mask": row["mask"],
                "sampled_at": row["sampled_at"], "data_source": row["data_source"], "interface": iface,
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
            "registered_address_count": len(devices), "machine_count": len(machine_nodes),
            "note": "圆点代表归并后的逻辑机器；线表示接口子网关系，不是已验证物理线缆。灰色表示缺少有效观测；红色表示观测到持续故障，不代表硬件损坏。"}
