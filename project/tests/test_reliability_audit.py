"""No network. Use the deployed collector logic, real SQLite, and replayed inputs."""
from datetime import timedelta
import multiprocessing
import os
from unittest.mock import patch

import pytest

from app.core.config import Settings
from app.core.db import Database
from app.core.network_inventory import NODES
from app.modules.alarm_status import AlarmSnapshot
from app.modules.discovery import latest_discoveries, store_inventory
from app.modules.fault_config import acknowledge_event, record_ping
from app.modules.independent_alerts import check_snmp
from app.modules.machine_topology import machine_topology
from app.service import CollectorService
from tools.reliability_audit import first_detection, load_schedule, replay, triggers
from tools.replay_examples import loss_example

BASE, LENGTH, TIMES, UNKNOWN = load_schedule()
STEPS = loss_example()
GOOD, LOST = STEPS[0], STEPS[4]
GAP = {**LOST, "query_status": "timeout", "packets_sent": None, "packets_received": None,
       "loss_pct": None, "error": "no measurement"}
TARGET, CONTROL = "host-2", "r-2-2"


def now(seconds):
    return BASE + timedelta(seconds=seconds)


def stamp(seconds):
    return now(seconds).isoformat().replace("+00:00", "Z")


def save(db, device, seconds, result):
    address = db.row("SELECT address FROM devices WHERE device_id=?", (device,))["address"]
    record_ping(db, device, address, stamp(seconds), result)


def health(db, seconds):
    graph = machine_topology(db, latest_discoveries(db), now=now(seconds))
    return {n["node_id"]: n["health"]["state"] for n in graph["nodes"]}


def test_whole_day_replay():
    assert len(TIMES) == 1418 and len(UNKNOWN) == 1
    assert max(b - a for a, b in zip(TIMES, TIMES[1:])) == 1080
    rows = replay(load_schedule())
    assert [r["eligible"] for r in rows] == [0, 83821, 84301, 85081]
    assert [r["without_probe"] for r in rows] == [1320, 900, 780, 480]
    assert all(r["eligible"] + r["missed"] == r["windows"] == 85801 for r in rows)


@pytest.mark.parametrize("case", ["fast", "slow", "gap", "invalid", "end_exclusive",
                                  "long", "longer"])
def test_eligibility_matches_persisted_event(tmp_path, case):
    db = Database(tmp_path / "scenario.sqlite3")
    db.initialize()
    boundaries = triggers(BASE, TIMES, UNKNOWN)
    i = max(range(1, len(TIMES)), key=lambda n: TIMES[n] - TIMES[n - 1])
    four = next(n for n, t in enumerate(boundaries) if n >= 3 and t == TIMES[n - 3])
    start, duration = {
        "fast": (TIMES[0], 180),
        "slow": (TIMES[four - 3], TIMES[four] - TIMES[four - 3] + 1),
        "gap": (TIMES[i - 1] + 1, 600),
        "invalid": (TIMES[min(UNKNOWN) - 2], 600),
        "end_exclusive": (TIMES[0], TIMES[2] - TIMES[0]),
        "long": (TIMES[i - 1] - 60, 1250),
        "longer": (TIMES[i - 1] - 60, 1261),
    }[case]
    first = None
    for index, t in enumerate(TIMES):
        if start <= t < start + duration:
            save(db, TARGET, t, GAP if index in UNKNOWN else LOST)
            if AlarmSnapshot(db, now(t)).confirmed and first is None:
                first = t - start
    assert first == first_detection(TIMES, boundaries, start, duration)
    if case == "long":
        # After a simulated 1080 s gap only two new samples fit.
        # A raw event is available. It is never confirmed before recovery.
        assert first is None
        event, = AlarmSnapshot(db, now(start + duration - 1)).events
        assert event["alarm_state"] == "observation"
        assert health(db, start + duration - 1)["R6"] == "unknown"
        save(db, TARGET, TIMES[i + 3], GOOD)
        assert db.row("SELECT state FROM events")["state"] == "recovered"
    elif case == "longer":
        assert first == 1260
        assert health(db, start + first)["R6"] == "critical"
    elif case in ("gap", "end_exclusive"):
        assert first is None
    else:
        assert first is not None


def _crash_mid_poll(path):
    """The child ends without any finally blocks during the fourth poll."""
    db = Database(path)
    db.initialize()
    settings = Settings(db_path=path, enable_live=True, snmp_community="test-only")
    collector = CollectorService(db, settings)
    with patch("app.service.ping.probe") as ping, patch("app.service.SnmpClient") as client:
        client.return_value.get.side_effect = TimeoutError()
        ping.return_value = LOST
        for t in TIMES[:3]:
            save(db, CONTROL, t, GOOD)
            with patch("app.service.utc_now", return_value=stamp(t)):
                collector.run_once(TARGET)
        with patch("app.modules.fault_config.utc_now", return_value=stamp(TIMES[2] + 1)):
            acknowledge_event(db, 1)
        ping.side_effect = lambda *_: os._exit(75)
        with patch("app.service.utc_now", return_value=stamp(TIMES[3])):
            collector.run_once(TARGET)


