"""Bounded offline NetFlow/IPFIX decoding. No sockets, payload capture or raw exports in SQLite."""
from __future__ import annotations

from contextlib import closing
from dataclasses import dataclass
from datetime import datetime, timezone
from hashlib import sha256
from ipaddress import ip_address
from pathlib import Path
import re
import sqlite3
import stat
import struct
import time

from app.core.network_inventory import NODES
from app.modules.analytics import epoch, stamp

MAX_BYTES = 32 * 1024 * 1024
MAX_RECORDS = 200_000
MAX_SPAN_MS = 31 * 86_400_000
FORMATS = {5: "NetFlow v5", 9: "NetFlow v9", 10: "IPFIX"}
TRANSPORT = {1: "ICMP", 6: "TCP", 17: "UDP", 58: "ICMPv6"}
# Documentation prefixes, exclusively for the synthetic replay.
DEMO_NODES = {f"192.0.2.{i}": f"S{i}" for i in range(1, 4)}
DEMO_NODES.update({f"2001:db8::{i}": f"S{i}" for i in range(1, 4)})
APP_ID = 0x4E4D5346  # NMSF
MASK = 0xFFFFFFFF


def require(condition, message="报文格式或长度无效"):
    if not condition:
        raise ValueError(message)


@dataclass(frozen=True)
class Flow:
    version: int
    domain: int
    identity: bytes
    signature: bytes
    start: int
    end: int
    src: str
    dst: str
    octets: int
    protocol: int


def _relative(export_ms, uptime, first, last):
    # sysUpTime wraps every 2**32 ms. Bound the accepted age to avoid
    # mistaking a future timestamp for an observation before a rollover.
    age = (uptime - first) & MASK
    recent = (uptime - last) & MASK
    require(recent <= age <= MAX_SPAN_MS, "设备运行时间与流记录时间不符")
    return export_ms - age, export_ms - recent


def _flow(version, domain, exported, sequence, index, raw, start, end, src, dst, amount, protocol,
          *, reverse=False):
    require(0 <= start <= end < exported + 1000 and end - start <= MAX_SPAN_MS, "流时间无效")
    # v5/v10 count data records, v9 counts packets. Include the export time
    # to distinguish reboots and normal sequence wraps. Never store addresses.
    # Both directions of an IPFIX Biflow share one sequence number. Preserve
    # existing forward identities so older archives can be re-imported.
    position = index if version == 9 else int(reverse)
    serial = sequence if version == 9 else (sequence + index) & MASK
    uid = struct.pack("!BIQII", version, domain, exported, serial, position)
    return Flow(version, domain, sha256(uid).digest(), sha256(raw).digest(), start, end,
                str(ip_address(src)), str(ip_address(dst)), amount, protocol)


def _v5(packet):
    require(len(packet) >= 24)
    _, count, uptime, seconds, nanos, seq, engine, sampling = struct.unpack_from("!HHIIIIHH", packet)
    require(1 <= count <= 30 and len(packet) == 24 + count * 48 and nanos < 1_000_000_000)
    require(not sampling, "不接受启用采样的 NetFlow v5 导出")
    exported = seconds * 1000 + nanos // 1_000_000
    for i in range(count):
        raw = packet[24 + i * 48:24 + (i + 1) * 48]
        amount, first, last = struct.unpack_from("!III", raw, 20)
        start, end = _relative(exported, uptime, first, last)
        yield _flow(5, engine, exported, seq, i, raw, start, end,
                    raw[:4], raw[4:8], amount, raw[38])


# Mandatory fixed-width fields and supported time representations.
LENGTHS = {1: range(1, 9), 4: (1,), 8: (4,), 12: (4,), 21: (4,), 22: (4,),
           27: (16,), 28: (16,), 150: (4,), 151: (4,), 152: (8,), 153: (8,), 160: (8,)}
SAMPLING = {34, 35, 48, 49, 50, *range(302, 312)}
REVERSE_PEN = 29305  # RFC 5103, section 6.1
TIME_FIELDS = {150, 151, 152, 153, 21, 22}
REVERSE_LENGTHS = {code: LENGTHS[code] for code in TIME_FIELDS | {1}}
REVERSE_LENGTHS[2] = range(1, 9)  # optional packetDeltaCount


def _check_times(fields, has_reference):
    times = fields.keys() & TIME_FIELDS
    require(times in ({150, 151}, {152, 153}, {21, 22}), "时间字段不完整或存在歧义")
    require(21 not in fields or has_reference, "IPFIX 相对时间缺少设备启动时间")


