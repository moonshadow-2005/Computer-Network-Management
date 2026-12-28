"""P0 服务变化记录与风险状态留痕：schema v5、接口与审计字段。"""
from __future__ import annotations

import asyncio
import os
import threading
import time
from dataclasses import replace

import pytest
from httpx import ASGITransport, AsyncClient

from app.core.config import Settings
from app.core.db import CURRENT_SCHEMA_VERSION, Database
from app.main import create_app
from app.modules.risk_audit import ACTIONS, ACTORS, record_risk_event, risk_events
from app.modules.perf_accounting import record_counter
from app.modules.scan_detection import ScanDetector, ScanPolicy
from app.modules.security import record_service_check, record_utilization_risk


@pytest.fixture
def database(tmp_path):
    db = Database(tmp_path / "nms.sqlite3")
    db.initialize()
    with db.connect() as conn:
        conn.execute(
            """INSERT INTO service_baselines(device_id,port,allowed,note,data_source)
               VALUES ('dev',5201,0,'样例：不应开放','configured')"""
        )
    return db


def states(database, device_id="dev"):
    return [row["state"] for row in database.rows(
        "SELECT state FROM service_checks WHERE device_id=? ORDER BY check_id", (device_id,))]


def changes(database, device_id="dev"):
    return database.rows(
        "SELECT * FROM service_changes WHERE device_id=? ORDER BY change_id", (device_id,))


def test_service_check_records_changes_only_when_state_changes(database):
    first = record_service_check(database, "dev", 5201, "closed", observed_at="2026-10-13T09:00:00Z")
    assert first["protocol"] == "tcp"
    assert first["change_type"] == "first_observed"
    assert record_service_check(database, "dev", 5201, "closed",
                                observed_at="2026-10-13T09:00:10Z")["change_id"] is None
    opened = record_service_check(database, "dev", 5201, "open", observed_at="2026-10-13T09:00:20Z")
    assert (opened["change_type"], opened["change_id"]) == ("opened", 2)
    closed = record_service_check(database, "dev", 5201, "closed", observed_at="2026-10-13T09:00:30Z")
    assert closed["change_type"] == "closed"
    unknown = record_service_check(database, "dev", 5201, "unavailable",
                                   error="TCP connect did not confirm port state",
                                   observed_at="2026-10-13T09:00:40Z")
    assert unknown["change_type"] == "unavailable"
    records = changes(database)
    assert [(item["change_type"], item["from_state"], item["to_state"]) for item in records] == [
        ("first_observed", None, "closed"),
        ("opened", "closed", "open"),
        ("closed", "open", "closed"),
        ("unavailable", "closed", "unavailable"),
    ]
    assert all(item["protocol"] == "tcp" and item["data_source"] == "live" for item in records)


def test_service_check_requires_supported_protocol_and_known_state(database):
    with pytest.raises(ValueError):
        record_service_check(database, "dev", 5201, "open", protocol="udp")
    with pytest.raises(ValueError):
        record_service_check(database, "dev", 5201, "maybe")
    with pytest.raises(LookupError):
        record_service_check(database, "dev", 22, "open")
    assert database.rows("SELECT * FROM service_checks") == []


def test_risk_events_created_acknowledged_and_resolved(database, monkeypatch):
    monkeypatch.setenv("NMS_API_TOKEN", "risk-events-token")
    record_service_check(database, "dev", 5201, "open", observed_at="2026-10-13T09:00:00Z")
    risk = database.row("SELECT * FROM risks WHERE rule_id='unexpected_open_tcp_5201'")
    events = risk_events(database, risk["risk_id"])
    assert [(item["action"], item["from_state"], item["to_state"], item["actor"]) for item in events] == [
        ("created", None, "open", "system"),
    ]

    async def verify():
        app = create_app(replace(Settings(), db_path=database.path))
        async with app.router.lifespan_context(app):
            async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
                detail = (await client.get(f"/api/v1/risks/{risk['risk_id']}")).json()["data"]
                assert [item["action"] for item in detail["events"]] == ["created"]
                assert detail["events"][0]["actor"] == "system"
                assert "actor" in detail["event_note"]
                assert (await client.post(
                    f"/api/v1/risks/{risk['risk_id']}/acknowledge")).status_code == 401
                acknowledged = await client.post(
                    f"/api/v1/risks/{risk['risk_id']}/acknowledge",
                    headers={"X-Admin-Token": "risk-events-token"},
                )
                assert acknowledged.status_code == 200
                assert acknowledged.json()["data"]["state"] == "acknowledged"
                repeated = await client.post(
                    f"/api/v1/risks/{risk['risk_id']}/acknowledge",
                    headers={"X-Admin-Token": "risk-events-token"},
                )
                assert repeated.json()["data"] == acknowledged.json()["data"]

    asyncio.run(verify())
    record_service_check(database, "dev", 5201, "closed", observed_at="2026-10-13T09:01:00Z")
    final = database.row("SELECT * FROM risks WHERE risk_id=?", (risk["risk_id"],))
    assert final["state"] == "resolved"
    assert [item["action"] for item in risk_events(database, risk["risk_id"])] == [
        "created", "acknowledged", "resolved"]


