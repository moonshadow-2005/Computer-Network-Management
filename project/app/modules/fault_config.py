from __future__ import annotations

from app.core.db import Database, decode, encode, utc_now


def acknowledge_event(database: Database, event_id: int) -> dict | None:
    """Record operator acknowledgement without changing active/recovered lifecycle."""
    with database.connect() as db:
        found = db.execute("SELECT event_id FROM events WHERE event_id=?", (event_id,)).fetchone()
        if found is None:
            return None
        db.execute(
            "UPDATE events SET acknowledged_at=? WHERE event_id=? AND acknowledged_at IS NULL",
            (utc_now(), event_id),
        )
    return database.row("SELECT * FROM events WHERE event_id=?", (event_id,))


def _trigger_samples(db, device_id, threshold, source, *, target=None, interface_id=None):
    """Preserve the actual consecutive trigger samples, oldest first.

    Fetch before filtering. Skipping an intervening timeout, different target or
    sample source could otherwise link unrelated failures to the same event.
    """
    if interface_id is None:
        rows = db.execute("""SELECT sample_id, data_source, query_status, target, loss_pct,
                    packets_sent, packets_received FROM ping_samples WHERE device_id=?
                    ORDER BY sampled_at DESC, sample_id DESC LIMIT ?""", (device_id, threshold))
    else:
        rows = db.execute("""SELECT sample_id, data_source, query_status, admin_status, oper_status
                    FROM interface_status_samples WHERE interface_id=?
                    ORDER BY sampled_at DESC, sample_id DESC LIMIT ?""", (interface_id, threshold))
    ids = []
    for row in rows:
        if row["query_status"] != "ok" or row["data_source"] != source:
            break
        if interface_id is None:
            if (row["target"] != target or row["loss_pct"] != 100
                    or (row["packets_sent"] or 0) <= 0 or row["packets_received"] != 0):
                break
        elif row["admin_status"] != "up" or row["oper_status"] != "down":
            break
        ids.append(row["sample_id"])
    return ids[::-1]


def _current_event(db, active, device, source, sampled_at, interface=None):
    # A late or unrelated sample remains available in the raw history. It
    # cannot move the event clock backwards or recover another source's fault.
    return not active or db.execute(
        """SELECT 1 FROM events WHERE event_id=? AND device_id=? AND interface_id IS ?
           AND state='active' AND data_source=? AND last_seen<=?""",
        (active, device, interface, source, sampled_at),
    ).fetchone() is not None


