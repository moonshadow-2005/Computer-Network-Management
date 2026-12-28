from __future__ import annotations

import asyncio
from contextlib import contextmanager
from dataclasses import replace
import http.client
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import threading

from httpx import ASGITransport, AsyncClient
import pytest

from app.core.config import Settings
from app.main import create_app
from deploy.direct_dashboard import HOST
from deploy.local_gateway import Gateway
from deploy import local_gateway

TOKEN = "test-token-for-local-gateway"


@pytest.mark.parametrize("failure", [None, FileNotFoundError("missing credential"),
                                    RuntimeError("credential belongs to another account")])
def test_quiet_credential_check_returns_status_without_output(monkeypatch, capsys, failure):
    def load():
        if failure is not None:
            raise failure
        return TOKEN

    monkeypatch.setattr(local_gateway, "load_token", load)
    monkeypatch.setattr("sys.argv", ["local_gateway.py", "check", "--quiet"])
    assert local_gateway.main() == (1 if failure else 0)
    output = capsys.readouterr()
    assert output.out == output.err == ""


@contextmanager
def running(server):
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        yield server
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=3)


@pytest.fixture
def gateway():
    calls = []

    class Upstream(BaseHTTPRequestHandler):
        def log_message(self, *_args):
            pass

        def do_GET(self):
            calls.append({"path": self.path, "headers": dict(self.headers), "method": self.command,
                          "body": self.rfile.read(int(self.headers.get("Content-Length", "0")))})
            body = json.dumps({"status": "ok", "data": {"authenticated": True}}).encode()
            self.send_response(200)
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Set-Cookie", "untrusted=value")
            self.end_headers()
            self.wfile.write(body)

        do_POST = do_GET
        do_PUT = do_GET
        do_DELETE = do_GET

    with running(ThreadingHTTPServer(("127.0.0.1", 0), Upstream)) as upstream:
        with running(Gateway(0, upstream.server_port, TOKEN)) as server:
            def request(path, method="GET", headers=None, body=None):
                connection = http.client.HTTPConnection("127.0.0.1", server.server_port, timeout=5)
                try:
                    connection.request(method, path, headers=headers or {}, body=body)
                    response = connection.getresponse()
                    return response.status, dict(response.getheaders()), response.read()
                finally:
                    connection.close()
            yield server, request, calls


def test_gateway_keeps_token_out_of_browser_and_read_requests(gateway):
    server, request, calls = gateway
    code, headers, body = request("/api/v1/auth/status", headers={"X-NMS-Local-Auth": "1"})
    assert code == 200 and headers["X-NMS-Local-Gateway"] == "1"
    assert calls[-1]["headers"]["X-Admin-Token"] == TOKEN
    assert TOKEN.encode() not in body and TOKEN not in str(headers)
    assert "Set-Cookie" not in headers and headers["Cache-Control"] == "no-store"
    request("/api/v1/health", headers={"X-Admin-Token": "do-not-forward", "Cookie": "ignore=me",
                                       "X-NMS-Actor": "system", "X-NMS-Local-Auth": "1"})
    assert "X-Admin-Token" not in calls[-1]["headers"] and "Cookie" not in calls[-1]["headers"]
    assert "X-NMS-Actor" not in calls[-1]["headers"]
    for path in ("/api/v1/events/42/acknowledge", "/api/v1/risks/5/acknowledge"):
        code, _, body = request(path, "POST", {"Origin": server.origin, "X-NMS-Local-Auth": "1",
                                             "Sec-Fetch-Site": "same-origin"})
        assert code == 200 and calls[-1]["headers"]["X-Admin-Token"] == TOKEN
        assert calls[-1]["headers"]["X-NMS-Actor"] == "local-gateway"
        assert TOKEN.encode() not in body


