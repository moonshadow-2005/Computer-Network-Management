"""Real scheduling, SQLite and API handlers. All device inputs are isolated."""
from __future__ import annotations

import asyncio
import threading
import time
from datetime import datetime, timedelta, timezone

import pytest
from httpx import ASGITransport, AsyncClient

from app.core.config import Settings
from app.core.db import Database
from app.main import create_app
from app.modules import reliability as rel
from app.modules.discovery import store_inventory
from app.modules.fault_config import acknowledge_event
from app.service import CollectorService
from tools.reliability_watch import Watch, export

T = datetime(2026, 12, 26, 9, 48, 36, tzinfo=timezone.utc)


def iso(sec):
    return (T + timedelta(seconds=sec)).isoformat().replace("+00:00", "Z")


def sample(down=False):
    return dict(query_status="ok", packets_sent=2, packets_received=0 if down else 2,
                loss_pct=100 if down else 0, rtt_ms=None if down else 2, error=None)


@pytest.fixture
def rig(tmp_path, monkeypatch):
    config = Settings(db_path=tmp_path / 'test.sqlite3', enable_live=True, poll_interval_s=15,
                      pulse_interval_s=15, witness_file=tmp_path / "second.json")
    db = Database(config.db_path)
    db.initialize()
    s = CollectorService(db, config)
    pulse = s.pulse
    monkeypatch.setattr(pulse, "_loop", lambda: s._stop.wait(30))
    pulse.start()
    def step(sec, loss=("host-2",)):
        monkeypatch.setattr(rel, "utc_now", lambda: iso(sec))
        monkeypatch.setattr(rel.time, "time", lambda: T.timestamp() + sec)
        class Clock(datetime):
            @classmethod
            def now(cls, tz=None):
                return T + timedelta(seconds=sec)
        monkeypatch.setattr(rel, "datetime", Clock)
        monkeypatch.setattr(rel.ping, "probe", lambda a, timeout: sample(
            a in [rel.ALLOWED[k] for k in loss]))
        pulse.tick()
    try:
        yield s, step
    finally:
        s.stop()


def test_independent_of_inventory_lock_and_previous_20_minute_gap(rig, monkeypatch):
    service, step = rig
    db = service.database
    with service._lock:
        step(0)
        step(15)
        step(30)
    report = rel.report(service.pulse)
    assert report["heartbeat"]["measured"] == 12
    assert report["groups"][0]["nodes"] == ["R6"]
    e, = report["events"]
    assert e["alarm_state"] == "confirmed" and e["detection_s"] == 30
    with monkeypatch.context() as mp:
        mp.setattr("app.modules.fault_config.utc_now", lambda: iso(45))
        acknowledge_event(db, e["event_id"])
    for n in range(45, 1200, 15):
        step(n)
    step(1200, ())
    info = rel.report(service.pulse)
    event, = info["events"]
    assert info["groups"] == [] and info["gaps"] == []
    assert event["recovery_s"] == 1200 and event["acknowledgement_s"] == 15
    assert event["alarm_state"] == "recovered"
    assert db.row("SELECT COUNT(*) n FROM ping_samples")["n"] == 81 * 12
    assert not db.rows("SELECT * FROM collector_runs")


def test_simultaneous_losses_are_grouped_without_hiding_events(rig):
    s, step = rig
    for sec in (0, 15, 30):
        step(sec, [key for key in rel.ALLOWED if key != "dev"])
    r = rel.report(s.pulse)
    g, = r["groups"]
    assert len(g["nodes"]) == len(set(g["event_ids"])) == g["confirmed"] == 10
    assert not g["root_cause_confirmed"]
    assert "共同上游" in g["summary"]
    heartbeat = r["heartbeat"]
    path = s.settings.witness_file
    export(path, heartbeat)
    assert rel.report(s.pulse)["witness"] == "same_site"
    heartbeat["observer"] = "b" * 32
    heartbeat["nodes"] = dict(heartbeat["nodes"], R6=dict(at=iso(29), state="reply"))
    export(path, heartbeat)
    r = rel.report(s.pulse)
    assert r["witness"] == "ready"
    assert sorted((x["basis"], len(x["nodes"])) for x in r["groups"]) == [
        ("both_loss", 9), ("different_paths", 1)]
    assert len(r["events"]) == 11  # includes test alias, not another machine
    assert rel.witness(path, s.pulse.heartbeat(), T.timestamp() + 76)[0] == "stale"
    path.write_text("{" * 20000)
    assert rel.report(s.pulse)["witness"] == "invalid"


