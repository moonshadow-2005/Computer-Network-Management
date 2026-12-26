"""Windows account encrypted credential store and loopback-only DEV gateway.

The browser never receives the DEV token. No third-party packages are needed.
"""
from __future__ import annotations

import argparse
import ctypes
import gzip
import hmac
import http.client
import json
import os
from pathlib import Path
import queue
import re
import subprocess
import sys
import tempfile
import threading
import time
from concurrent.futures import Future, wait
from contextlib import contextmanager
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import urlsplit
from types import SimpleNamespace

# direct_dashboard runs this gateway from deploy/ with Windows Python.
if __package__ in (None, ""):
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from app.modules import assistant
from app.modules.assistant_provider import ProviderError, normalize_endpoint

AUTH_PATH = "/api/v1/auth/status"
LIMITS_PATH = "/api/v1/settings/write-limits"
ADMIN_READS = {AUTH_PATH, LIMITS_PATH}
WRITE_PATHS = {
    "POST": re.compile(
        r"/api/v1/(?:collect|service-baselines|security/probe|tasks/iperf3"
        r"|events/[0-9]+/acknowledge|risks/[0-9]+/acknowledge|tasks/[a-zA-Z0-9-]+/cancel"
        r"|assistant/(?:status|test|ask|openai-key)|devices)"
    ),
    "PUT": re.compile(re.escape(LIMITS_PATH)),
    "DELETE": re.compile(r"/api/v1/service-baselines/[a-zA-Z0-9_-]+/([1-9][0-9]{0,4})"),
}
HOP_HEADERS = {"connection", "keep-alive", "proxy-authenticate", "proxy-authorization",
               "te", "trailer", "transfer-encoding", "upgrade"}


class StreamBody:
    """Incremental raw HTTP body, including chunk coding and trailers."""

    def __init__(self, read):
        self._read = read
        self._buffer = bytearray()
        self._remaining = None

    def _line(self):
        while b"\r\n" not in self._buffer:
            data = self._read(32768)
            if not data:
                raise EOFError("Incomplete HTTP header.")
            self._buffer.extend(data)
        line, _, rest = self._buffer.partition(b"\r\n")
        self._buffer = bytearray(rest)
        return bytes(line)

    def _size(self):
        try:
            size = int(self._line().split(b";", 1)[0].strip(), 16)
        except ValueError:
            raise ValueError("Invalid HTTP chunk length.") from None
        if not 0 <= size <= 128 * 1024 * 1024:
            raise ValueError("Invalid HTTP chunk length.")
        return size

    def start(self, coding):
        coding = coding.lower().strip()
        if coding not in ("", "identity", "chunked"):
            raise ValueError("Unsupported HTTP transfer coding.")
        self._chunked = coding == "chunked"
        self._remaining = self._size() if self._chunked else 0

    def fixed(self, length):
        self._chunked = False
        self._remaining = length

    def chunks(self):
        while True:
            if self._remaining == 0:
                if not self._chunked:
                    return
                self._remaining = self._size()
                if self._remaining == 0:
                    while self._line():
                        pass
                    return
            if self._remaining is None:
                data = self._read(32768)
                if data:
                    yield data
                else:
                    return
                continue
            while not self._buffer:
                data = self._read(min(32768, self._remaining))
                if not data:
                    raise EOFError("Incomplete HTTP body.")
                self._buffer.extend(data)
            take = bytes(self._buffer[:self._remaining])
            del self._buffer[:len(take)]
            self._remaining -= len(take)
            if self._chunked:
                if len(self._buffer) < 2:
                    while len(self._buffer) < 2:
                        data = self._read(2 - len(self._buffer))
                        if not data:
                            raise EOFError("Incomplete HTTP chunk boundary.")
                        self._buffer.extend(data)
                if self._buffer[:2] != b"\r\n":
                    raise ValueError("Invalid HTTP chunk boundary.")
                del self._buffer[:2]
            yield take