def test_gateway_settings_and_baseline_authorization(gateway):
    server, request, calls = gateway
    browser = {"X-NMS-Local-Auth": "1", "Sec-Fetch-Site": "same-origin",
               "X-Admin-Token": "discard-me", "X-NMS-Actor": "system"}
    settings = "/api/v1/settings/write-limits"
    payload = b'{"global_enabled":true}'
    for method, path, body in [
        ("GET", settings, None),
        ("GET", "/api/v1/interfaces/reference-history?interface_id=sample%3A1", None),
        ("PUT", settings, payload),
        ("DELETE", "/api/v1/service-baselines/host-1/5201", None),
    ]:
        headers = dict(browser)
        if method != "GET":
            headers["Origin"] = server.origin
        if body:
            headers["Content-Type"] = "application/json"
        code, response_headers, response_body = request(path, method, headers, body)
        assert code == 200
        sent = calls[-1]
        assert (sent["method"], sent["path"], sent["body"]) == (method, path, body or b"")
        assert sent["headers"]["X-Admin-Token"] == TOKEN
        assert sent["headers"]["X-NMS-Actor"] == "local-gateway"
        assert "X-NMS-Local-Auth" not in sent["headers"]
        assert TOKEN.encode() not in response_body and TOKEN not in str(response_headers)


def test_gateway_rejects_wrong_method_or_missing_protection(gateway):
    server, request, calls = gateway
    settings = "/api/v1/settings/write-limits"
    baseline = "/api/v1/service-baselines/host-1/5201"
    headers = {"X-NMS-Local-Auth": "1", "Origin": server.origin}
    for method, path in [("GET", "/api/v1/interfaces/reference-history"), ("GET", settings), ("PUT", settings), ("DELETE", baseline)]:
        assert request(path, method, {"Origin": server.origin})[0] == 403
        assert request(path, method, {**headers, "Origin": "https://other.example"})[0] == 403
        if method != "GET":
            assert request(path, method, {"X-NMS-Local-Auth": "1"})[0] == 403
    for method, path in [
        ("PUT", baseline), ("POST", baseline), ("DELETE", settings), ("POST", settings),
        ("DELETE", "/api/v1/collect"), ("PUT", "/api/v1/events/42/acknowledge"),
        ("DELETE", "/api/v1/service-baselines/host-1/65536"),
        ("DELETE", "/api/v1/service-baselines/host-1/0"),
        ("DELETE", "/api/v1/service-baselines/host-1%2Fdev/80"),
        ("DELETE", baseline + "/extra"), ("PUT", settings + "/extra"),
    ]:
        assert request(path, method, headers)[0] == 403
    assert not calls


@pytest.mark.parametrize("path,method,headers", [
    ("/api/v1/auth/status", "GET", {}),
    ("/api/v1/auth/status", "GET", {"Host": "attacker.example", "X-NMS-Local-Auth": "1"}),
    ("/api/v1/auth/status", "GET", {"Origin": "https://attacker.example", "X-NMS-Local-Auth": "1"}),
    ("/api/v1/auth/status", "GET", {"Sec-Fetch-Site": "cross-site", "X-NMS-Local-Auth": "1"}),
    ("/api/v1/auth/status", "GET", {"Sec-Fetch-Site": "same-site", "X-NMS-Local-Auth": "1"}),
    ("/api/v1/events/1/acknowledge", "POST", {"X-NMS-Local-Auth": "1"}),
    ("/api/v1/events/1/acknowledge", "POST", {"Origin": "null", "X-NMS-Local-Auth": "1"}),
    ("/api/v1/events/1/acknowledge", "OPTIONS", {}),
    ("/", "GET", {"Sec-Fetch-Dest": "iframe"}),
    ("http://attacker.example/", "GET", {}),
])
def test_gateway_rejects_cross_origin_or_unauthorized_requests(gateway, path, method, headers):
    _, request, calls = gateway
    assert request(path, method, headers)[0] in (400, 403)
    assert not calls


def test_gateway_rejects_unknown_writes_and_oversized_bodies(gateway):
    server, request, calls = gateway
    headers = {"Origin": server.origin, "X-NMS-Local-Auth": "1"}
    assert request("/api/v1/unknown", "POST", headers)[0] == 403
    assert request("/api/v1/events/1/acknowledge", "POST",
                   {**headers, "Content-Length": "65537"})[0] == 413
    assert not calls


