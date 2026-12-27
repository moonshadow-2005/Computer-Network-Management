"""Synthetic loss and recovery. Never connect to DEV or send packets here."""
from datetime import datetime, timedelta
import json

import pytest

from app.core.db import Database
from app.modules.alarm_status import AlarmSnapshot
from app.modules.discovery import latest_discoveries, store_inventory
from app.modules.fault_config import acknowledge_event, record_ping
from app.modules.machine_topology import machine_topology
from tools.replay_examples import loss_example, stamp

STEPS = loss_example()
DEVICE = "host-2"


def instant(stamp):
    return datetime.fromisoformat(stamp.replace("Z", "+00:00"))


@pytest.fixture
def database(tmp_path):
    db = Database(tmp_path / "drill.sqlite3")
    db.initialize()
    return db


@pytest.mark.parametrize("mode", ["ping_only", "with_snmp"])
def test_synthetic_measurements_and_acknowledgement(database, mode):
    db = database
    target = db.row("SELECT address FROM devices WHERE device_id=?", (DEVICE,))["address"]
    if mode == "with_snmp":
        store_inventory(db, DEVICE, stamp(0), [], status="ok", data_source="live")
    # A fresh independent response rules out the loss-only explanation.
    expected_nodes = (["healthy"] * 10 if mode == "with_snmp" else
                      ["healthy", "unknown", "unknown", "healthy", "unknown", "unknown",
                       "critical", "critical", "healthy", "healthy"])
    for step, expected_node in zip(STEPS, expected_nodes, strict=True):
        now = instant(step["sampled_at"])
        index = step["id"]
        active = index in (7, 8)
        result = record_ping(db, DEVICE, target, step["sampled_at"], step)
        assert result["sample_id"] == index
        snapshot = AlarmSnapshot(db, now=now)
        assert len(snapshot.confirmed) == int(active and mode == "ping_only")
        assert len(snapshot.events) == int(active)
        graph = machine_topology(db, latest_discoveries(db), now=now)
        node = next(n for n in graph["nodes"] if n["node_id"] == "R6")
        assert node["health"]["state"] == expected_node
        events = db.rows("SELECT * FROM events")
        assert len(events) == int(index >= 7)
        if not events:
            continue
        event = events[0]
        snapshot.annotate(event)
        assert event["event_id"] == 1
        expected = "confirmed" if mode == "ping_only" else "observation"
        assert event["alarm_state"] == (expected if active else "recovered")
        assert bool(event["acknowledged_at"]) == (mode == "ping_only" and index > 7)
        if mode == "ping_only" and step["id"] == 7:
            ack = acknowledge_event(db, event["event_id"])
            assert ack["state"] == "active" and ack["acknowledged_at"]
            assert len(AlarmSnapshot(db, now=instant(stamp(75))).confirmed) == 1
    assert event["recovered_at"] == stamp(90)
    assert json.loads(event["evidence_sample_ids"]) == [5, 6, 7, 8, 9]


def test_sustained_loss_at_one_minute_intervals(database):
    """Simulate complete loss for 100 samples."""
    db = database
    target = db.row("SELECT address FROM devices WHERE device_id=?", (DEVICE,))["address"]
    loss = STEPS[4]
    times = [stamp(t * 60) for t in range(100)]
    states = []
    after_30s = []
    for index, timestamp in enumerate(times):
        now = instant(timestamp)
        record_ping(db, DEVICE, target, timestamp, loss)
        if index < 2:
            continue
        active = AlarmSnapshot(db, now=now)
        assert len(active.events) == 1 and active.events[0]["state"] == "active"
        states.append(active.events[0]["alarm_state"])
        if index + 1 < len(times) and instant(times[index + 1]) > now + timedelta(seconds=30):
            delayed = AlarmSnapshot(db, now=now + timedelta(seconds=30))
            after_30s.append(delayed.events[0]["alarm_state"])
    print("At sample time:", len(states), "confirmed:", states.count("confirmed"),
          "30s later:", len(after_30s), "confirmed:", after_30s.count("confirmed"))
    assert len(states) == 98 and set(states) <= {"confirmed", "observation"}
    assert states.count("confirmed") == 98
    assert len(after_30s) == 97 and after_30s.count("confirmed") == 97
    assert db.row("SELECT count(*) AS n FROM events")["n"] == 1
    assert not AlarmSnapshot(db, now=instant(times[-1]) + timedelta(seconds=181)).confirmed


