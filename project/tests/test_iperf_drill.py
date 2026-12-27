import asyncio
import json
from dataclasses import replace
from unittest.mock import Mock
from pathlib import Path

import pytest
from httpx import ASGITransport, AsyncClient

from app.main import create_app
from app.core.config import Settings
from app.modules.iperf_drill import ReceiverExercise, ExerciseStep, retry_evidence, PAIR
from app.modules.iperf_tasks import TaskConflict, TaskUnavailable
from app.modules.remediation import Reject


@pytest.fixture
def drill(tmp_path, monkeypatch):
    app = create_app(Settings(db_path=tmp_path/"test.db", enable_live=True, enable_iperf3=True,
                              enable_iperf_drill=True, iperf_ssh_key=Path("fixture")))
    app.state.database.initialize()
    d = app.state.exercise
    monkeypatch.setattr(d, "_transfer", Mock(return_value={"received_bytes": 251000, "server_bytes": 251000}))
    monkeypatch.setattr(d, "_retry", Mock(return_value="refused"))
    return d


def step(action, previous="none"):
    return ExerciseStep(exercise="receiver_gap", step=action, previous=previous, approved=True)


def test_gated_three_steps_and_repeat(drill):
    d = drill
    job = d.act(step("start"), "one")
    assert job["state"] == "baseline"
    i = job["id"]
    with pytest.raises(TaskConflict):
        d.act(step("restore", i), "one")
    with pytest.raises(Reject) as denied:
        d.act(step("retry", i), "two")
    assert denied.value.status == 403
    assert d.act(step("retry", i), "one")["state"] == "gap"
    with pytest.raises(TaskConflict):
        d.act(step("retry", i), "one")
    job = d.act(step("restore", i), "one")
    assert job["state"] == "restored" and len(job["history"]) == 6
    assert not {"port", "session", "owner"}.intersection(job)
    assert d.status()["jobs"] == [job]
    assert d._transfer.call_count == 2
    assert d._transfer.call_args_list[0].args == d._transfer.call_args_list[1].args == d._retry.call_args.args
    for action in ["restore", "cancel"]:
        with pytest.raises(TaskConflict):
            d.act(step(action, i), "one")
    with pytest.raises(TaskConflict):
        d.act(step("start"), "one")
    assert not d.manager._endpoints


def test_expiry_restart_cancel_and_lock(drill):
    d = drill
    d.clock = lambda: 100
    with d.manager.reserve_exercise(PAIR):
        with pytest.raises(TaskConflict):
            d.act(step("start"), "one")
    i = d.act(step("start"), "one")["id"]
    assert ReceiverExercise(d.manager).status()["jobs"][0]["state"] == "interrupted"
    d.clock = lambda: 220
    with pytest.raises(TaskConflict):
        d.act(step("retry", i), "one")
    assert d.status()["jobs"][0]["state"] == "expired"
    j = d.act(step("start", i), "one")["id"]
    assert d.act(step("cancel", j), "one")["state"] == "cancelled"
    assert not d._retry.called
    d._transfer.side_effect = RuntimeError("do not leak")
    result = d.act(step("start", j), "one")
    assert result["state"] == "inconclusive" and "leak" not in str(result)
    assert not d.manager._endpoints


@pytest.mark.parametrize("changes", [{"enable_iperf_drill":False}, {"enable_live":False}, {"enable_iperf3":False},
                                     {"remediation_lab":True}, {"iperf_allowed_devices":("host-1",)},
                                     {"iperf_ssh_key":None}, {"iperf_ssh_user":"root"}])
def test_scope(drill, changes):
    drill.manager.settings = replace(drill.manager.settings, **changes)
    with pytest.raises(TaskUnavailable):
        drill.act(step("start"), "one")
    assert not drill._transfer.called


def test_refusal_requires_client_evidence(drill):
    data = {"start":{"connected":[]}, "end":{}, "error":"unable to connect to server: Connection refused"}
    assert retry_evidence(1, json.dumps(data), "") == "refused"
    assert not retry_evidence(255, json.dumps(data), "ssh: Connection refused")
    assert not retry_evidence(1, json.dumps(dict(data, end={"sum_sent":{}})), "")
    data.pop("error")
    assert not retry_evidence(1, json.dumps(data), "Connection refused")
    assert not retry_evidence(1, json.dumps(data), "Timed out")
    assert retry_evidence(1, json.dumps(data), "iperf3: error - unable to send control message: Bad file descriptor\n") == "no_transfer"
    drill._retry.return_value = False
    i = drill.act(step("start"), "one")["id"]
    assert drill.act(step("retry", i), "one")["state"] == "inconclusive"
    with pytest.raises(TaskConflict):
        drill.act(step("restore", i), "one")


def test_two_ended_evidence(drill):
    client = {"address":"192.168.1.1","device_id":"host-1"}
    server = {"address":"192.168.2.1"}
    def end(a, b, p):
        return {"start":{"connected":[{"remote_host":a,"local_port":b,"remote_port":p}]},
                "end":{"sum_sent":{"bytes":12},"sum_received":{"bytes":12,"bits_per_second":95}}}
    r1, r6 = end(server["address"],41000,52080), end("::ffff:"+client["address"],52080,41000)
    r1["start"]["connected"][0]["local_host"] = client["address"]
    r6["start"]["connected"][0]["local_host"] = server["address"]
    def verify():
        return drill.manager.verify_receiver(r1, r6, client, server, 52080)
    assert verify() == {"server_bytes":12}
    # Match a multi-address R1 and short TCP test byte accounting.
    r1["start"]["connected"][0]["local_host"] = "192.168.0.1"
    r6["start"]["connected"][0]["remote_host"] = "::ffff:192.168.0.1"
    r1["end"]["sum_sent"]["bytes"] = 19
    assert verify() == {"server_bytes":12}
    r1["end"]["sum_sent"]["bytes"] = 11
    with pytest.raises(ValueError):
        verify()
    r1["end"]["sum_sent"]["bytes"] = 19
    r6["end"]["sum_received"]["bytes"] = 5
    with pytest.raises(ValueError):
        verify()
    r6["end"]["sum_received"]["bytes"] = 12
    r6["start"]["connected"][0]["remote_host"] = "192.168.1.9"
    with pytest.raises(ValueError):
        verify()
    r1["start"]["connected"][0]["local_host"] = "192.0.2.2"
    r6["start"]["connected"][0]["remote_host"]="192.0.2.2"
    with pytest.raises(ValueError):
        verify()


def test_http_contract(tmp_path, monkeypatch):
    monkeypatch.setenv("NMS_API_TOKEN", "demo-test")
    async def run():
        app=create_app(Settings(db_path=tmp_path/"api.db"))
        async with app.router.lifespan_context(app), AsyncClient(
                transport=ASGITransport(app=app), base_url="http://test/api/v1/") as c:
            assert not (await c.get("iperf-drill")).json()["data"]["enabled"]
            body=step("start").model_dump()
            url="tasks/iperf3"
            assert (await c.post(url,json=body)).status_code==401
            c.headers["X-Admin-Token"]="demo-test"
            for key in ("command","port","host","client_device_id","target_bps"):
                assert (await c.post(url,json={**body,key:"extra"})).status_code==422
            assert (await c.post(url,json=body)).status_code==503
    asyncio.run(run())
