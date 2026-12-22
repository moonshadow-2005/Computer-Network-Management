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


def stream_event(content=None, **fields):
    data = {"choices": [{"delta": {"content": content, **fields}}]}
    return ("data: " + json.dumps(data, ensure_ascii=False) + "\r\n\r\n").encode()


def stream_call(pieces, waits=None):
    return provider.complete(URL, KEY, "deepseek-flash", MESSAGES, on_text=pieces.append,
                             on_wait=waits.append if waits is not None else None)


def stream_server(monkeypatch, chunks):
    conn = MagicMock()
    reply = conn.getresponse.return_value
    reply.status = 200
    reply.length = 0
    reply.read1.side_effect = chunks
    monkeypatch.setattr(provider, "_PinnedHTTPS", lambda *a, **kw: conn)
    return conn


def test_stream_delivers_each_short_delta_before_next_read_and_done(monkeypatch):
    pieces = []

    def chunks():
        yield b": keepalive\r\n\r\n" + stream_event(role="assistant", reasoning_content="hidden")
        assert not pieces
        yield stream_event(" 网络")
        assert pieces == ["网络"]
        yield stream_event("正常")
        assert pieces == ["网络", "正常"]
        yield stream_event("，时延 < 5 毫秒")
        assert pieces == ["网络", "正常", "，时延 < 5 毫秒"]
        yield b'data: {"choices":[]}\n\ndata: [DONE]\n\n' + stream_event("after termination")
        yield b""

    conn = stream_server(monkeypatch, chunks())
    assert stream_call(pieces) == "".join(pieces) == "网络正常，时延 < 5 毫秒"
    assert json.loads(conn.request.call_args.args[2]) == {
        "messages": MESSAGES, "model": "deepseek-flash", "stream": True,
    }
    conn.close.assert_called_once()


def test_stream_official_endpoint_can_disable_thinking(monkeypatch):
    pieces = []
    conn = stream_server(monkeypatch, [stream_event("网络正常"), b"data: [DONE]\n", b""])
    assert provider.complete("https://api.deepseek.com", KEY, "deepseek-flash", MESSAGES,
                             on_text=pieces.append) == "网络正常"
    assert json.loads(conn.request.call_args.args[2]) == {
        "messages": MESSAGES, "model": "deepseek-flash", "stream": True,
        "thinking": {"type": "disabled"},
    }
    assert pieces == ["网络正常"]


def test_stream_byte_fragments_and_nested_hidden_tags(monkeypatch):
    pieces = []
    text = "  <THINK flag='1'>secret<analysis>private</analysis></THINK>网络\n正常  "
    data = b"".join(stream_event(ch, reasoning_content="sensitive") for ch in text)
    data += stream_event([{"type": "reasoning", "text": "private"}, {"type": "text", "text": "！"}])
    data += b'data: {"choices":[{"delta":{},"finish_reason":"stop"}]}\n'
    stream_server(monkeypatch, (data[i:i+1] for i in range(len(data)+1)))
    assert stream_call(pieces) == "".join(pieces) == "网络\n正常  ！"


@pytest.mark.parametrize("secret", [
    KEY, HOST.upper(), URL, "sk-abcdef", "nms2_abcdef", "ghp_abcdef", "github_pat_abcdef",
    "bEaReR abcdef", "-----BEGIN RSA PRIVATE KEY-----", "API_key = abcdef", "密码：abcdef",
    "口令=abcdef", "令牌: abcdef", "密钥=abcdef", "password : abcdef", "community=abcdef",
])
def test_stream_split_credentials_are_never_released(monkeypatch, secret):
    pieces = []
    data = stream_event("检查") + b"".join(stream_event(ch) for ch in secret) + b"data: [DONE]\n"
    stream_server(monkeypatch, [data, b""])
    with pytest.raises(provider.ProviderError) as exc:
        stream_call(pieces)
    assert exc.value.status == 502
    assert secret not in str(exc.value)
    assert pieces == ["检查"]