def test_auth_status_checks_credentials_without_mutation(tmp_path, monkeypatch):
    monkeypatch.setenv("NMS_API_TOKEN", TOKEN)

    async def verify():
        app = create_app(replace(Settings(), db_path=tmp_path / "auth.sqlite3", enable_live=False, poll_interval_s=0))
        async with app.router.lifespan_context(app):
            async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
                assert (await client.get("/api/v1/auth/status")).status_code == 401
                assert (await client.get("/api/v1/auth/status", headers={"X-Admin-Token": "wrong"})).status_code == 401
                response = await client.get("/api/v1/auth/status", headers={"X-Admin-Token": TOKEN})
                assert response.status_code == 200 and response.json()["data"] == {"authenticated": True}
                assert TOKEN not in response.text and "X-NMS-Local-Gateway" not in response.headers
                assert (await client.get("/api/v1/collector-runs")).json()["data"]["items"] == []
                assert (await client.get("/static/auth.js")).status_code == 200
    asyncio.run(verify())


def test_assistant_uses_private_profile_without_forwarding_messages(gateway, monkeypatch):
    server, request, calls = gateway
    profile = {"endpoint": "https://model.example.com/v1", "api_key": "personal-example-only"}
    monkeypatch.setattr(local_gateway, "load_model_profile", lambda: profile)
    provider_calls = []

    def complete(endpoint, key, model, messages):
        provider_calls.append((endpoint, key, model, messages))
        return "测试通过"

    monkeypatch.setattr(local_gateway.assistant.provider, "complete", complete)
    headers = {"Origin": server.origin, "X-NMS-Local-Auth": "1", "Content-Type": "application/json"}

    def post(operation, **data):
        code, response_headers, body = request("/api/v1/assistant/" + operation, "POST",
                                              headers, json.dumps(data).encode())
        assert response_headers["Cache-Control"] == "no-store"
        for secret in [*profile.values(), TOKEN]:
            assert secret.encode() not in body and secret not in str(response_headers)
        return code, json.loads(body)["data"]

    code, status = post("status")
    assert code == 200 and status["local_profile"] and status["parallel"] == 2
    assert not provider_calls
    code, result = post("test", provider="local", version="1017")
    assert code == 200 and result["connected"]
    assert provider_calls[0][:3] == (*profile.values(), "DeepSeek-V4.1-Flash-1017")
    assert post("test", provider="local", base_url="https://other.example.com")[0] == 422
    assert post("test", provider="official", api_key=TOKEN)[0] == 422
    assert post("ask", provider="local", question="请检查" + TOKEN)[0] == 422
    assert len(provider_calls) == 1
    code, result = post("ask", provider="local", question="查询拓扑", scope="topology")
    assert code == 200 and result["answer"] == "测试通过" and result["actions"] == []
    assert len(provider_calls) == 2 and TOKEN not in str(provider_calls)
    assert all(r["method"] == "GET" and r["body"] == b"" for r in calls)
    assert {r["path"] for r in calls} == {local_gateway.AUTH_PATH, "/api/v1/topology"}
    assert "X-Admin-Token" not in calls[-1]["headers"] and profile["api_key"] not in str(calls)


def test_assistant_rejects_untrusted_browser_or_invalid_dev_authorization(gateway, monkeypatch):
    server, request, calls = gateway
    path = "/api/v1/assistant/test"
    headers = {"Origin": server.origin, "X-NMS-Local-Auth": "1", "Content-Type": "application/json"}
    assert request(path, "GET")[0] == 403
    assert request(path, "POST", {}, b"{}")[0] == 403
    assert request(path, "POST", dict(headers, Origin="https://other.example.com"), b"{}")[0] == 403
    assert request(path + "?key=bad", "POST", headers, b"{}")[0] == 403
    assert request(path, "POST", {**headers, "Content-Type": "text/plain"}, b"{}")[0] == 415
    monkeypatch.setattr(local_gateway.Handler, "assistant_read", lambda *args: {"authenticated": False})
    monkeypatch.setattr(local_gateway, "load_model_profile", lambda: pytest.fail("private profile read"))
    assert request(path, "POST", headers, b"{}")[0] == 401
    assert not calls