class HTTPReply:
    """No urllib, proxies or extra requests; the upstream owns every HTTP boundary."""

    def __init__(self, read):
        self._source = StreamBody(read)
        self._consumed = False
        parts = self._source._line().split()
        if len(parts) < 2 or not parts[0].startswith(b"HTTP/") or not parts[1].isdigit():
            raise ValueError("Invalid HTTP response.")
        self.status = int(parts[1])
        if not 200 <= self.status <= 599:
            raise ValueError("Invalid HTTP response status.")
        self._nms_headers = []
        for _ in range(256):
            field = self._source._line()
            if not field:
                break
            name, colon, value = field.partition(b":")
            if not colon or not name or not name.strip():
                raise ValueError("Invalid HTTP header.")
            self._nms_headers.append((name.decode("latin-1"), value.decode("latin-1").strip()))
        else:
            raise ValueError("Too many HTTP response headers.")
        self._pending = None

    def getheader(self, name, default=None):
        name = name.lower()
        return next((value for key, value in self._nms_headers if key.lower() == name), default)

    def getheaders(self):
        return list(self._nms_headers)

    def close(self):
        pass

    def chunks(self):
        if self._pending is not None:
            yield self._pending
            self._pending = None
            return
        if self._consumed:
            raise ValueError("Response body was already consumed.")
        self._consumed = True
        try:
            yield from self._source.chunks()
        except ValueError:
            self._pending = b""
            raise

    def finish(self, head):
        """Read a non-streaming response, including HTTP/1.0 close-delimited bodies."""
        length = self.getheader("Content-Length")
        coding = self.getheader("Transfer-Encoding", "")
        if length is not None and coding and coding.lower().strip() != "identity":
            raise ValueError("Ambiguous HTTP response length.")
        if length is not None:
            if not length.isdigit() or len(length) > 12:
                raise ValueError("Invalid HTTP response length.")
            self._source.fixed(int(length))
        elif coding or not head:
            self._source.start(coding)
        else:
            self._source.fixed(None)
        try:
            for _ in self.chunks():
                pass
        except EOFError:
            if self.getheader("Content-Length") is not None:
                raise
        response = _TunnelResponse(self.status, self._nms_headers, self._source._read)
        response._nms_fixed = self._source._remaining
        response._nms_coding = "chunked" if self._source._chunked else ""
        response.chunks = self.chunks
        return response
        return self._consumed


def credential_path() -> Path:
    if os.name != "nt":
        raise RuntimeError("Run this helper with Windows Python.")
    return Path(os.environ["LOCALAPPDATA"]) / "NMS-Team2" / "admin-token.dpapi"


def crypt(data: bytes, *, decrypt: bool = False, model_profile: bool = False, openai: bool = False) -> bytes:
    if os.name != "nt":
        raise RuntimeError("Windows DPAPI is required.")
    from ctypes import wintypes

    class Blob(ctypes.Structure):
        _fields_ = [("size", wintypes.DWORD), ("data", ctypes.POINTER(ctypes.c_ubyte))]

    raw = ctypes.create_string_buffer(data)
    source = Blob(len(data), ctypes.cast(raw, ctypes.POINTER(ctypes.c_ubyte)))
    purpose = b"NMS-Team2:assistant:v1" if model_profile else b"NMS-Team2:DEV-admin:v1"
    if openai:
        purpose = b"NMS-Team2:openai-official:v1"
    entropy_raw = ctypes.create_string_buffer(purpose)
    entropy = Blob(len(entropy_raw.value), ctypes.cast(entropy_raw, ctypes.POINTER(ctypes.c_ubyte)))
    output = Blob()
    library = ctypes.WinDLL("crypt32", use_last_error=True)
    kernel = ctypes.WinDLL("kernel32", use_last_error=True)
    kernel.LocalFree.argtypes = [ctypes.c_void_p]
    kernel.LocalFree.restype = ctypes.c_void_p
    function = library.CryptUnprotectData if decrypt else library.CryptProtectData
    function.argtypes = [ctypes.POINTER(Blob), ctypes.c_void_p if decrypt else wintypes.LPCWSTR,
                         ctypes.POINTER(Blob), ctypes.c_void_p, ctypes.c_void_p,
                         wintypes.DWORD, ctypes.POINTER(Blob)]
    function.restype = wintypes.BOOL
    # CRYPTPROTECT_UI_FORBIDDEN, current-user scope (not LOCAL_MACHINE).
    label = "NMS Team2 assistant profile" if model_profile else "NMS Team2 DEV admin token"
    if openai:
        label = "NMS Team2 OpenAI official"
    if not function(ctypes.byref(source), None if decrypt else label,
                    ctypes.byref(entropy), None, None, 1, ctypes.byref(output)):
        raise RuntimeError("Windows could not decrypt this account's credential." if decrypt
                           else "Windows could not encrypt the credential.")
    try:
        return ctypes.string_at(output.data, output.size)
    finally:
        ctypes.memset(output.data, 0, output.size)
        kernel.LocalFree(ctypes.cast(output.data, ctypes.c_void_p))


