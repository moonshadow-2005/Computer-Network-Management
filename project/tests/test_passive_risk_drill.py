"""Offline passive-risk drill. Only synthetic metadata, no capture or network I/O."""
import asyncio
from dataclasses import replace
from types import SimpleNamespace

import pytest
from httpx import ASGITransport, AsyncClient

from app import main
from app.core.config import Settings
from app.core.db import Database, decode
from app.modules import risk_audit
from app.modules.scan_detection import ScanDetector, ScanPolicy, stamp


BASE = 1_767_225_600  # Fixed quarter-hour boundary, 2026-01-01 UTC
TARGET = "192.0.2.12"
SOURCE = "198.51.100.7"
POLICY = ScanPolicy(sensor_id="offline-drill", targets=(TARGET,), internal_networks=("192.0.2.0/24",))


def advance(sensor, offset, ports=()):
    """Advance the synthetic clock, preserving heartbeats between observations."""
    at = BASE + offset
    while sensor.last_tick + 10 < at:
        assert sensor.flush(sensor.last_tick + 10)
    for port in ports:
        sensor.observe(SOURCE, TARGET, port, at)
    assert sensor.flush(at)


@pytest.fixture
def db(tmp_path):
    database = Database(tmp_path / "passive-drill.sqlite3")
    database.initialize()
    return database


def test_passive_risk_api_lifecycle_across_capture_gap(db, monkeypatch):
    sensor = ScanDetector(db, replace(POLICY, quiet_seconds=315), BASE, data_source="sample")
    monkeypatch.setenv("NMS_API_TOKEN", "offline-drill")
    monkeypatch.setattr(main, "time", SimpleNamespace(time=lambda: sensor.last_tick))
    monkeypatch.setattr(risk_audit, "utc_now", lambda: stamp(sensor.last_tick))
    app = main.create_app(Settings(db_path=db.path))

    async def exercise(client):
        async def read(path):
            response = await client.get("/api/v1/" + path)
            assert response.status_code == 200
            return response.json()["data"]

        async def dashboard(pending, unresolved):
            counts = (await read("overview"))["counts"]
            assert (counts["open_risks"], counts["unresolved_risks"]) == (pending, unresolved)
            assert counts["sample_unresolved_risks"] == unresolved
            assert counts["scan_observations"] == counts["confirmed_alarms"] == 0

        advance(sensor, 1, [*range(10001, 10008), 10001])
        await dashboard(0, 0)
        advance(sensor, 2, [10008])
        await dashboard(1, 1)
        risk, = (await read("risks?state=open"))["items"]
        detail = f"risks/{risk['risk_id']}"
        assert risk["data_source"] == "sample"
        window, = (await read("security/scan-windows?matched=true&source_scope=external"))["items"]
        assert (window["syn_packets"], window["port_count"]) == (9, 8)
        for _ in range(2):
            response = await client.post(f"/api/v1/{detail}/acknowledge", headers={"X-Admin-Token": "offline-drill"})
            assert response.status_code == 200 and response.json()["data"]["state"] == "acknowledged"
        advance(sensor, 3, [10009])
        await dashboard(0, 1)
        assert (await read(detail))["evidence"]["distinct_ports"] == 9

        advance(sensor, 45)
        sensor.gap(BASE + 45, kernel_drops=1)
        advance(sensor, 359)  # 356 seconds since last match, but only 314 in good health.
        assert (await read("security/scan-status"))["items"][0]["effective_state"] == "degraded"
        await dashboard(0, 1)
        advance(sensor, 360)
        await dashboard(0, 0)
        closed = await read(detail)
        assert closed["state"] == "resolved" and closed["resolved_at"] == stamp(BASE + 360)
        assert "315 秒" in closed["evidence"]["resolution"]
        assert [(e["action"], e["actor"]) for e in closed["events"]] == [
            ("created", "system"), ("acknowledged", "token"), ("resolved", "system")]
        advance(sensor, 361, range(10001, 10009))
        await dashboard(1, 1)
        again, = (await read("risks?state=open"))["items"]
        assert again["risk_id"] != risk["risk_id"] and again["first_seen"] == stamp(BASE + 361)
        assert await read(detail) == closed

    async def run():
        async with app.router.lifespan_context(app):
            async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
                await exercise(client)

    asyncio.run(run())


def test_resolved_long_window_requires_fresh_evidence_in_same_quarter_hour(db):
    sensor = ScanDetector(db, POLICY, BASE, data_source="sample")
    advance(sensor, 1, range(10001, 10008))
    advance(sensor, 61, range(10008, 10015))
    advance(sensor, 121, range(10015, 10021))
    advance(sensor, 421)
    original, = db.rows("SELECT * FROM risks")
    assert original["state"] == "resolved"
    assert decode(original["evidence"])["sustained"]

    advance(sensor, 422, [10001])
    assert db.rows("SELECT * FROM risks") == [original]
    aggregate, = db.rows("SELECT * FROM scan_windows WHERE matched=1")
    assert aggregate["window_seconds"] == 900 and aggregate["syn_packets"] == 21
    advance(sensor, 423, range(10002, 10008))
    advance(sensor, 481, range(10008, 10015))
    advance(sensor, 541, range(10015, 10020))
    assert db.rows("SELECT * FROM risks") == [original]
    advance(sensor, 542, [10020])
    again, = db.rows("SELECT * FROM risks WHERE state='open'")
    assert again["first_seen"] == stamp(BASE + 422) > original["resolved_at"]
    evidence = decode(again["evidence"])
    assert evidence["syn_packets"] == evidence["distinct_ports"] == 20
    assert evidence["active_minutes"] == 3 and evidence["window_seconds"] == 900


@pytest.mark.parametrize("changes", [{"targets": ("192.0.2.13",)}, {"interface": "other"}])
def test_restarting_outside_previous_scope_does_not_clear_risk(db, changes):
    policy = replace(POLICY, interface="original")
    initial = ScanDetector(db, policy, BASE, data_source="sample")
    advance(initial, 1, range(10001, 10009))
    replacement = ScanDetector(db, replace(policy, **changes), BASE + 2, data_source="sample")
    advance(replacement, 302)
    assert initial.flush(BASE + 302) is False
    assert db.row("SELECT state FROM risks")["state"] == "open"
    restored = ScanDetector(db, policy, BASE + 303, data_source="sample")
    advance(restored, 602)
    assert db.row("SELECT state FROM risks")["state"] == "open"
    advance(restored, 603)
    assert db.row("SELECT state FROM risks")["state"] == "resolved"
