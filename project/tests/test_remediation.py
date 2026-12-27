"""The only kernel operations in this file are confined to the disposable lab."""
import asyncio
from concurrent.futures import ThreadPoolExecutor
import os
import subprocess
import sys

from httpx import ASGITransport, AsyncClient
import pytest

from app.core.config import Settings
from app.core.db import Database
from app.main import create_app
from app.modules.remediation import Center, Reject
from app.service import CollectorService


@pytest.fixture
def center(tmp_path):
    db = Database(tmp_path / "lab.sqlite3")
    db.initialize()
    c = Center(CollectorService(db, Settings(db_path=db.path, remediation_lab=True)))
    c.start()
    try:
        yield c
    finally:
        c.close()


def test_operator_expiry_cancel_and_replacement(center):
    c = center
    t = [1000]
    c.clock = lambda: t[0]
    job = c.prepare("collector", "first", True)
    plan = c.prepare("collector", "first")
    assert plan["id"] == job["id"]
    with pytest.raises(Reject) as error:
        c.act(plan["id"], "confirm", "second")
    assert error.value.status == 403
    with pytest.raises(Reject):
        c.prepare("collector", "first")
    t[0] += 120
    with pytest.raises(Reject):
        c.act(plan["id"], "confirm", "first")
    assert c._job(plan["id"])["state"] == "expired"
    plan = c.prepare("collector", "first")
    assert c.act(plan["id"], "cancel", "first")["state"] == "cancelled"
    with pytest.raises(Reject):
        c.act(plan["id"], "confirm", "first")
    assert not c.poller.observe("collector")["healthy"]
    plan = c.prepare("collector", "first")
    c.poller.generation += 1
    assert c.act(plan["id"], "confirm", "first")["state"] == "superseded"


def test_concurrent_confirmation_and_rollback(center):
    c = center
    c.prepare("collector", "one", True)
    plan = c.prepare("collector", "one")

    def confirm():
        try:
            return c.act(plan["id"], "confirm", "one")["state"]
        except Reject:
            return "refused"

    with ThreadPoolExecutor(2) as pool:
        assert sorted(pool.map(lambda _: confirm(), range(2))) == ["refused", "succeeded"]
    checked = c.act(plan["id"], "verify", "one")
    assert checked["verification"]["heartbeat_advanced"]
    done = c.act(plan["id"], "rollback", "one")
    assert done["state"] == "rolled_back" and done["rollback_check"]["ok"]
    with pytest.raises(Reject):
        c.act(plan["id"], "rollback", "one")
    assert not c.poller.observe("collector")["healthy"]


@pytest.mark.parametrize("fault,expected", [("execute", "failed"), ("verify", "rolled_back"),
                                             ("rollback", "rollback_failed")])
def test_failed_execution_and_compensation(center, monkeypatch, fault, expected):
    c = center
    c.prepare("collector", "one", True)
    plan = c.prepare("collector", "one")

    def fail(*args):
        raise RuntimeError("must not be disclosed")
    verify = c.poller.verify
    if fault == "execute":
        monkeypatch.setattr(c.poller, "repair", fail)
    else:
        monkeypatch.setattr(c.poller, "verify",
                            lambda k, v: {"ok": False} if v is True else verify(k, v))
        if fault == "rollback":
            monkeypatch.setattr(c.poller, "rollback", fail)
    status = c.act(plan["id"], "confirm", "one")
    assert status["state"] == expected
    assert "must not" not in str(c.overview())
    assert c.poller.observe("collector")["healthy"] == (fault == "rollback")


def test_auto_only_after_three_checks_and_never_retries(center):
    center.auto = True
    center.prepare("collector", "one", True)
    for _ in range(2):
        center.tick()
        assert not center.poller.observe("collector")["healthy"]
    center.tick()
    job = center._latest("collector")
    assert job["state"] == "succeeded" and job["owner"] == "system"
    center.prepare("collector", "one", True)
    for _ in range(4):
        center.tick()
    assert center._latest("collector")["state"] == "detected"


def test_restart_preserves_archive_and_never_replays(center):
    c = center
    c.prepare("collector", "one", True)
    plan = c.prepare("collector", "one")
    c._save(plan, "applying", "one", "restart")
    c.close()
    other = Center(c.poller.service)
    other.start()
    try:
        archive = other.overview()["jobs"][0]
        assert archive["state"] == "interrupted"
        assert [x["state"] for x in archive["history"]][-2:] == ["applying", "interrupted"]
        assert "owner" not in archive and "session" not in archive["before"]
    finally:
        other.close()


