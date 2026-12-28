"""Read-only, directional accounting. Link counters and endpoint flows never mix."""
from __future__ import annotations

from collections import Counter, defaultdict
from datetime import datetime
from functools import lru_cache
import csv
import ipaddress
from itertools import groupby
import os
from pathlib import Path
import re
import sqlite3
import stat
import threading
import time

from app.core.network_inventory import NODES, registered_nodes
from app.modules.alarm_status import course_network
from app.modules.analytics import ByteSum, epoch, stamp
from app.modules.flow_archive import archive_report
from app.modules.perf_accounting import MAX_GAP_S, UINT64_MAX, pair_traffic_report


MAPPING_TTL = 300
MAX_EXPORT_BYTES = 32 * 1024 * 1024
MAX_FLOW_ROWS = 200_000
MAX_LINK_WINDOWS = 4096
NOTES = {
    "inventory": "DEV 全网盘点中的 SNMP 应用字节。请求按本机已发送计，应答只计通过校验的报文。按每台设备完整采集时段入账，不含快速采样、协议头开销或其他业务。与接口统计有重叠，请勿相加。",
    "links": "仅统计两端地址归属明确的 /30 链路。按发送端出方向累计，对端入方向仅供核对，含转发和控制流量。",
    "flows": "仅汇总已接入的授权流记录。按登记身份归并源和目的，未识别的地址单列计数。覆盖范围以导出端为准。",
    "replay": "合成报文回放，使用独立演示节点。仅用于验证解析、去重与汇总流程，不代表实际网络用量。",
    "tests": "只统计完整落在窗口内的成功 iperf3 任务的接收字节。",
    "interfaces": "按接口统计有效区间。跨设备或多接口汇总可能重复计算同一传输。",
}


def _catalog(db, source):
    devices = [dict(r) for r in db.execute("SELECT * FROM devices ORDER BY device_id")
               if (r["data_source"] == "sample") == (source == "sample")]
    nodes = registered_nodes(devices)
    by_device = {member: n["node_id"] for n in nodes for member in n["member_ids"]}
    aliases = defaultdict(set)
    for node in nodes:
        for key in [node["node_id"], *node["member_ids"], node["address"],
                    *(a["address"] for a in node["addresses"])]:
            aliases[key].add(node["node_id"])
    return by_device, {key: next(iter(ids)) for key, ids in aliases.items() if len(ids) == 1}


@lru_cache(maxsize=512)
def _networks(network, address, mask):
    # Long windows contain thousands of copies of the same address table.
    # Cache the parsing only. Discovery time, source and status are checked per row.
    try:
        net = ipaddress.IPv4Network(network)
        addr = ipaddress.IPv4Address(address)
    except (ValueError, TypeError):
        return None, None
    if (not course_network(net) or addr not in net or str(net.netmask) != mask
            or (net.prefixlen <= 30 and addr in (net.network_address, net.broadcast_address))):
        return None, None
    # Even an address advertised with a different mask can conflict with a
    # /30 endpoint. It cannot establish a link or block unrelated addresses.
    link = ipaddress.IPv4Network((addr, 30), strict=False)
    return net, str(link) if addr not in (link.network_address, link.broadcast_address) else None