def test_gateway_flushes_ndjson_while_model_is_waiting(gateway, monkeypatch):
    server, _, calls = gateway
    end = threading.Event()
    profile = {"endpoint": "https://model.example.com/v1", "api_key": "personal-example-only"}
    monkeypatch.setattr(local_gateway, "load_model_profile", lambda: profile)
    monkeypatch.setattr(local_gateway.assistant, "HEARTBEAT_SECONDS", 0.04)

    def complete(endpoint, key, model, messages, *, on_text, on_wait):
        on_wait("fallback")
        on_text("先返回")
        assert end.wait(4), "browser must receive a partial answer before the worker returns"
        on_text("剩余答案")
        return "先返回剩余答案"

    monkeypatch.setattr(local_gateway.assistant.provider, "complete", complete)
    headers = {"Origin": server.origin, "X-NMS-Local-Auth": "1", "Content-Type": "application/json",
               "Accept": "application/x-ndjson"}
    connection = http.client.HTTPConnection("127.0.0.1", server.server_port, timeout=6)
    try:
        payload = {"provider": "local", "scope": "topology", "question": "查看拓扑"}
        connection.request("POST", "/api/v1/assistant/ask", json.dumps(payload).encode(), headers)
        response = connection.getresponse()
        assert response.status == 200 and response.headers["Content-Type"] == "application/x-ndjson"
        assert "no-store" in response.headers["Cache-Control"] and "Content-Length" not in response.headers
        events = []
        while line := response.readline():
            event = json.loads(line)
            events.append(event)
            if event["type"] == "heartbeat" and any(e.get("text") == "先返回" for e in events):
                end.set()
        assert end.is_set()
        assert any(e.get("stage") == "fallback" for e in events)
        assert events[-1]["type"] == "done"
        assert events[-1]["data"]["answer"] == "先返回剩余答案"
        assert all(value not in str(events) for value in [TOKEN, *profile.values()])
        assert [r["path"] for r in calls] == [local_gateway.AUTH_PATH, "/api/v1/topology"]
        assert all(r["method"] == "GET" and not r["body"] for r in calls)
    finally:
        end.set()
        connection.close()


def test_openai_local_key_lifecycle_and_isolation(gateway, tmp_path, monkeypatch):
    server, request, calls = gateway
    path = tmp_path / "assistant-openai.dpapi"
    key = "sk-proj-private-fixture-only"
    headers = {"Origin": server.origin, "X-NMS-Local-Auth": "1", "Content-Type": "application/json"}
    monkeypatch.setattr(local_gateway, "_openai_path", lambda: path)
    monkeypatch.delenv("OPENAI_API_KEY", raising=False)
    monkeypatch.setattr(local_gateway, "load_model_profile",
                        lambda: {"endpoint": "https://example.com/v1", "api_key": "separate-ds-key"})
    def fake_crypt(data, *, decrypt=False, openai=False):
        assert openai
        return data[::-1]
    monkeypatch.setattr(local_gateway, "crypt", fake_crypt)
    sent = []
    def complete(endpoint, secret, model, messages, **options):
        sent.append((endpoint, secret, model))
        return "ok"
    monkeypatch.setattr(local_gateway.assistant.provider, "complete", complete)

    def post(operation, data, code=200):
        status, h, raw = request("/api/v1/assistant/" + operation, "POST", headers, json.dumps(data).encode())
        assert status == code and h["Cache-Control"] == "no-store"
        assert all(secret not in str(raw) + str(h) + str(calls) for secret in (key, "separate-ds-key"))
        return json.loads(raw)["data"]

    saved = {"action": "save", "api_key": key}
    auto = {"provider": "openai", "model": "gpt-6.2-sol", "use_local_key": True}
    assert post("status", {})["openai_key_source"] == "none"
    post("test", auto, 422)
    post("openai-key", {"action": "save", "api_key": TOKEN}, 422)
    post("openai-key", {**saved, "base_url": "https://example.com"}, 422)
    assert not path.exists()
    assert post("openai-key", saved)["openai_key_source"] == "saved"
    assert key.encode() not in path.read_bytes()
    assert post("status", {})["local_profile"] is True
    assert post("status", {})["openai_key_source"] == "saved"
    for patch in ({"provider":"local"}, {"provider":"custom"}, {"provider":"official"},
                  {"api_key":"other"}, {"version":"1017"}, {"base_url":"https://example.com"},
                  {"use_local_key":"yes"}, {"model":"gpt-6.3-astra"}):
        post("test", {**auto, **patch}, 422)
    assert not sent
    assert post("test", auto)["connected"]
    assert post("ask", {**auto, "question":"查看拓扑", "scope":"topology"})["answer"] == "ok"
    assert sent == [(local_gateway.assistant.provider.OPENAI, key, "gpt-6.2-sol")] * 2
    assert post("test", {"provider":"local", "version":"1214"})["connected"]
    assert sent[-1][1] == "separate-ds-key"
    assert post("openai-key", {"action":"remove"})["openai_key_source"] == "none"
    assert not path.exists()
    post("test", auto, 422)
    assert all(r["method"] == "GET" and r["body"] == b"" for r in calls)


