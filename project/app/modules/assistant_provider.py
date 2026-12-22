"""Synchronous, credential-isolated Responses and Chat Completions transport.

Only the configured HTTPS origin receives a request. Concurrency is controlled
by the caller, including the time spent on the single permitted retry.
"""
from __future__ import annotations

from contextvars import ContextVar
import http.client
import ipaddress
import json
import re
import socket
import ssl
import sys
import time
from typing import Callable
from urllib.parse import urlsplit
from urllib.request import getproxies, proxy_bypass


class ProviderError(Exception):
    def __init__(self, status: int, message: str):
        super().__init__(message)
        self.status = status


_TIMEOUT = 150
OPENAI = "https://api.openai.com/v1/responses"
OPENAI_MODELS = ("gpt-6-luna", "gpt-6.2-sol", "gpt-6.1-sol", "gpt-5.4", "gpt-5.4-mini")
_MAX_RESPONSE = 8 * 1024 * 1024  # transport safety bound, independent of token usage
_BAD_URL = "请填写有效的公网 HTTPS 接口地址，地址中不能包含密钥、查询参数或片段。"
_BAD_REPLY = "模型响应格式不完整或没有最终正文，请检查模型与接口是否兼容。"
_DNS_LABEL = re.compile(r"[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?")
SECRET_PATTERN = re.compile(
    r"(?i)(?:sk-|nms2_|ghp_|github_pat_)[A-Za-z0-9_./+=-]{6,}|Bearer\s+\S+|"
    r"-----BEGIN [^-\n]*PRIVATE KEY|(?:api[_ -]?key|密码|口令|令牌|密钥|password|community)\s*[:=：]\s*\S+"
)


def _public_address(address: str) -> None:
    ip = ipaddress.ip_address(address)
    # is_global alone includes multicast addresses and, on some Python
    # releases, IPv4 translation/transition ranges.
    if (not ip.is_global or ip.is_multicast or ip.is_reserved or ip.is_link_local
            or ip.is_loopback or ip.is_unspecified or "%" in address
            or (ip.version == 6 and (ip.sixtofour or ip.teredo or ip.ipv4_mapped or ip.is_site_local))):
        raise ProviderError(422, _BAD_URL)


def normalize_endpoint(base_url: str) -> str:
    """Normalize syntax here; validate all resolved addresses just before use."""
    if (not isinstance(base_url, str) or len(base_url) > 2048
            or re.search(r"[^!-~]|[\\?#%@]", base_url)):
        raise ProviderError(422, _BAD_URL)
    try:
        url = urlsplit(base_url)
        host, port = url.hostname, url.port
        if url.scheme != "https" or not host or port == 0 or url.netloc.endswith(":"):
            raise ProviderError(422, _BAD_URL)
        if ":" in host or all(re.fullmatch(r"(?:\d+|0x[a-f0-9]+)", part) for part in host.split(".")):
            _public_address(host)
        elif (len(host) > 253 or "." not in host or host.endswith((".localhost", ".local", ".internal"))
              or not all(_DNS_LABEL.fullmatch(label) for label in host.split("."))):
            raise ProviderError(422, _BAD_URL)
        authority = f"[{host}]" if ":" in host else host
        if port is not None:
            authority += f":{port}"
        if url.netloc.lower() != authority:
            raise ProviderError(422, _BAD_URL)
        path = url.path.rstrip("/")
        if path and any(part in (".", "..") or not re.fullmatch(r"[a-zA-Z0-9._~:+-]+", part)
                        for part in path[1:].split("/")):
            raise ProviderError(422, _BAD_URL)
        if not path and host != "api.deepseek.com":
            path = "/v1"
        if not path.endswith("/chat/completions"):
            path += "/chat/completions"
        return f"https://{authority}{path}"
    except ValueError:
        raise ProviderError(422, _BAD_URL) from None