@pytest.mark.parametrize("unsafe", [
    stream_event("<analysis>secret") + b"data: [DONE]\n",
    stream_event("<analysis <bad>secret") + b"data: [DONE]\n",
    stream_event("<think>secret</analysis>") + b"data: [DONE]\n",
    stream_event("<reasoning_content>secret</reasoning_content>") + b"data: [DONE]\n",
    stream_event(reasoning_content="secret") + b"data: [DONE]\n",
    b'data: {"error":"secret"}\n',
    b'data: {"choices":[{"delta":{"content":"secret"},"finish_reason":"length"}]}\n',
    response([{"type": "text", "text": "正常"}, {"type": "text", "text": KEY}]),
    response("正常<think>secret"),
])
def test_stream_bad_or_private_response_has_no_visible_text(monkeypatch, unsafe):
    pieces = []
    stream_server(monkeypatch, [unsafe, b""])
    with pytest.raises(provider.ProviderError) as exc:
        stream_call(pieces)
    assert exc.value.status == 502 and "secret" not in str(exc.value)
    assert not pieces


@pytest.mark.parametrize("first", [200, 400, 406, 415, 422, 429])
def test_stream_json_compatibility_and_wait_events(monkeypatch, first):
    pieces, waits = [], []
    replies = [(first, b"")] if first != 200 else []
    body = response("<think>secret</think> API 文档可用 ")
    post = MagicMock(side_effect=[*replies, (200, body)])
    sleep = MagicMock()
    monkeypatch.setattr(provider, "_post", post)
    monkeypatch.setattr(provider.time, "sleep", sleep)
    assert stream_call(pieces, waits) == "API 文档可用"
    assert pieces == ["API 文档可用"]
    assert post.call_count == (1 if first == 200 else 2)
    assert post.call_args_list[0].args[2]["stream"] is True
    if first == 429:
        assert waits == ["retry"]
        sleep.assert_called_once_with(1)
        assert post.call_args.args[2]["stream"] is True
    else:
        sleep.assert_not_called()
        assert waits == ([] if first == 200 else ["fallback"])
        if first != 200:
            assert post.call_args.args[2] == {
                "model": "deepseek-flash", "messages": MESSAGES, "stream": False,
            }


@pytest.mark.parametrize("failure", [b"", TimeoutError("private"), stream_event("正常")])
def test_stream_interruption_and_aggregate_size_bound_do_not_replay(monkeypatch, failure):
    pieces, waits = [], []
    first = stream_event("网络")
    monkeypatch.setattr(provider, "_MAX_RESPONSE", len(first) + 1)
    conn = stream_server(monkeypatch, [first, failure, b""])
    with pytest.raises(provider.ProviderError) as exc:
        stream_call(pieces, waits)
    assert exc.value.status == (504 if isinstance(failure, TimeoutError) else 502)
    assert pieces == ["网络"] and not waits
    conn.request.assert_called_once()
    conn.close.assert_called_once()


def openai_response(text="就绪"):
    return {"status": "completed", "output": [
        {"type": "reasoning", "summary": [{"text": "private"}]},
        {"type": "message", "role": "assistant", "phase": "commentary",
         "content": [{"type": "output_text", "text": "not final"}]},
        {"type": "message", "role": "assistant", "phase": "final_answer",
         "content": [{"type": "output_text", "text": text}]}]}


@pytest.mark.parametrize("model", provider.OPENAI_MODELS)
def test_openai_responses_json(monkeypatch, model):
    def post(url, key, body):
        assert url == "https://api.openai.com/v1/responses" and key == KEY
        assert body == {"model": model, "input": MESSAGES, "stream": False, "store": False,
                        "reasoning": {"effort": "low"}}
        return 200, json.dumps(openai_response()).encode()

    monkeypatch.setattr(provider, "_post", post)
    assert provider.complete(provider.OPENAI, KEY, model, MESSAGES, effort="low") == "就绪"