def test_openai_environment_rejects_other_origins_and_broken_profile(tmp_path, monkeypatch):
    path = tmp_path / "openai.dpapi"
    monkeypatch.setattr(local_gateway, "_openai_path", lambda: path)
    key = "sk-proj-fake-environment"
    monkeypatch.setenv("OPENAI_API_KEY", key)
    monkeypatch.setenv("OPENAI_BASE_URL", "https://other.example/v1")
    assert local_gateway.load_openai_key(TOKEN) == ("none", None)
    monkeypatch.delenv("OPENAI_BASE_URL")
    assert local_gateway.load_openai_key(TOKEN) == ("environment", key)
    assert local_gateway.load_openai_key(key) == ("none", None)
    path.write_bytes(b"broken")
    monkeypatch.setattr(local_gateway, "crypt", lambda *a, **kw: b"bad")
    assert local_gateway.load_openai_key(TOKEN) == ("unavailable", None)
    with pytest.raises(local_gateway.ProviderError):
        local_gateway.update_openai_key(json.dumps({"action":"save","api_key":key}), TOKEN)
    assert path.read_bytes() == b"broken"


def test_openai_profile_requires_active_gateway_authorization(gateway, monkeypatch):
    server, request, calls = gateway
    headers = {"Origin": server.origin, "X-NMS-Local-Auth": "1", "Content-Type": "application/json"}
    monkeypatch.setattr(local_gateway, "update_openai_key", lambda *args: pytest.fail("unauthorized write"))
    url = "/api/v1/assistant/openai-key"
    assert request(url, "POST", {**headers, "Origin":"https://other.example"}, b"{}")[0] == 403
    monkeypatch.setattr(local_gateway.Handler, "assistant_read", lambda *args: {"authenticated": False})
    assert request(url, "POST", headers, b"{}")[0] == 401
    assert not calls


