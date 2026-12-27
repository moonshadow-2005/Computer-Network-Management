"""Offline router drills. Only the clock and SNMP observations are synthetic.

CollectorService writes through its normal live-observation path, exclusively to
pytest's temporary database. There are no device, network or ping operations.
"""
import asyncio
from datetime import datetime, timedelta, timezone
import json

import pytest
from httpx import ASGITransport, AsyncClient

from app import service
from app.collectors.snmp import SnmpValue, parse_oid
from app.core.config import Settings
from app.core.db import Database
from app.main import create_app
from app.modules import discovery
from app.modules.fault_config import acknowledge_event
from app.modules.machine_topology import machine_topology


START = datetime(2026, 12, 26, 5, tzinfo=timezone.utc)
DEVICE = {"device_id": "r-0-1", "address": "192.168.0.1"}


class RouterFrame:
    """One in-memory interface, one route and an optional address table."""

    def __init__(self, seconds, oper, incoming, outgoing, inventory):
        self.inventory = inventory
        self.values = {
            service.SYS_UPTIME: 1000 + seconds * 100,
            service.IF_DESCR + ".3": "ens3",
            service.IF_ADMIN + ".3": 1,
            service.IF_OPER + ".3": oper,
            service.IF_HIGH_SPEED + ".3": 1,  # reference speed 1 Mbit/s
            service.IF_IN + ".3": incoming,
            service.IF_OUT + ".3": outgoing,
            service.IF_DISCONTINUITY + ".3": 0,
            service.ROUTE_MASK + ".192.168.0.0": "255.255.255.0",
            service.ROUTE_NEXT_HOP + ".192.168.0.0": "0.0.0.0",
            service.ROUTE_IF_INDEX + ".192.168.0.0": 3,
            discovery.SYS_NAME: "drill",
            discovery.SYS_OBJECT_ID: "1.3.6.1",
            discovery.IP_IF_INDEX + ".192.168.0.1": 3,
            discovery.IP_MASK + ".192.168.0.1": "255.255.255.0",
        }

    def get(self, address, oid):
        assert address == DEVICE["address"]
        return SnmpValue(parse_oid(oid), self.values[oid], 0x02)

    def walk(self, address, prefix, limit):
        assert address == DEVICE["address"]
        if prefix == discovery.IP_ADDR and not self.inventory:
            return []
        suffix, value = {
            service.IF_INDEX: ("3", 3),
            service.ROUTE_DEST: ("192.168.0.0", "192.168.0.0"),
            discovery.IP_ADDR: ("192.168.0.1", "192.168.0.1"),
        }[prefix]
        return [SnmpValue(parse_oid(prefix + "." + suffix), value, 0x02)]


@pytest.fixture
def drill(tmp_path, monkeypatch):
    db = Database(tmp_path / "interface-drill.sqlite3")
    db.initialize()
    collector = service.CollectorService(db, Settings(db_path=db.path))
    clock = START
    for module in ("app.service", "app.modules.fault_config", "app.modules.risk_audit"):
        monkeypatch.setattr(module + ".utc_now", lambda: clock.isoformat())

    def observe(seconds, incoming=0, outgoing=0, *, oper=1, inventory=True):
        nonlocal clock
        clock = START + timedelta(seconds=seconds)
        frame = RouterFrame(seconds, oper, incoming, outgoing, inventory)
        result = collector._router(frame, DEVICE)
        assert result["status"] == "ok"
        assert result["network_discovery"]["query_status"] == ("ok" if inventory else "unavailable")
        return health(db, clock)

    return db, observe


def health(db, now):
    graph = machine_topology(db, discovery.latest_discoveries(db), now)
    node = next(n for n in graph["nodes"] if n["node_id"] == "R1")
    edge = next(e for e in graph["edges"] if e["source"] == "R1" and e["network"] == "192.168.0.0/24")
    return node["health"], edge["health"]


def test_slow_interface_fault_loses_and_regains_inventory_before_recovery(drill):
    db, observe = drill
    assert observe(0)[1]["state"] == "healthy"
    for second in (105, 210):
        node, edge = observe(second, oper=2)
        assert edge["state"] == "unknown" and node["events"] == []
    node, edge = observe(315, oper=2)
    event, = node["events"]
    assert event["alarm_state"] == "observation" and edge["state"] == "unknown"
    first = event["event_id"]

    node, edge = observe(420, oper=2)
    assert (node["state"], edge["state"]) == ("warning", "critical")
    reason = node["events"][0]["alarm_reason"]
    assert "4 次" in reason and reason in edge["reasons"]
    ack = acknowledge_event(db, first)
    assert ack["state"] == "active" and ack["acknowledged_at"]

    # Missing attribution or stale observations may hide a fault, never resolve it.
    node, edge = observe(525, oper=2, inventory=False)
    assert node["events"][0]["alarm_state"] == "observation" and edge["state"] == "unknown"
    node, edge = observe(630, oper=2)
    event, = node["events"]
    assert edge["state"] == "critical" and event["event_id"] == first
    assert event["acknowledged_at"] == ack["acknowledged_at"]
    node, edge = health(db, START + timedelta(seconds=811))
    assert edge["state"] == "unknown" and node["events"][0]["state"] == "active"

    node, edge = observe(812)
    assert node["events"] == [] and edge["state"] == node["state"] == "healthy"
    original = db.row("SELECT * FROM events WHERE event_id=?", (first,))
    assert original["state"] == "recovered"
    assert json.loads(original["evidence_sample_ids"]) == [2, 3, 4, 5, 6, 7, 8]
    for second in (822, 832, 842):
        node, edge = observe(second, oper=2)
    again, = node["events"]
    assert edge["state"] == "critical" and again["event_id"] != first
    assert not again["acknowledged_at"] and "3 次" in again["alarm_reason"]
    assert db.row("SELECT COUNT(*) AS n FROM ping_samples")["n"] == 0