class _PinnedHTTPS(http.client.HTTPSConnection):
    def connect(self) -> None:
        # Refuse mixed public/private answers. Do not repeat resolution
        # between this check and connect, even during IPv4/IPv6 fallback.
        records = socket.getaddrinfo(self.host, self.port, type=socket.SOCK_STREAM)
        for _, _, _, _, address in records:
            _public_address(address[0])
        for family, kind, protocol, _, address in records[:4]:
            raw = socket.socket(family, kind, protocol)
            try:
                raw.settimeout(8)
                raw.connect(address)
            except OSError:
                raw.close()
                continue
            with raw:
                raw.settimeout(self.timeout)
                self.sock = self._context.wrap_socket(raw, server_hostname=self.host)
            return
        raise OSError("connection failed")


def _local_proxy():
    """Respect an existing Windows loopback CONNECT proxy for the fixed OpenAI host only."""
    if sys.platform != "win32":
        return None
    try:
        url = urlsplit(getproxies().get("https", ""))
        if (url.scheme == "http" and url.hostname in ("127.0.0.1", "::1", "localhost")
                and url.port and url.username is None and url.path in ("", "/")
                and not url.query and not url.fragment and not proxy_bypass("api.openai.com")):
            return ("127.0.0.1" if url.hostname == "localhost" else url.hostname, url.port)
    except (OSError, ValueError):
        pass
    return None


def _connection(endpoint):
    url = urlsplit(endpoint)
    context = ssl.create_default_context()
    proxy = _local_proxy() if endpoint == OPENAI else None
    if proxy:
        # No authorization on CONNECT. TLS and hostname verification precede the POST.
        conn = http.client.HTTPSConnection(*proxy, timeout=_TIMEOUT, context=context)
        conn.set_tunnel("api.openai.com", 443)
        return conn
    return _PinnedHTTPS(url.hostname, url.port or 443, timeout=_TIMEOUT, context=context)


def _post(endpoint: str, key: str, payload: dict,
          on_chunk: Callable[[bytes], None] | None = None) -> tuple[int, bytes]:
    url = urlsplit(endpoint)
    conn = _connection(endpoint)
    conn.set_debuglevel(0)
    try:
        conn.request("POST", url.path, json.dumps(payload, ensure_ascii=False).encode("utf-8"), {
            "Content-Type": "application/json",
            "Accept": "application/json, text/event-stream",
            "Authorization": "Bearer " + key,
        })
        response = conn.getresponse()
        with response:
            if response.status != 200:
                # No redirects, no upstream error pages, no header reflection.
                return response.status, b""
            result = bytearray()
            size = 0
            deadline = time.monotonic() + _TIMEOUT
            while True:
                if time.monotonic() >= deadline:
                    raise TimeoutError
                part = response.read1(65536)
                if not part:
                    break
                size += len(part)
                if size > _MAX_RESPONSE:
                    raise ProviderError(502, "模型返回的数据过大，请缩小查询范围。")
                if on_chunk is None:
                    result.extend(part)
                else:
                    on_chunk(part)
            if response.length:
                raise ProviderError(502, _BAD_REPLY)
            return response.status, bytes(result)
    finally:
        conn.close()


_HIDDEN_NAMES = ("think", "thinking", "analysis", "reasoning", "reasoning_content")
_TAG_START = re.compile(r"<\s*(?:(/)\s*)?(" + "|".join(_HIDDEN_NAMES) + r")\b", re.I)
_HIDDEN_TAG = re.compile(_TAG_START.pattern + r"[^<>]*>", re.I)
_PARTIAL_TAG = re.compile(r"<\s*(?:/\s*)?([a-z_]*)\Z", re.I)
# Include the beginning of every SECRET_PATTERN alternative. As soon as a
# possible credential starts, hold that suffix until the final safety check.
_MARKERS = ("sk-", "nms2_", "ghp_", "github_pat_", "bearer", "-----begin",
            "api", "密码", "口令", "令牌", "密钥", "password", "community", "http://", "https://")
_POTENTIAL = re.compile("|".join(map(re.escape, _MARKERS)), re.I)
_PREFIX = re.compile("(?:" + "|".join(re.escape(word[:i]) for word in _MARKERS
                                      for i in range(1, len(word))) + r")\Z", re.I)


