"""Independent alerts use in-process HTTP, an isolated database and synthetic observations."""
import asyncio
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace

import pytest
from httpx import ASGITransport, AsyncClient

from app import service
from app.core.config import Settings
from app.core.db import Database, decode
from app.main import create_app
from app.modules import independent_alerts as alerts
from app.modules.discovery import store_inventory
from app.modules.fault_config import record_ping
from app.modules.risk_audit import risk_events
from app.modules.security import record_service_check


def at(seconds):
    return (datetime(2026, 12, 26, tzinfo=timezone.utc) + timedelta(seconds=seconds)).isoformat()


@pytest.fixture
def db(tmp_path):
    database = Database(tmp_path / "isolated.db")
    database.initialize()
    return database


def risks(db, rule, source="live"):
    return db.rows("SELECT * FROM risks WHERE rule_id=? AND data_source=? ORDER BY risk_id", (rule, source))


@pytest.fixture
def acknowledge(db, monkeypatch):
    """Exercise the same protected route as the UI and check its audit log after recovery."""
    monkeypatch.setenv("NMS_API_TOKEN", "temporary")
    ids = []

    def ack(rule):
        risk, = risks(db, rule)
        assert risk["state"] == "open"
        rid = risk["risk_id"]
        ids.append(rid)

        async def exercise():
            app = create_app(Settings(db_path=db.path))
            async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
                url = f"/api/v1/risks/{rid}/acknowledge"
                assert (await client.post(url)).status_code == 401
                client.headers["X-Admin-Token"] = "temporary"
                for _ in range(2):
                    response = await client.post(url)
                    assert response.json()["data"]["state"] == "acknowledged"
        asyncio.run(exercise())
        return risks(db, rule)[0]

    yield ack
    assert ids
    for rid in ids:
        assert [e["action"] for e in risk_events(db, rid)] == ["created", "acknowledged", "resolved"]


def test_only_explicitly_required_services_and_real_refusals_can_trigger(db, monkeypatch):
    monkeypatch.setenv("NMS_API_TOKEN", "temporary")
    observed = iter(("closed", "unavailable", "closed", "closed", "unavailable", "open"))
    monkeypatch.setattr("app.main.check_tcp", lambda *_: (next(observed), None))

    async def run():
        app = create_app(Settings(db_path=db.path, enable_live=True, enable_service_probe=True))
        async with app.router.lifespan_context(app):
            async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test/api/v1/") as client:
                target = {"device_id": "host-1", "port": 8001}
                payload = {**target, "allowed": True, "note": "关键设备的一般服务"}
                assert (await client.post("service-baselines", json=payload)).status_code == 401
                client.headers["X-Admin-Token"] = "temporary"
                assert (await client.post("service-baselines", json=payload)).status_code == 200
                assert (await client.post("security/probe", json=target)).json()["data"]["risk_id"] is None
                payload["note"] = alerts.REQUIRED_MARKER + " test"
                assert (await client.post("service-baselines", json=payload)).status_code == 200
                assert (await client.post("security/probe", json=target)).json()["data"]["state"] == "unavailable"
                assert (await client.get("risks")).json()["data"]["items"] == []
                rid = (await client.post("security/probe", json=target)).json()["data"]["risk_id"]
                assert rid
                detail = f"risks/{rid}"
                for _ in range(2):
                    response = await client.post(detail + "/acknowledge")
                    assert response.json()["data"]["state"] == "acknowledged"
                for expected in ("closed", "unavailable"):
                    assert (await client.post("security/probe", json=target)).json()["data"]["state"] == expected
                record_service_check(db, "host-1", 8001, "open", data_source="sample")
                counts = (await client.get("overview")).json()["data"]["counts"]
                assert counts["unresolved_risks"] == 1
                assert counts["open_risks"] == counts["confirmed_alarms"] == 0
                assert (await client.post("security/probe", json=target)).json()["data"]["state"] == "open"
                resolved = (await client.get(detail)).json()["data"]
                assert resolved["state"] == "resolved" and resolved["rule_id"] == "critical_service_closed_tcp_8001"
                assert resolved["evidence"]["trigger"]["check_id"] == 3
                assert resolved["evidence"]["recovery"]["observed_state"] == "open"
                assert [r["action"] for r in resolved["events"]] == ["created", "acknowledged", "resolved"]
    asyncio.run(run())


