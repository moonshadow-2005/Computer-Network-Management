"""P0 服务变化记录与风险状态留痕：schema v5、接口与审计字段。"""
from __future__ import annotations

import asyncio
import os
from dataclasses import replace

import pytest
from httpx import ASGITransport, AsyncClient

from app.core.config import Settings
from app.core.db import CURRENT_SCHEMA_VERSION, Database
from app.main import create_app
from app.modules.risk_audit import ACTIONS, ACTORS, record_risk_event, risk_events
from app.modules.security import record_service_check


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