def validate_token(token: str) -> str:
    if not 16 <= len(token) <= 1024 or not all(33 <= ord(c) <= 126 for c in token):
        raise ValueError("Expected a nonempty printable ASCII admin token (16-1024 characters).")
    return token


def ensure_credential_directory() -> Path:
    """Create the per-user credential directory with a user-only DACL."""
    directory = credential_path().parent
    if directory.is_dir():
        return directory
    directory.mkdir(parents=True, exist_ok=True)
    # An explicit per-user DACL; remove inherited access before writing even encrypted bytes.
    script = r"""
$ErrorActionPreference='Stop'
$sid=[System.Security.Principal.WindowsIdentity]::GetCurrent().User
$acl=New-Object System.Security.AccessControl.DirectorySecurity
$acl.SetOwner($sid)
$acl.SetAccessRuleProtection($true,$false)
$rule=New-Object System.Security.AccessControl.FileSystemAccessRule($sid,'FullControl','ContainerInherit,ObjectInherit','None','Allow')
$acl.AddAccessRule($rule)
$directory=[System.IO.DirectoryInfo]::new($env:NMS_CREDENTIAL_DIRECTORY)
$directory.SetAccessControl($acl)
"""
    env = os.environ.copy()
    env["NMS_CREDENTIAL_DIRECTORY"] = str(directory)
    result = subprocess.run(["powershell.exe", "-NoProfile", "-NonInteractive", "-Command", script],
                            env=env, capture_output=True)
    if result.returncode:
        raise RuntimeError("Could not restrict the credential directory to the current Windows user.")
    return directory


def store_token(token: str) -> Path:
    token = validate_token(token)
    path = ensure_credential_directory() / "admin-token.dpapi"
    encrypted = crypt(token.encode("ascii"))
    temporary = path.with_suffix(".new")
    try:
        temporary.write_bytes(encrypted)
        if crypt(temporary.read_bytes(), decrypt=True) != token.encode("ascii"):
            raise RuntimeError("Encrypted credential verification failed.")
        os.replace(temporary, path)
    finally:
        temporary.unlink(missing_ok=True)
    return path


def load_token() -> str:
    return validate_token(crypt(credential_path().read_bytes(), decrypt=True).decode("ascii"))


def store_model_profile(endpoint: str, key: str) -> None:
    """Bind a personal key to a single origin under the current Windows user."""
    key = validate_token(key)
    if key.startswith("nms2_") or hmac.compare_digest(key, load_token()):
        raise ValueError("Expected a model key.")
    path = ensure_credential_directory() / "assistant-profile.dpapi"
    raw = json.dumps({"endpoint":normalize_endpoint(endpoint), "api_key":key}).encode()
    encrypted = crypt(raw, model_profile=True)
    if not hmac.compare_digest(crypt(encrypted,decrypt=True,model_profile=True),raw):
        raise RuntimeError("Could not verify encrypted assistant configuration.")
    temporary = path.with_suffix(".new")
    with temporary.open("xb") as stream:
        stream.write(encrypted)
    os.replace(temporary,path)


def load_model_profile():
    if os.name != "nt":
        return None
    try:
        path = credential_path().with_name("assistant-profile.dpapi")
        return json.loads(crypt(path.read_bytes(),decrypt=True,model_profile=True))
    except (OSError, RuntimeError, ValueError):
        return None


def _openai_path():
    return credential_path().with_name("assistant-openai.dpapi")


def _valid_openai_key(key, admin):
    return (isinstance(key, str) and re.fullmatch(r"sk-[A-Za-z0-9_-]{13,1021}", key)
            and not hmac.compare_digest(key, admin))


def load_openai_key(admin):
    """Resolve only the current user's official profile, never a compatible endpoint."""
    try:
        encrypted = _openai_path().read_bytes()
    except FileNotFoundError:
        base = os.environ.get("OPENAI_BASE_URL", "").strip().rstrip("/")
        key = os.environ.get("OPENAI_API_KEY", "").strip()
        if base in ("", "https://api.openai.com/v1") and _valid_openai_key(key, admin):
            return "environment", key
        return "none", None
    except (OSError, RuntimeError):
        return "unavailable", None
    try:
        key = crypt(encrypted, decrypt=True, openai=True).decode("ascii")
        if _valid_openai_key(key, admin):
            return "saved", key
    except (OSError, RuntimeError, ValueError):
        pass
    # A broken profile must not silently switch billing to the environment.
    return "unavailable", None