@dataclass
class _Template:
    fields: dict[int, slice]
    reverse: dict[int, slice]
    width: int
    layout: bytes
    first: int
    latest: int

    def observe(self, exported):
        require(exported >= self.first, "IPFIX 导出时间早于当前模板的生效时间")
        self.latest = max(self.latest, exported)


def _templates(version, body, exported):
    offset = 0
    while offset < len(body):
        start = offset
        require(len(body) - offset >= 4)
        tid, count = struct.unpack_from("!HH", body, offset)
        offset += 4
        require(tid >= 256 and count <= 128, "模板编号或字段数量不受支持")
        if count == 0 and version == 10:
            yield tid, None  # single-template withdrawal
            continue
        require(count > 0)
        fields, reverse, width = {}, {}, 0
        for _ in range(count):
            require(len(body) - offset >= 4)
            field, size = struct.unpack_from("!HH", body, offset)
            offset += 4
            require(0 < size < 65535 and width + size <= 16384, "仅接受固定长度模板")
            if version == 10 and field & 0x8000:
                require(len(body) - offset >= 4)
                pen = struct.unpack_from("!I", body, offset)[0]
                offset += 4
                if pen == REVERSE_PEN:
                    code = field & 0x7FFF
                    require(code not in reverse and size in REVERSE_LENGTHS.get(code, ()),
                            "反向字段重复、长度无效或不受支持")
                    reverse[code] = slice(width, width + size)
            elif field in LENGTHS:
                require(field not in fields and size in LENGTHS[field], "关键字段重复或长度无效")
                fields[field] = slice(width, width + size)
            else:
                require(field and field not in SAMPLING, "不支持未定义或采样字段")
            width += size
        addresses = fields.keys() & {8, 12, 27, 28}
        require(addresses in ({8, 12}, {27, 28}) and 1 in fields, "模板缺少唯一的端点或字节增量")
        _check_times(fields, version == 9 or 160 in fields)
        if reverse:
            require(1 in reverse, "双向模板缺少反向字节增量")
            if reverse.keys() & TIME_FIELDS:
                _check_times(reverse, 160 in fields)
        yield tid, _Template(fields, reverse, width, body[start:offset], exported, exported)


def _times(raw, fields, exported, uptime, init):
    def value(code):
        return int.from_bytes(raw[fields[code]], "big")

    if 152 in fields:
        return value(152), value(153)
    if 150 in fields:
        return value(150) * 1000, value(151) * 1000
    if uptime is not None:
        return _relative(exported, uptime, value(22), value(21))
    # IPFIX export time is in whole seconds. Both boot and flow timestamps
    # may be later within the export second.
    reference = exported + 999
    require(init <= reference, "设备启动时间无效")
    start, end = _relative(reference, reference - init, value(22), value(21))
    require(start >= init, "流时间早于设备启动时间")
    return start, end


def _directions(raw, fields, reverse, exported, uptime):
    src, dst = (8, 12) if 8 in fields else (27, 28)
    a, b = raw[fields[src]], raw[fields[dst]]
    protocol = raw[fields[4].start] if 4 in fields else -1
    init = int.from_bytes(raw[fields[160]], "big") if 160 in fields else None
    start, end = _times(raw, fields, exported, uptime, init)
    yield start, end, a, b, int.from_bytes(raw[fields[1]], "big"), protocol
    if reverse:
        amount = int.from_bytes(raw[reverse[1]], "big")
        if 2 in reverse:
            require(bool(amount) == any(raw[reverse[2]]), "反向包数与字节数不符")
        if reverse.keys() & TIME_FIELDS:
            start, end = _times(raw, reverse, exported, uptime, init)
        elif not amount:
            # A counters-only template can also describe a uniflow (RFC 5103 §4).
            return
        yield start, end, b, a, amount, protocol


