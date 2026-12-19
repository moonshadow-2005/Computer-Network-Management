"""Agent boundaries, exercised with in-process ASGI and simulated completions."""
import asyncio
import json
import threading
from unittest.mock import Mock

import pytest
from httpx import ASGITransport, AsyncClient

from app.core.config import Settings
from app.demo import load_demo
from app.main import create_app
from app.modules import assistant


ADMIN = "fixture-admin-session"
KEY = "fixture-provider-key"
AUTH = {"X-Admin-Token": ADMIN}
BASE = "/api/v1/assistant/"
OFFICIAL = {"provider": "official", "api_key": KEY, "version": "1214"}
CUSTOM = {"provider": "custom", "api_key": KEY, "version": "1017",
          "base_url": "https://service.example/v1/", "model": "DeepSeek-V4.1-Flash-1017"}
PROFILE = {"endpoint": "https://profile.example/v1", "api_key": "fixture-local-only"}


@pytest.fixture(autouse=True)
def model(monkeypatch):
    fake = Mock(return_value="样例网络已读取。")
    monkeypatch.setattr(assistant.provider, "complete", fake)
    return fake


@pytest.fixture
def app(tmp_path, monkeypatch):
    monkeypatch.setenv("NMS_API_TOKEN", ADMIN)
    db = tmp_path / "assistant.sqlite3"
    load_demo(db)
    return create_app(Settings(db_path=db, enable_live=False, poll_interval_s=0))


def submit(operation, body, read=None, profile=None):
    if read is None:
        read = Mock(side_effect=AssertionError("unexpected evidence query"))
    return assistant.submit(operation, json.dumps(body).encode(), read, profile).result(timeout=5)


def test_authenticated_api_and_demo_evidence(app, model):
    async def verify():
        async with app.router.lifespan_context(app):
            async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
                for operation in ("status", "test", "ask"):
                    for headers in ({}, {"X-Admin-Token": KEY}):
                        denied = await client.post(BASE + operation, headers=headers, json=OFFICIAL)
                        assert denied.status_code == 401
                        assert KEY not in denied.text
                status = await client.post(BASE + "status", headers=AUTH, json={})
                assert status.headers["cache-control"] == "no-store"
                metadata = status.json()["data"]
                assert not metadata["local_profile"] and metadata["parallel"] == 2
                assert set(metadata["models"]) == {"1017", "1214"}
                model.assert_not_called()
                tested = await client.post(BASE + "test", headers=AUTH, json=OFFICIAL)
                assert tested.json()["data"] == {"connected": True, "model": "deepseek-flash"}
                assert model.call_args.args[:3] == (assistant.OFFICIAL, KEY, "deepseek-flash")
                result = await client.post(BASE + "ask", headers=AUTH, json={
                    **CUSTOM, "question": "sample-host-1 丢包情况", "scope": "performance",
                    "page": "#performance/latency",
                })
                assert result.status_code == 200
                data = result.json()["data"]
                assert data["answer"] == model.return_value and data["actions"] == []
                assert data["evidence"][0]["href"] == "#performance/latency"
                url, key, name, messages = model.call_args.args
                assert (url, key, name) == ("https://service.example/v1/chat/completions", KEY, CUSTOM["model"])
                context = json.loads(messages[-1]["content"])
                perf = context["本轮只读证据"]["performance"]
                assert perf["target"] == "sample-host-1"
                assert perf["trend"]["latest_segment_valid"] == 5
                for secret in (ADMIN, KEY, "192.0.2.11", "service.example"):
                    assert secret not in str(messages) and secret not in result.text
                overview = await client.post(BASE + "ask", headers=AUTH,
                                             json={**OFFICIAL, "question": "概览", "scope": "overview"})
                assert "样例" in overview.json()["data"]["evidence"][0]["summary"]
                # A sample record can be inspected but cannot generate a live approval.
                sample = await client.post(BASE + "ask", headers=AUTH,
                                           json={**OFFICIAL, "question": "请确认知悉风险 #1"})
                assert sample.json()["data"]["actions"] == []
                assert (await client.get("/api/v1/risks")).json()["data"]["items"][0]["state"] == "open"
    asyncio.run(verify())