def _windows(db, by_device, start, end, source):
    """Sweep observed /30 membership across the window. Expire old assignments.

    A valid mapping begins at successful discovery, and ends at the first
    failed/changed discovery or a five-minute gap. Never project today's
    address list backwards. Keep only unambiguous ports and distinct peers.
    """
    changes = defaultdict(list)
    change_count = 0
    shared = set()
    origin, finish = epoch(start), epoch(end)
    for device, node in by_device.items():
        rows = db.execute("""
            SELECT d.discovery_id,d.sampled_at,d.query_status,
                   a.interface_id,a.address,a.mask,a.network,a.data_source AS addr_source,
                   a.sampled_at AS addr_time,a.if_index,i.if_index AS port_index
            FROM network_discoveries d
            LEFT JOIN interface_addresses a ON a.discovery_id=d.discovery_id AND a.device_id=d.device_id
            LEFT JOIN interfaces i ON i.interface_id=a.interface_id AND i.device_id=d.device_id
                                    AND i.data_source=d.data_source
            WHERE d.device_id=? AND d.data_source=? AND d.sampled_at>=? AND d.sampled_at<?
            ORDER BY d.sampled_at,d.discovery_id
        """, (device, source, stamp(origin - MAPPING_TTL), end))
        ports, last, shared_now = set(), None, set()

        def update(new_ports, when):
            nonlocal change_count
            if ports == new_ports:
                return
            change_count += len(ports ^ new_ports)
            # Bound memory even if a flapping, ambiguous port never forms a link.
            if change_count > MAX_LINK_WINDOWS * 8:
                raise TimeoutError("地址变化过多，请缩短时段。")
            for port in ports - new_ports:
                changes[port[0]].append((when, -1, port[1:]))
            for port in new_ports - ports:
                changes[port[0]].append((when, 1, port[1:]))

        for _, records in groupby(rows, lambda r: r["discovery_id"]):
            batch = list(records)
            head = batch[0]
            at = epoch(head["sampled_at"])
            if last is not None and min(at, last + MAPPING_TTL) > max(origin, last):
                shared.update(shared_now)
            if last is not None and at > last + MAPPING_TTL:
                update(set(), last + MAPPING_TTL)
                ports = set()
            candidates, shared_now = set(), set()
            if head["query_status"] in ("ok", "partial"):
                complete = head["query_status"] == "ok"
                counts = Counter(r["interface_id"] for r in batch)
                for row in batch:
                    iid = row["interface_id"]
                    if (not iid or row["addr_source"] != source or row["addr_time"] != head["sampled_at"]
                            or row["if_index"] != row["port_index"]):
                        continue
                    net, link = _networks(row["network"], row["address"], row["mask"])
                    if link:
                        # Preserve conflicting claims even on multi-address ports
                        # or partial discoveries, but never bill those counters.
                        eligible = complete and net.prefixlen == 30 and counts[iid] == 1
                        candidates.add((link, node, iid, row["address"], eligible))
                    if complete and net and net.prefixlen < 30:
                        shared_now.add(str(net))
            update(candidates, at)
            ports, last = candidates, at
        if last is not None:
            if last + MAPPING_TTL > origin:
                shared.update(shared_now)
            update(set(), min(finish, last + MAPPING_TTL))

    windows = []
    for network, events in sorted(changes.items()):
        active = set()
        previous = origin
        for when, batch in groupby(sorted(events, key=lambda item: item[0]), lambda item: item[0]):
            if when > previous and len(active) == 2 and all(eligible for *_, eligible in active):
                left, right = sorted(active)
                if left[0] != right[0] and left[2] != right[2]:
                    windows.append((network, left, right, stamp(previous), stamp(when)))
                    if len(windows) > MAX_LINK_WINDOWS:
                        raise TimeoutError("地址变化过多，请缩短时段。")
            for _, action, port in batch:
                if action == 1:
                    active.add(port)
                else:
                    active.discard(port)
            previous = max(origin, when)
    return windows, sorted(shared)


# Read bytes as integers, even when they exceed the exact range of a JS Number.
# SQLite length(TEXT) and GLOB stop at NUL, and GLOB may coerce BLOBs to text.
_TOTALS = """
    SELECT byte_sum(in_delta_bytes) AS rx, byte_sum(out_delta_bytes) AS tx,
           min(interval_start) AS first_at, max(sampled_at) AS last_at,
           count(*) AS samples, interval_coverage(interval_start,sampled_at) AS covered
    FROM (
        SELECT in_delta_bytes,out_delta_bytes,interval_start,sampled_at
        FROM metric_samples
        WHERE interface_id=? AND data_source=? AND sampled_at>? AND sampled_at<=?
          AND valid=1 AND coalesce(invalid_reason,'')='' AND interval_start>=? AND interval_start<sampled_at
          AND (strftime('%s',sampled_at) - strftime('%s',interval_start)) BETWEEN 1 AND ?
          AND typeof(in_delta_bytes)='text' AND typeof(out_delta_bytes)='text'
          AND instr(in_delta_bytes,char(0))=0 AND instr(out_delta_bytes,char(0))=0
          AND length(in_delta_bytes) BETWEEN 1 AND 20 AND length(out_delta_bytes) BETWEEN 1 AND 20
          AND (length(in_delta_bytes)<20 OR in_delta_bytes<=?)
          AND (length(out_delta_bytes)<20 OR out_delta_bytes<=?)
          AND in_delta_bytes NOT GLOB '*[^0-9]*' AND out_delta_bytes NOT GLOB '*[^0-9]*'
        ORDER BY sampled_at,metric_id
    )
"""