def test_diag_local_only_fail_closed_and_never_forwarded(gateway, monkeypatch):
    from deploy import local_terminal
    server, request, calls = gateway
    path = "/local/terminal"
    assert request(path)[0] == 404
    hits = []
    monkeypatch.setattr(local_terminal, "open_console", lambda: hits.append("open") or "cancelled")
    monkeypatch.setattr(local_terminal, "read_summary", lambda t: hits.append(t) or {"free": 125})
    server.terminal = local_terminal.Terminal(lambda: "fixed")
    code, headers, html = request(path)
    assert code == 200 and TOKEN.encode() not in html and b"terminal.js" in html
    assert "frame-ancestors 'none'" in headers["Content-Security-Policy"]
    for suffix in [".js", ".css"]:
        assert request(path + suffix)[0] == 200
    valid = {"Origin": server.origin, "X-NMS-Local-Auth": "1",
             "Sec-Fetch-Site": "same-origin", "Referer": server.origin + path}
    for key in valid:
        assert request(path + "/open", "POST", {k:v for k,v in valid.items() if k!=key})[0] == 403
    for key, value in [("Origin","https://example.test"), ("Host","example.test"),
                       ("Referer",server.origin + "/"), ("Sec-Fetch-Site","cross-site"),
                       ("Sec-Fetch-Dest","iframe")]:
        assert request(path + "/check", "POST", {**valid,key:value})[0] == 403
    for suffix in ("/open?target=R1", "/check?command=anything", "/exec", "/check/", "/open#other"):
        assert request(path + suffix, "POST", valid)[0] == 404
    for suffix in ("/open", "/check"):
        assert request(path + suffix, "GET", valid)[0] == 404
        assert request(path + suffix, "POST", valid, b'{"command":"ignored"}')[0] == 403
    assert not hits
    assert json.loads(request(path + "/check", "POST", valid)[2])["report"] == {"free": 125}
    assert json.loads(request(path + "/open", "POST", valid)[2])["state"] == "cancelled"
    assert json.loads(request(path + "/open", "POST", valid)[2])["state"] == "busy"
    assert hits == ["fixed","open"] and not calls


def test_terminal_template_visibility_and_restricted_data():
    from deploy import local_terminal as t
    page = (t.ROOT/"app/web/index.html").read_bytes()
    assert t.decorate(page).count(t.LINK) == 2
    assert t.LINK not in page
    args = t.ssh_arguments()
    assert args[-1] == f"root@{HOST}"
    assert "StrictHostKeyChecking=yes" in args and "ClearAllForwardings=yes" in args
    assert "PubkeyAuthentication=no" in args and TOKEN not in str(args)
    data = dict(total=1000, free=90, uptime=20, db_bytes=100, at=500,
                app="active", sensor="failed", password="untrusted", runs=[
                    [8, "running", "2026-12-27T01:20:00Z", None]])
    assert "password" not in t.sanitize(data)
    assert t.sanitize({**data,"sensor":"private"})["sensor"] == "unknown"
    for patch in [{"runs":[[1, "ok", "raw log", ""]]}, {"free": -1}, {"at": True}]:
        with pytest.raises(ValueError):
            t.sanitize({**data, **patch})
    assert t.sanitize({**data, "runs": None})["runs"] is None


def test_terminal_disconnect_and_sensitive_exception_are_sanitized(monkeypatch):
    from deploy import local_terminal as t
    term=t.Terminal(lambda: None)
    assert term.perform("check") == {"state": "unavailable"}
    def fail():
        raise RuntimeError(TOKEN)
    monkeypatch.setattr(t, "open_console", fail)
    assert term.perform("open") == {"state": "unavailable"}
    with pytest.raises(ValueError):
        term.perform("command")


def test_native_handoff_requires_independent_confirmation(monkeypatch):
    from types import SimpleNamespace
    from deploy import local_terminal as t
    if not hasattr(t.os,"startfile"):
        windows = SimpleNamespace(name="nt", environ={"SystemRoot": "/windows"})
    else:
        windows = SimpleNamespace(name="nt", environ=t.os.environ)
    calls = []
    windows.startfile = lambda *args: calls.append(args)
    choice = [7,6]
    dialog = SimpleNamespace(MessageBoxW=lambda *a: choice.pop(0))
    monkeypatch.setattr(t,"os",windows)
    monkeypatch.setattr(t.ctypes,"windll",SimpleNamespace(user32=dialog),raising=False)
    monkeypatch.setattr(t.Path,"is_file",lambda p: True)
    assert t.open_console()=="cancelled" and not calls
    assert t.open_console()=="opened"
    client, op, args, cwd = calls[0]
    assert client.endswith("ssh.exe") and op=="open" and cwd==str(t.ROOT)
    assert args.endswith(f"root@{HOST}") and TOKEN not in args
