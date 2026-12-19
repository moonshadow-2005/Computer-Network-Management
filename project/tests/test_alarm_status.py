"""Current alarm classification must never change the underlying event lifecycle."""
import asyncio
from dataclasses import replace
from datetime import datetime, timedelta, timezone

import pytest
from httpx import ASGITransport, AsyncClient

from app.core.config import Settings
from app.core.db import Database
from app.main import create_app
from app.modules.alarm_status import AlarmSnapshot
from app.modules.discovery import latest_discoveries, store_inventory
from app.modules.fault_config import acknowledge_event, record_interface_status, record_ping
from app.modules.machine_topology import machine_topology


@pytest.fixture
def database(tmp_path):
    db = Database(tmp_path / "alarms.db")
    db.initialize()
    return db


def stamp(now, offset=0):
    return (now + timedelta(seconds=offset)).isoformat()


def ping(db, device_id, now, loss, offset=0, source="live"):
    target = db.row("SELECT address FROM devices WHERE device_id=?", (device_id,))["address"]
    record_ping(db, device_id, target, stamp(now, offset),
                {"query_status": "ok", "loss_pct": loss, "packets_sent": 2,
                 "packets_received": 2 - loss // 50, "rtt_ms": None if loss == 100 else 2, "error": None},
                data_source=source)


def down(db, now, index, name):
    iid = f"r-0-1:{index}"
    with db.connect() as conn:
        conn.execute("""INSERT INTO interfaces(interface_id,device_id,if_index,description,
            admin_status,oper_status,query_status,sampled_at,data_source)
            VALUES (?,'r-0-1',?,?,'up','down','ok',?,'live')""", (iid, index, name, stamp(now)))
    for dt in (-90, -45, 0):
        result = record_interface_status(db, iid, "r-0-1", stamp(now, dt), "up", "down", "ok")
    return result["active_event_id"]


def inventory(db, now, status="ok"):
    store_inventory(db, "r-0-1", stamp(now), [
        {"interface_id": "r-0-1:3", "if_index": 3, "address": "192.168.0.1",
         "mask": "255.255.255.0", "network": "192.168.0.0/24"},
        {"interface_id": "r-0-1:7", "if_index": 7, "address": "192.168.122.1",
         "mask": "255.255.255.0", "network": "192.168.122.0/24"},
    ], status=status)


def test_events_summary_topology_and_diagnostics_agree_without_rewriting_evidence(database):
    db = database
    now = datetime.now(timezone.utc) - timedelta(seconds=3)
    ping(db, "r-0-1", now, 50)
    link = down(db, now, 3, "ens3")
    bridge = down(db, now, 7, "virbr0")
    inventory(db, now)
    acknowledge_event(db, link)
    before = db.rows("SELECT * FROM events ORDER BY event_id")

    async def verify():
        app = create_app(replace(Settings(), db_path=db.path, enable_live=False, poll_interval_s=0))
        async with app.router.lifespan_context(app):
            async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test/api/v1/") as client:
                async def get(path):
                    result = await client.get(path)
                    assert result.status_code == 200
                    return result.json()["data"]

                overview = await get("overview")
                counts = overview["counts"]
                assert counts["active_events"] == 2
                assert counts["confirmed_alarms"] == counts["observation_events"] == 1
                assert [e["event_id"] for e in overview["recent_alarms"]] == [link]
                assert "evidence_sample_ids" not in overview["recent_alarms"][0]
                assert overview["recent_alarms"][0]["acknowledged_at"]
                # The most recent row is only an observation. Pagination cannot hide the real alarm.
                page = await get("events?state=active&limit=1&evidence_limit=0")
                assert page["items"][0]["event_id"] == bridge
                assert page["items"][0]["alarm_state"] == "observation"
                for event_id, kind in ((link, "confirmed"), (bridge, "observation")):
                    item = await get(f"events/{event_id}")
                    assert item["state"] == "active" and item["alarm_state"] == kind
                    assert item["alarm_reason"] and item["evidence_count"] > 0
                graph = (await get("topology"))["machine_graph"]
                health = next(n for n in graph["nodes"] if n["node_id"] == "R1")["health"]
                assert health["state"] == "warning"
                assert {e["event_id"]: e["alarm_state"] for e in health["events"]} == {
                    link: "confirmed", bridge: "observation"}
                findings = (await get("diagnostics?device_id=r-0-1"))["items"][0]["findings"]
                assert {f["interface_id"]: f["level"] for f in findings if "interface_id" in f} == {
                    "r-0-1:3": "warning", "r-0-1:7": "info"}
                assert db.rows("SELECT * FROM events ORDER BY event_id") == before

                record_interface_status(db, "r-0-1:3", "r-0-1", stamp(now, 1), "up", "up", "ok")
                assert (await get(f"events/{link}"))["alarm_state"] == "recovered"
                assert not (await get("overview"))["recent_alarms"]
                assert (await get("overview"))["counts"]["observation_events"] == 1

    asyncio.run(verify())


@pytest.mark.parametrize("cause", ["stale", "future", "sample", "error", "unavailable", "unmapped"])
def test_uncertain_link_is_never_an_alarm(database, cause):
    now = datetime(2026, 12, 19, 12, tzinfo=timezone.utc)
    db = database
    ping(db, "r-0-1", now, 50)
    # The interface name alone neither forces nor suppresses an alarm.
    down(db, now, 3, "virbr0")
    down(db, now, 7, "ens7")
    inventory(db, now, "partial" if cause == "unavailable" else "ok")
    with db.connect() as conn:
        if cause in {"stale", "future"}:
            conn.execute("UPDATE interface_status_samples SET sampled_at=? WHERE sample_id=1",
                         (stamp(now, -181 if cause == "stale" else 1),))
        if cause == "sample":
            conn.execute("UPDATE interface_status_samples SET data_source='sample' WHERE sample_id=2")
        if cause == "error":
            conn.execute("UPDATE interface_status_samples SET query_status='timeout' WHERE sample_id=2")
        if cause == "unmapped":
            conn.execute("DELETE FROM interface_addresses WHERE if_index=3")
    readings = AlarmSnapshot(db, now)
    assert len(readings.events) == 2 and readings.confirmed == []
    graph = machine_topology(db, latest_discoveries(db), now)
    assert next(n for n in graph["nodes"] if n["node_id"] == "R1")["health"]["state"] == "healthy"
    assert not any(e["health"]["state"] in {"warning", "critical"} for e in graph["edges"])


def test_partial_loss_alias_and_invalid_samples_cannot_confirm_outage(database):
    db = database
    now = datetime(2026, 12, 19, 12, tzinfo=timezone.utc)
    ping(db, "r-0-1", now, 50, -170)
    assert AlarmSnapshot(db, now).replied("r-0-1")
    for dt in (-90, -45, 0):
        ping(db, "r-0-1", now, 100, dt)
    assert len(AlarmSnapshot(db, now).confirmed) == 1
    ping(db, "host-1", now, 0)
    assert not AlarmSnapshot(db, now).confirmed
    with db.connect() as conn:
        conn.execute("UPDATE ping_samples SET data_source='sample' WHERE device_id='host-1'")
        conn.execute("UPDATE ping_samples SET packets_received=1 WHERE sample_id=3")
    assert not AlarmSnapshot(db, now).confirmed
    with db.connect() as conn:
        conn.execute("UPDATE ping_samples SET packets_received=0,target='192.0.2.1' WHERE sample_id=3")
    assert not AlarmSnapshot(db, now).confirmed