def test_gap_unknown_partial_and_independent_heartbeat(rig, monkeypatch):
    s, step = rig
    for t in (0, 15, 30):
        step(t)
    h = s.pulse.heartbeat()
    assert h["state"] == "ok"
    monkeypatch.setattr(rel.time, "time", lambda: T.timestamp() + 76)
    assert s.pulse.heartbeat()["state"] == "stale"
    assert rel.report(s.pulse)["groups"] == []
    step(90, ())
    assert rel.report(s.pulse)["gaps"][0]["seconds"] == 60
    s.pulse.inventory = (time.monotonic() - 182, 1, "succeeded")
    assert s.pulse.heartbeat()["inventory_late"]
    monkeypatch.setattr(rel, "utc_now", lambda: iso(105))
    monkeypatch.setattr(rel.time, "time", lambda: T.timestamp() + 105)
    def unavailable(*_):
        raise OSError("measurement tool missing")
    monkeypatch.setattr(rel.ping, "probe", unavailable)
    s.pulse.tick()
    assert s.pulse.heartbeat()["state"] == "partial"
    assert s.pulse.heartbeat()["measured"] == 0
    assert rel.report(s.pulse)["groups"] == []


def test_transaction_rollback_and_no_duplicate_inventory_measurement(rig, monkeypatch):
    s, step = rig
    step(0, ())
    monkeypatch.setattr(rel, "_mark", lambda *_: (_ for _ in ()).throw(RuntimeError("rollback")))
    with pytest.raises(RuntimeError):
        step(15, ())
    assert s.pulse.heartbeat()["seq"] == 1
    assert s.database.row("SELECT COUNT(*) n FROM ping_samples")["n"] == 12
    s._thread = threading.current_thread()
    monkeypatch.setattr(s, "_host", lambda *_: pytest.fail("duplicate probe"))
    try:
        details = s.run_once("host-2")["details"]
        assert details[0]["ping"]["origin"] == "pulse"
        assert details[0]["ping"]["ping_sample_id"]
    finally:
        s._thread = None


def test_online_evidence_keeps_icmp_as_observation(rig):
    s, step = rig
    store_inventory(s.database, "host-2", iso(1), [], status="ok")
    for t in (0, 15, 30):
        step(t)
    r = rel.report(s.pulse)
    assert r["groups"][0]["confirmed"] == 0
    assert r["events"][0]["confirmed_at"] is None
    step(45, ())
    assert rel.report(s.pulse)["events"][0]["detection_s"] is None


def test_detached_watchdog_detects_dead_process_and_frozen_seq(monkeypatch):
    w = Watch()
    assert [w.assess(None) for _ in range(3)] == ["retry", "retry", "unreachable"]
    h = dict(observer="x", seq=2, state="ok", deadline_s=45)
    assert w.assess(h) == "ok"
    w.changed -= 46
    assert w.assess(h) == "frozen"
    assert w.assess(dict(h, seq=3)) == "ok"


def test_no_probes_outside_registered_devices(rig):
    s, step = rig
    with s.database.connect() as db:
        db.execute("UPDATE devices SET address='192.0.2.99' WHERE device_id='host-2'")
    step(0)
    assert s.pulse.heartbeat()["expected"] == 11
    assert not s.database.rows("SELECT * FROM ping_samples WHERE device_id='host-2'")


def test_read_only_api_real_worker_then_disabled(tmp_path, monkeypatch):
    monkeypatch.setattr(rel.ping, "probe", lambda *_: sample())
    async def visit(live):
        app = create_app(Settings(db_path=tmp_path / "api.sqlite3", enable_live=live,
                                  poll_interval_s=120, pulse_interval_s=15))
        async with app.router.lifespan_context(app):
            async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as c:
                for _ in range(40):
                    res = await c.get("/api/v1/monitor/heartbeat")
                    hb = res.json()["data"]
                    if hb["state"] != "starting":
                        break
                    await asyncio.sleep(.1)
                assert hb["state"] == ("ok" if live else "disabled")
                assert (await c.post("/api/v1/monitor/heartbeat", json={})).status_code == 405
                response = await c.get("/api/v1/monitor/reliability")
                assert response.json()["data"]["heartbeat"]["state"] == hb["state"]
                assert "reliability.js" in (await c.get("/")).text
                assert "pulse-detail" in (await c.get("/static/reliability.js")).text
    asyncio.run(visit(True))
    asyncio.run(visit(False))


