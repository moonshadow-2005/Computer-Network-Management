"""Use a private SQLite fixture and fake counter readings; no network or device writes."""
import asyncio
import sqlite3
from datetime import datetime, timedelta
from types import SimpleNamespace

import pytest
from httpx import ASGITransport, AsyncClient

from app.core.config import Settings
from app.core.db import Database, decode
from app.main import create_app
from app.modules import capacity
from app.modules.perf_accounting import record_counter
from app.modules.security import record_utilization_risk
from app.service import CollectorService, IF_INDEX, IF_SPEED, SYS_UPTIME
from deploy.local_gateway import WRITE_PATHS


PORT = "r-0-1:3"
URL = "/api/v1/interfaces/reference-speed"
AUTH = {"X-Admin-Token": "fixture-admin"}


def at(i):
    return (datetime(2026, 10, 13, 9) + timedelta(seconds=i * 10)).isoformat() + "Z"


@pytest.fixture
def database(tmp_path, monkeypatch):
    monkeypatch.setenv("NMS_API_TOKEN", AUTH["X-Admin-Token"])
    db = Database(tmp_path / "capacity.sqlite3")
    db.initialize()
    with db.connect() as conn:
        conn.executemany("""INSERT INTO interfaces(interface_id,device_id,if_index,
            reference_speed_bps,query_status,data_source) VALUES(?,?,3,?,'ok','live')""",
                         [(PORT, "r-0-1", 100_000_000), ("dev:3", "dev", None)])
    return db


def client(db):
    app = create_app(Settings(db_path=db.path))
    return AsyncClient(transport=ASGITransport(app=app), base_url="http://fixture")


def test_settings_authorization_validation_and_limits(database):
    assert WRITE_PATHS["PUT"].fullmatch(URL)
    assert not WRITE_PATHS["PUT"].fullmatch(URL + "/extra")
    assert not WRITE_PATHS["POST"].fullmatch(URL)

    async def check():
        async with client(database) as api:
            body = {"interface_id": PORT, "mbps": 1.25}
            assert (await api.put(URL, json=body)).status_code == 401
            assert (await api.put(URL, json=body, headers={"X-Admin-Token":"wrong"})).status_code == 401
            api.headers.update(AUTH)
            for bad in ({"mbps": 0}, {"mbps": -1}, {"mbps": True}, {"mbps": "1.2"},
                        {"mbps": 2**32}, {"mbps": 0.0000001}, {"override": True}):
                assert (await api.put(URL, json={**body, **bad})).status_code == 422
            assert (await api.put(URL, json={"interface_id": PORT})).status_code == 422
            assert (await api.put(URL, json=dict(body, interface_id="absent"))).status_code == 404
            assert not database.rows("SELECT * FROM interface_references")
            result = (await api.put(URL, json=body)).json()["data"]
            assert result["effective_reference_bps"] == result["configured_reference_bps"] == 1_250_000
            assert result["reference_source"] == "configured" and result["reference_updated_at"]
            assert result["reference_speed_bps"] == 100_000_000
            capped = await api.put(URL, json=dict(body, mbps=None))
            assert capped.status_code == 429 and "Retry-After" in capped.headers
            assert (await api.put("/api/v1/settings/write-limits", json={})).status_code == 429
    asyncio.run(check())


def test_inventory_refresh_clear_persistence_and_historical_basis(database):
    async def check():
        async with client(database) as api:
            async def change(value):
                response = await api.put(URL, headers=AUTH, json={"interface_id": PORT, "mbps": value})
                assert response.status_code == 200
                return response.json()["data"]

            def collect(i, raw):
                return record_counter(database, PORT, i*1_125_000, 0, at(i), i*1000, reference_speed_bps=raw)

            collect(0, None)
            collect(1, None)
            collect(2, 100_000_000)
            before = database.rows("SELECT * FROM metric_samples ORDER BY metric_id")
            await change(1)
            with database.connect() as db:
                db.execute("UPDATE interfaces SET reference_speed_bps=200000000 WHERE interface_id=?", (PORT,))
            database.initialize()
            assert database.row("PRAGMA user_version")["user_version"] == 5
            items = (await api.get("/api/v1/interfaces")).json()["data"]["items"]
            dev, router = items
            assert dev["reference_source"] == "unknown" and dev["effective_reference_bps"] is None
            assert router["effective_reference_bps"] == 1_000_000
            assert router["reference_speed_bps"] == 200_000_000
            collect(3, 200_000_000)
            cleared = await change(None)
            assert cleared["effective_reference_bps"] == 200_000_000
            assert cleared["reference_source"] == "snmp" and cleared["configured_reference_bps"] is None
            collect(4, 200_000_000)
            rows = (await api.get("/api/v1/metrics")).json()["data"]["items"]
            assert [r["reference_source"] for r in rows] == ["snmp","configured","snmp","unknown","unknown"]
            assert [r["in_util_pct"] for r in rows] == [0.45,90,0.9,None,None]
            assert rows[1]["reference_speed_bps"] == 1_000_000
            assert database.rows("SELECT * FROM metric_samples ORDER BY metric_id LIMIT 3") == before
    asyncio.run(check())