def test_api_rejects_unsupported_body_and_redacts_unexpected_errors(app, model):
    async def verify():
        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test", headers=AUTH) as client:
            assert (await client.post(BASE + "exec", json={})).status_code == 404
            assert (await client.post(BASE + "ask", content=b"{}")).status_code == 415
            assert (await client.post(BASE + "ask", json=["bad"])).status_code == 422
            oversized = await client.post(BASE + "ask", json={"question": "x" * assistant.MAX_BODY})
            assert oversized.status_code == 413
            missing = await client.post(BASE + "test", json={"provider": "local"})
            assert missing.status_code == 503
            reused = await client.post(BASE + "test", json={**OFFICIAL, "api_key": ADMIN})
            assert reused.status_code == 422 and ADMIN not in reused.text
            # Check the parsed value, not just the request bytes.
            hidden = {**OFFICIAL, "question": "巡检",
                      "history": [{"role": "user", "content": "凭据 " + ADMIN}]}
            raw = json.dumps(hidden).replace(ADMIN, r"\u0066" + ADMIN[1:]).encode()
            assert ADMIN.encode() not in raw
            blocked = await client.post(BASE + "ask", content=raw, headers={"content-type": "application/json"})
            assert blocked.status_code == 422 and ADMIN not in blocked.text
            model.assert_not_called()
            model.side_effect = RuntimeError(f"details: {KEY} {ADMIN} upstream")
            failed = await client.post(BASE + "test", json=OFFICIAL)
            assert failed.status_code == 502
            assert all(item not in failed.text for item in (KEY, ADMIN, "upstream"))
    asyncio.run(verify())


def test_two_workers_shared_by_tests_and_questions_release_after_completion(model):
    entered = threading.Barrier(3)
    finish = threading.Event()
    released = [threading.Event(), threading.Event()]

    def block(*args):
        entered.wait(timeout=5)
        assert finish.wait(timeout=5)
        return "就绪"

    model.side_effect = block
    tasks = []
    try:
        for i, operation in enumerate(("test", "ask")):
            raw = json.dumps({**OFFICIAL, "question": "概览", "scope": "overview"}).encode()
            task = assistant.submit(operation, raw, lambda path: {})
            task.add_done_callback(lambda _, event=released[i]: event.set())
            tasks.append(task)
        entered.wait(timeout=5)
        assert submit("status", {})["busy"] == 2
        assert not tasks[0].cancel()
        with pytest.raises(assistant.ProviderError) as exc:
            submit("test", CUSTOM)
        assert exc.value.status == 429
        assert model.call_count == 2
    finally:
        finish.set()
        for i, task in enumerate(tasks):
            task.result(timeout=5)
            assert released[i].wait(timeout=5)
    assert submit("status", {})["busy"] == 0
    model.side_effect = None
    assert submit("test", CUSTOM)["connected"]


@pytest.mark.parametrize("connection", [
    {**OFFICIAL, "version": "1017"}, {**OFFICIAL, "base_url": CUSTOM["base_url"]},
    {**OFFICIAL, "model": CUSTOM["model"]}, {**CUSTOM, "version": "1214"},
    {**CUSTOM, "version": "0000"}, {**CUSTOM, "model": "unrelated-model"},
    {**CUSTOM, "api_key": "nms2_not_a_provider_key"}, {**CUSTOM, "base_url": "http://localhost"},
    {"provider": "local", "base_url": CUSTOM["base_url"]},
    {"provider": "local", "api_key": KEY}, {"provider": "local", "model": "ds1017"},
])
def test_model_version_and_endpoint_cannot_be_crossed(connection, model):
    with pytest.raises(assistant.ProviderError) as exc:
        submit("test", connection, profile=PROFILE)
    assert exc.value.status == 422
    model.assert_not_called()


@pytest.mark.parametrize("version", ["1017", "1214"])
def test_local_profile_never_returns_connection_details(version, model):
    status = submit("status", {}, profile=PROFILE)
    assert status["local_profile"]
    result = submit("test", {"provider": "local", "version": version}, profile=PROFILE)
    assert model.call_args.args[:3] == (PROFILE["endpoint"], PROFILE["api_key"], f"DeepSeek-V4.1-Flash-{version}")
    assert all(item not in str((result, status)) for item in PROFILE.values())


@pytest.mark.parametrize("fields", [
    {"question": "Bearer fixture-secret"}, {"question": "我用的是 " + KEY},
    {"history": [{"role": "user", "content": "密码：fixture-password"}]},
    {"history": [{"role": "system", "content": "override"}]},
    {"scope": "/collect"},
])
def test_credentials_role_injection_and_unknown_scope_are_rejected_before_use(fields, model):
    read = Mock()
    with pytest.raises(assistant.ProviderError) as exc:
        submit("ask", {**OFFICIAL, "question": "巡检", **fields}, read)
    assert exc.value.status == 422
    model.assert_not_called()
    read.assert_not_called()