@pytest.mark.parametrize("seconds, expected", [
    ([0, 110, 236], False),             # a slow triple alone is insufficient
    ([0, 70, 180, 306], True),          # four uninterrupted failures
    ([0, 45, 205, 280], False),         # too long a gap
    ([0, 130, 250, 361], False),        # evidence too spread out
    ([0, 110, 110, 180], False),        # timestamps must be distinct
])
def test_slow_sample_boundaries(database, seconds, expected):
    start = instant(STEPS[4]["sampled_at"])
    for offset in seconds:
        when = start + timedelta(seconds=offset)
        record_ping(database, DEVICE, "192.168.2.1", when.isoformat(), STEPS[4])
    assert bool(AlarmSnapshot(database, now=when).confirmed) is expected
    store_inventory(database, DEVICE, when.isoformat(), [])
    assert not AlarmSnapshot(database, now=when).confirmed


def test_timeout_interrupts_trigger_but_cannot_recover_an_alarm(database):
    failure = STEPS[4]
    unknown = {**failure, "query_status": "timeout", "loss_pct": None, "packets_received": None}
    for i, sample in enumerate([failure, failure, unknown, failure, failure, failure, unknown]):
        record_ping(database, DEVICE, "192.168.2.1", STEPS[i]["sampled_at"], sample)
        event = database.row("SELECT * FROM events")
        if i < 5:
            assert not event
    assert event["state"] == "active"
    assert json.loads(event["evidence_sample_ids"]) == [4, 5, 6]
    assert not AlarmSnapshot(database, now=instant(STEPS[6]["sampled_at"])).confirmed


def test_late_wrong_target_and_other_source_cannot_recover(database):
    target = "192.168.2.1"
    failure, success = STEPS[4], STEPS[0]
    times = [s["sampled_at"] for s in STEPS]
    for at in times[1:4]:
        record_ping(database, DEVICE, target, at, failure)
    for addr, at, source in [(target, times[0], "live"), (target, times[4], "sample"),
                             ("192.0.2.1", times[5], "live")]:
        record_ping(database, DEVICE, addr, at, success, data_source=source)
    event = database.row("SELECT * FROM events")
    assert event["state"] == "active" and event["last_seen"] == times[3]
    assert json.loads(event["evidence_sample_ids"]) == [1, 2, 3]
    record_ping(database, DEVICE, target, times[6], success)
    assert database.row("SELECT state FROM events")["state"] == "recovered"


def test_interface_fault_evidence_and_verified_recovery(database):
    from app.modules.fault_config import record_interface_status
    with database.connect() as db:
        db.execute("""INSERT INTO interfaces(interface_id,device_id,if_index,query_status,data_source)
                      VALUES ('host-2:3','host-2',3,'ok','live')""")
    times = [s["sampled_at"] for s in STEPS]
    for i, (admin, oper) in enumerate([("up", "down")] * 3 + [("up", "testing"), ("down", "down")]):
        record_interface_status(database, "host-2:3", DEVICE, times[i], admin, oper, "ok")
    event = database.row("SELECT * FROM events")
    assert event["state"] == "active"
    assert json.loads(event["evidence_sample_ids"]) == [1, 2, 3]
    record_interface_status(database, "host-2:3", DEVICE, times[5], "up", "up", "ok")
    event = database.row("SELECT * FROM events")
    assert event["state"] == "recovered" and json.loads(event["evidence_sample_ids"]) == [1, 2, 3, 6]