def test_openai_stream_requires_completion_and_only_emits_final_text(monkeypatch):
    pieces = []

    def event(kind, **data):
        return ("event: response." + kind + "\ndata: " + json.dumps(
            {"type": "response." + kind, **data}, ensure_ascii=False) + "\n\n").encode()

    def chunks():
        yield event("created")
        yield event("reasoning_text.delta", delta="private")
        yield event("output_item.added", item={"type":"message","role":"assistant","phase":"commentary","id":"c"})
        yield event("output_text.delta", item_id="c", delta="private")
        assert not pieces
        yield event("output_item.added", item={"type":"message","role":"assistant","id":"m"})
        raw = event("output_text.delta", item_id="m", delta="网络")
        for byte in raw:
            yield bytes([byte])
        assert pieces == ["网络"]
        yield event("output_text.delta", item_id="m", delta="正常")
        yield event("output_text.done", text="网络正常")
        yield event("completed", response=openai_response("网络正常"))
        yield b""

    monkeypatch.setattr(provider, "_local_proxy", lambda: None)
    conn = stream_server(monkeypatch, chunks())
    text = provider.complete(provider.OPENAI, KEY, "gpt-5.4", MESSAGES, on_text=pieces.append)
    assert text == "".join(pieces) == "网络正常"
    assert conn.request.call_args.args[1] == "/v1/responses"
    assert json.loads(conn.request.call_args.args[2])["reasoning"]["effort"] == "medium"


@pytest.mark.parametrize("raw", [
    b'data: {"type":"response.incomplete"}\n',
    b'data: {"type":"response.failed"}\n', b'data: [DONE]\n',
    b'data: {"type":"response.output_text.done","text":"partial"}\n',
    json.dumps(openai_response(KEY)).encode(), json.dumps(openai_response("")).encode(),
])
def test_openai_rejects_partial_and_secret_outputs(monkeypatch, raw):
    pieces = []
    monkeypatch.setattr(provider, "_post", lambda *args: (200,raw))
    with pytest.raises(provider.ProviderError):
        provider.complete(provider.OPENAI, KEY, "gpt-5.4", MESSAGES, on_text=pieces.append)
    assert not pieces


def test_openai_never_retries_chat_body_or_routes_project_key_elsewhere(monkeypatch):
    sent = []
    def post(url, key, payload):
        sent.append(url)
        return 400, b"upstream"
    monkeypatch.setattr(provider, "_post", post)
    for endpoint in [provider.OPENAI, URL]:
        with pytest.raises(provider.ProviderError):
            provider.complete(endpoint, "sk-proj-fixture", "gpt-5.4", MESSAGES)
    assert sent == [provider.OPENAI]


def test_windows_openai_connect_tunnel_only_for_fixed_target(monkeypatch):
    monkeypatch.setattr(provider, "sys", MagicMock(platform="win32"))
    monkeypatch.setattr(provider, "proxy_bypass", lambda host: False)
    monkeypatch.setattr(provider, "getproxies", lambda: {"https":"http://127.0.0.1:7890"})
    assert isinstance(provider._connection(URL), provider._PinnedHTTPS)
    connection = MagicMock()
    monkeypatch.setattr(provider.http.client, "HTTPSConnection", connection)
    assert provider._connection(provider.OPENAI) is connection.return_value
    connection.return_value.set_tunnel.assert_called_once_with("api.openai.com",443)
    monkeypatch.setattr(provider, "getproxies", lambda: {"https":"http://external.example:7890"})
    assert provider._local_proxy() is None


def test_astra_cannot_reach_openai_transport(monkeypatch):
    def forbidden(*args):
        pytest.fail("disabled model reached transport")

    monkeypatch.setattr(provider, "_post", forbidden)
    with pytest.raises(provider.ProviderError) as exc:
        provider.complete(provider.OPENAI, KEY, "gpt-6.3-astra", MESSAGES)
    assert exc.value.status == 422