class _Coverage:
    """Reject overlap even when gaps elsewhere hide it in total coverage."""
    def __init__(self):
        self.last = None
        self.last_stamp = None
        self.seconds = 0
        self.invalid = False

    def step(self, begin, end):
        try:
            # Adjacent intervals share a timestamp already parsed and validated.
            a = self.last if begin == self.last_stamp else epoch(begin)
            b = epoch(end)
        except (ValueError, OverflowError, OSError):
            self.invalid = True
            return
        if a >= b or (self.last is not None and a < self.last):
            self.invalid = True
        self.seconds += b - a
        self.last = b
        self.last_stamp = end

    def finalize(self):
        return None if self.invalid else self.seconds


def _totals(db, interface, source, start, end):
    maximum = str(UINT64_MAX)
    result = db.execute(_TOTALS, (interface, source, start, end, start, MAX_GAP_S, maximum, maximum)).fetchone()
    if result["samples"] and result["covered"] is None:
        raise TimeoutError("计数区间重叠或时间异常，请先核对接口原始样本。")
    return result


def _links(db, by_device, start, end, source):
    windows, shared = _windows(db, by_device, start, end, source)
    directions = {}
    duration = epoch(end) - epoch(start)
    for net, left, right, begin, stop in windows:
        a = _totals(db, left[1], source, begin, stop)
        b = _totals(db, right[1], source, begin, stop)
        for src, dst, sent, received in ((left, right, a, b), (right, left, b, a)):
            row = directions.setdefault((net, src[:2], dst[:2]), dict(
                src=src[0], dst=dst[0], network=net, interface=src[1], peer_interface=dst[1],
                bytes=None, peer_bytes=None, samples=0, covered=0, peer_covered=0, mapped=0,
                comparable=True))
            row["mapped"] += epoch(stop) - epoch(begin)
            # Equal durations alone can hide a shifted sample or different gaps.
            if sent["samples"] or received["samples"]:
                row["comparable"] &= bool(
                    sent["samples"] and received["samples"]
                    and sent["first_at"] == received["first_at"]
                    and sent["last_at"] == received["last_at"]
                    and sent["covered"] == received["covered"] == epoch(sent["last_at"]) - epoch(sent["first_at"]))
            if sent["samples"]:
                row["samples"] += sent["samples"]
                row["covered"] += sent["covered"]
                row["bytes"] = str(int(row["bytes"] or 0) + int(sent["tx"]))
            if received["samples"]:
                row["peer_covered"] += received["covered"]
                row["peer_bytes"] = str(int(row["peer_bytes"] or 0) + int(received["rx"]))
    for item in directions.values():
        item["coverage_pct"] = round(100 * item["covered"] / duration, 2)
        complete = item["bytes"] is not None and item["peer_bytes"] is not None
        aligned = item.pop("comparable") and complete
        item["comparison"] = "aligned" if aligned else "unaligned" if complete else "missing"
        item["difference_bytes"] = str(int(item["bytes"]) - int(item["peer_bytes"])) if aligned else None
    return dict(items=list(directions.values()), shared_networks=shared)