def test_crash_mid_poll_ack_persists_and_recovery_is_independent(tmp_path):
    path = tmp_path / "crash.sqlite3"
    child = multiprocessing.get_context("spawn").Process(target=_crash_mid_poll, args=(path,))
    child.start()
    try:
        child.join(15)
        assert child.exitcode == 75
    finally:
        if child.is_alive():
            child.terminate()
            child.join(5)
    db = Database(path)
    assert db.row("SELECT state FROM collector_runs WHERE run_id=4")["state"] == "running"
    db.initialize()
    assert db.row("PRAGMA integrity_check")["integrity_check"] == "ok"
    assert db.row("SELECT state FROM collector_runs WHERE run_id=4")["state"] == "failed"
    assert len(db.rows("SELECT * FROM collector_runs")) == 4
    assert db.row("SELECT state FROM risks WHERE rule_id='snmp_unreachable'")["state"] == "open"
    active, = AlarmSnapshot(db, now(TIMES[3])).confirmed
    assert active["event_id"] == 1 and active["acknowledged_at"] == stamp(TIMES[2] + 1)
    states = health(db, TIMES[3])
    assert (states["R6"], states["R7"]) == ("critical", "healthy")

    # No data for 181 seconds after the last loss. Do not clear the event.
    stale = TIMES[2] + 181
    save(db, CONTROL, stale, GOOD)
    states = health(db, stale)
    assert (states["R6"], states["R7"]) == ("unknown", "healthy")
    assert db.row("SELECT state FROM events")["state"] == "active"
    for offset in (1, 61, 121):
        save(db, TARGET, stale + offset, LOST)
    again, = AlarmSnapshot(db, now(stale + 121)).confirmed
    assert again["event_id"] == active["event_id"] and again["acknowledged_at"]
    save(db, TARGET, stale + 130, GOOD)
    event, = db.rows("SELECT * FROM events")
    assert event["state"] == "recovered" and event["recovered_at"] == stamp(stale + 130)
    assert health(db, stale + 130)["R6"] == "healthy"
    assert db.row("SELECT state FROM risks WHERE rule_id='snmp_unreachable'")["state"] == "open"
    check_snmp(db, TARGET, stamp(stale + 135), "ok", ticks=1200)
    assert db.row("SELECT state FROM risks WHERE rule_id='snmp_unreachable'")["state"] == "resolved"


def test_shared_path_loss_cannot_identify_individual_machines(tmp_path):
    db = Database(tmp_path / "path.sqlite3")
    db.initialize()
    for t in TIMES[:3]:
        for node in NODES:
            save(db, node["device_id"], t, GOOD if node["node_id"] == "DEV" else LOST)
    states = health(db, TIMES[2])
    assert states["DEV"] == "healthy"
    assert sum(state == "critical" for state in states.values()) == 10
    alarms = AlarmSnapshot(db, now(TIMES[2])).confirmed
    assert len(alarms) == 10 and all("仅表示从 DEV 不可达" in e["alarm_reason"] for e in alarms)


def test_recent_address_table_prevents_machine_alarm(tmp_path):
    db = Database(tmp_path / "icmp.sqlite3")
    db.initialize()
    for t in TIMES[:4]:
        save(db, TARGET, t, LOST)
        store_inventory(db, TARGET, stamp(t), [], status="ok", data_source="live")
    snapshot = AlarmSnapshot(db, now(TIMES[3]))
    assert len(snapshot.events) == 1 and not snapshot.confirmed
    assert health(db, TIMES[3])["R6"] == "healthy"


@pytest.mark.parametrize("age", [None, 0, 60, 180, 181])
def test_observed_interface_delays_machine_alarm_until_stale(tmp_path, age):
    """Cross-check the off-line timing bound against the real alarm reader."""
    db = Database(tmp_path / "late.sqlite3")
    db.initialize()
    if age is not None:
        with db.connect() as c:
            c.execute("""INSERT INTO interfaces(interface_id,device_id,if_index,query_status,sampled_at,data_source)
                         VALUES('host-2:4',?,4,'ok',?,'live')""", (TARGET, stamp(-age)))
    times = list(range(0, 230, 15))
    first = None
    for t in times:
        save(db, TARGET, t, LOST)
        current = AlarmSnapshot(db, now(t))
        if t == 30 and age in (0, 60):
            assert len(current.events) == 1 and not current.confirmed
        if current.confirmed and first is None:
            first = t
    assert first == first_detection(times, triggers(BASE, times, set()), 0, 230, online_age_s=age)
    assert first == {None: 30, 0: 195, 60: 135, 180: 30, 181: 30}[age]
    save(db, TARGET, 240, GOOD)
    assert not AlarmSnapshot(db, now(240)).events
    assert db.row("SELECT state FROM events")["state"] == "recovered"
