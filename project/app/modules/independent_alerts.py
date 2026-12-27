"""Evaluate existing observations only. No active probes or device writes.

Independent alerts share the risk timeline and acknowledgement API. Current
reachability and topology colours remain the responsibility of AlarmSnapshot.
"""
from __future__ import annotations

from collections import defaultdict
from datetime import datetime
import ipaddress
import math

from app.core.db import Database, decode, encode, utc_now
from app.core.network_inventory import registered_nodes
from app.modules.alarm_status import FRESH_SECONDS, course_network
from app.modules.security import _policy_risk

REQUIRED_MARKER = "[NMS:REQUIRED]"
LATENCY_MS = 100
JITTER_MS = 50
CONSECUTIVE = 3
RECOVERY = 2


def _seconds(at: str) -> float:
    instant = datetime.fromisoformat(at.replace("Z", "+00:00"))
    if instant.tzinfo is None:
        raise ValueError("observation time must carry a timezone")
    return instant.timestamp()


def _recent(at, previous):
    return bool(previous) and 0 < _seconds(at) - _seconds(previous) <= FRESH_SECONDS


def _load(db, key):
    row = db.execute("SELECT value FROM metadata WHERE key=?", (key,)).fetchone()
    return decode(row[0]) if row else {}


def _save(db, key, record):
    db.execute("""INSERT INTO metadata(key,value) VALUES (?,?)
        ON CONFLICT(key) DO UPDATE SET value=excluded.value""", (key, encode(record)))


def _publish(db, device, rule, at, present, source, summary, recommendation, evidence, *, actor="system"):
    """Do not overwrite the opening evidence on recovery or revive older history."""
    previous = db.execute("""SELECT risk_id,state,last_seen,evidence FROM risks
        WHERE device_id=? AND rule_id=? AND data_source=? ORDER BY risk_id DESC LIMIT 1""",
        (device, rule, source)).fetchone()
    if previous and _seconds(at) < _seconds(previous["last_seen"]):
        return None
    active = previous and previous["state"] != "resolved"
    if not present and not active:
        return None
    details = {"summary": summary, "recommendation": recommendation, "observed_at": at, **evidence}
    if active:
        old = decode(previous["evidence"])
        if present:
            details["trigger"] = old.get("trigger", old)
        else:
            details = {**old, "trigger": old.get("trigger", old), "summary": summary,
                       "resolution": summary, "recovery": evidence, "observed_at": at,
                       "recommendation": recommendation}
    return _policy_risk(db, device, rule, at, present, details, source, actor=actor, note=summary)


def check_service(db, baseline, check_id, observed_at, state, source, actor):
    """A positive refusal is evidence of closure. Timeouts are never closure."""
    if state not in {"closed", "open"}:
        return None
    required = baseline["allowed"] and baseline["note"].split(maxsplit=1)[:1] == [REQUIRED_MARKER]
    if not required and state != "open":
        return None
    port, device = baseline["port"], baseline["device_id"]
    down = state == "closed"
    return _publish(
        db, device, f"critical_service_closed_tcp_{port}", observed_at, down, source,
        f"关键服务 TCP/{port} 明确拒绝连接。" if down else f"TCP/{port} 已重新接受连接。",
        "核对监听进程和访问策略，服务恢复后重新检查。" if down else "应用层功能仍需另行核实。",
        {"port": port, "check_id": check_id, "observed_state": state, "required": bool(required)}, actor=actor)


def check_latency(database: Database, device: str, sample_id: int, source="live"):
    """Compare successive mean RTTs. Never bridge a missing or invalid reply."""
    with database.connect() as db:
        rows = db.execute("""SELECT * FROM ping_samples WHERE device_id=? AND data_source=?
            ORDER BY sampled_at DESC,sample_id DESC LIMIT ?""", (device, source, CONSECUTIVE + 1)).fetchall()
        if not rows or rows[0]["sample_id"] != sample_id:
            return
        target = db.execute("SELECT address FROM devices WHERE device_id=?", (device,)).fetchone()[0]
        values = []
        for row in rows:
            rtt, sent, received = row["rtt_ms"], row["packets_sent"], row["packets_received"]
            if (row["query_status"] != "ok" or row["target"] != target or
                    not sent or not received or not 0 < received <= sent or
                    row["loss_pct"] is None or not 0 <= row["loss_pct"] < 100 or
                    rtt is None or not math.isfinite(rtt) or rtt < 0 or
                    (values and not _recent(rows[len(values) - 1]["sampled_at"], row["sampled_at"]))):
                break
            values.append(rtt)
        swings = [abs(x - y) for x, y in zip(values, values[1:])]
        for rule, label, numbers, threshold, extra in (
            ("sustained_latency", "平均往返时延", values, LATENCY_MS, 0),
            ("sustained_jitter", "相邻轮平均时延变化", swings, JITTER_MS, 1),
        ):
            high = len(numbers) >= CONSECUTIVE and min(numbers[:CONSECUTIVE]) >= threshold
            low = len(numbers) >= RECOVERY and max(numbers[:RECOVERY]) < threshold
            if high or low:
                count = CONSECUTIVE if high else RECOVERY
                used = rows[:count + extra][::-1]
                _publish(db, device, rule, rows[0]["sampled_at"], high, source,
                         f"{label}连续 {count} 次{'达到或超过' if high else '低于'} {threshold} ms。",
                         "对照同时段接口速率、端口状态和任务记录，核实路径拥塞或测量噪声。",
                         {"sample_ids": [r["sample_id"] for r in used], "threshold_ms": threshold,
                          "rtt_ms": values[:count + extra][::-1], "values_ms": numbers[:count][::-1]})


