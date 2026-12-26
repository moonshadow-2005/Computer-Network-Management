"""本机分流入口：路由菜单、令牌读取与真实网关就绪契约。"""
import io
import json
from pathlib import Path
from types import SimpleNamespace

import pytest

from deploy import open_dashboard as od


def test_route_menu_redirects_only_enabled_modes():
    server = od.RouteServer(0, ("demo", "dev"), demo_port=18001, dev_port=18000)
    try:
        status, _, headers, body = server.response("GET", "/")
        assert status == 200
        page = body.decode()
        assert 'href="/demo"' in page and 'href="/dev"' in page
        assert "只读样例" in page and "DEV 真实数据" in page
        assert f"http://127.0.0.1:18001/" in page
        status, _, headers, _ = server.response("GET", "/demo")
        assert (status, headers["Location"]) == (303, "http://127.0.0.1:18001/")
        assert server.response("GET", "/dev")[0] == 303
        assert server.response("GET", "/../.env")[0] == 400
        assert server.response("GET", "/missing")[0] == 404
    finally:
        server.close()


def test_route_hides_disabled_mode():
    server = od.RouteServer(0, ("demo",), demo_port=18001, dev_port=18000)
    try:
        page = server.response("GET", "/")[3].decode()
        assert 'href="/demo"' in page and 'href="/dev"' not in page
        assert server.response("GET", "/dev")[0] == 404
    finally:
        server.close()


def test_route_refuses_menu_on_data_port():
    server = od.RouteServer(0, ("demo", "dev"), demo_port=18001, dev_port=18000)
    try:
        server.demo_port = server.port
        assert server.response("GET", "/")[0] == 409
    finally:
        server.close()


def test_read_token_uses_named_value_from_repo_env(tmp_path, monkeypatch):
    token = "dev-token-for-test-123456"
    env_file = tmp_path / ".env"
    env_file.write_text(f"# roots\nDEV_PASSWORD=should-not-be-needed\nDEV_TOKEN='{token}'\n",
                        encoding="utf-8")
    monkeypatch.delenv("DEV_TOKEN", raising=False)
    monkeypatch.setattr(od, "ENV_FILE", env_file)
    assert od.read_token() == token


def test_read_token_prefers_environment(tmp_path, monkeypatch):
    env_file = tmp_path / ".env"
    env_file.write_text("DEV_TOKEN=file-token-1234567890\n", encoding="utf-8")
    token = "environment-token-123456"
    monkeypatch.setenv("DEV_TOKEN", token)
    monkeypatch.setattr(od, "ENV_FILE", env_file)
    assert od.read_token() == token


@pytest.mark.parametrize("text", ["", "DEV_PASSWORD=not-a-token\n", "DEV_TOKEN=short\n",
                                  "DEV_TOKEN=one-123456789012\nDEV_TOKEN=two-123456789012\n"])
def test_read_token_rejects_missing_invalid_or_duplicate(tmp_path, monkeypatch, text):
    env_file = tmp_path / ".env"
    env_file.write_text(text, encoding="utf-8")
    monkeypatch.delenv("DEV_TOKEN", raising=False)
    monkeypatch.setattr(od, "ENV_FILE", env_file)
    with pytest.raises(od.ConfigurationError):
        od.read_token()


def test_demo_child_env_strips_dev_and_management_settings(monkeypatch):
    for name in ("NMS_API_TOKEN", "NMS_DB", "DEV_TOKEN", "DEV_PASSWORD"):
        monkeypatch.setenv(name, "private")
    monkeypatch.setenv("PATH", "kept")
    child = od.demo_child_env()
    assert all(name not in child for name in ("NMS_API_TOKEN", "NMS_DB", "DEV_TOKEN", "DEV_PASSWORD"))
    assert child["PATH"] == "kept"


def test_tunnel_argv_only_binds_loopback_and_uses_batch_mode():
    argv = od.tunnel_argv(Path("ssh"), "dev", local_port=18123)
    assert argv[-1] == "dev"
    assert "127.0.0.1:18123:127.0.0.1:8000" in argv
    assert "BatchMode=yes" in argv and "ExitOnForwardFailure=yes" in argv
    assert argv[1:3] == ["-N", "-T"]


@pytest.mark.parametrize("host,ok", [("240a:a019::100", True), ("240A:A019::0100", True),
                                     ("192.0.2.10", False), ("240a:a019::101", False)])
def test_ssh_target_must_be_the_course_dev(monkeypatch, host, ok):
    monkeypatch.setattr(od.subprocess, "run",
                        lambda *args, **kwargs: SimpleNamespace(
                            returncode=0, stdout=f"user root\nhostname {host}\nport 22\n"))
    if ok:
        od.validate_ssh_target(Path("ssh"), "dev")
    else:
        with pytest.raises(od.ConfigurationError):
            od.validate_ssh_target(Path("ssh"), "dev")


def _gateway_response(payload, headers=None):
    response = io.BytesIO(json.dumps(payload).encode())
    response.headers = headers or {}
    return response


def test_verify_gateway_requires_marker_only_on_auth(monkeypatch):
    requests = []

    class Opener:
        def open(self, request, timeout):
            requests.append(request)
            if request.full_url.endswith("/health"):
                # 真实网关的 health 响应没有 X-NMS-Local-Gateway。
                return _gateway_response(
                    {"status": "ok", "data": {"database": "ok", "live_enabled": True}})
            return _gateway_response(
                {"status": "ok", "data": {"authenticated": True}},
                {"X-NMS-Local-Gateway": "1"})

    monkeypatch.setattr(od, "_opener", lambda: Opener())
    assert od.verify_gateway(8000) == {"authenticated": True}
    assert [request.full_url for request in requests] == [
        "http://127.0.0.1:8000/api/v1/health",
        "http://127.0.0.1:8000/api/v1/auth/status",
    ]
    assert all(request.get_header("X-nms-local-auth") == "1" for request in requests)


def test_verify_gateway_rejects_missing_marker_or_rejected_token(monkeypatch):
    def opener_for(auth_marker, authenticated):
        class Opener:
            def open(self, request, timeout):
                if request.full_url.endswith("/health"):
                    return _gateway_response(
                        {"status": "ok", "data": {"database": "ok", "live_enabled": True}})
                headers = {"X-NMS-Local-Gateway": auth_marker} if auth_marker else {}
                return _gateway_response(
                    {"status": "ok", "data": {"authenticated": authenticated}}, headers)

        return Opener()

    monkeypatch.setattr(od, "_opener", lambda: opener_for(None, True))
    with pytest.raises(od.ConfigurationError):
        od.verify_gateway(8000)

    monkeypatch.setattr(od, "_opener", lambda: opener_for("1", False))
    with pytest.raises(od.ConfigurationError):
        od.verify_gateway(8000)


def test_launchers_are_ascii_only_and_run_the_split_entry():
    for name in ("一键打开网络管理网页.cmd", "一键打开真实网页.cmd"):
        content = (Path(__file__).resolve().parents[1] / name).read_bytes()
        assert all(byte < 128 for byte in content), name
        assert b"deploy\\open_dashboard.py" in content
