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
import re
import subprocess
import sys
import tempfile
import threading
import time
from concurrent.futures import wait
from contextlib import contextmanager
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import urlsplit

# direct_dashboard runs this gateway from deploy/ with Windows Python.
if __package__ in (None, ""):
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
    import local_terminal
else:
    from . import local_terminal

from app.modules import assistant
from app.modules.assistant_provider import ProviderError, normalize_endpoint

AUTH_PATH = "/api/v1/auth/status"
LIMITS_PATH = "/api/v1/settings/write-limits"
ADMIN_READS = {AUTH_PATH, LIMITS_PATH, "/api/v1/interfaces/reference-history"}
WRITE_PATHS = {
    "POST": re.compile(
        r"/api/v1/(?:collect|service-baselines|security/probe|tasks/iperf3"
        r"|remediation/(?:preview|inject|[0-9a-f]{32}/(?:confirm|cancel|rollback|verify))"
        r"|events/[0-9]+/acknowledge|risks/[0-9]+/acknowledge|tasks/[a-zA-Z0-9-]+/cancel"
        r"|assistant/(?:status|test|ask|openai-key))"
    ),
    "PUT": re.compile(r"/api/v1/(?:settings/write-limits|interfaces/reference-speed)"),
    "DELETE": re.compile(r"/api/v1/service-baselines/[a-zA-Z0-9_-]+/([1-9][0-9]{0,4})"),
}
HOP_HEADERS = {"connection", "keep-alive", "proxy-authenticate", "proxy-authorization",
               "te", "trailer", "transfer-encoding", "upgrade"}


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


def store_token(token: str) -> Path:
    token = validate_token(token)
    path = credential_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    # An explicit per-user DACL; remove inherited access before writing even encrypted bytes.
    script = r"""
$ErrorActionPreference='Stop'
$sid=[System.Security.Principal.WindowsIdentity]::GetCurrent().User
$acl=New-Object System.Security.AccessControl.DirectorySecurity
$acl.SetOwner($sid)
$acl.SetAccessRuleProtection($true,$false)
$rule=New-Object System.Security.AccessControl.FileSystemAccessRule($sid,'FullControl','ContainerInherit,ObjectInherit','None','Allow')
$acl.AddAccessRule($rule)
Set-Acl -LiteralPath $env:NMS_CREDENTIAL_DIRECTORY -AclObject $acl
"""
    env = os.environ.copy()
    env["NMS_CREDENTIAL_DIRECTORY"] = str(path.parent)
    result = subprocess.run(["powershell.exe", "-NoProfile", "-NonInteractive", "-Command", script],
                            env=env, capture_output=True)
    if result.returncode:
        raise RuntimeError("Could not restrict the credential directory to the current Windows user.")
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
    path = credential_path().with_name("assistant-profile.dpapi")
    if not path.parent.is_dir():
        raise RuntimeError("Initialize the local gateway first.")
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
    with credential_path().with_name("assistant-slots.lock").open("a+b", buffering=0) as stream:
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

    def __init__(self, port: int, upstream_port: int, token: str):
        self.upstream_port = upstream_port
        self.token = token
        self.terminal = None
        super().__init__(("127.0.0.1", port), Handler)
        self.origin = f"http://127.0.0.1:{self.server_port}"


