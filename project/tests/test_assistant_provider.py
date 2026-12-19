"""Exercise the transport without DNS, sockets, provider keys or external calls."""
from __future__ import annotations

from io import BytesIO
import json
import socket
import ssl
import traceback
from unittest.mock import MagicMock

import pytest

from app.modules import assistant_provider as provider


HOST = "service.example"
URL = f"https://{HOST}/compatible/v1"
KEY = "fixture-only-testing"
MESSAGES = [{"role": "user", "content": "查看全网状态"}]


def invoke():
    return provider.complete(URL, KEY, "deepseek-flash", MESSAGES)


def response(value="正常", **fields):
    message = {"content": value, "reasoning_content": "sensitive"}
    return json.dumps({"choices": [{"message": message, **fields}]}).encode()


@pytest.fixture(autouse=True)
def offline(monkeypatch):
    def disallow(*args, **kwargs):
        pytest.fail("a unit test attempted network access")

    monkeypatch.setattr(socket, "getaddrinfo", disallow)
    monkeypatch.setattr(socket, "socket", disallow)


@pytest.mark.parametrize(("base", "full"), [
    ("https://api.deepseek.com/", "https://api.deepseek.com/chat/completions"),
    ("https://API.DEEPSEEK.COM/v1", "https://api.deepseek.com/v1/chat/completions"),
    ("https://service.example", "https://service.example/v1/chat/completions"),
    (URL + "/", URL + "/chat/completions"),
    (URL + "/chat/completions/", URL + "/chat/completions"),
    ("https://service.example:8443/api/v3", "https://service.example:8443/api/v3/chat/completions"),
])
def test_normalized_endpoint(base, full):
    assert provider.normalize_endpoint(base) == full
    assert provider.normalize_endpoint(full) == full


@pytest.mark.parametrize("base", [
    "", "http://api.deepseek.com", "file:///local", URL + "?key=private", URL + "#fragment",
    URL + "?", "https://private:token@service.example", "https://@service.example",
    "https://service.example:0", "https://service.example:65536", "https://service.example:",
    "https://127.0.0.1", "https://localhost", "https://127.1", "https://2130706433",
    "https://10.0.3.1", "https://192.168.1.1", "https://169.254.1.1", "https://100.64.0.1",
    "https://[::1]", "https://[::ffff:127.0.0.1]", "https://[fc00::1]", "https://[fe80::2]",
    "https://[64:ff9b::a00:1]", "https://[2002:7f00:1::]", "https://224.0.0.1",
    URL + "/../other", URL + "/%2e%2e", URL + "/\\other", URL + "/\r\nX-Test:x",
])
def test_deny_invalid_urls_before_request(base):
    with pytest.raises(provider.ProviderError) as exc:
        provider.complete(base, KEY, "deepseek-flash", MESSAGES)
    assert exc.value.status == 422
    assert "private" not in str(exc.value)


@pytest.mark.parametrize(("key", "model"), [
    ("", "deepseek-flash"), (KEY + "\r\nX-Test: value", "deepseek-flash"), (KEY, "ds\ninvalid")
])
def test_invalid_credentials_and_model_never_reach_transport(key, model):
    with pytest.raises(provider.ProviderError) as exc:
        provider.complete(URL, key, model, MESSAGES)
    assert exc.value.status == 422
    assert KEY not in str(exc.value)


@pytest.mark.parametrize("oversized", [True, False])
def test_bound_response_and_reject_short_read(monkeypatch, oversized):
    conn = MagicMock()
    reply = conn.getresponse.return_value
    reply.status = 200
    reply.read1.side_effect = [response(), b""]
    reply.length = 0 if oversized else 80
    if oversized:
        monkeypatch.setattr(provider, "_MAX_RESPONSE", 8)
    monkeypatch.setattr(provider, "_PinnedHTTPS", lambda *a, **kw: conn)
    with pytest.raises(provider.ProviderError) as exc:
        invoke()
    assert exc.value.status == 502
    conn.close.assert_called_once()


def _address(ip):
    return socket.AF_INET, socket.SOCK_STREAM, 6, "", (ip, 443)


def test_dns_mixed_answers_do_not_send_credentials(monkeypatch):
    monkeypatch.setattr(socket, "getaddrinfo", lambda *a, **kw: [_address("1.1.1.1"), _address("10.0.0.1")])
    with pytest.raises(provider.ProviderError) as exc:
        invoke()
    assert exc.value.status == 422