class _VisibleAnswer:
    """Only send irreversible deltas after checking tag and secret boundaries."""

    def __init__(self, key, host, callback):
        self.key, self.host, self.callback = key, host, callback
        self.hidden = []
        self.tag = ""
        self.parts = []
        self.pending = ""
        self.sent = 0
        self.hold = False

    def feed(self, text):
        # SSE deltas can cut an opening or closing tag at any character.
        text = self.tag + text
        self.tag = ""
        start = 0
        for tag in _HIDDEN_TAG.finditer(text):
            if tag[1] and not self.hidden:
                raise ProviderError(502, _BAD_REPLY)
            if not self.hidden:
                self._visible(text[start:tag.start()])
            name = tag[2].lower()
            if tag[1]:
                if self.hidden.pop() != name:
                    raise ProviderError(502, _BAD_REPLY)
            else:
                if len(self.hidden) >= 32:
                    raise ProviderError(502, _BAD_REPLY)
                self.hidden.append(name)
            start = tag.end()
        tail = text[start:]
        pos = tail.rfind("<")
        if pos != -1 and ">" not in tail[pos:]:
            # Distinguish unfinished tags from ordinary metrics like RTT < 5 ms.
            part = tail[pos:]
            match = _PARTIAL_TAG.match(part)
            if _TAG_START.match(part) or (match and any(name.startswith(match[1].lower()) for name in _HIDDEN_NAMES)):
                self.tag, tail = part, tail[:pos]
                if len(self.tag) > 1024:
                    raise ProviderError(502, _BAD_REPLY)
        if not self.hidden:
            self._visible(tail)

    def _visible(self, text):
        if not text:
            return
        if _TAG_START.search(text):  # malformed nested delimiter
            raise ProviderError(502, _BAD_REPLY)
        self.parts.append(text)
        if not self.callback or self.hold:
            return
        chunk = self.pending + text
        if not self.sent:
            chunk = chunk.lstrip()
        if (_POTENTIAL.search(chunk) or self.key in chunk or self.host in chunk.lower()
                or re.search(r"[\ud800-\udfff]", chunk)):
            self.hold = True
            return
        partial = _PREFIX.search(chunk)
        cut = partial.start() if partial else len(chunk)
        # A bare key or hostname can straddle deltas without a known prefix.
        for word, value in ((self.key, chunk), (self.host, chunk.lower())):
            for i in range(min(len(value), len(word) - 1), 0, -1):
                if word.startswith(value[-i:]):
                    cut = min(cut, len(chunk) - i)
                    break
        ready = chunk[:cut].rstrip()
        self.pending = chunk[len(ready):]
        if len(self.pending) > 4096:
            self.hold = True
        if ready:
            self.callback(ready)
            self.sent += len(ready)

    def finish(self):
        if self.hidden or _TAG_START.match(self.tag):
            raise ProviderError(502, _BAD_REPLY)
        answer = ("".join(self.parts) + self.tag).strip()
        if not answer or re.search(r"[\ud800-\udfff]", answer):
            raise ProviderError(502, _BAD_REPLY)
        if SECRET_PATTERN.search(answer) or self.key in answer or self.host in answer.lower():
            raise ProviderError(502, "响应包含敏感连接信息，已阻止展示。")
        if self.callback and len(answer) > self.sent:
            self.callback(answer[self.sent:])
        return answer


meter = ContextVar("assistant_meter", default=None)


def _usage(obj):
    if not isinstance(obj, dict):
        return None
    incoming = obj.get("input_tokens", obj.get("prompt_tokens"))
    outgoing = obj.get("output_tokens", obj.get("completion_tokens"))
    details = obj.get("input_tokens_details") or obj.get("prompt_tokens_details") or {}
    cached = details.get("cached_tokens", obj.get("prompt_cache_hit_tokens", 0)) if isinstance(details,dict) else 0
    if all(type(x) is int and 0 <= x <= 10**10 for x in (incoming,outgoing,cached)) and cached <= incoming:
        return dict(input=incoming, output=outgoing, cached=cached)