class Decoder:
    """One in-order, single-exporter import batch. Never reuse templates across batches."""
    def __init__(self):
        self.templates = {}
        self.withdrawn = {}

    def _update(self, key, template, exported):
        # v9 replaces templates in order. For IPFIX the offline batch has no
        # transport/session metadata from which to infer template expiration.
        if key[0] == 10:
            old = self.templates.get(key)
            if old and template:
                require(old.layout == template.layout, "IPFIX 同编号模板变更前须先撤回原模板")
                old.observe(exported)  # A refresh preserves the initial definition time.
                return
            latest = old.latest if old else self.withdrawn.get(key, 0)
            require(exported >= latest, "IPFIX 模板撤回或重新定义的时间顺序有误")
        if template is None:
            self.templates.pop(key, None)
            self.withdrawn[key] = exported
        else:
            self.withdrawn.pop(key, None)
            self.templates[key] = template
        require(len(self.templates) + len(self.withdrawn) <= 1024, "模板数量超限")

    def packet(self, packet):
        require(2 <= len(packet) <= 65535)
        version = struct.unpack_from("!H", packet)[0]
        if version == 5:
            yield from _v5(packet)
            return
        require(version in (9, 10), "只支持 NetFlow v5、v9 和 IPFIX 导出报文")
        offset = 20 if version == 9 else 16
        require(len(packet) >= offset + 4)
        if version == 9:
            _, count, uptime, seconds, seq, domain = struct.unpack_from("!HHIIII", packet)
        else:
            _, size, seconds, seq, domain = struct.unpack_from("!HHIII", packet)
            require(size == len(packet))
            uptime = None
        exported = seconds * 1000
        templates = index = 0
        while offset < len(packet):
            require(len(packet) - offset >= 4)
            sid, length = struct.unpack_from("!HH", packet, offset)
            require(4 < length <= len(packet) - offset)
            body = packet[offset + 4:offset + length]
            offset += length
            if sid == (0 if version == 9 else 2):
                for tid, template in _templates(version, body, exported):
                    templates += 1
                    self._update((version, domain, tid), template, exported)
                continue
            require(sid >= 256, "当前仅支持普通模板与数据集，请先剔除选项集")
            template = self.templates.get((version, domain, sid))
            require(template is not None, "未找到同版本、同观察域的有效模板")
            if version == 10:
                template.observe(exported)
            fields, reverse, width = template.fields, template.reverse, template.width
            records, pad = divmod(len(body), width)
            require(records and (version == 10 or pad <= 3) and not any(body[records * width:]), "数据集截断或填充异常")
            for i in range(records):
                raw = body[i * width:(i + 1) * width]
                for direction, data in enumerate(_directions(raw, fields, reverse, exported, uptime)):
                    yield _flow(version, domain, exported, seq, index, raw, *data, reverse=bool(direction))
                index += 1
        require(version != 9 or count == templates + index, "NetFlow v9 记录数与报文头不符")


def demo_packets():
    """Small fabricated datagrams, never emitted on the network."""
    now = int(datetime(2026, 10, 13, 9, 0, 12, tzinfo=timezone.utc).timestamp())
    a, b, c = (ip_address(f"192.0.2.{i}").packed for i in (1, 2, 3))
    v5 = struct.pack("!HHIIIIHH", 5, 1, 50_000, now, 0, 300, 0, 0)
    v5 += struct.pack("!4s4s8xIIII6xB9x", a, b, 100, 125_000, 40_000, 42_000, 6)
    yield v5
    yield v5  # exact retransmission
    for version, src, dst, amount, proto in [(9, b, a, 75_000, 17), (10, a, c, 300_000, 6)]:
        fields = [(8, 4), (12, 4), (1, 8), (4, 1)]
        if version == 9:
            fields += [(22, 4), (21, 4)]
            times = struct.pack("!II", 43_000, 45_000)
        else:
            fields += [(152, 8), (153, 8)]
            times = struct.pack("!QQ", now * 1000 - 3000, now * 1000 - 500)
        template = struct.pack("!HH", 256, len(fields)) + b"".join(struct.pack("!HH", *field) for field in fields)
        data = src + dst + struct.pack("!QB", amount, proto) + times + b"\0" * 3
        sets = (struct.pack("!HH", 0 if version == 9 else 2, 4 + len(template)) + template
                + struct.pack("!HH", 256, 4 + len(data)) + data)
        header = (struct.pack("!HHIIII", 9, 2, 50_000, now, 100, 0) if version == 9
                  else struct.pack("!HHIII", 10, 16 + len(sets), now, 200, 0))
        yield header + sets