def test_legacy_metrics_do_not_inherit_current_inventory_or_overrides(database):
    with database.connect() as db:
        db.execute("DROP TABLE metric_references")
        db.execute("DROP TABLE interface_references")
        db.execute("""INSERT INTO metric_samples(interface_id,sampled_at,valid,in_util_pct,
            source_sample_ids,data_source) VALUES(?,?,1,91,'[]','live')""", (PORT, at(1)))
    database.initialize()
    capacity.configure(database, PORT, 1)
    rows = database.rows("SELECT * FROM metric_samples")
    with database.connect(read_only=True) as db:
        capacity.annotate_metrics(db, rows)
    assert rows[0]["reference_source"] == "legacy"
    assert rows[0]["reference_speed_bps"] is None and rows[0]["in_util_pct"] == 91


@pytest.mark.parametrize("first", [None, 0.9])
def test_risk_requires_three_consecutive_intervals_on_one_basis(database, first):
    # Both a change of speed and a change of origin restart the streak.
    def measure(i, raw=1_000_000):
        metric = record_counter(database, PORT, i*1_125_000, 0, at(i), i*1000, reference_speed_bps=raw)
        return record_utilization_risk(database, "r-0-1", PORT, metric["metric_id"])
    if first:
        capacity.configure(database, PORT, first)
    assert [measure(i) for i in range(3)] == [None]*3
    capacity.configure(database, PORT, 1)
    assert measure(3) is None and measure(4) is None
    opened = measure(5)
    assert opened is not None
    evidence = decode(database.row("SELECT evidence FROM risks")["evidence"])
    assert evidence["consecutive_metric_ids"] == [4, 5, 6]
    assert evidence["reference_source"] == "configured" and evidence["reference_speed_bps"] == 1_000_000
    capacity.configure(database, PORT, None)
    assert measure(6, None) == opened
    assert database.row("SELECT state FROM risks")["state"] == "open"
    for index in (7, 8):
        assert measure(index, 2_000_000) == opened
        assert database.row("SELECT state FROM risks")["state"] == "open"
    assert measure(9, 2_000_000) == opened
    risk = database.row("SELECT state, evidence FROM risks")
    assert risk["state"] == "resolved"
    reason = decode(risk["evidence"])
    assert reason["resolution_reason"] == "reference_reassessed"
    assert reason["previous_reference_bps"] == 1_000_000
    assert reason["reference_speed_bps"] == 2_000_000
    assert reason["trigger_metric_ids"] == [4, 5, 6]
    assert reason["review_metric_ids"] == [8, 9, 10]
    assert "不能证明实际流量下降" in reason["resolution"]


def test_incomplete_interval_breaks_streak(database):
    for i in range(4):
        metric = record_counter(database, PORT, i*1_125_000, 0, at(i), i*1000, reference_speed_bps=1_000_000)
    with database.connect() as db:
        db.execute("UPDATE metric_samples SET out_util_pct=NULL WHERE sampled_at=?", (at(2),))
    assert record_utilization_risk(database, "r-0-1", PORT, metric["metric_id"]) is None


def test_collector_keeps_manual_basis_when_equipment_returns_unknown(database, monkeypatch):
    collector = CollectorService(database, Settings())
    device = {"device_id": "r-0-1", "address": "192.168.0.1"}
    monkeypatch.setattr("app.service.utc_now", iter([at(0), at(1)]).__next__)
    monkeypatch.setattr("app.service.read_inventory", lambda *_: {
        "query_status":"unavailable", "addresses":[], "issues":[]})

    class Fake:
        counter = 0
        def walk(self, _, oid, limit):
            return [SimpleNamespace(value=3)] if oid == IF_INDEX else []

        def get(self, _, oid):
            return SimpleNamespace(value=1000 if oid == SYS_UPTIME else 2**32 - 1 if oid == IF_SPEED + ".3" else 1)

        def get_many(self, _, oids):
            self.counter += 1_125_000
            return [SimpleNamespace(value=x) for x in ("ens4", 1, 1, 0, self.counter, 0, 0)]

    fake = Fake()
    capacity.configure(database, PORT, 1)
    collector._router(fake, device)
    collector._router(fake, device)
    assert database.row("SELECT reference_speed_bps FROM interfaces WHERE interface_id=?", (PORT,)) == {
        "reference_speed_bps": None}
    assert database.row("SELECT in_util_pct FROM metric_samples WHERE valid=1")["in_util_pct"] == 90