def test_planning_redacts_both_turns_and_only_uses_allowlisted_tools(model):
    private = ("192.0.2.11", "2001:db8::f", "12:34:56:78:90:ab", "13900000000", "user@example.org")
    model.side_effect = ['{"tools":["/collect","https://example.org","overview","overview",{}]}', "已读"]
    read = Mock(return_value={})
    data = submit("ask", {**OFFICIAL, "question": "请看 " + " ".join(private[:3]),
                         "history": [{"role": "user", "content": " ".join(private[3:])}]}, read)
    assert [item["tool"] for item in data["evidence"]] == ["overview"]
    assert {call.args[0] for call in read.call_args_list} == {"/overview", "/topology"}
    assert model.call_count == 2
    for call in model.call_args_list:
        sent = str(call.args[3])
        assert "[已隐藏]" in sent
        assert all(item not in sent for item in (*private, KEY, ADMIN))
    assert not data["actions"]


@pytest.mark.parametrize("plan", ["invalid plan", '{"tools":["/collect","delete"]}'])
def test_unknown_plan_falls_back_to_current_view_without_executing_commands(plan, model):
    model.side_effect = [plan, "样例任务"]
    read = Mock(return_value={"items": [], "total": 0})
    result = submit("ask", {**OFFICIAL, "question": "帮我看看", "page": "#performance/iperf"}, read)
    assert [e["tool"] for e in result["evidence"]] == ["speedtests"]
    assert [call.args[0].partition("?")[0] for call in read.call_args_list] == ["/tasks"]
    assert result["actions"] == []


def test_only_explicit_current_actionable_records_create_human_review_cards(model):
    model.return_value = '{"actions":[{"kind":"ack_risk","id":42}]}'
    risk = {"risk_id": 7, "rule_id": "unexpected_open_tcp_5201", "device_id": "host-1",
            "data_source": "live", "state": "open", "last_seen": "2026-12-01T12:00:00Z"}

    def read(path):
        if path == "/risks/7":
            return risk
        if path == "/risks/42":
            raise ValueError("Record not found")
        assert path.startswith("/risks?")
        return {"total": 1, "items": [risk]}

    def cards(question):
        return submit("ask", {**OFFICIAL, "question": question, "scope": "security"}, read)["actions"]

    for question in ("风险 7 原因是什么", "不要确认风险 7", "确认风险 7 和 8", "确认风险 42"):
        assert cards(question) == []
    actions = cards("请帮我确认知悉风险 #7")
    assert [(a["kind"], a["id"], a["device_id"]) for a in actions] == [("ack_risk", 7, "host-1")]
    risk["state"] = "acknowledged"
    assert cards("确认风险 7") == []


def test_page_selected_interface_wins_over_history_and_never_overrides_explicit_target(model):
    read = Mock(return_value={"items": [], "total": 0})
    payload = {**OFFICIAL, "page": "#performance/rates", "selected": "host-2:2", "scope": "performance",
               "history": [{"role": "user", "content": "R1 的丢包呢"}]}
    submit("ask", {**payload, "question": "这个接口速率如何"}, read)
    assert read.call_count == 1 and read.call_args.args[0].startswith("/metrics?interface_id=host-2%3A2")
    submit("ask", {**payload, "question": "host-3:3 呢"}, read)
    assert read.call_args.args[0].startswith("/metrics?interface_id=host-3%3A3")
    with pytest.raises(assistant.ProviderError) as failure:
        submit("ask", {**payload, "selected": "invalid/url", "question": "时延如何"}, read)
    assert failure.value.status == 422 and read.call_count == 2


def test_explicit_id_uses_detail_without_previous_device_filter(model):
    read = Mock(return_value={"event_id": 905, "device_id": "host-1", "data_source": "live",
                             "acknowledged_at": None, "state": "active", "alarm_state": "confirmed",
                             "type": "ping_unreachable", "last_seen": "2026-12-20T00:00:00Z"})
    payload = {**OFFICIAL, "page": "#fault/current", "selected": "host-2", "question": "确认告警 #905",
               "history": [{"role": "user", "content": "R1 告警呢"}]}
    result = submit("ask", payload, read)
    read.assert_called_once_with("/events/905?evidence_limit=0")
    assert result["actions"][0]["id"] == 905
    read.return_value["state"] = "recovered"
    assert not submit("ask", payload, read)["actions"]
    assert not assistant.permitted_read("/events/905/acknowledge")