def test_critical_check_does_not_reopen_by_older_evidence(db):
    with db.connect() as conn:
        conn.execute("""INSERT INTO service_baselines(device_id,port,allowed,note)
                       VALUES ('host-1', 8001, 1, ?)""", (alerts.REQUIRED_MARKER,))
    for seconds, state in [(10, "closed"), (5, "open"), (11, "closed"), (12, "open"), (9, "closed")]:
        record_service_check(db, "host-1", 8001, state, observed_at=at(seconds))
    risk, = risks(db, "critical_service_closed_tcp_8001")
    assert risk["state"] == "resolved" and risk["resolved_at"] == at(12)
    record_service_check(db, "host-1", 8001, "closed", observed_at=at(13))
    assert len(risks(db, risk["rule_id"])) == 2


def test_route_baseline_persists_and_requires_two_matching_complete_reads(db, acknowledge):
    initial = {"destination":"0.0.0.0", "mask":"0.0.0.0", "next_hop":"192.168.0.1", "interface_id":"r-0-1:1"}
    local = {"destination":"192.168.1.0", "mask":"255.255.255.0", "next_hop":"0.0.0.0", "interface_id":"r-0-1:2"}
    modified = {**initial, "next_hop":"192.168.0.2"}

    def feed(t, table, source="live"):
        with Database(db.path).connect() as conn:
            alerts.check_routes(conn, "r-0-1", at(t), table, source)
    feed(0, [initial, local])
    feed(1, [local, initial])
    feed(2, [local])
    feed(3, None)
    feed(4, [local])
    feed(5, [{**local, "mask": None}])
    feed(6, [modified, local])
    feed(7, [local])
    feed(7, [local])
    feed(8, [local], "sample")
    assert not risks(db, "route_change")
    feed(9, [local])
    first, = risks(db, "route_change")
    assert first["state"] == "open"
    assert decode(first["evidence"])["changes"] == [
        {"prefix":"0.0.0.0/0", "before":["192.168.0.1", "r-0-1:1"], "after":None}]
    first = acknowledge("route_change")
    feed(10, [])
    feed(11, [local, initial], "sample")
    assert risks(db, "route_change") == [first]
    feed(12, [local, initial])
    assert risks(db, "route_change")[0]["state"] == "resolved"
    feed(13, [local, modified])
    feed(200, [modified, local])
    assert len(risks(db, "route_change")) == 1
    feed(201, [modified, local])
    assert len(risks(db, "route_change")) == 2


def test_duplicate_address_requires_two_overlapping_complete_inventories(db, acknowledge):
    first, second = "r-0-1", "r-0-2"
    rule = "ip_address_conflict_192.168.0.9"

    def feed(device, t, address="192.168.0.9", status="ok", source="live"):
        iid = device + ":3"
        with db.connect() as conn:
            conn.execute("""INSERT OR IGNORE INTO interfaces(interface_id,device_id,if_index,query_status,data_source)
                           VALUES (?,?,3,'ok',?)""", (iid, device, source))
        row = {"address":address, "if_index":3, "interface_id":iid,
               "mask":"255.255.255.0", "network":"192.168.0.0/24"}
        store_inventory(db, device, at(t), [row], status, data_source=source)
        alerts.check_address_conflicts(db, at(t), source)

    for t in (0, 1):
        feed(first, t)
        feed("host-1", t)  # an alias of the first node
        feed(second, t, source="sample")
    assert not risks(db, rule)
    feed(second, 5)
    feed(second, 6)
    assert not risks(db, rule)  # first node was seen only before second node
    feed(first, 7)
    event, = risks(db, rule)
    assert decode(event["evidence"])["devices"] == [first, second]
    event = acknowledge(rule)
    alerts.check_address_conflicts(db, at(8))
    feed(second, 9, status="partial")
    feed(first, 10, address="192.168.0.10")
    alerts.check_address_conflicts(db, at(200))
    assert risks(db, rule) == [event]
    feed(second, 210)
    assert risks(db, rule) == [event]  # other inventory is stale
    feed(first, 211, address="192.168.0.10")
    assert risks(db, rule)[0]["state"] == "resolved"
    for t in (220, 230):
        feed(first, t)
        feed(second, t)
    assert len(risks(db, rule)) == 2