def update_openai_key(raw, admin):
    try:
        obj = json.loads(raw)
    except (ValueError, RecursionError):
        obj = None
    try:
        path = _openai_path()
        if not path.parent.is_dir():
            ensure_credential_directory()
        if obj == {"action": "remove"}:
            path.unlink(missing_ok=True)
        elif (isinstance(obj, dict) and set(obj) == {"action", "api_key"}
              and obj["action"] == "save" and _valid_openai_key(obj["api_key"], admin)):
            plain = obj["api_key"].encode("ascii")
            encrypted = crypt(plain, openai=True)
            if not hmac.compare_digest(crypt(encrypted, decrypt=True, openai=True), plain):
                raise RuntimeError("OpenAI credential verification failed")
            # The existing gateway directory has a current-user-only ACL.
            with tempfile.NamedTemporaryFile(dir=path.parent, delete=False) as tmp:
                temporary = Path(tmp.name)
            try:
                temporary.write_bytes(encrypted)
                os.replace(temporary, path)
            finally:
                temporary.unlink(missing_ok=True)
        else:
            raise ProviderError(422, "请填写完整的 OpenAI 官方 API Key（sk- 开头）。")
    except (RuntimeError, OSError):
        raise ProviderError(503, "无法更新本机密钥，请检查 Windows 账户和本机网关。") from None
    return {"openai_key_source": load_openai_key(admin)[0]}


@contextmanager
def model_slot(operation):
    """Share two nonblocking slots across this user's Windows gateway processes."""
    if operation == "status" or os.name != "nt":
        yield
        return
    import msvcrt

    # The file contains no data. Windows releases byte locks when a process exits.
    with (ensure_credential_directory() / "assistant-slots.lock").open("a+b", buffering=0) as stream:
        for index in range(2):
            stream.seek(index)
            try:
                msvcrt.locking(stream.fileno(), msvcrt.LK_NBLCK, 1)
            except OSError:
                continue
            try:
                yield
            finally:
                stream.seek(index)
                msvcrt.locking(stream.fileno(), msvcrt.LK_UNLCK, 1)
            return
        raise ProviderError(429, "本机两路模型请求都在处理中，请稍后再试。")


class Gateway(ThreadingHTTPServer):
    daemon_threads = True

    def __init__(self, port: int, upstream_port: int, token: str, *, connect=None):
        self.upstream_port = upstream_port
        self.token = token
        self.connect = connect
        self.closed = threading.Event()
        super().__init__(("127.0.0.1", port), Handler)
        self.origin = f"http://127.0.0.1:{self.server_port}"


