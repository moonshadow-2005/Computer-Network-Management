"""Check simulated loss on each disposable peer. No sockets or network changes."""
from datetime import timedelta
from ipaddress import ip_address, ip_network
import json

import pytest

from app.core.db import Database
from app.core.network_inventory import NODES
from app.modules.alarm_status import AlarmSnapshot
from app.modules.fault_config import acknowledge_event, record_ping
from app.modules.machine_topology import machine_topology
from tools.isolated_recovery import PEERS
from tools.replay_examples import EPOCH


def test_isolated_peers_use_distinct_test_addresses():
    assert set(PEERS) == {"lab_link", "lab_address"}
    assert len(set(PEERS.values())) == 2
    registered = {a["address"] for node in NODES for a in node["addresses"]}
    for address in PEERS.values():
        assert ip_address(address) in ip_network("192.0.2.0/24")
        assert address not in registered


@pytest.mark.parametrize("kind", sorted(PEERS))
def test_synthetic_failures_and_repair(tmp_path, kind):
    db = Database(tmp_path / "evidence.sqlite3")
    db.initialize()
    control, = [k for k in PEERS if k != kind]
    with db.connect() as conn:
        conn.executemany("""INSERT INTO devices(device_id,address,label,role,identity_status,data_source)
            VALUES (?,?,'isolated','test-host','isolated','live')""", PEERS.items())
    states = ["healthy", "unknown", "unknown", "critical", "critical", "healthy", "healthy"]
    first_event = None
    for idx, color in enumerate(states):
        now = EPOCH + timedelta(seconds=15 * idx)
        for target in (kind, control):
            lost = target == kind and 1 <= idx <= 4
            record_ping(db, target, PEERS[target], now.isoformat(), {
                "query_status": "ok", "packets_sent": 2, "packets_received": 0 if lost else 2,
                "loss_pct": 100 if lost else 0, "rtt_ms": None if lost else 1, "error": None})
        view = AlarmSnapshot(db, now)
        assert len(view.confirmed) == int(idx in (3, 4))
        nodes = {n["node_id"]: n["health"]["state"] for n in machine_topology(db,[],now)["nodes"]}
        assert nodes[kind] == color and nodes[control] == "healthy"
        events = db.rows("SELECT * FROM events")
        assert len(events) == int(idx >= 3)
        if not events:
            continue
        incident, = events
        assert incident["state"] == ("active" if idx <= 4 else "recovered")
        assert bool(incident["acknowledged_at"]) == (idx > 3)
        if idx == 3:
            first_event = incident["event_id"]
            acknowledge_event(db,first_event)
        assert first_event == incident["event_id"]
    assert incident["state"] == "recovered"
    assert len(json.loads(incident["evidence_sample_ids"])) == 5