def _catalog(allowed):
    # Only pre-reviewed logical identities can enter a live archive. Ignore IPs
    # not mapped uniquely, even when another address of that device is allowed.
    names, addresses = set(), {}
    for node in NODES:
        key = node["node_id"]
        names.add(key)
        for row in node["addresses"]:
            addresses.setdefault(row["address"], set()).add(key)
    require(len(allowed) >= 2 and allowed <= names, "须明确许可至少两个已登记的逻辑节点")
    return {address: next(iter(nodes)) for address, nodes in addresses.items()
            if len(nodes) == 1 and nodes <= allowed}


def _metadata(db, source):
    require(db.execute("PRAGMA application_id").fetchone()[0] == APP_ID, "文件并非业务流量归档")
    row = db.execute("SELECT version,source,boundary,domain FROM archive_info").fetchone()
    require(row and row[0] == 1 and row[1] == source, "归档版本或数据来源不匹配")
    return row


def _initialize(db, source, boundary):
    db.execute(f"PRAGMA application_id={APP_ID}")
    db.execute("CREATE TABLE archive_info(version INTEGER, source TEXT, boundary BLOB, domain TEXT)")
    db.execute("INSERT INTO archive_info VALUES(1,?,?,NULL)", (source, boundary))
    db.execute("""CREATE TABLE flows(
        uid BLOB PRIMARY KEY, signature BLOB NOT NULL, start_ms INTEGER NOT NULL, end_ms INTEGER NOT NULL,
        src TEXT NOT NULL, dst TEXT NOT NULL, octets TEXT NOT NULL, version INTEGER NOT NULL,
        protocol INTEGER NOT NULL) WITHOUT ROWID""")
    db.execute("CREATE INDEX by_time ON flows(start_ms)")
    db.execute("""CREATE TABLE imports(
        id INTEGER PRIMARY KEY, at INTEGER, packets INTEGER, added INTEGER, duplicates INTEGER,
        unknown INTEGER, internal INTEGER)""")


def _write(db, packets, source, boundary, aliases):
    _, _, saved, domain = _metadata(db, source)
    require(boundary == saved, "观察边界或授权节点已变化，请单独归档")
    decoder = Decoder()
    added = duplicates = unknown = internal = records = size = files = 0
    for packet in packets:
        files += 1
        size += len(packet)
        require(files <= 4096 and size <= MAX_BYTES, "本次导入报文或字节数超限")
        for flow in decoder.packet(packet):
            records += 1
            require(records <= MAX_RECORDS, "本次导入记录数超限")
            if source == "live":
                actual = f"{flow.version}:{flow.domain}"
                if domain is None:
                    domain = actual
                    db.execute("UPDATE archive_info SET domain=?", (domain,))
                require(actual == domain, "不同协议或观察域须使用独立实网归档")
            src, dst = aliases.get(flow.src), aliases.get(flow.dst)
            if not src or not dst:
                unknown += 1
                continue
            if src == dst:
                internal += 1
                continue
            row = (flow.identity, flow.signature, flow.start, flow.end, src, dst, str(flow.octets),
                   flow.version, flow.protocol)
            if db.execute("INSERT INTO flows VALUES(?,?,?,?,?,?,?,?,?) ON CONFLICT(uid) DO NOTHING", row).rowcount:
                added += 1
            else:
                old = db.execute("SELECT * FROM flows WHERE uid=?", (flow.identity,)).fetchone()
                require(old == row, "同一导出序号对应的记录不一致，已拒绝整批数据")
                duplicates += 1
    require(records > 0, "缺少可解析的数据记录")
    stats = dict(packets=files, added=added, duplicates=duplicates, unknown=unknown, internal=internal)
    db.execute("INSERT INTO imports(at,packets,added,duplicates,unknown,internal) VALUES(?,?,?,?,?,?)",
               (int(time.time()), *stats.values()))
    return {"source": source, **stats}


def import_packets(path, packets, *, source, boundary, allowed=()):
    """One transaction per approved batch. No HTTP entry point."""
    require(source in ("sample", "live"), "归档来源无效")
    require(re.fullmatch(r"[A-Za-z0-9_-]{1,64}", boundary), "观察边界只能使用简短代号")
    allowed = frozenset(allowed)
    require(not allowed or source == "live", "回放数据仅支持演示节点")
    aliases = _catalog(allowed) if source == "live" else DEMO_NODES
    tag = sha256(("|".join([boundary, *sorted(allowed)])).encode()).digest()
    path = Path(path).absolute()
    created = False
    try:
        try:
            path.touch(mode=0o600, exist_ok=False)
            created = True
        except FileExistsError:
            require(stat.S_ISREG(path.lstat().st_mode), "归档须为普通文件")
        with closing(sqlite3.connect(path.as_uri() + "?mode=rw", uri=True, timeout=3)) as db, db:
            db.execute("PRAGMA trusted_schema=OFF")
            db.execute("BEGIN IMMEDIATE")
            if created:
                _initialize(db, source, tag)
            return _write(db, packets, source, tag, aliases)
    except BaseException:
        if created:
            path.unlink(missing_ok=True)
        raise