def test_live_never_injects_and_requires_new_successful_round(tmp_path):
    db = Database(tmp_path / "no-network.sqlite3")
    db.initialize()
    settings = Settings(db_path=db.path, enable_live=True, poll_interval_s=180, recover_collector=True)
    service = CollectorService(db, settings)
    c = Center(service)
    c.start()
    try:
        for kind in ("lab_link", "lab_address", "collector"):
            with pytest.raises(Reject):
                c.prepare(kind, "a", True)
        assert not c.auto
        plan = c.prepare("collector", "a")
        assert c.act(plan["id"], "confirm", "a")["state"] == "verifying"
        assert c._run_id() == 0
        with db.connect() as conn:
            for state in ["partial", "succeeded"]:
                conn.execute("""INSERT INTO collector_runs(started_at,finished_at,state,details)
                             VALUES ('2026-12-26T00:00:00Z','2026-12-26T00:00:01Z',?,'[]')""", (state,))
                conn.commit()
                c.tick()
                # A manually inserted success is not evidence about the new thread.
                assert c._job(plan["id"])["state"] == "verifying"
                if state == "succeeded":
                    service._scheduled_success = (service._thread, c._run_id())
                    c.tick()
                    assert c._job(plan["id"])["state"] == "succeeded"
        with pytest.raises(Reject):
            c.act(plan["id"], "rollback", "a")
    finally:
        c.close()
        service.stop()


def test_http_access_default_denied_and_strict_input(tmp_path, monkeypatch):
    monkeypatch.setenv("NMS_API_TOKEN", "local-test")
    async def run():
        for lab in (False, True):
            app = create_app(Settings(db_path=tmp_path / f"{lab}.sqlite3", remediation_lab=lab))
            async with app.router.lifespan_context(app), AsyncClient(
                    transport=ASGITransport(app=app), base_url="http://test/api/v1/remediation/") as client:
                body = {"kind": "collector"}
                assert (await client.post("inject", json=body)).status_code == 401
                client.headers["X-Admin-Token"] = "local-test"
                for bad in ({"kind": "system"}, dict(body, command="ignored"), dict(body, host="anything")):
                    assert (await client.post("inject", json=bad)).status_code == 422
                inject = await client.post("inject", json=body)
                if not lab:
                    assert inject.status_code == 403
                    continue
                assert inject.json()["data"]["state"] == "detected"
                plan = (await client.post("preview", json=body)).json()["data"]
                path = plan["id"] + "/confirm"
                assert "owner" not in plan and "session" not in plan["before"]
                for bad in ({}, {"approved": 1}, {"approved": True, "script": "ignored"}):
                    assert (await client.post(path, json=bad)).status_code == 422
                ok = await client.post(path, json={"approved": True})
                assert ok.json()["data"]["state"] == "succeeded"
                assert (await client.post(path, json={"approved": True})).status_code == 409
                assert (await client.get(plan["id"])).json()["data"]["verification"]["ok"]
    asyncio.run(run())


@pytest.mark.parametrize("kind", ["lab_link","lab_address"])
def test_namespace_recovery_through_center(center, kind):
    if sys.platform != "linux" or subprocess.run(["unshare","--user","--map-root-user","--net","--","true"],
            capture_output=True).returncode:
        pytest.skip("No isolated namespaces")
    c = center
    original = os.readlink("/proc/self/ns/net")
    assert c.prepare(kind, "lab", True)["state"] == "detected"
    plan = c.prepare(kind, "lab")
    assert plan["diagnosis"]["ping_ok"] is False
    result = c.act(plan["id"], "confirm", "lab")
    assert result["state"] == "succeeded" and result["verification"]["received"] == 1
    assert c.act(plan["id"], "rollback", "lab")["state"] == "rolled_back"
    again = c.prepare(kind, "lab")
    assert c.act(again["id"], "confirm", "lab")["verification"]["ping_ok"]
    assert os.readlink("/proc/self/ns/net") == original

def test_new_periodic_worker_and_independent_database_evidence(tmp_path, monkeypatch):
    import time
    db = Database(tmp_path / "poll.sqlite3")
    db.initialize()
    service = CollectorService(db, Settings(db_path=db.path, enable_live=True, poll_interval_s=.1,
                                           recover_collector=True))
    # Preserve the real scheduler and transactions, replacing all device I/O.
    monkeypatch.setattr(service, "_collect_device", lambda d: dict(device_id=d["device_id"], status="ok"))
    c = Center(service)
    c.start()
    try:
        plan = c.prepare("collector", "admin")
        c.act(plan["id"], "confirm", "admin")
        deadline = time.monotonic() + 5
        while time.monotonic() < deadline and c._job(plan["id"])["state"] == "verifying":
            time.sleep(.05)
            c.tick()
        job = c._job(plan["id"])
        assert job["state"] == "succeeded" and job["verification"]["new_run"]["run_id"] >= 1
    finally:
        c.close()
        service.stop()