def test_shared_path_contradiction_and_recovery(rig):
    s, step = rig
    for t in (0, 15, 30):
        step(t, ("r-0-5", "host-2", "r-2-2"))
    info = rel.report(s.pulse)
    g, = info["groups"]
    d = g["diagnosis"]
    assert d["kind"] == "shared_path" and d["reference"]
    assert d["candidates"] == [dict(node="R5", affected=["R6", "R7"], responding=["DEV", "R1", "R2", "R8"])]
    assert len(info["events"]) == g["confirmed"] == 3
    step(45, ("r-0-5", "host-2"))
    g, = rel.report(s.pulse)["groups"]
    assert g["diagnosis"]["kind"] == "contradiction"
    assert g["diagnosis"]["conflicts"] == [dict(node="R5", responding=["R7"])]
    step(60, ())
    assert not rel.report(s.pulse)["groups"]


def test_timing_suppresses_premature_root_cause(rig):
    s, step = rig
    for t in (0, 15, 30):
        step(t, ("r-0-5", "host-2", "r-2-2"))
    for t, timing in ((-1, "before"), (12, "since")):
        store_inventory(s.database, "r-0-5", iso(t), [], status="ok")
        info = rel.report(s.pulse)
        e = next(e for e in info["events"] if e["node"] == "R5")
        assert e["online"]["timing"] == timing and e["alarm_state"] == "observation"
        assert not info["groups"][0]["diagnosis"]["candidates"]


def test_witness_and_port_evidence_have_different_scopes():
    from app.modules.incidents import analyze, memberships
    links = [l for n in rel.NODES for l in memberships(n, n["addresses"])]
    see = {"DEV", "R1", "R2", "R8"}
    assert analyze(["R5","R6","R7"], see, links, basis="different_paths")["kind"] == "path_disagreement"
    assert not analyze(["R1","R3"], see - {"R1"}, links)["candidates"]  # alternate path through R4
    assert analyze(["R5","R6","R7"], {"DEV"}, links)["kind"] == "observer"
    hit = analyze(["R6"], see | {"R5"}, links, down={"r-0-5:5":71, "r-0-5:3":72})
    assert hit["ports"] == [dict(event=71,interface="r-0-5:5",peer="R6")]
    assert not hit["root_cause_confirmed"]


def test_ai_current_report_only_typed_evidence(rig):
    from app.modules.assistant_tools import incident_evidence
    import json
    s, step = rig
    for t in (0, 15, 30):
        step(t, ("r-0-5", "host-2", "r-2-2"))
    report = rel.report(s.pulse)
    report["groups"][0]["summary"] = "private-message"
    report["events"][0]["alarm_reason"] = "private-message"
    data = incident_evidence(report, "host-2")
    assert data["groups"][0]["diagnosis"]["kind"] == "shared_path"
    assert "private-message" not in json.dumps(data) and "192.168" not in json.dumps(data)
    assert not incident_evidence(report, "r-0-2")["groups"]
    report["heartbeat"]["state"] = "stale"
    assert not incident_evidence(report, "")["groups"]


def test_same_node_risk_is_a_clue_not_a_new_outage(rig):
    from app.modules.security import _policy_risk
    s, step = rig
    for t in (0, 15, 30):
        step(t)
    with s.database.connect() as c:
        for key, rule, at in (("host-2", "route_change", iso(5)), ("host-2", "sustained_latency", iso(-600)),
                              ("host-3", "snmp_unreachable", iso(15)),("host-2","snmp_common_default_read_access",iso(15))):
            _policy_risk(c,key,rule,at,True,{},"live")
    g, = rel.report(s.pulse)["groups"]
    assert [item["kind"] for item in g["signals"]]==["route_change"] and g["confirmed"]==1