def record_ping(database: Database, device_id: str, target: str, sampled_at: str,
                measurement: dict, threshold: int = 3, data_source: str = "live") -> dict:
    with database.connect() as db:
        cursor = db.execute(
            """INSERT INTO ping_samples
               (device_id,target,sampled_at,query_status,packets_sent,packets_received,
                rtt_ms,loss_pct,error,data_source) VALUES (?,?,?,?,?,?,?,?,?,?)""",
            (device_id, target, sampled_at, measurement["query_status"],
             measurement["packets_sent"], measurement["packets_received"],
             measurement["rtt_ms"], measurement["loss_pct"], measurement["error"],
             data_source),
        )
        sample_id = cursor.lastrowid
        state = db.execute("SELECT * FROM fault_state WHERE device_id=?", (device_id,)).fetchone()
        failures = state["failures"] if state else 0
        active = state["active_event_id"] if state else None
        event_id = active
        # A failed command or unparseable reply is unknown, not proof of outage.
        sent, received = measurement["packets_sent"], measurement["packets_received"]
        loss = measurement["loss_pct"]
        if (_current_event(db, active, device_id, data_source, sampled_at)
                and db.execute("SELECT 1 FROM devices WHERE device_id=? AND address=?", (device_id, target)).fetchone()
                and measurement["query_status"] == "ok" and isinstance(loss, (int, float)) and 0 <= loss <= 100
                and isinstance(sent, int) and sent > 0 and isinstance(received, int) and 0 <= received <= sent
                and (received == 0) == (loss == 100)):
            if measurement["loss_pct"] == 100:
                failures += 1
                if active:
                    existing = db.execute("SELECT evidence_sample_ids FROM events WHERE event_id=?", (active,)).fetchone()
                    evidence = list(decode(existing[0], [])) + [sample_id]
                    db.execute("UPDATE events SET last_seen=?,evidence_sample_ids=? WHERE event_id=?",
                               (sampled_at, encode(evidence), active))
                elif failures >= threshold:
                    ids = _trigger_samples(db, device_id, threshold, data_source, target=target)
                    failures = len(ids)
                    if len(ids) == threshold and ids[-1] == sample_id:
                        event_id = db.execute(
                            """INSERT INTO events
                               (device_id,interface_id,type,state,first_seen,last_seen,
                                recovered_at,evidence_sample_ids,data_source)
                               VALUES (?,NULL,'ping_unreachable','active',?,?,NULL,?,?)""",
                            (device_id, sampled_at, sampled_at, encode(ids), data_source),
                        ).lastrowid
            else:
                failures = 0
                if active:
                    db.execute(
                        """UPDATE events SET state='recovered',last_seen=?,recovered_at=?,
                           evidence_sample_ids=? WHERE event_id=?""",
                        (sampled_at, sampled_at,
                         encode(list(decode(db.execute("SELECT evidence_sample_ids FROM events WHERE event_id=?",
                                                       (active,)).fetchone()[0], [])) + [sample_id]), active),
                    )
                event_id = None
        else:
            failures = 0
        db.execute(
            """INSERT INTO fault_state(device_id,failures,active_event_id)
               VALUES (?,?,?) ON CONFLICT(device_id) DO UPDATE SET
               failures=excluded.failures,active_event_id=excluded.active_event_id""",
            (device_id, failures, event_id),
        )
        return {"sample_id": sample_id, "failure_streak": failures,
                "active_event_id": event_id}


def record_interface_status(database: Database, interface_id: str, device_id: str,
                            sampled_at: str, admin_status: str | None,
                            oper_status: str | None, query_status: str,
                            threshold: int = 3, data_source: str = "live") -> dict:
    """Only an administratively up / operationally down interface is a fault."""
    with database.connect() as db:
        sample_id = db.execute(
            """INSERT INTO interface_status_samples
               (interface_id,sampled_at,admin_status,oper_status,query_status,data_source)
               VALUES (?,?,?,?,?,?)""",
            (interface_id, sampled_at, admin_status, oper_status, query_status, data_source),
        ).lastrowid
        state = db.execute("SELECT failures,active_event_id FROM interface_fault_state WHERE interface_id=?",
                           (interface_id,)).fetchone()
        failures = state["failures"] if state else 0
        active = state["active_event_id"] if state else None
        event_id = active
        if (query_status == "ok" and admin_status == "up" and oper_status in ("down", "up")
                and _current_event(db, active, device_id, data_source, sampled_at, interface_id)):
            if oper_status == "down":
                failures += 1
                if active:
                    evidence = list(decode(db.execute("SELECT evidence_sample_ids FROM events WHERE event_id=?",
                                                      (active,)).fetchone()[0], [])) + [sample_id]
                    db.execute("UPDATE events SET last_seen=?,evidence_sample_ids=? WHERE event_id=?",
                               (sampled_at, encode(evidence), active))
                elif failures >= threshold:
                    ids = _trigger_samples(db, device_id, threshold, data_source, interface_id=interface_id)
                    failures = len(ids)
                    if len(ids) == threshold and ids[-1] == sample_id:
                        event_id = db.execute(
                            """INSERT INTO events
                               (device_id,interface_id,type,state,first_seen,last_seen,
                                recovered_at,evidence_sample_ids,data_source)
                               VALUES (?,?, 'interface_oper_down','active',?,?,NULL,?,?)""",
                            (device_id, interface_id, sampled_at, sampled_at, encode(ids), data_source),
                        ).lastrowid
            else:
                failures = 0
                if active:
                    evidence = list(decode(db.execute("SELECT evidence_sample_ids FROM events WHERE event_id=?",
                                                      (active,)).fetchone()[0], [])) + [sample_id]
                    db.execute("""UPDATE events SET state='recovered',last_seen=?,recovered_at=?,
                               evidence_sample_ids=? WHERE event_id=?""",
                               (sampled_at, sampled_at, encode(evidence), active))
                event_id = None
        else:
            failures = 0
        db.execute(
            """INSERT INTO interface_fault_state(interface_id,failures,active_event_id)
               VALUES (?,?,?) ON CONFLICT(interface_id) DO UPDATE SET
               failures=excluded.failures,active_event_id=excluded.active_event_id""",
            (interface_id, failures, event_id),
        )
        return {"sample_id": sample_id, "failure_streak": failures,
                "active_event_id": event_id}