class Handler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def log_message(self, *_args):
        pass  # Do not record request headers, credentials or payloads.

    def connect(self):
        return self.server.connect() if self.server.connect else self.tcp_connection()

    def tcp_connection(self):
        return tcp_connection(self.server.upstream_port)

    def reject(self, code: int, message: str):
        self.close_connection = True
        payload = json.dumps({"status": "error", "data": None,
                              "error": {"message": message}}).encode()
        self.send_response(code)
        self.send_header("Content-Type", "application/json")
        self.send_header("Cache-Control", "no-store")
        self.send_header("X-NMS-Local-Gateway", "1")
        self.send_header("Content-Length", str(len(payload)))
        self.send_header("Connection", "close")
        self.end_headers()
        self.wfile.write(payload)

    def do_GET(self):
        self.forward()

    def do_POST(self):
        self.forward()

    def do_PUT(self):
        self.forward()

    def do_DELETE(self):
        self.forward()

    def do_OPTIONS(self):
        self.reject(403, "Cross-origin access is not enabled.")

    def assistant_read(self, path):
        history = path.startswith("/api/v1/analysis?")
        connection = self.connect()
        try:
            # Only the authorization check needs the dashboard credential.
            headers = {"X-Admin-Token":self.server.token} if path == AUTH_PATH else {}
            if history:
                headers["Accept-Encoding"] = "gzip"
            connection.call(("127.0.0.1", self.server.upstream_port), "GET", path, headers, None, head=False)
            response = connection.reply(False)
            if response.status != 200:
                raise ValueError("Dashboard read failed.")
            raw = b"".join(response.chunks())
            if history and response.getheader("Content-Encoding")=="gzip":
                raw = gzip.decompress(raw)
            return json.loads(raw)["data"]
        finally:
            connection.close()

    def stream_assistant(self, stream, ready, task):
        # The connection is closed after the terminal frame. No length or compression
        # buffering, and a disconnected tab cannot release a model slot prematurely.
        self.close_connection = True
        try:
            self.send_response(200)
            self.send_header("Content-Type", assistant.STREAM_TYPE)
            self.send_header("Cache-Control", "no-store, no-transform")
            self.send_header("X-Content-Type-Options", "nosniff")
            self.send_header("X-Accel-Buffering", "no")
            self.send_header("Vary", "Accept")
            self.send_header("Connection", "close")
            self.end_headers()
            while True:
                if ready.wait(assistant.HEARTBEAT_SECONDS):
                    ready.clear()
                    payload, finished = stream.take()
                else:
                    payload, finished = assistant.HEARTBEAT, False
                if payload:
                    self.wfile.write(payload)
                    self.wfile.flush()
                if finished:
                    return
        except OSError:
            pass  # Do not attempt a second HTTP response after the client has left.
        finally:
            stream.close()
            wait([task])

    def serve_assistant(self, path, body):
        # Do not pass any assistant message or API key through the SSH tunnel.
        try:
            if self.assistant_read(AUTH_PATH).get("authenticated") is not True:
                return self.reject(401, "请重新连接本机管理员授权。")
        except Exception:
            return self.reject(503, "无法核对 DEV 授权，请检查本机连接。")
        try:
            operation = path.rsplit("/", 1)[-1]
            if operation == "openai-key":
                return self.assistant_result(update_openai_key(body or b"", self.server.token))
            with model_slot(operation):
                stream = None
                if assistant.wants_stream(operation, self.headers.get("Accept", "")):
                    ready = threading.Event()
                    stream = assistant.AssistantStream(ready.set)
                task = assistant.submit(operation, body or b"",
                                        lambda p: self.assistant_read("/api/v1"+p), load_model_profile(),
                                        admin_token=self.server.token, stream=stream,
                                        openai_local=lambda: load_openai_key(self.server.token))
                if stream is not None:
                    return self.stream_assistant(stream, ready, task)
                result = task.result()
        except ProviderError as error:
            return self.reject(error.status, str(error))
        except Exception:
            return self.reject(502, "助手无法完成请求，请检查模型连接和监测数据。")
        self.assistant_result(result)

    def assistant_result(self, result):
        data = json.dumps({"status":"ok", "data":result, "error":None}).encode()
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Cache-Control", "no-store")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    def forward(self):
        self.connection.settimeout(75)
        server = self.server
        host = server.origin.removeprefix("http://")
        if self.headers.get_all("Host", []) != [host]:
            return self.reject(403, "Use this gateway's 127.0.0.1 address.")
        parsed = urlsplit(self.path)
        if parsed.scheme or parsed.netloc or not self.path.startswith("/") or self.path.startswith("//"):
            return self.reject(400, "Invalid local path.")
        origins = self.headers.get_all("Origin", [])
        if origins and origins != [server.origin]:
            return self.reject(403, "Origin is not allowed.")
        if self.headers.get("Sec-Fetch-Site") in ("cross-site", "same-site"):
            return self.reject(403, "Cross-origin access is not allowed.")
        if self.headers.get("Sec-Fetch-Dest") in ("iframe", "frame"):
            return self.reject(403, "Embedded access is not allowed.")
        if self.headers.get("Transfer-Encoding") or len(self.headers.get_all("Content-Length", [])) > 1:
            return self.reject(400, "Unsupported request framing.")
        try:
            size = int(self.headers.get("Content-Length", "0"))
        except ValueError:
            return self.reject(400, "Invalid body size.")
        if size < 0 or size > 65536 or (self.command == "GET" and size):
            return self.reject(413, "Request body is too large or unexpected.")
        mutation = self.command != "GET"
        authorize = mutation or parsed.path in ADMIN_READS
        if authorize:
            if self.headers.get_all("X-NMS-Local-Auth", []) != ["1"]:
                return self.reject(403, "Local authorization header is required.")
            if mutation:
                if origins != [server.origin]:
                    return self.reject(403, "Same-origin browser request required.")
                allowed = WRITE_PATHS.get(self.command)
                match = allowed and allowed.fullmatch(parsed.path)
                if not match or (self.command == "DELETE" and int(match[1]) > 65535):
                    return self.reject(403, "This path is not allowed for local administration.")
        body = self.rfile.read(size) if size else None
        if parsed.path.startswith("/api/v1/assistant/"):
            if self.command != "POST" or parsed.query or parsed.fragment:
                return self.reject(403, "Invalid assistant request.")
            if self.headers.get_content_type() != "application/json":
                return self.reject(415, "Expected JSON.")
            return self.serve_assistant(parsed.path, body)
        # Forward only an explicit header allowlist. Never forward arbitrary credentials or cookies.
        headers = {name: self.headers[name] for name in ("Accept", "Content-Type")
                   if name in self.headers}
        if parsed.path == "/api/v1/analysis" and "gzip" in self.headers.get("Accept-Encoding",""):
            headers["Accept-Encoding"] = "gzip"
        if authorize:
            headers["X-Admin-Token"] = server.token
            headers["X-NMS-Actor"] = "local-gateway"
        source = None
        try:
            source = self.connect()
            head = self.command == "HEAD"
            source.call(("127.0.0.1", server.upstream_port), self.command, self.path, headers, body, head=head)
            response = source.reply(head)
            chunks = response.chunks()
            first = None
            if head:
                response.close()
            elif response.getheader("Content-Type", "").split(";", 1)[0].lower() in (
                    "application/x-ndjson", "text/event-stream"):
                first = next(chunks, None)
            else:
                # Validate complete bodies before acknowledging non-streaming requests.
                value = response.getheader("Content-Length")
                coding = response.getheader("Transfer-Encoding", "")
                if not (response.status in (204, 304) or 100 <= response.status < 200):
                    if value is not None:
                        if not value.isdigit() or len(value) > 12:
                            raise ValueError("Invalid HTTP response length.")
                        if coding and coding.lower().strip() != "identity":
                            raise ValueError("Ambiguous HTTP response length.")
                        response._source.fixed(int(value))
                    elif coding or not hasattr(response, "_nms_response"):
                        response._source.start(coding)
                    else:
                        response._source.fixed(None)
                chunks = response._source.chunks()
                if response.status not in (204, 304) and not 100 <= response.status < 200:
                    first = next(chunks, None)
            self._nms_auth = parsed.path == AUTH_PATH
            self.send_reply_headers(response)
            self._nms_started = True
            if not head:
                if first is not None:
                    self.wfile.write(f"{len(first):x}\r\n".encode("ascii") + first + b"\r\n")
                    self.wfile.flush()
                for chunk in chunks:
                    self.wfile.write(f"{len(chunk):x}\r\n".encode("ascii") + chunk + b"\r\n")
                    self.wfile.flush()
                self.wfile.write(b"0\r\n\r\n")
                self.wfile.flush()
        except (EOFError, ValueError, OSError, http.client.HTTPException):
            self.close_connection = True
            if not getattr(self, "_nms_started", False):
                self.reject(502, "DEV connection unavailable; restart the local connection.")
        finally:
            if source is not None:
                if getattr(source, "_nms_response", None) is not None:
                    source._nms_response.close()
                close = getattr(source, "close", None)
                if close is not None:
                    close()

    def send_reply_headers(self, response):
        self.send_response(response.status)
        for key, value in response.getheaders():
            if key.lower() not in HOP_HEADERS | {"content-length", "server", "date", "set-cookie",
                                                 "cache-control", "x-nms-local-gateway"}:
                self.send_header(key, value)
        self.send_header("Cache-Control", "no-store")
        self.send_header("X-Frame-Options", "DENY")
        self.send_header("Content-Security-Policy", "frame-ancestors 'none'")
        if getattr(self, "_nms_auth", False):
            self.send_header("X-NMS-Local-Gateway", "1")
        if self.command == "HEAD":
            self.send_header("Content-Length", response.getheader("Content-Length", "0"))
        else:
            self.send_header("Transfer-Encoding", "chunked")
        self.end_headers()