def check_snmp(database: Database, device: str, at: str, status: str, ticks=None, source="live"):
    """One observation per normal sysUpTime GET, independent of table walks."""
    key = f"alerts.snmp.{source}.{device}"
    with database.connect() as db:
        state = _load(db, key)
        last = state.get("at")
        if last and _seconds(at) <= _seconds(last):
            return
        if not _recent(at, last):
            state = {}
        state["at"] = at
        valid = status == "ok" and type(ticks) is int and 0 <= ticks < 2 ** 32
        failures = state.get("timeouts", []) if status == "timeout" else []
        if status == "timeout":
            failures = (failures + [at])[-CONSECUTIVE:]
        state["timeouts"] = failures
        if len(failures) == CONSECUTIVE or valid:
            _publish(db, device, "snmp_unreachable", at, not valid, source,
                     "SNMP 运行时间查询连续 3 次超时。" if not valid else "已收到有效的 SNMP 运行时间响应。",
                     "核对管理路径、代理进程与授权范围。该记录不能证明整机断电。",
                     {"timeout_times": failures, "query": "sysUpTime"})
        if valid:
            previous = state.get("ticks") if _recent(at, state.get("ticks_at")) else None
            if previous is not None and ticks < previous:
                # A 32-bit TimeTicks wrap close to elapsed wall time is not a reset.
                elapsed = _seconds(at) - _seconds(state["ticks_at"])
                wrap = (2 ** 32 - previous + ticks) / 100
                if abs(wrap - elapsed) > max(5, elapsed * 0.1):
                    _publish(db, device, "snmp_uptime_reset", at, True, source,
                             "SNMP 运行时间回退，设备或管理代理可能重启。",
                             "结合设备启动日志和维护记录核实。仅凭代理计时不能认定整机重启。",
                             {"previous_ticks": previous, "ticks": ticks, "previous_at": state["ticks_at"]})
                state["rising"] = 0
            elif previous is not None and ticks > previous:
                state["rising"] = min(RECOVERY, state.get("rising", 0) + 1)
                if state["rising"] == RECOVERY:
                    _publish(db, device, "snmp_uptime_reset", at, False, source,
                             "代理运行时间已连续两次递增。", "请保留维护记录以供复盘。",
                             {"ticks": ticks, "previous_ticks": previous})
            else:
                state["rising"] = 0
            state.update(ticks=ticks, ticks_at=at)
        else:
            state["rising"] = 0
        _save(db, key, state)


def _route_table(device, routes):
    if not routes:
        return None
    table = {}
    for row in routes:
        try:
            network = ipaddress.IPv4Network((row["destination"], row["mask"]))
            hop = str(ipaddress.IPv4Address(row["next_hop"]))
            iid = row["interface_id"]
            if (str(network) in table or not iid or not iid.startswith(device + ":")
                    or not iid[len(device) + 1:].isdecimal()):
                return None
        except (KeyError, TypeError, ValueError, AttributeError):
            return None
        table[str(network)] = [hop, iid]
    return table


def check_routes(db, device, at, routes, source="live"):
    """Two matching complete reads confirm a change from the last stable table."""
    key = f"alerts.routes.{source}.{device}"
    state = _load(db, key)
    previous = state.get("at")
    if previous and _seconds(at) <= _seconds(previous):
        return
    table = _route_table(device, routes)
    candidate = state.pop("candidate", None)
    state["at"] = at
    if table:
        original = state.setdefault("baseline", table)
        if table == original:
            state["baseline_at"] = at
            _publish(db, device, "route_change", at, False, source,
                     "完整路由表已恢复到变化前的配置。", "核对路由实际转发效果。", {"route_count": len(table)})
        else:
            state["candidate"] = table
            if candidate == table and _recent(at, previous):
                added, removed = table.keys() - original.keys(), original.keys() - table.keys()
                changed = sorted(k for k in table.keys() & original.keys() if table[k] != original[k])
                affected = sorted(added | removed) + changed
                _publish(db, device, "route_change", at, True, source,
                         f"两次完整路由表均有变化，新增 {len(added)}、缺失 {len(removed)}、修改 {len(changed)} 条。",
                         "比较变化前后配置快照和维护计划，重点检查关键网段、下一跳与出接口。",
                         {"baseline_at": state["baseline_at"], "confirmed_at": [previous, at],
                          "change_count": len(affected),
                          "changes": [{"prefix": prefix, "before": original.get(prefix), "after": table.get(prefix)}
                                      for prefix in affected[:12]]})
    _save(db, key, state)