class _ChatReply:
    """Read UTF-8 SSE events as they arrive. Also accept a single JSON body."""

    def __init__(self, key, host, callback):
        self.answer = _VisibleAnswer(key, host, callback)
        self.buffer = bytearray()
        self.mode = None
        self.finished = False
        self.usage = None

    def feed(self, data):
        start = len(self.buffer)
        self.buffer.extend(data)
        if self.mode == "json":
            return
        pos = 0
        while (end := self.buffer.find(b"\n", start)) != -1:
            line = self.buffer[pos:end].decode("utf-8-sig").strip()
            if self.mode is None and line.startswith("{"):
                self.mode = "json"
                break
            self._line(line)
            start = pos = end + 1
        del self.buffer[:pos]

    def _line(self, line):
        if not line.startswith("data:"):
            return
        self.mode = "sse"
        raw = line[5:].strip()
        if self.finished:
            # Some compatible providers emit a usage-only frame after finish_reason.
            if raw.startswith("{") and '"usage"' in raw:
                try:
                    info = json.loads(raw)
                    if isinstance(info,dict) and info.get("choices")==[]:
                        self.usage = _usage(info.get("usage")) or self.usage
                except ValueError:
                    pass
            return
        if raw == "[DONE]":
            self._done()
        elif raw:
            self._event(json.loads(raw), stream=True)

    def _done(self):
        self.finished = True

    def _event(self, event, *, stream):
        if not isinstance(event, dict) or "error" in event:
            raise ProviderError(502, _BAD_REPLY)
        self.usage = _usage(event.get("usage")) or self.usage
        choices = event.get("choices")
        if stream and choices == []:
            return  # usage-only event
        if not isinstance(choices, list) or not choices or not isinstance(choices[0], dict):
            raise ProviderError(502, _BAD_REPLY)
        first = choices[0]
        reason = first.get("finish_reason")
        if reason not in (None, "stop"):
            raise ProviderError(502, "模型未能完成回答，请缩小问题范围或检查服务配置。")
        if reason == "stop" or not stream:
            self.finished = True
        message = first.get("delta" if stream else "message") or {}
        if not isinstance(message, dict) or message.get("role", "assistant") != "assistant":
            raise ProviderError(502, _BAD_REPLY)
        value = message.get("content")
        if isinstance(value, str):
            self.answer.feed(value)
        elif isinstance(value, list):
            for item in value:
                if isinstance(item, dict) and item.get("type") == "text" and isinstance(item.get("text"), str):
                    self.answer.feed(item["text"])

    def finish(self):
        tail = self.buffer.decode("utf-8-sig").strip()
        if self.mode == "json" or self.mode is None and tail.startswith("{"):
            # The server ignored stream=true. Validate all parts atomically.
            self.answer.hold = True
            self._event(json.loads(tail), stream=False)
        else:
            self._line(tail)
        if not self.finished:
            raise ProviderError(502, _BAD_REPLY)
        return self.answer.finish()


class _ResponsesReply(_ChatReply):
    """Only final assistant text is visible. A terminal Responses event is required."""

    def __init__(self, key, host, callback):
        super().__init__(key, host, callback)
        self.visible_items = set()
        self.deltas = []

    def _done(self):
        # A chat-style [DONE] marker cannot replace response.completed.
        raise ProviderError(502, _BAD_REPLY)

    @staticmethod
    def _message(item):
        return (isinstance(item, dict) and item.get("type") == "message"
                and item.get("role") == "assistant" and item.get("phase") in (None, "final_answer"))

    def _event(self, event, *, stream):
        if not isinstance(event, dict) or event.get("error"):
            raise ProviderError(502, _BAD_REPLY)
        if stream:
            kind = event.get("type")
            if kind in ("error", "response.failed", "response.incomplete", "response.cancelled"):
                raise ProviderError(502, _BAD_REPLY)
            if kind == "response.output_item.added":
                item = event.get("item")
                if self._message(item) and isinstance(item.get("id"), str):
                    self.visible_items.add(item["id"])
            if kind == "response.output_text.delta" and event.get("item_id") in self.visible_items:
                delta = event.get("delta")
                if not isinstance(delta, str):
                    raise ProviderError(502, _BAD_REPLY)
                self.deltas.append(delta)
                self.answer.feed(delta)
            if kind != "response.completed":
                return
            event = event.get("response")
        if (not isinstance(event, dict) or event.get("status") != "completed" or event.get("error")
                or not isinstance(event.get("output"), list)):
            raise ProviderError(502, _BAD_REPLY)
        self.usage = _usage(event.get("usage"))
        text = "".join(part["text"] for item in event["output"] if self._message(item)
                       for part in item.get("content", []) if isinstance(part, dict)
                       and part.get("type") == "output_text" and isinstance(part.get("text"), str))
        if not text or (self.deltas and text != "".join(self.deltas)):
            raise ProviderError(502, _BAD_REPLY)
        if not self.deltas:
            self.answer.feed(text)
        self.finished = True