def serve(args):
    token = load_token()
    # Reserve the public listener first so a startup collision cannot leave an orphan SSH child.
    if getattr(args, "stream", None) is not None:
        connect = args.stream
    elif getattr(args, "ssh_argv", None):
        connect = make_tunnel(args.ssh_argv, args.upstream_port, args.password)
    else:
        connect = None
    server = Gateway(args.port, args.upstream_port, token, connect=connect)
    started = None
    try:
        deadline = time.monotonic() + 45
        while time.monotonic() < deadline:
            if started is not None and getattr(started, "exited", False):
                raise RuntimeError("SSH connection exited before the gateway was ready.")
            connection = connect() if connect is not None else None
            try:
                if connection is not None:
                    started = connection
                    connection.call(("127.0.0.1", args.upstream_port), "GET", AUTH_PATH,
                                    {"X-Admin-Token": token}, None, head=False)
                    response = connection.reply(False)
                    response.finish(False)
                    result = json.loads(b"".join(response.chunks()))
                else:
                    with http.client.HTTPConnection("127.0.0.1", args.upstream_port, timeout=2) as connection:
                        connection.request("GET", AUTH_PATH, headers={"X-Admin-Token": token})
                        response = connection.getresponse()
                        result = json.loads(response.read())
                if response.status == 200 and result.get("data", {}).get("authenticated"):
                    server.token = result["data"].get("local_token") or token
                    break
                if response.status in (401, 503):
                    raise RuntimeError("Stored credential is no longer valid; retrieve the current DEV token.")
            except (OSError, http.client.HTTPException, json.JSONDecodeError):
                time.sleep(0.3)
            finally:
                if connection is not None:
                    connection.close()
        else:
            raise RuntimeError("DEV authorization check timed out.")
        def watch_exit():
            started.wait()
            server.shutdown()
        if started is not None:
            threading.Thread(target=watch_exit, daemon=True).start()
        print(f"Local encrypted authorization ready: {server.origin}/", flush=True)
        def watch_stop():
            server.closed.wait()
            server.shutdown()
        threading.Thread(target=watch_stop, daemon=True).start()
        server.serve_forever()
    finally:
        server.closed.set()
        server.server_close()
        for close in (getattr(started, "terminate", None), getattr(started, "kill", None)):
            if started is not None and started.exited is False and close is not None:
                close()
                try:
                    started.wait(timeout=5)
                except TimeoutError:
                    pass