def _addresses(db, inventory):
    """Exclude incomplete, unbound, non-course or ambiguous address data."""
    if inventory["query_status"] != "ok":
        return None
    addresses = set()
    rows = db.execute("""SELECT a.address,a.mask,a.network,a.sampled_at,a.data_source,
            a.if_index,i.if_index AS current_index FROM interface_addresses a
            LEFT JOIN interfaces i ON i.interface_id=a.interface_id AND i.device_id=a.device_id
            WHERE a.discovery_id=? AND a.device_id=?""", (inventory["discovery_id"], inventory["device_id"]))
    found = False
    for row in rows:
        found = True
        if (row["if_index"] != row["current_index"] or row["sampled_at"] != inventory["sampled_at"]
                or row["data_source"] != inventory["data_source"]):
            return None
        try:
            addr = ipaddress.IPv4Address(row["address"])
            network = ipaddress.IPv4Network(row["network"])
        except (TypeError, ValueError):
            return None
        if str(network.netmask) != row["mask"] or addr not in network:
            return None
        if course_network(network) and addr not in (network.network_address, network.broadcast_address):
            addresses.add(str(addr))
    return addresses if found else None


def check_address_conflicts(database: Database, now=None, source="live"):
    """Run once after all workers join. No new queries are sent to devices."""
    now = now or utc_now()
    with database.connect() as db:
        nodes = registered_nodes([dict(r) for r in db.execute("SELECT * FROM devices ORDER BY device_id")])
        latest = {}
        seen = defaultdict(set)
        persistent = defaultdict(set)
        for node in nodes:
            device = node["device_id"]  # A test alias is not an independent owner.
            rows = db.execute("""SELECT * FROM network_discoveries WHERE device_id=? AND data_source=?
                ORDER BY sampled_at DESC,discovery_id DESC LIMIT 2""", (device, source)).fetchall()
            if not rows or not 0 <= _seconds(now) - _seconds(rows[0]["sampled_at"]) <= FRESH_SECONDS:
                continue
            current = _addresses(db, rows[0])
            if current is None:
                continue
            latest[device] = rows
            for ip in current:
                seen[ip].add(device)
            if len(rows) == 2 and _recent(rows[0]["sampled_at"], rows[1]["sampled_at"]):
                for ip in current & (_addresses(db, rows[1]) or set()):
                    persistent[ip].add(device)
        opened = {r["rule_id"].removeprefix("ip_address_conflict_"): r for r in db.execute(
            """SELECT * FROM risks WHERE data_source=? AND rule_id GLOB 'ip_address_conflict_*'
                AND state IN ('open','acknowledged')""", (source,))}
        for ip in sorted(persistent.keys() | opened.keys()):
            prior = opened.get(ip)
            owners = sorted(persistent[ip])
            existing = decode(prior["evidence"])["devices"] if prior else []
            if len(owners) >= 2:
                # Do not re-date the same observations or mix non-overlapping ownership.
                if max(_seconds(latest[d][1]["sampled_at"]) for d in owners) > min(
                        _seconds(latest[d][0]["sampled_at"]) for d in owners):
                    continue
                detail = f"{len(owners)} 台不同逻辑设备连续两次登记相同地址 {ip}，需核实地址冲突。"
                active = True
            elif prior and len(seen[ip]) < 2 and all(
                    d in latest and _seconds(latest[d][0]["sampled_at"]) > _seconds(prior["last_seen"]) for d in existing):
                owners = existing
                detail = f"原关联设备的完整地址表已不再重复登记 {ip}。"
                active = False
            else:
                continue
            at = max((latest[d][0]["sampled_at"] for d in owners), key=_seconds)
            if prior and _seconds(prior["last_seen"]) >= _seconds(at):
                continue
            _publish(db, prior["device_id"] if prior else owners[0], "ip_address_conflict_" + ip,
                     at, active, source, detail,
                     "核对所属接口、共享虚拟地址和高可用配置，地址表重复不能证明二层冲突。",
                     {"address": ip, "devices": owners,
                      "discovery_ids": {d: [r["discovery_id"] for r in latest[d][:2 if active else 1]]
                                        for d in owners}})