def snapshot_content(interfaces: list[dict], routes: list[dict], addresses: list[dict] | None) -> dict:
    """Use the same fields for collector snapshots and read-only export comparisons."""
    content = {
        "interfaces": {x["interface_id"]: {
            "description": x.get("description"), "admin_status": x.get("admin_status"),
            "oper_status": x.get("oper_status"), "reference_speed_bps": x.get("reference_speed_bps"),
        } for x in interfaces},
        "routes": {x["route_id"]: {
            "destination": x.get("destination"), "mask": x.get("mask"),
            "next_hop": x.get("next_hop"), "interface_id": x.get("interface_id"),
        } for x in routes},
    }
    content["addresses"] = ({f"{x['interface_id']}@{x['address']}": {
        k: x[k] for k in ("interface_id", "address", "mask", "network")
    } for x in addresses} if addresses is not None else None)
    return content


def save_snapshot(database: Database, device_id: str, sampled_at: str,
                  interfaces: list[dict], routes: list[dict],
                  data_source: str = "live", addresses: list[dict] | None = None) -> int:
    content = snapshot_content(interfaces, routes, addresses)
    with database.connect() as db:
        previous = db.execute(
            """SELECT snapshot_id,content FROM config_snapshots WHERE device_id=? AND data_source=?
               ORDER BY snapshot_id DESC LIMIT 1""",
            (device_id, data_source),
        ).fetchone()
        if previous and decode(previous["content"]) == content:
            return previous["snapshot_id"]
        return db.execute(
            "INSERT INTO config_snapshots(device_id,sampled_at,content,data_source) VALUES (?,?,?,?)",
            (device_id, sampled_at, encode(content), data_source),
        ).lastrowid


def diff_snapshots(database: Database, before_id: int, after_id: int) -> dict:
    rows = database.rows("SELECT * FROM config_snapshots WHERE snapshot_id IN (?,?)", (before_id, after_id))
    by_id = {x["snapshot_id"]: x for x in rows}
    if before_id not in by_id or after_id not in by_id:
        raise LookupError("snapshot not found")
    if by_id[before_id]["device_id"] != by_id[after_id]["device_id"]:
        raise ValueError("snapshots belong to different devices")
    before = decode(by_id[before_id]["content"])
    after = decode(by_id[after_id]["content"])
    sources = {by_id[before_id]["data_source"], by_id[after_id]["data_source"]}
    return {"device_id": by_id[before_id]["device_id"], "before_id": before_id,
            "after_id": after_id, "data_source": next(iter(sources)) if len(sources) == 1 else "mixed",
            **compare_snapshot_content(before, after)}


def compare_snapshot_content(before: dict, after: dict) -> dict:
    changes = []
    incomplete_sections = []
    for kind in ("interfaces", "routes", "addresses"):
        old, new = before.get(kind), after.get(kind)
        if old is None or new is None:
            incomplete_sections.append(kind)
            continue
        for key in sorted(old.keys() | new.keys()):
            if key not in old:
                changes.append({"kind": kind, "id": key, "change": "added", "before": None, "after": new[key]})
            elif key not in new:
                changes.append({"kind": kind, "id": key, "change": "removed", "before": old[key], "after": None})
            elif old[key] != new[key]:
                changes.append({"kind": kind, "id": key, "change": "changed", "before": old[key], "after": new[key]})
    return {"changes": changes, "incomplete_sections": incomplete_sections}
