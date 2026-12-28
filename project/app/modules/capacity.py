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


def changes(database: Database, interface_id: str, before: int | None, limit: int) -> dict:
    # Keep old entries after clearing an override or removing an interface.
    query = "SELECT * FROM reference_changes WHERE interface_id=?"
    params = [interface_id]
    if before is not None:
        query += " AND change_id<?"
        params.append(before)
    with database.connect(read_only=True) as db:
        rows = db.execute(query + " ORDER BY change_id DESC LIMIT ?", (*params, limit + 1)).fetchall()
    return {"interface_id": interface_id, "items": [dict(r) for r in rows[:limit]],
            "next_before": rows[limit - 1]["change_id"] if len(rows) > limit else None}


def configure(database: Database, interface_id: str, mbps: float | int | None,
              *, actor: str = "system") -> dict:
    speed = _bps(mbps)
    with database.transaction() as db:
        db.execute("BEGIN IMMEDIATE")
        row = db.execute("SELECT * FROM interfaces WHERE interface_id=?", (interface_id,)).fetchone()
        if row is None:
            raise LookupError("接口不存在。")
        iid, source = row["interface_id"], row["data_source"]
        if source not in ("live", "sample"):
            raise ValueError("接口来源不明确，无法设置参考带宽。")
        previous = dict(row)
        annotate_interfaces(db, [previous])
        old = previous["configured_reference_bps"]
        if old == speed:
            return previous
        changed_at = utc_now()
        if speed is None:
            db.execute("DELETE FROM interface_references WHERE interface_id=? AND data_source=?", (iid, source))
        else:
            db.execute("""INSERT INTO interface_references(interface_id,data_source,speed_bps,updated_at)
                VALUES(?,?,?,?) ON CONFLICT(interface_id,data_source) DO UPDATE SET
                speed_bps=excluded.speed_bps,updated_at=excluded.updated_at""", (iid, source, speed, changed_at))
        updated = dict(row)
        annotate_interfaces(db, [updated])
        action = "clear" if speed is None else "set" if old is None else "update"
        db.execute("""INSERT INTO reference_changes
            (interface_id,data_source,changed_at,actor,action,old_bps,old_source,new_bps,new_source)
            VALUES(?,?,?,?,?,?,?,?,?)""",
            (iid, source, changed_at, actor, action, previous["effective_reference_bps"],
             previous["reference_source"], updated["effective_reference_bps"], updated["reference_source"]))
        return updated