def test_risk_event_validation():
    assert ACTORS == ("token", "local-gateway", "system")
    assert ACTIONS == ("created", "acknowledged", "resolved")


def test_service_changes_api_filters_and_note(database):
    record_service_check(database, "dev", 5201, "closed", observed_at="2026-10-13T09:00:00Z")
    record_service_check(database, "dev", 5201, "open", observed_at="2026-10-13T09:00:20Z")

    async def verify():
        app = create_app(replace(Settings(), db_path=database.path))
        async with app.router.lifespan_context(app):
            async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
                result = (await client.get("/api/v1/security/service-changes")).json()
                assert result["data"]["total"] == 2
                assert [item["change_type"] for item in result["data"]["items"]] == ["opened", "first_observed"]
                assert "不表示发现" in result["data"]["note"]
                only_open = await client.get(
                    "/api/v1/security/service-changes",
                    params={"device_id": "dev", "port": 5201, "change_type": "opened"},
                )
                assert [item["change_type"] for item in only_open.json()["data"]["items"]] == ["opened"]
                assert (await client.get(
                    "/api/v1/security/service-changes", params={"change_type": "bad"})).status_code == 422
                assert (await client.get(
                    "/api/v1/security/service-changes",
                    params={"from": "2026-10-13T09:00:21Z", "to": "2026-10-13T09:01:00Z"},
                )).json()["data"]["total"] == 0
                policy = (await client.get("/api/v1/security/policy")).json()
                assert policy["data_source"] == "configured"
                assert policy["data"]["risk_level"] == "warning"
                assert policy["data"]["service_probe"]["protocols"] == ["tcp"]

    asyncio.run(verify())


def test_service_baseline_delete_keeps_history(database, monkeypatch):
    monkeypatch.setenv("NMS_API_TOKEN", "baseline-token")
    record_service_check(database, "dev", 5201, "open", observed_at="2026-10-13T09:00:00Z")

    async def verify():
        app = create_app(replace(Settings(), db_path=database.path))
        async with app.router.lifespan_context(app):
            async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
                headers = {"X-Admin-Token": "baseline-token"}
                assert (await client.delete("/api/v1/service-baselines/dev/5201")).status_code == 401
                assert (await client.delete("/api/v1/service-baselines/dev/22",
                                            headers=headers)).status_code == 404
                assert (await client.delete("/api/v1/service-baselines/dev/0",
                                            headers=headers)).status_code == 422
                deleted = await client.delete("/api/v1/service-baselines/dev/5201", headers=headers)
                assert deleted.status_code == 200
                assert deleted.json()["data"]["deleted"] is True
                assert "历史" in deleted.json()["data"]["note"]
                assert (await client.delete("/api/v1/service-baselines/dev/5201",
                                            headers=headers)).status_code == 404

    asyncio.run(verify())
    assert database.rows("SELECT * FROM service_baselines") == []
    assert states(database) == ["open"]
    assert database.row("SELECT state FROM risks")["state"] == "open"
    with pytest.raises(LookupError):
        record_service_check(database, "dev", 5201, "open")


@pytest.mark.skipif(os.name == "nt", reason="迁移备份 chmod 0600 在 Windows 不生效，需在 Linux/WSL 验证")
def test_v4_migration_adds_protocol_and_audit_tables(tmp_path):
    path = tmp_path / "legacy.sqlite3"
    database = Database(path)
    database.initialize()
    with database.connect() as db:
        db.execute("DROP TABLE service_changes")
        db.execute("DROP TABLE risk_events")
        db.execute("ALTER TABLE service_baselines DROP COLUMN protocol")
        db.execute("ALTER TABLE service_checks DROP COLUMN protocol")
        db.execute("PRAGMA user_version=4")
    migrated = Database(path)
    migrated.initialize()
    assert migrated.row("PRAGMA user_version")["user_version"] == CURRENT_SCHEMA_VERSION
    baseline_columns = [row["name"] for row in migrated.rows("PRAGMA table_info(service_baselines)")]
    check_columns = [row["name"] for row in migrated.rows("PRAGMA table_info(service_checks)")]
    assert "protocol" in baseline_columns and "protocol" in check_columns
    assert migrated.rows("SELECT * FROM service_changes") == []
    assert migrated.rows("SELECT * FROM risk_events") == []
    assert list((path.parent / "backups").glob("*.sqlite3"))