def tcp_reply(response, read):
    reply = _SocketReply(response, read or response.read)
    reply._source._read = response.read
    return reply


def tcp_connection(upstream_port):
    connection = http.client.HTTPConnection("127.0.0.1", upstream_port, timeout=70)

    def call(target, method, path, headers, body, *, head):
        assert target == ("127.0.0.1", upstream_port)
        connection.request(method, path, body=body, headers=headers)
        connection._nms_response = connection.getresponse()
        length = connection._nms_response.getheader("Content-Length")
        if head and length is not None and length.isdigit():
            connection.close()

    def reply(head):
        # Keep the socket readable until the response body has been consumed.
        return tcp_reply(connection._nms_response, None)
    connection.call = call
    connection.reply = reply
    return connection


def tunnel_read(stream):
    reader = getattr(stream, "recv")
    header = bytearray()
    while not header.endswith(b"\r\n\r\n"):
        if len(header) >= 65536:
            raise ValueError("Invalid tunnel response header.")
        part = reader(1)
        if not part:
            raise EOFError("The tunnel closed before a response.")
        header += part
    lines = bytes(header).split(b"\r\n")
    first = lines[0].split(None, 2)
    if len(first) < 2 or first[0] != b"HTTP/1.1" or not first[1].isdigit():
        raise ValueError("Invalid tunnel response.")
    headers = []
    for line in lines[1:-2]:
        name, colon, value = line.partition(b":")
        if not colon or not name:
            raise ValueError("Invalid tunnel response header.")
        headers.append((name.decode("latin-1"), value.strip().decode("latin-1")))
    coding = next((v.strip().lower() for k, v in headers if k.lower() == "transfer-encoding"), "")
    length = next((v.strip() for k, v in headers if k.lower() == "content-length"), None)
    if length is not None and (not length.isdigit() or len(length) > 12 or coding not in ("", "identity")):
        raise ValueError("Invalid tunnel response length.")
    response = _TunnelResponse(int(first[1]), headers, reader)
    response._nms_fixed = int(length) if length is not None else None
    response._nms_coding = coding
    return response