def _inventory(db, start, end):
    # Timestamps have whole-second precision. Include only observations whose
    # last occupied second precedes the exclusive upper bound.
    totals = db.execute("""
        SELECT node, count(*) AS rounds, sum(requests) AS requests, sum(replies) AS replies,
               byte_sum(sent) AS sent, byte_sum(received) AS received,
               min(started_at) AS first_at, max(finished_at) AS last_at
        FROM inventory_traffic
        WHERE started_at>=? AND started_at<? AND finished_at<? AND finished_at>=started_at
        GROUP BY node ORDER BY node
    """, (start, end, end)).fetchall()
    recent = db.execute("""
        SELECT run_id,node,started_at,finished_at,requests,replies,sent,received
        FROM inventory_traffic
        WHERE started_at>=? AND started_at<? AND finished_at<? AND finished_at>=started_at
        ORDER BY started_at DESC,run_id DESC,node LIMIT 24
    """, (start, end, end))
    items = []
    for row in totals:
        detail = {k: row[k] for k in ("rounds", "first_at", "last_at")}
        items.append(dict(src="DEV", dst=row["node"], bytes=row["sent"], samples=row["requests"], **detail))
        items.append(dict(src=row["node"], dst="DEV", bytes=row["received"] if row["replies"] else None,
                          samples=row["replies"], **detail))
    return dict(items=items, inventory=dict(
        observations=sum(r["rounds"] for r in totals), requests=sum(r["requests"] for r in totals),
        replies=sum(r["replies"] for r in totals), recent=[dict(r) for r in recent]))


_VIRTUAL_PORT = re.compile(
    r"(?:lo|(?:in)?loopback|null|virbr|virtual[- ]?(?:template|access|ethernet)|tunnel|vlanif)\s*\d*(?:[./:]\d+)*",
    re.ASCII | re.IGNORECASE)


def _coverage_exclusion(db, iface, totals, start, end, source):
    """Only the device coverage denominator changes. Never discard bytes."""
    if totals["rx"] not in (None, "0") or totals["tx"] not in (None, "0"):
        return None
    name = iface["description"]
    if isinstance(name, str) and _VIRTUAL_PORT.fullmatch(name.strip()):
        return "idle_virtual"
    # A current inventory snapshot cannot establish historical status. Keep
    # unknown ports and admin-up / oper-down faults in the denominator.
    disabled = db.execute("""
        SELECT EXISTS (
            SELECT 1 FROM interface_status_samples
            WHERE interface_id=?1 AND data_source=?2 AND sampled_at>=?3 AND sampled_at<?4
        ) AND NOT EXISTS (
            SELECT 1 FROM interface_status_samples
            WHERE interface_id=?1 AND data_source=?2 AND sampled_at>=?3 AND sampled_at<?4
              AND (query_status!='ok' OR admin_status IS NOT 'down' OR oper_status IS NOT 'down')
        )
    """, (iface["interface_id"], source, start, end)).fetchone()[0]
    return "admin_down" if disabled else None


def _interfaces(db, by_device, start, end, source):
    duration = epoch(end) - epoch(start)
    rows = []
    # by_device contains only identities matched by registered_nodes. The
    # reviewed port list is a reporting scope, never a claim of current state.
    course_indices = {}
    if source == "live":
        for node in NODES:
            if by_device.get(node["device_id"]) != node["node_id"]:
                continue
            indices = sorted({a["if_index"] for a in node["addresses"] if a["if_index"]})
            if indices:
                course_indices[node["node_id"]] = indices
    for iface in db.execute("""SELECT interface_id, device_id, if_index, description FROM interfaces
                               WHERE data_source=? ORDER BY device_id, if_index""", (source,)):
        if iface["device_id"] not in by_device:
            continue
        totals = _totals(db, iface["interface_id"], source, start, end)
        seconds = totals["covered"] or 0
        device = by_device[iface["device_id"]]
        if device in course_indices:
            exclusion = None if iface["if_index"] in course_indices[device] else "not_mapped"
        else:
            exclusion = _coverage_exclusion(db, iface, totals, start, end, source)
        rows.append(dict(device=device, interface=iface["interface_id"], if_index=iface["if_index"],
                         description=iface["description"], inbound=totals["rx"], outbound=totals["tx"],
                         device_coverage_exclusion=exclusion,
                         samples=totals["samples"], covered=seconds, coverage_pct=round(100 * seconds / duration, 2)))
    return dict(items=rows, course_indices=course_indices)