def test_one_direction_saturation_ack_gap_recovery_and_recurrence(drill, monkeypatch):
    db, observe = drill
    # 1,000,000 B over 10 seconds on a 1 Mbit/s port is exactly 80%.
    step = 1_000_000
    observe(0)
    observe(10, step, 0)
    observe(20, step, step)
    observe(30, 0, 0)  # counter reset breaks the streak
    observe(40, step, 0)
    observe(50, step, step)
    assert not db.rows("SELECT * FROM risks")
    node, edge = observe(60, 2 * step, step)
    risk, = node["risks"]
    assert risk["rule_id"] == "high_utilization_r-0-1:3" and risk["state"] == "open"
    assert node["events"] == [] and node["state"] == edge["state"] == "healthy"

    monkeypatch.setenv("NMS_API_TOKEN", "temporary-drill")

    async def verify():
        app = create_app(Settings(db_path=db.path))
        async with app.router.lifespan_context(app):
            async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test/api/v1/",
                                   headers={"X-Admin-Token": "temporary-drill"}) as client:
                path = f"risks/{risk['risk_id']}"
                first = (await client.get(path)).json()["data"]
                assert first["evidence"]["consecutive_metric_ids"] == [5, 6, 7]
                assert first["evidence"]["in_util_pct"] == 80
                assert (await client.post(path + "/acknowledge")).json()["data"]["state"] == "acknowledged"
                observe(70, 2 * step, 2 * step)
                summary = (await client.get("overview")).json()["data"]["counts"]
                assert summary["unresolved_risks"] == 1
                assert summary["confirmed_alarms"] == summary["open_risks"] == 0
                node, _ = observe(131, 2 * step, 2 * step)  # a 61-second gap is invalid
                assert node["risks"][0]["state"] == "acknowledged"
                still = (await client.get(path)).json()["data"]
                assert still["evidence"]["consecutive_metric_ids"] == [6, 7, 8]
                assert still["resolved_at"] is None
                # Both directions fall just below 80%. Do not sum or round them first.
                low = 3 * step - 1
                assert not observe(141, low, low)[0]["risks"]
                closed = (await client.get(path)).json()["data"]
                assert closed["state"] == "resolved"
                assert [e["action"] for e in closed["events"]] == ["created", "acknowledged", "resolved"]
                for i in (1, 2, 3):
                    node, _ = observe(141 + i * 10, low, low + i * step)
                repeat, = node["risks"]
                assert repeat["risk_id"] != risk["risk_id"] and repeat["state"] == "open"
                summary = (await client.get("overview")).json()["data"]["counts"]
                assert summary["risks"] == 2 and summary["unresolved_risks"] == 1
                assert summary["events"] == summary["ping_samples"] == 0

    asyncio.run(verify())


def test_lower_layer_loss_requires_fresh_samples_and_correct_admin_state(drill):
    """Only ifOperStatus=7 means lower layer down. Unknown and dormant break the streak."""
    db, observe = drill
    for i, code in enumerate((7, 7, 4, 7, 7, 5, 7, 7)):
        node, edge = observe(i * 10, oper=code)
        assert not node["events"] and edge["state"] == "unknown"
    node, edge = observe(80, oper=7)
    assert edge["state"] == "critical" and node["state"] == "warning"
    assert service._status(7) is None  # ifAdminStatus must not inherit the operational mapping.
    assert observe(90, oper=1)[1]["state"] == "healthy"
    assert db.row("SELECT state FROM events")["state"] == "recovered"


def test_synthetic_link_loss_replays_through_router_pipeline(drill):
    db, observe = drill
    # ifOperStatus 7 means lowerLayerDown. Hold for four polls, then recover.
    steps = [(1, "healthy", "healthy", 0),
             (7, "healthy", "unknown", 0), (7, "healthy", "unknown", 0),
             (7, "warning", "critical", 1), (7, "warning", "critical", 1),
             (1, "healthy", "healthy", 0)]
    for index, (code, router, link, count) in enumerate(steps):
        node, edge = observe(index * 10, oper=code)
        assert (node["state"], edge["state"]) == (router, link)
        assert len([e for e in node["events"] if e["alarm_state"] == "confirmed"]) == count
    event, = db.rows("SELECT * FROM events")
    assert event["state"] == "recovered"
    assert len(json.loads(event["evidence_sample_ids"])) == 5
