"""Interface reference speeds, independent of inventory refresh and historical metrics."""
from __future__ import annotations

from decimal import Decimal

from app.core.db import Database, utc_now


# IF-MIB ifHighSpeed is in integer megabits/s. Manual values can specify
# fractions of a megabit down to a single bit/s.
MAX_MBPS = 2**32 - 1


def _bps(mbps):
    if mbps is None:
        return None
    if type(mbps) not in (int, float) or not 0 < mbps <= MAX_MBPS:
        raise ValueError("参考带宽必须为正数且不超过 4294967295 Mbps。")
    value = Decimal(str(mbps)) * 1_000_000
    if value != value.to_integral_value():
        raise ValueError("参考带宽最小单位为 1 bit/s，请最多保留六位小数。")
    return int(value)


def _resolve(interface_id, source, raw, configured):
    if configured is not None:
        return configured, "configured"
    if type(raw) is not int or not 0 < raw <= MAX_MBPS * 1_000_000:
        return None, "unknown"
    if source == "sample":
        return raw, "sample"
    if source == "live":
        if interface_id.startswith("dev:"):
            return raw, "local"
        # Old inventories may retain ifSpeed's out-of-range sentinel.
        if raw != 2**32 - 1:
            return raw, "snmp"
    return None, "unknown"


def for_counter(db, interface_id, source, raw):
    # Called inside the same write transaction that stores the reading.
    row = db.execute("""SELECT speed_bps FROM interface_references
        WHERE interface_id=? AND data_source=?""", (interface_id, source)).fetchone()
    return _resolve(interface_id, source, raw, row["speed_bps"] if row else None)


def annotate_interfaces(db, items):
    if not items:
        return
    identifiers = [i["interface_id"] for i in items]
    marks = ",".join("?" for _ in identifiers)
    settings = {(r["interface_id"], r["data_source"]): r for r in db.execute(
        f"SELECT * FROM interface_references WHERE interface_id IN ({marks})", identifiers)}
    for item in items:
        iid, source = item["interface_id"], item["data_source"]
        current = settings.get((iid, source))
        configured = current["speed_bps"] if current else None
        speed, origin = _resolve(iid, source, item["reference_speed_bps"], configured)
        item.update(effective_reference_bps=speed, configured_reference_bps=configured,
                    reference_source=origin, reference_updated_at=current["updated_at"] if current else None)


def annotate_metrics(db, items):
    if not items:
        return
    identifiers = [i["metric_id"] for i in items]
    marks = ",".join("?" for _ in identifiers)
    recorded = {r["metric_id"]: r for r in db.execute(
        f"SELECT * FROM metric_references WHERE metric_id IN ({marks})", identifiers)}
    for item in items:
        row = recorded.get(item["metric_id"])
        legacy = item["in_util_pct"] is not None or item["out_util_pct"] is not None
        item.update(reference_speed_bps=row["speed_bps"] if row else None,
                    reference_source=row["source"] if row else "legacy" if legacy else "unknown")


def configure(database: Database, interface_id: str, mbps: float | int | None) -> dict:
    speed = _bps(mbps)
    with database.transaction() as db:
        db.execute("BEGIN IMMEDIATE")
        row = db.execute("SELECT * FROM interfaces WHERE interface_id=?", (interface_id,)).fetchone()
        if row is None:
            raise LookupError("接口不存在。")
        iid, source = row["interface_id"], row["data_source"]
        if source not in ("live", "sample"):
            raise ValueError("接口来源不明确，无法设置参考带宽。")
        if speed is None:
            db.execute("DELETE FROM interface_references WHERE interface_id=? AND data_source=?", (iid, source))
        else:
            db.execute("""INSERT INTO interface_references(interface_id,data_source,speed_bps,updated_at)
                VALUES(?,?,?,?) ON CONFLICT(interface_id,data_source) DO UPDATE SET
                speed_bps=excluded.speed_bps,updated_at=excluded.updated_at""", (iid, source, speed, utc_now()))
        updated = dict(row)
        annotate_interfaces(db, [updated])
        return updated
