"""Classify current alarms on read, without changing event history or acknowledgements."""
from __future__ import annotations

import ipaddress
from datetime import datetime, timezone

from app.core.db import Database, decode
from app.core.network_inventory import registered_nodes
from app.modules.discovery import LATEST_DISCOVERIES_SQL

FRESH_SECONDS = 180
COURSE_NETWORKS = tuple(ipaddress.ip_network(f"192.168.{n}.0/24") for n in range(4))


def fresh(row, now, field="sampled_at"):
    if not row or row.get("data_source") != "live":
        return False
    try:
        age = (now - datetime.fromisoformat(row[field].replace("Z", "+00:00"))).total_seconds()
        return 0 <= age <= FRESH_SECONDS
    except (KeyError, TypeError, ValueError, AttributeError):
        return False


def course_network(network):
    return any(network.subnet_of(net) for net in COURSE_NETWORKS)


def _down(row, now):
    return (fresh(row, now) and row["query_status"] == "ok"
            and row["admin_status"] == "up" and row["oper_status"] == "down")


def _streak(rows, event, valid):
    """Anchor the evidence window to the latest measurement, not page refresh.

    The caller independently requires a live event no older than 180s. A slow
    collection cycle needs a fourth corroborating measurement, never just a
    longer timeout for old events. No gaps, duplicates or skipped rows.
    """
    if len(rows) < 3 or rows[0]["sampled_at"] != event["last_seen"]:
        return 0
    times = []
    for row in rows[:4]:
        if row["data_source"] != "live" or row["query_status"] != "ok" or not valid(row):
            return 0
        try:
            stamp = datetime.fromisoformat(row["sampled_at"].replace("Z", "+00:00"))
            if stamp.tzinfo is None or (times and stamp >= times[-1]):
                return 0
        except (TypeError, ValueError, AttributeError):
            return 0
        times.append(stamp)
        span = (times[0] - stamp).total_seconds()
        if len(times) == 3 and span <= FRESH_SECONDS:
            return 3
        if len(times) == 4 and span <= 360 and all(
                (a - b).total_seconds() <= 150 for a, b in zip(times, times[1:])):
            return 4
    return 0