@pytest.mark.parametrize("change", ["delete", "replace"])
def test_probe_rejects_stale_baseline_without_history(database, monkeypatch, change):
    monkeypatch.setenv("NMS_API_TOKEN", "fixture")
    entered, resume = threading.Event(), threading.Event()

    def blocked_check(*args):
        entered.set()
        assert resume.wait(5)
        return "open", None

    monkeypatch.setattr("app.main.check_tcp", blocked_check)

    async def exercise():
        app = create_app(Settings(db_path=database.path, enable_live=True, enable_service_probe=True))
        async with app.router.lifespan_context(app):
            async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test",
                                   headers={"X-Admin-Token": "fixture"}) as client:
                target = {"device_id": "host-1", "port": 5201}
                baselines = "/api/v1/service-baselines"
                assert (await client.post(baselines, json={**target, "allowed": False})).status_code == 200
                pending = asyncio.create_task(client.post("/api/v1/security/probe", json=target))
                try:
                    assert await asyncio.to_thread(entered.wait, 3)
                    if change == "delete":
                        response = await client.delete(baselines + "/host-1/5201")
                    else:
                        response = await client.post(baselines, json={**target, "allowed": True})
                    assert response.status_code == 200
                finally:
                    resume.set()
                stale = await pending
                assert stale.status_code == 409
                assert stale.json()["error"]["code"] == "CONFLICT"

    asyncio.run(exercise())
    for table in ("service_checks", "service_changes", "risks", "risk_events"):
        assert database.rows(f"SELECT * FROM {table}") == []


@pytest.mark.parametrize(("hint", "actor"), [("local-gateway", "local-gateway"), ("system", "token")])
def test_audit_actor_is_a_hint_and_late_ack_preserves_resolution(database, monkeypatch, hint, actor):
    monkeypatch.setenv("NMS_API_TOKEN", "fixture")
    monkeypatch.setattr("app.main.check_tcp", lambda *_: ("open", None))

    async def exercise():
        app = create_app(Settings(db_path=database.path, enable_live=True, enable_service_probe=True))
        async with app.router.lifespan_context(app):
            async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test",
                                   headers={"X-NMS-Actor": hint}) as client:
                target = {"device_id": "host-1", "port": 5201}
                headers = {"X-Admin-Token": "fixture"}
                await client.post("/api/v1/service-baselines", headers=headers, json={**target, "allowed": False})
                resp = await client.post("/api/v1/security/probe", headers=headers, json=target)
                risk_id = resp.json()["data"]["risk_id"]
                path = f"/api/v1/risks/{risk_id}/acknowledge"
                assert (await client.post(path)).status_code == 401
                assert (await client.post(path, headers=headers)).json()["data"]["state"] == "acknowledged"
                record_service_check(database, "host-1", 5201, "closed")
                assert (await client.post(path, headers=headers)).json()["data"]["state"] == "resolved"
                assert [(e["action"], e["actor"]) for e in risk_events(database, risk_id)] == [
                    ("created", actor), ("acknowledged", actor), ("resolved", "system")]

    asyncio.run(exercise())


def test_recovery_note_matches_single_low_utilization_sample(database):
    with database.connect() as conn:
        conn.execute("""INSERT INTO interfaces(interface_id,device_id,if_index,query_status,data_source)
                        VALUES ('r-0-1:2','r-0-1',2,'ok','live')""")
    # Three valid 90% readings followed by exactly one 20% reading.
    for index, value in enumerate([0, 1_125_000, 2_250_000, 3_375_000, 3_625_000]):
        sample = record_counter(database, "r-0-1:2", value, value,
                                f"2026-10-13T10:00:{index * 10:02d}Z", index * 1000,
                                reference_speed_bps=1_000_000)
        risk_id = record_utilization_risk(database, "r-0-1", "r-0-1:2", sample["metric_id"])
    history = risk_events(database, risk_id)
    assert [e["action"] for e in history] == ["created", "resolved"]
    assert f"当前有效采样 #{sample['metric_id']}" in history[-1]["note"]
    assert "同一参考带宽" in history[-1]["note"]


def test_policy_uses_real_sensor_config_and_marks_stale_or_missing(database, monkeypatch):
    monkeypatch.setenv("NMS_SCAN_FAST_PORTS", "99")  # The app and sensor have separate environments.
    now = time.time()

    async def exercise():
        app = create_app(Settings(db_path=database.path))
        async with app.router.lifespan_context(app):
            async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
                async def policy():
                    return (await client.get("/api/v1/security/policy")).json()["data"]["scan"]

                sample = ScanPolicy(sensor_id="demo", targets=("192.0.2.10",), fast_ports=77)
                ScanDetector(database, sample, now, data_source="sample").flush(now)
                defaults = await policy()
                assert defaults["source"] == "defaults" and defaults["fast_port_threshold"] == 8
                sensor = replace(sample, sensor_id="actual", fast_ports=11, slow_ports=27,
                                 slow_minutes=4, quiet_seconds=420)
                ScanDetector(database, sensor, now - 60).flush(now - 60)
                old = await policy()
                assert old["source"] == "last_report" and old["fast_port_threshold"] == 11
                ScanDetector(database, sensor, now).flush(now)
                active = await policy()
                assert active["source"] == "sensor" and active["sensor_id"] == "actual"
                assert (active["fast_port_threshold"], active["slow_port_threshold"],
                        active["slow_active_minutes"], active["quiet_seconds"]) == (11, 27, 4, 420)

    asyncio.run(exercise())