def complete(endpoint: str, api_key: str, model: str, messages: list[dict], *,
             effort: str = "medium",
             on_text: Callable[[str], None] | None = None,
             on_wait: Callable[[str], None] | None = None) -> str:
    """Return the visible answer. Optional on_text receives deltas, never the plan."""
    openai = endpoint == OPENAI
    if not openai:
        endpoint = normalize_endpoint(endpoint)
    if not isinstance(api_key, str) or not re.fullmatch(r"[!-~]{1,4096}", api_key):
        raise ProviderError(422, "请检查 API Key，不能包含空格或换行。")
    if not isinstance(model, str) or not re.fullmatch(r"[A-Za-z0-9._:/+-]{1,200}", model):
        raise ProviderError(422, "请检查模型名称。")
    host = urlsplit(endpoint).hostname
    if openai:
        if model not in OPENAI_MODELS or effort not in ("low", "medium"):
            raise ProviderError(422, "请检查 OpenAI 模型与推理设置。")
        payload = {"model": model, "input": messages, "stream": on_text is not None,
                   "reasoning": {"effort": effort}, "store": False}
        reply = _ResponsesReply(api_key, host, on_text)
    else:
        if api_key.lower().startswith("sk-proj-"):
            raise ProviderError(422, "OpenAI 项目密钥只可用于 OpenAI 官方入口。")
        payload = {"model": model, "messages": messages, "stream": on_text is not None}
        if not payload["stream"] or host == "api.deepseek.com":
            payload["thinking"] = {"type": "disabled"}
        reply = _ChatReply(api_key, host, on_text)

    def send(body):
        if body["stream"]:
            return _post(endpoint, api_key, body, reply.feed)
        return _post(endpoint, api_key, body)

    try:
        status, data = send(payload)
        if not openai and (status in (400, 422) or (payload["stream"] and status in (406, 415))):
            if on_wait:
                on_wait("fallback")
            # One compatibility retry without either optional feature.
            status, data = send({"model": model, "messages": messages, "stream": False})
        elif status == 429:
            if on_wait:
                on_wait("retry")
            time.sleep(1)
            status, data = send(payload)
        if status == 200:
            reply.feed(data)
            answer = reply.finish()
            if meter.get() is not None:
                meter.get().append(reply.usage)
            return answer
        if openai and status in (403, 404):
            raise ProviderError(502, "请核对 OpenAI 项目的模型权限、可用地区，或选择其他模型测试。")
        if openai and status == 429:
            raise ProviderError(429, "OpenAI 请求受限，请检查项目额度、账单和速率限制。")
        if status in (401, 403):
            raise ProviderError(502, "模型服务鉴权失败，请核对 API Key 和模型使用权限。")
        if status in (400, 404, 422):
            raise ProviderError(502, "模型服务未接受请求，请核对地址、模型名和上下文长度。")
        if status == 429:
            raise ProviderError(429, "模型服务正忙，稍后再试。")
        if status in (408, 504):
            raise ProviderError(504, "模型服务响应超时，请稍后再试。")
        raise ProviderError(502, "模型服务暂时不可用，请检查服务地址或稍后再试。")
    except ProviderError:
        raise
    except TimeoutError:
        raise ProviderError(504, "模型服务响应超时，请稍后再试。") from None
    except ssl.SSLError:
        raise ProviderError(502, "无法建立可信 HTTPS 连接，请核对服务地址和证书。") from None
    except (OSError, http.client.HTTPException):
        raise ProviderError(502, "无法连接模型服务，请检查网络或服务地址。") from None
    except (TypeError, ValueError, RecursionError):
        raise ProviderError(502, _BAD_REPLY) from None