class AlarmSnapshot:
    """Use one SQLite read snapshot and only recent, indexed evidence for active events."""

    def __init__(self, database: Database, now=None, discoveries=None):
        self.now = now or datetime.now(timezone.utc)
        with database.connect(read_only=True) as db:
            if not db.in_transaction:
                db.execute("BEGIN")
            devices = [dict(r) for r in db.execute("SELECT * FROM devices ORDER BY device_id")]
            self.devices = {r["device_id"]: r for r in devices}
            self.nodes = registered_nodes(devices)
            self.by_member = {m: node for node in self.nodes for m in node["member_ids"]}
            self.interfaces = {r["interface_id"]: dict(r) for r in db.execute("SELECT * FROM interfaces")}
            if discoveries is None:
                discoveries = [dict(r) for r in db.execute(LATEST_DISCOVERIES_SQL)]
                for row in discoveries:
                    row["issues"] = decode(row["issues"], [])
            self.discoveries = {r["device_id"]: r for r in discoveries}
            self.addresses = {
                device_id: [dict(r) for r in db.execute(
                    "SELECT * FROM interface_addresses WHERE discovery_id=? AND device_id=?",
                    (inv["discovery_id"], device_id))]
                for device_id, inv in self.discoveries.items() if inv["query_status"] == "ok"
            }
            self.pings = {
                device_id: [dict(r) for r in db.execute(
                    """SELECT * FROM ping_samples WHERE device_id=?
                       ORDER BY sampled_at DESC,sample_id DESC LIMIT 4""", (device_id,))]
                for device_id in self.devices
            }
            # Do not load the full evidence_sample_ids arrays for long-lived events.
            self.events = [dict(r) for r in db.execute(
                """SELECT event_id,device_id,interface_id,type,state,last_seen,acknowledged_at,data_source
                   FROM events WHERE state='active' ORDER BY last_seen DESC,event_id DESC""")]
            for event in self.events:
                event["alarm_state"], event["alarm_reason"] = self._classify(db, event)
        self.by_id = {event["event_id"]: event for event in self.events}
        self.confirmed = [e for e in self.events if e["alarm_state"] == "confirmed"]

    def annotate(self, item):
        """Reads of a changed event cannot inherit an older alarm assessment."""
        active = self.by_id.get(item["event_id"])
        if item["state"] == "recovered":
            item.update(alarm_state="recovered", alarm_reason="后续观测已恢复，保留历史记录。")
        elif active and active["last_seen"] == item["last_seen"]:
            item.update(alarm_state=active["alarm_state"], alarm_reason=active["alarm_reason"])
        else:
            item.update(alarm_state="observation", alarm_reason="事件状态已变化，请刷新后核对。")

    def _valid_ping(self, sample, device_id):
        return (fresh(sample, self.now) and sample["query_status"] == "ok"
                and sample["target"] == self.devices[device_id]["address"]
                and isinstance(sample["loss_pct"], (int, float)) and 0 <= sample["loss_pct"] <= 100)

    def replied(self, device_id):
        rows = self.pings[device_id]
        return bool(rows and self._valid_ping(rows[0], device_id) and rows[0]["loss_pct"] < 100
                    and (rows[0]["packets_received"] is None or rows[0]["packets_received"] > 0))

    def inventory_ok(self, device_id):
        inv = self.discoveries.get(device_id)
        return fresh(inv, self.now) and inv["query_status"] == "ok"

    def _classify(self, db, event):
        if event["data_source"] != "live":
            return "observation", "非实时采集记录，不计入当前告警。"
        if not fresh(event, self.now, "last_seen"):
            return "observation", "最近 180 秒内缺少有效事件证据，状态待核实。"
        device = event["device_id"]
        if event["type"] == "ping_unreachable":
            node = self.by_member[device]
            if device != node["device_id"]:
                return "observation", "测试别名地址未响应，需结合主管理地址判断整机可达性。"
            pings = self.pings[device]
            count = _streak(pings, event, lambda p: (
                p["target"] == self.devices[device]["address"] and p["loss_pct"] == 100
                and (p["packets_sent"] or 0) > 0 and p["packets_received"] == 0))
            if not count:
                return "observation", "连续全丢包证据不足或采样间隔过长，等待复核。"
            for member in node["member_ids"]:
                inv = self.discoveries.get(member)
                if self.replied(member) or (fresh(inv, self.now) and inv["query_status"] in ("ok", "partial")):
                    return "observation", "该机器仍有地址响应或地址表返回，不能认定整机不可达。"
            if any(i["device_id"] in node["member_ids"] and fresh(i, self.now)
                   and i["query_status"] == "ok" for i in self.interfaces.values()):
                return "observation", "近期仍能读取机器接口状态，需核对 ICMP 路径和策略。"
            return "confirmed", f"管理地址连续 {count} 次有效探测均全丢包，且无近期在线证据。仅表示从 DEV 不可达。"
        if event["type"] != "interface_oper_down":
            return "observation", "暂无可核实的持续故障证据。"
        iid = event["interface_id"]
        iface = self.interfaces.get(iid)
        if not _down(iface, self.now) or iface["device_id"] != device:
            return "observation", "缺少当前接口管理开启、运行关闭的有效观测。"
        if not self.inventory_ok(device):
            return "observation", "缺少近期完整的地址表，无法核实接口用途。"
        # Names alone do not establish whether a bridge carries course traffic.
        if not any(r["interface_id"] == iid and fresh(r, self.now)
                   and course_network(ipaddress.ip_network(r["network"]))
                   for r in self.addresses.get(device, ())):
            return "observation", "当前地址表未显示该接口承载实验网段，保留为接口观察。"
        samples = [dict(r) for r in db.execute(
            """SELECT * FROM interface_status_samples WHERE interface_id=?
               ORDER BY sampled_at DESC,sample_id DESC LIMIT 4""", (iid,))]
        count = _streak(samples, event, lambda r: r["admin_status"] == "up" and r["oper_status"] == "down")
        if not count:
            return "observation", "连续接口异常证据不足或采样间隔过长，等待复核。"
        return "confirmed", f"该接口承载实验网段，连续 {count} 次有效观测均为管理开启、运行关闭。"