def test_dev_fast_counters_use_setting_and_sample_source_isolated(database):
    service = CollectorService(database, Settings())
    dev = database.row("SELECT * FROM interfaces WHERE interface_id='dev:3'")
    capacity.configure(database, "dev:3", 1)
    for i in range(2):
        with database.transaction():
            service._save_counter(dev, at(i), i*1000, 0, i*1_125_000, None, fast=True)
    assert database.row("SELECT out_util_pct FROM metric_samples WHERE valid=1")["out_util_pct"] == 90
    for i in range(2,4):
        record_counter(database, "dev:3", 0, i*1_125_000, at(i), i*1000, data_source="sample")
    assert database.row("SELECT out_util_pct FROM metric_samples WHERE valid=1 AND data_source='sample'") == {
        "out_util_pct": None}


def test_history_is_admin_only_paginated_and_atomic(database):
    from app.modules.write_limits import actor_id

    async def check():
        path = "/api/v1/interfaces/reference-history"
        async with client(database) as api:
            params = {"interface_id": PORT, "limit": 2}
            assert (await api.get(path, params=params)).status_code == 401
            assert (await api.get(path, params=params, headers={"X-Admin-Token": "invalid"})).status_code == 401
            api.headers.update(AUTH)
            for speed in (1, 1, 2, None, None):
                assert (await api.put(URL, json={"interface_id": PORT, "mbps": speed})).status_code == 200
            database.initialize()
            response = await api.get(path, params=params)
            assert AUTH["X-Admin-Token"] not in response.text
            first = response.json()["data"]
            second = (await api.get(path, params={**params, "before": first["next_before"]})).json()["data"]
            assert len(first["items"]) == 2 and second["next_before"] is None
            rows = first["items"] + second["items"]
            assert [(r["action"], r["old_bps"], r["new_bps"]) for r in rows] == [
                ("clear", 2_000_000, 100_000_000), ("update", 1_000_000, 2_000_000),
                ("set", 100_000_000, 1_000_000)]
            assert rows[0]["new_source"] == rows[-1]["old_source"] == "snmp"
            assert all(row["actor"] == actor_id(AUTH["X-Admin-Token"]) for row in rows)
            assert (await api.get(path, params={**params, "limit": 101})).status_code == 422
            assert not (await api.get(path, params={"interface_id": "dev:3"})).json()["data"]["items"]
    asyncio.run(check())
    with database.connect() as db:
        db.execute("""CREATE TRIGGER fail_audit BEFORE INSERT ON reference_changes
                     BEGIN SELECT RAISE(ABORT, 'audit failed'); END""")
    with pytest.raises(sqlite3.IntegrityError):
        capacity.configure(database, PORT, 1)
    assert not database.rows("SELECT * FROM interface_references")


def test_changed_basis_does_not_clear_on_one_sample_or_on_unknown(database):
    def measure(i, speed=1_000_000):
        sample = record_counter(database, PORT, i*1_125_000, 0, at(i), i*1000, reference_speed_bps=speed)
        record_utilization_risk(database, "r-0-1", PORT, sample["metric_id"])
        return database.row("SELECT state,evidence FROM risks")
    for i in range(4):
        measure(i)
    with database.connect() as db:
        db.execute("UPDATE risks SET state='acknowledged'")
    capacity.configure(database, PORT, 2)
    assert measure(4)["state"] == "acknowledged"
    assert "等待连续" in decode(measure(5)["evidence"])["summary"]
    capacity.configure(database, PORT, None)
    assert measure(6, None)["state"] == "acknowledged"
    capacity.configure(database, PORT, 3)
    assert measure(7)["state"] == measure(8)["state"] == "acknowledged"
    assert measure(9)["state"] == "resolved"
    events = database.rows("SELECT action,note FROM risk_events ORDER BY event_id")
    assert [e["action"] for e in events] == ["created", "resolved"]
    assert "按新基准" in events[-1]["note"]


def test_source_only_change_and_high_interval_restart_review(database):
    counter = 0

    def measure(i, high):
        nonlocal counter
        counter += 1_125_000 if high else 125_000
        sample = record_counter(database, PORT, counter, 0, at(i), i*1000, reference_speed_bps=1_000_000)
        for _ in range(2):  # A replay of a single measurement is not a second interval.
            record_utilization_risk(database, "r-0-1", PORT, sample["metric_id"])
        return database.row("SELECT state, evidence FROM risks")

    for i in range(4):
        measure(i, True)
    capacity.configure(database, PORT, 1)  # Same numeric speed, different source.
    for i in range(4, 9):
        assert measure(i, i == 6)["state"] == "open"
    resolved = measure(9, False)
    assert resolved["state"] == "resolved"
    evidence = decode(resolved["evidence"])
    assert evidence["review_metric_ids"] == [8, 9, 10]
    assert evidence["previous_reference_source"] == "snmp"
    assert evidence["reference_source"] == "configured"
    assert len(database.rows("SELECT * FROM risk_events WHERE action='resolved'")) == 1