class _TunnelResponse:
    def __init__(self, status, headers, recv):
        self.status, self._nms_headers, self.recv = status, headers, recv
        self._nms_fixed = None
        self._nms_coding = ""

    def getheader(self, name, default=None):
        return next((v for k, v in self._nms_headers if k.lower() == name.lower()), default)

    def getheaders(self):
        return list(self._nms_headers)

    def read(self, size):
        if self._nms_fixed == 0:
            return b""
        data = self.recv(min(32768, size))
        if not data:
            raise EOFError("The tunnel closed in a response body.")
        if self._nms_fixed is not None:
            self._nms_fixed -= len(data)
        return data

    def finishexchange(self):
        body = StreamBody(self.recv)
        if self._nms_fixed is not None:
            body.fixed(self._nms_fixed)
        else:
            body.start(self._nms_coding)
        return b"".join(body.chunks())

    def close(self):
        pass


class _TunnelConnection:
    def __init__(self, argv, upstream_port, password=None):
        import socket
        import subprocess
        self.socket, peer = socket.socketpair()
        self.upstream_port = upstream_port
        self.exited = False
        self.response = None
        self.proc = subprocess.Popen(argv, stdin=subprocess.PIPE, stdout=peer,
                                     stderr=subprocess.DEVNULL)
        peer.close()
        self.stdin = self.proc.stdin
        self.socket.setsockopt(socket.SOL_SOCKET, socket.SO_RCVTIMEO, 70 * 1000)

    def call(self, target, method, path, headers, body, *, head):
        if target != ("127.0.0.1", self.upstream_port):
            raise ValueError("Unexpected upstream endpoint.")
        data = json.dumps({"method": method, "path": path, "headers": headers,
                           "body": None if body is None else body.decode("latin-1")}).encode("ascii") + b"\n"
        self.stdout.sendall(data)

    def reply(self, head):
        return tunnel_read(self.stdout)

    def close(self):
        pass

    def wait(self, timeout=None):
        if self.proc.poll() is not None:
            self.exited = True
            return self.proc.returncode
        if not timeout:
            self.proc.wait()
            self.exited = True
            return self.proc.returncode
        raise TimeoutError("Tunnel still running.")

    def terminate(self):
        self.proc.terminate()

    def kill(self):
        self.proc.kill()

    def setup(self):
        self.stdout, self.stdin = self.socket.makefile("rb"), self.proc.stdin
        return self


def make_tunnel(argv, upstream_port, password=None):
    return lambda: _TunnelConnection(argv, upstream_port, password).setup()


class _SocketReply(HTTPReply):
    """Expose a received HTTPResponse to the shared forwarding writer."""

    def __init__(self, response, read):
        self._nms_headers = response.getheaders()
        self._nms_response = response
        self.status = response.status
        self._source = StreamBody(read)
        self._consumed = False
        self._pending = None
        self._chunked = response.chunked
        self._remaining = None

    def chunks(self):
        if self._nms_response is None or self._consumed:
            return
        self._consumed = True
        while chunk := self._nms_response.read(32768):
            yield chunk

    def finish(self, head):
        for _ in self.chunks():
            pass
        return True

    def close(self):
        if self._nms_response is not None:
            self._nms_response.close()


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest="command", required=True)
    commands.add_parser("store", help="Encrypt the token supplied only through stdin.")
    check = commands.add_parser("check", help="Check decryptability without printing the token.")
    check.add_argument("--quiet", action="store_true", help="Report availability only through the exit code.")
    run = commands.add_parser("serve")
    run.add_argument("--port", type=int, default=8000)
    run.add_argument("--upstream-port", type=int, default=18080)
    run.set_defaults(tunnel=True)
    direct = commands.add_parser("direct", help="Serve an authenticated loopback only; the caller supplies a byte stream.")
    direct.add_argument("--port", type=int, default=8000)
    direct.add_argument("--upstream-port", type=int, default=18080)
    args = parser.parse_args()
    try:
        if args.command == "store":
            path = store_token(sys.stdin.read(2048).strip())
            print(json.dumps({"stored": True, "encryption": "DPAPI CurrentUser", "path": str(path)}))
        elif args.command == "check":
            load_token()
            if not args.quiet:
                print(json.dumps({"decryptable": True, "encryption": "DPAPI CurrentUser"}))
        else:
            if args.port == args.upstream_port or not 1 <= args.port <= 65535 or not 1 <= args.upstream_port <= 65535:
                raise ValueError("Expected two distinct valid loopback ports.")
            serve(args)
    except (OSError, ValueError, RuntimeError) as exc:
        if not getattr(args, "quiet", False):
            print(f"Local authorization: {exc}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