def test_https_request_and_pinned_address(monkeypatch):
    dns = MagicMock(side_effect=[[_address("1.1.1.1")], [_address("127.0.0.1")]])
    raw, secure = MagicMock(), MagicMock()
    data = response()
    secure.makefile.return_value = BytesIO(
        b"HTTP/1.1 200 OK\r\nContent-Length: " + str(len(data)).encode() + b"\r\n\r\n" + data)
    context = ssl.create_default_context()
    assert context.check_hostname and context.verify_mode == ssl.CERT_REQUIRED
    wrap = MagicMock(return_value=secure)
    monkeypatch.setattr(context, "wrap_socket", wrap)
    monkeypatch.setattr(ssl, "create_default_context", lambda: context)
    monkeypatch.setattr(socket, "getaddrinfo", dns)
    monkeypatch.setattr(socket, "socket", lambda *args: raw)

    assert invoke() == "正常"
    dns.assert_called_once_with(HOST, 443, type=socket.SOCK_STREAM)
    raw.connect.assert_called_once_with(("1.1.1.1", 443))
    wrap.assert_called_once_with(raw, server_hostname=HOST)
    assert raw.settimeout.call_args.args[0] >= 120
    wire = b"".join(call.args[0] for call in secure.sendall.call_args_list)
    header, body = wire.split(b"\r\n\r\n")
    assert header.startswith(b"POST /compatible/v1/chat/completions HTTP/1.1")
    assert b"Host: service.example" in header
    assert b"Authorization: Bearer " + KEY.encode() in header
    assert json.loads(body) == {"model": "deepseek-flash", "messages": MESSAGES,
                                "thinking": {"type": "disabled"}, "stream": False}
    secure.close.assert_called()


@pytest.mark.parametrize("first", [400, 422, 429])
def test_one_retry_with_appropriate_payload(monkeypatch, first):
    post = MagicMock(side_effect=[(first, b"private diagnostics"), (200, response())])
    sleep = MagicMock()
    monkeypatch.setattr(provider, "_post", post)
    monkeypatch.setattr(provider.time, "sleep", sleep)
    assert invoke() == "正常"
    assert post.call_count == 2
    original, retry = (call.args[2] for call in post.call_args_list)
    if first == 429:
        sleep.assert_called_once_with(1)
        assert retry == original
    else:
        assert "thinking" in original
        assert retry == {"model": "deepseek-flash", "messages": MESSAGES, "stream": False}
        sleep.assert_not_called()


@pytest.mark.parametrize(("status", "mapped"), [
    (302, 502), (307, 502), (401, 502), (403, 502), (429, 429), (500, 502), (504, 504)
])
def test_upstream_failures_never_leak_or_redirect(monkeypatch, capsys, status, mapped):
    post = MagicMock(return_value=(status, f"{KEY} {HOST} upstream detail".encode()))
    monkeypatch.setattr(provider, "_post", post)
    monkeypatch.setattr(provider.time, "sleep", MagicMock())
    with pytest.raises(provider.ProviderError) as exc:
        invoke()
    assert post.call_count == (2 if status == 429 else 1)
    assert exc.value.status == mapped
    assert all(text not in str(exc.value) for text in (HOST, KEY, "upstream detail"))
    assert capsys.readouterr() == ("", "")


@pytest.mark.parametrize(("error", "status"), [
    (TimeoutError, 504), (ssl.SSLError, 502), (socket.gaierror, 502), (ConnectionResetError, 502),
])
def test_transport_errors_are_redacted(monkeypatch, error, status):
    post = MagicMock(side_effect=error(f"{KEY} {HOST}"))
    monkeypatch.setattr(provider, "_post", post)
    with pytest.raises(provider.ProviderError) as exc:
        invoke()
    assert exc.value.status == status
    assert post.call_count == 1
    formatted = "".join(traceback.format_exception(exc.value))
    assert KEY not in formatted and HOST not in formatted


def test_sse_only_returns_completed_text(monkeypatch):
    def event(delta):
        return "data: " + json.dumps({"choices": [{"delta": delta}]}) + "\n\n"

    data = (": keepalive\n\n" + event({"role": "assistant", "content": None})
            + event({"reasoning_content": "sensitive", "content": "<thi"})
            + event({"content": "nk>private</think>网"}) + event({"content": "络正常"})
            + 'data: {"choices":[]}\n\ndata: [DONE]\n\n')
    monkeypatch.setattr(provider, "_post", lambda *args: (200, data.encode()))
    assert invoke() == "网络正常"


@pytest.mark.parametrize("body", [
    response("<analysis>secret</analysis>正常"),
    response([{"type": "reasoning", "text": "sensitive"}, {"type": "text", "text": "正常"}]),
])
def test_extract_final_text(monkeypatch, body):
    monkeypatch.setattr(provider, "_post", lambda *args: (200, body))
    assert invoke() == "正常"


@pytest.mark.parametrize("bad_data", [
    b"", b"{}", b"not json", b"\xff", b'{"choices":[null]}', b'{"error":"sensitive"}',
    b'data: {"choices":[{"delta":{"content":"incomplete"}}]}\n',
    response(None), response(""), response("answer", finish_reason="length"),
    response(KEY), response(HOST.upper()), response("<think>private"), response("\ud800"),
])
def test_reject_incomplete_or_sensitive_content(monkeypatch, bad_data):
    monkeypatch.setattr(provider, "_post", lambda *args: (200, bad_data))
    with pytest.raises(provider.ProviderError) as exc:
        invoke()
    assert exc.value.status == 502
    assert all(text not in str(exc.value) for text in (KEY, HOST, "sensitive", "private", "incomplete"))