class Handler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def handle(self):
        try:
            super().handle()
        except (ConnectionAbortedError, ConnectionResetError, BrokenPipeError):
            # A browser can navigate away while a failed upstream read is reported.
            self.close_connection = True

    def log_message(self, *_args):
        pass  # Do not record request headers, credentials or payloads.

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
        history = path.startswith(("/api/v1/analysis?", "/api/v1/traffic/matrix?"))
        connection = http.client.HTTPConnection("127.0.0.1", self.server.upstream_port, timeout=65 if history else 20)
        try:
            # Only the authorization check needs the dashboard credential.
            headers = {"X-Admin-Token":self.server.token} if path == AUTH_PATH else {}
            if history:
                headers["Accept-Encoding"] = "gzip"
            connection.request("GET", path, headers=headers)
            response = connection.getresponse()
            if response.status != 200:
                raise ValueError("Dashboard read failed.")
            raw = response.read()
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
        if parsed.path.startswith(local_terminal.URL):
            if server.terminal is None:
                return self.reject(404, "This gateway has no terminal.")
            return local_terminal.serve(self, size)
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
        if parsed.path in ("/api/v1/analysis", "/api/v1/traffic/matrix") and "gzip" in self.headers.get("Accept-Encoding",""):
            headers["Accept-Encoding"] = "gzip"
        if authorize:
            headers["X-Admin-Token"] = server.token
            headers["X-NMS-Actor"] = "local-gateway"
        upstream = http.client.HTTPConnection("127.0.0.1", server.upstream_port, timeout=70)
        try:
            upstream.request(self.command, self.path, body=body, headers=headers)
            response = upstream.getresponse()
            data = response.read()
            decorated = (server.terminal is not None and self.command == "GET" and parsed.path == "/"
                         and response.status == 200 and not response.getheader("Content-Encoding")
                         and response.headers.get_content_type() == "text/html")
            if decorated:
                data = local_terminal.decorate(data)
            self.send_response(response.status)
            for key, value in response.getheaders():
                if decorated and key.lower() in ("etag", "last-modified", "content-md5", "digest"):
                    continue
                if key.lower() not in HOP_HEADERS | {"content-length", "server", "date", "set-cookie",
                                                     "cache-control", "x-nms-local-gateway"}:
                    self.send_header(key, value)
            self.send_header("Cache-Control", "no-store")
            self.send_header("X-Frame-Options", "DENY")
            self.send_header("Content-Security-Policy", "frame-ancestors 'none'")
            if parsed.path == AUTH_PATH:
                self.send_header("X-NMS-Local-Gateway", "1")
            self.send_header("Content-Length", str(len(data)))
            self.end_headers()
            self.wfile.write(data)
        except (OSError, http.client.HTTPException):
            self.reject(502, "DEV connection unavailable; restart the local connection.")
        finally:
            upstream.close()


def serve(args):
    token = load_token()
    # Reserve the public listener first so a startup collision cannot leave an orphan SSH child.
    server = Gateway(args.port, args.upstream_port, token)
    tunnel = None
    try:
        tunnel = subprocess.Popen(args.ssh_command, stdin=subprocess.DEVNULL)
        deadline = time.monotonic() + 45
        while time.monotonic() < deadline:
            if tunnel.poll() is not None:
                raise RuntimeError("SSH connection exited before the gateway was ready.")
            connection = http.client.HTTPConnection("127.0.0.1", args.upstream_port, timeout=2)
            try:
                connection.request("GET", AUTH_PATH, headers={"X-Admin-Token": token})
                response = connection.getresponse()
                result = json.loads(response.read())
                if response.status == 200 and result.get("data", {}).get("authenticated"):
                    break
                if response.status in (401, 503):
                    raise RuntimeError("Stored credential is no longer valid; retrieve the current DEV token.")
            except (OSError, http.client.HTTPException, json.JSONDecodeError):
                time.sleep(0.3)
            finally:
                connection.close()
        else:
            raise RuntimeError("DEV authorization check timed out.")
        def watch_tunnel():
            tunnel.wait()
            server.shutdown()
        threading.Thread(target=watch_tunnel, daemon=True).start()
        print(f"Local encrypted authorization ready: {server.origin}/", flush=True)
        server.serve_forever()
    finally:
        server.server_close()
        if tunnel is not None and tunnel.poll() is None:
            tunnel.terminate()
            try:
                tunnel.wait(timeout=5)
            except subprocess.TimeoutExpired:
                tunnel.kill()


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest="command", required=True)
    commands.add_parser("store", help="Encrypt the token supplied only through stdin.")
    check = commands.add_parser("check", help="Check decryptability without printing the token.")
    check.add_argument("--quiet", action="store_true", help="Report availability only through the exit code.")
    run = commands.add_parser("serve")
    run.add_argument("--port", type=int, default=8000)
    run.add_argument("--upstream-port", type=int, default=18080)
    run.add_argument("--ssh-command", nargs=argparse.REMAINDER, required=True)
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
            if not args.ssh_command or args.port == args.upstream_port:
                raise ValueError("Expected a separate upstream port and an SSH command.")
            serve(args)
    except (OSError, ValueError, RuntimeError) as exc:
        if not getattr(args, "quiet", False):
            print(f"Local authorization: {exc}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