_FLOW_TIME = re.compile(
    r"(\d{4}-\d\d-\d\d)[T ](\d\d:\d\d)(?::(\d\d)(?:\.(\d+))?)?"
    r"(?:Z|([+-](?:[01]\d|2[0-3]))(?::?([0-5]\d))?)", re.ASCII)


def _flow_time(value):
    # Keep arbitrary decimal fractions as digits, in sync with accounting.js.
    # Comparing (UTC second, digits) avoids truncating a flow into a window.
    if len(value) == 13 and value.isascii() and value.isdecimal():
        return int(value[:10]), value[10:].rstrip("0")
    match = _FLOW_TIME.fullmatch(value)
    if not match:
        raise ValueError("invalid flow timestamp or timezone")
    day, hm, second, digits, hours, minutes = match.groups()
    dt = datetime.fromisoformat(f"{day}T{hm}:{second or '00'}{hours or '+00'}:{minutes or '00'}")
    return int(dt.timestamp()), (digits or "").rstrip("0")


def _flows(path, aliases, start, end):
    """A local, operator-configured normalized export. No client-supplied paths."""
    if not path:
        return dict(items=[], configured=False, note="服务端尚未接入流记录。可使用本地 CSV，或查看相邻链路。")
    path = Path(path)
    if not path.is_absolute() or not stat.S_ISREG(path.lstat().st_mode):
        raise ValueError("invalid export")
    low, high = _flow_time(start), _flow_time(end)
    pairs, seen = {}, {}
    counts = dict(invalid=0, outside=0, unknown=0, duplicate=0, internal=0, used=0)

    # Check the opened file too, in case an exporter rotates it between stat and open.
    def open_export(name, flags):
        return os.open(name, flags | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0))

    with open(path, encoding="utf-8-sig", newline="", opener=open_export) as file:
        before = os.fstat(file.fileno())
        if not stat.S_ISREG(before.st_mode) or before.st_size > MAX_EXPORT_BYTES:
            raise ValueError("invalid export")
        reader = csv.reader(file, strict=True)
        header = [x.strip().lower() for x in next(reader, [])]
        fields = (("start", "flowstartmilliseconds"), ("end", "flowendmilliseconds"),
                  ("src", "sourceipv4address"), ("dst", "destinationipv4address"),
                  ("bytes", "octetdeltacount"))
        columns = []
        for choices in fields:
            indexes = [i for i, name in enumerate(header) if name in choices]
            if len(indexes) != 1:
                raise ValueError("missing or ambiguous export field")
            columns.append(indexes[0])
        if header.count("flow_id") > 1:
            raise ValueError("ambiguous flow identifier")
        id_index = header.index("flow_id") if "flow_id" in header else None
        for index, values in enumerate(reader, 1):
            if index > MAX_FLOW_ROWS:
                raise ValueError("export too large")
            if len(values) != len(header):
                counts["invalid"] += 1
                continue
            record = tuple(values[i].strip() for i in columns)
            t0, t1, src, dst, amount = record
            try:
                begin, finish = _flow_time(t0), _flow_time(t1)
                if (begin > finish or len(amount) > 24 or not amount.isascii() or not amount.isdecimal()
                        or not src or not dst):
                    raise ValueError
            except (ValueError, OverflowError, OSError):
                counts["invalid"] += 1
                continue
            # IDs must be consistent across the entire export, even if the
            # two conflicting rows would otherwise appear in different bills.
            duplicate = False
            if id_index is not None:
                identifier = values[id_index].strip()
                if not identifier or len(identifier) > 128:
                    counts["invalid"] += 1
                    continue
                duplicate = identifier in seen
                if seen.setdefault(identifier, record) != record:
                    raise ValueError("conflicting flow identifiers")
            if begin < low or finish > high or begin >= high:
                counts["outside"] += 1
                continue
            if duplicate:
                counts["duplicate"] += 1
                continue
            if src not in aliases or dst not in aliases:
                counts["unknown"] += 1
                continue
            key = aliases[src], aliases[dst]
            if key[0] == key[1]:
                counts["internal"] += 1
                continue
            row = pairs.setdefault(key, dict(src=key[0], dst=key[1], bytes="0", samples=0))
            row["bytes"] = str(int(row["bytes"]) + int(amount))
            row["samples"] += 1
            counts["used"] += 1
        after = os.fstat(file.fileno())
        if (before.st_size, before.st_mtime_ns) != (after.st_size, after.st_mtime_ns):
            raise ValueError("export changed while reading")
    return dict(items=list(pairs.values()), configured=True, counts=counts,
                has_ids=id_index is not None, exported_at=stamp(int(before.st_mtime)))