def test_collector_latency_and_jitter_streaks(db, acknowledge, monkeypatch):
    collector = service.CollectorService(db, Settings(db_path=db.path))
    target = db.row("SELECT * FROM devices WHERE device_id='host-1'")

    def feed(t, rtt, source="live"):
        measurement = dict(query_status="ok" if rtt is not None else "timeout", packets_sent=2,
                           packets_received=2 if rtt is not None else None, rtt_ms=rtt,
                           loss_pct=0 if rtt is not None else None, error=None)
        if source == "live":
            monkeypatch.setattr(service, "utc_now", lambda: at(t))
            monkeypatch.setattr(service.ping, "probe", lambda *a: measurement)
            collector._host(target)
        else:
            sample = record_ping(db, target["device_id"], target["address"], at(t), measurement, data_source=source)
            alerts.check_latency(db, target["device_id"], sample["sample_id"], source)

    for t, value in enumerate((100, 101, None, 100, 100)):
        feed(t, value)
    assert not risks(db, "sustained_latency")
    feed(5, 100)
    acknowledge("sustained_latency")
    feed(6, None)
    feed(7, 10, "sample")
    feed(8, 10, "sample")
    feed(9, 10)
    assert risks(db, "sustained_latency")[0]["state"] == "acknowledged"
    feed(10, 60)
    assert risks(db, "sustained_latency")[0]["state"] == "resolved"
    feed(11, 10)
    assert not risks(db, "sustained_jitter")
    feed(12, 60)
    risk, = risks(db, "sustained_jitter")
    assert decode(risk["evidence"])["values_ms"] == [50, 50, 50]
    acknowledge("sustained_jitter")
    feed(13, 60)
    feed(240, 60)  # gap cannot resolve
    feed(241, 60)
    assert risks(db, "sustained_jitter")[0]["state"] == "acknowledged"
    feed(242, 60)
    assert risks(db, "sustained_jitter")[0]["state"] == "resolved"
    assert not db.rows("SELECT * FROM events")


def test_snmp_timeout_only_counts_failed_first_get(db, acknowledge, monkeypatch):
    collector = service.CollectorService(db, Settings(db_path=db.path, snmp_community="fake"))
    target = db.row("SELECT * FROM devices WHERE device_id='r-0-1'")
    snmp = SimpleNamespace()
    monkeypatch.setattr(service, "SnmpClient", lambda *a: snmp)
    monkeypatch.setattr(collector, "_host", lambda *a: {"status":"ok"})

    def feed(t, error=None):
        monkeypatch.setattr(service, "utc_now", lambda: at(t))

        def read(*_):
            if error:
                raise service.SnmpError(error)
            return SimpleNamespace(value=100000 + t * 100)

        snmp.get = read
        snmp.walk = lambda *args: []  # table unavailable after a valid uptime
        assert collector._collect_device(target)["status"] == "error"

    timeout = "SNMP query timed out"
    for t, error in enumerate((timeout, timeout, "bad response", timeout, timeout)):
        feed(t, error)
    assert not risks(db, "snmp_unreachable")
    feed(5, timeout)
    acknowledge("snmp_unreachable")
    feed(6, timeout)
    active, = risks(db, "snmp_unreachable")
    assert decode(active["evidence"])["timeout_times"] == [at(4), at(5), at(6)]
    feed(7, "bad response")
    assert risks(db, "snmp_unreachable")[0] == active
    feed(8)
    assert risks(db, "snmp_unreachable")[0]["state"] == "resolved"
    assert [e["action"] for e in risk_events(db, active["risk_id"])] == ["created", "acknowledged", "resolved"]
    assert "fake" not in str(active)


def test_uptime_wrap_gaps_reboots_and_stabilization(db, acknowledge):
    def feed(t, ticks):
        alerts.check_snmp(db, "r-0-1", at(t), "ok", ticks)

    feed(0, 2 ** 32 - 400)
    feed(5, 100)  # plausible TimeTicks wrap
    feed(10, 600)
    feed(191, 10)  # stale prior sample
    feed(201, 1010)
    assert not risks(db, "snmp_uptime_reset")
    feed(202, 5)
    feed(201, 1)
    feed(203, 105)
    feed(204, None)
    feed(205, 305)
    event, = risks(db, "snmp_uptime_reset")
    assert event["state"] == "open" and decode(event["evidence"])["previous_ticks"] == 1010
    acknowledge("snmp_uptime_reset")
    feed(206, 405)
    assert risks(db, "snmp_uptime_reset")[0]["state"] == "resolved"

def test_repeated_unknown_observations_cannot_bridge_uptime_gap(db):
    for t, status, ticks in [(0, "ok", 70000), (140, "timeout", None), (190, "ok", 50)]:
        alerts.check_snmp(db, "r-0-1", at(t), status, ticks)
    assert not risks(db, "snmp_uptime_reset")
