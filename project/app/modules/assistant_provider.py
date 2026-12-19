"""Synchronous, credential-isolated OpenAI-compatible chat transport.

Only the configured HTTPS origin receives a request. Concurrency is controlled
by the caller, including the time spent on the single permitted retry.
"""
from __future__ import annotations

import http.client
import io
import ipaddress
import json
import re
import socket
import ssl
import time
from urllib.parse import urlsplit


class ProviderError(Exception):
    def __init__(self, status: int, message: str):
        super().__init__(message)
        self.status = status


_TIMEOUT = 150
_MAX_RESPONSE = 8 * 1024 * 1024  # transport safety bound, independent of token usage
_BAD_URL = "请填写有效的公网 HTTPS 接口地址，地址中不能包含密钥、查询参数或片段。"
_BAD_REPLY = "模型响应格式不完整或没有最终正文，请检查模型与接口是否兼容。"
_DNS_LABEL = re.compile(r"[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?")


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


def _post(endpoint: str, key: str, payload: dict) -> tuple[int, bytes]:
    url = urlsplit(endpoint)
    conn = _PinnedHTTPS(url.hostname, url.port or 443, timeout=_TIMEOUT, context=ssl.create_default_context())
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
            deadline = time.monotonic() + _TIMEOUT
            while True:
                if time.monotonic() >= deadline:
                    raise TimeoutError
                part = response.read1(65536)
                if not part:
                    break
                result.extend(part)
                if len(result) > _MAX_RESPONSE:
                    raise ProviderError(502, "模型返回的数据过大，请缩小查询范围。")
            if response.length:
                raise ProviderError(502, _BAD_REPLY)
            return response.status, bytes(result)
    finally:
        conn.close()


def _content(data: bytes) -> str:
    text = data.decode("utf-8-sig").strip()
    stream = not text.startswith("{")
    events = (line[5:].strip() for line in io.StringIO(text) if line.startswith("data:")) if stream else (text,)
    parts = []
    finished = not stream
    for raw in events:
        if raw == "[DONE]":
            finished = True
            break
        if not raw:
            continue
        event = json.loads(raw)
        if not isinstance(event, dict) or "error" in event:
            raise ProviderError(502, _BAD_REPLY)
        choices = event.get("choices")
        if stream and choices == []:
            continue  # usage-only event
        if not isinstance(choices, list) or not choices or not isinstance(choices[0], dict):
            raise ProviderError(502, _BAD_REPLY)
        first = choices[0]
        reason = first.get("finish_reason")
        if reason not in (None, "stop"):
            raise ProviderError(502, "模型未能完成回答，请缩小问题范围或检查服务配置。")
        if reason == "stop":
            finished = True
        message = first.get("delta" if stream else "message") or {}
        if not isinstance(message, dict) or message.get("role", "assistant") != "assistant":
            raise ProviderError(502, _BAD_REPLY)
        value = message.get("content")
        if isinstance(value, str):
            parts.append(value)
        elif isinstance(value, list):
            parts.extend(item["text"] for item in value if isinstance(item, dict)
                         and item.get("type") == "text" and isinstance(item.get("text"), str))
    # Some compatible gateways inline reasoning, including across SSE chunks.
    answer = re.split(r"</(?:think|analysis|reasoning)\s*>", "".join(parts), flags=re.I)[-1].strip()
    if (not finished or not answer or re.search(r"[\ud800-\udfff]", answer)
            or re.search(r"<(?:think|analysis|reasoning)\b", answer, re.I)):
        raise ProviderError(502, _BAD_REPLY)
    return answer


def complete(endpoint: str, api_key: str, model: str, messages: list[dict]) -> str:
    """Return final content only. Do not include any provider diagnostics in errors."""
    endpoint = normalize_endpoint(endpoint)
    if not isinstance(api_key, str) or not re.fullmatch(r"[!-~]{1,4096}", api_key):
        raise ProviderError(422, "请检查 API Key，不能包含空格或换行。")
    if not isinstance(model, str) or not re.fullmatch(r"[A-Za-z0-9._:/+-]{1,200}", model):
        raise ProviderError(422, "请检查模型名称。")
    payload = {"model": model, "messages": messages, "stream": False, "thinking": {"type": "disabled"}}
    try:
        status, data = _post(endpoint, api_key, payload)
        if status in (400, 422):
            # Strict OpenAI-compatible servers can reject the thinking extension.
            status, data = _post(endpoint, api_key, {k: v for k, v in payload.items() if k != "thinking"})
        elif status == 429:
            time.sleep(1)
            status, data = _post(endpoint, api_key, payload)
        if status == 200:
            answer = _content(data)
            if api_key in answer or urlsplit(endpoint).hostname.lower() in answer.lower():
                raise ProviderError(502, "响应包含敏感连接信息，已阻止展示。")
            return answer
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