class Accounting:
    """Serialize bounded reports independently of the main application event loop."""
    def __init__(self, database, export=None, *, archive=None, replay=None):
        self.database = database
        self.export = export
        self.archive = archive
        self.replay = replay
        self.lock = threading.Lock()

    def read(self, start, end, source, kind):
        if (kind not in NOTES or source not in ("live", "sample")
                or not 0 < epoch(end) - epoch(start) <= 31 * 86400
                or (kind in ("flows", "inventory") and source != "live")
                or (kind == "replay" and source != "sample")):
            raise ValueError("请选择有效口径和来源，时段最长 31 天。")
        if not self.lock.acquire(timeout=5):
            raise TimeoutError("正在统计其他账期，请稍后重试。")
        try:
            with self.database.transaction(read_only=True) as db:
                deadline = time.monotonic() + 50
                db.set_progress_handler(lambda: time.monotonic() > deadline, 25000)
                db.create_aggregate("byte_sum", 1, ByteSum)
                db.create_aggregate("interval_coverage", 2, _Coverage)
                by_device, aliases = _catalog(db, source)
                if kind == "links":
                    detail = _links(db, by_device, start, end, source)
                elif kind == "inventory":
                    detail = _inventory(db, start, end)
                elif kind == "interfaces":
                    detail = _interfaces(db, by_device, start, end, source)
                elif kind == "tests":
                    # Keep completed transfers and endpoint aliases on the same snapshot.
                    report = pair_traffic_report(self.database, start, end)
            if kind == "replay":
                detail = archive_report(self.replay, source, aliases, start, end)
            elif kind == "flows" and self.archive is not None:
                # One observation boundary at a time. Never add an overlapping CSV
                # or silently substitute a different source if the archive fails.
                detail = archive_report(self.archive, source, aliases, start, end)
            elif kind == "flows":
                try:
                    detail = _flows(self.export, aliases, start, end)
                except (OSError, ValueError, csv.Error):
                    raise TimeoutError("流记录不可用，请核对导出文件、字段、大小和记录编号。") from None
            elif kind == "tests":
                # Multiple registered aliases may refer to the same logical node.
                pairs = {}
                for item in report["items"]:
                    src, dst = (by_device.get(item[k]) for k in ("client_device_id", "server_device_id"))
                    if item["data_source"] != source or not src or not dst or src == dst:
                        continue
                    row = pairs.setdefault((src, dst), dict(src=src, dst=dst, bytes="0", samples=0))
                    row["bytes"] = str(int(row["bytes"]) + int(item["received_bytes"]))
                    row["samples"] += item["task_count"]
                detail = dict(items=list(pairs.values()))
            return {"from": start, "to": end, "source": source, "kind": kind,
                    "network_total_available": False, "note": NOTES[kind], **detail}
        except sqlite3.OperationalError as exc:
            if "interrupted" in str(exc):
                raise TimeoutError("统计超时，请缩短账期。") from exc
            if "locked" in str(exc) or "busy" in str(exc):
                raise TimeoutError("采样库正在忙，请稍后再试。") from exc
            raise
        finally:
            self.lock.release()