def _aggregate(db, source, aliases, low, high):
    _metadata(db, source)
    latest = db.execute("""SELECT at,packets,added,duplicates,unknown,internal
                           FROM imports ORDER BY id DESC LIMIT 1""").fetchone()
    require(latest is not None, "归档缺少导入记录")
    batch = dict(zip(("at", "packets", "added", "duplicates", "unknown", "internal"), latest))
    batch["at"] = stamp(batch["at"])
    permitted = set(DEMO_NODES.values()) if source == "sample" else set(aliases.values())
    pairs, formats, transports = {}, {}, {}
    counts = dict(invalid=0, outside=0, unknown=0, duplicate=0, internal=0, used=0)
    # Bound query effort without silently truncating a bill. A flow crossing a
    # boundary is counted as skipped, never prorated or counted in both windows.
    rows = db.execute("""SELECT start_ms,end_ms,src,dst,octets,version,protocol FROM flows
                       WHERE start_ms>=? AND start_ms<? AND (end_ms>? OR start_ms>=?)
                       ORDER BY start_ms LIMIT ?""",
                      (low - MAX_SPAN_MS, high, low, low, MAX_RECORDS + 1))
    for count, (start, end, src, dst, octets, version, proto) in enumerate(rows, 1):
        require(count <= MAX_RECORDS, "账期内记录过多，请缩短时段")
        require(version in FORMATS and octets.isascii() and octets.isdigit() and len(octets) <= 20
                and int(octets) < 2**64 and start <= end, "归档记录无效")
        if start < low or end > high:
            counts["outside"] += 1
            continue
        if src not in permitted or dst not in permitted:
            counts["unknown"] += 1
            continue
        if src == dst:
            counts["internal"] += 1
            continue
        counts["used"] += 1
        pair = pairs.setdefault((src, dst), dict(src=src, dst=dst, bytes=0, samples=0))
        pair["bytes"] += int(octets)
        pair["samples"] += 1
        transport = TRANSPORT.get(proto, "未提供" if proto < 0 else "其他")
        for group, label in ((formats, FORMATS[version]), (transports, transport)):
            item = group.setdefault(label, dict(name=label, bytes=0, samples=0))
            item["samples"] += 1
            item["bytes"] += int(octets)

    def summary(group):
        return [dict(item, bytes=str(item["bytes"])) for item in sorted(
            group.values(), key=lambda item: -item["bytes"])]

    return dict(items=summary(pairs), counts=counts, configured=True, has_ids=True,
                archive=dict(latest=batch, formats=summary(formats), transports=summary(transports)))


def archive_report(path, source, aliases, start, end):
    """Only summarize local normalized rows. Never send the importer path, addresses or ids."""
    try:
        require(source in ("live", "sample"))
        if path is None:
            require(source == "sample")
            db = sqlite3.connect(":memory:")
        else:
            path = Path(path)
            require(path.is_absolute() and stat.S_ISREG(path.lstat().st_mode))
            db = sqlite3.connect(path.as_uri() + "?mode=ro", uri=True, timeout=2)
        with closing(db):
            db.execute("PRAGMA trusted_schema=OFF")
            if path is None:
                # Always run the actual binary decoder and the SQLite deduplicator.
                _initialize(db, "sample", b"demo")
                _write(db, demo_packets(), "sample", b"demo", DEMO_NODES)
                db.commit()
            db.execute("PRAGMA query_only=ON")
            db.execute("BEGIN")
            deadline = time.monotonic() + 12
            db.set_progress_handler(lambda: time.monotonic() > deadline, 10_000)
            result = _aggregate(db, source, aliases, epoch(start) * 1000, epoch(end) * 1000)
            result["archive"]["in_memory"] = path is None
            if path is None:
                result["archive"]["latest"]["at"] = None
            return result
    except (OSError, ValueError, TypeError, AttributeError, OverflowError, sqlite3.Error):
        raise TimeoutError("流量归档不可用，请核对来源与文件，或缩短统计时段。") from None
