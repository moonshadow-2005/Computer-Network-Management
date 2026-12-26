"""本机分流入口：只读演示样例，或经本机网关访问真实 DEV。

Windows 双击请用「一键打开网络管理网页.cmd」。令牌只用于本次连接，
不写入源码、临时文件、命令行参数或浏览器。Linux 仍可使用 run.py。
"""
from __future__ import annotations

import argparse
from dataclasses import dataclass
import ipaddress
import json
import os
from pathlib import Path
import re
import shutil
import socket
import subprocess
import sys
import threading
import time
import urllib.request
import webbrowser
from urllib.parse import urlsplit

ROOT = Path(__file__).resolve().parents[1]
ENV_FILE = ROOT.parent / ".env"
HOST = "240a:a019::100"
LOCAL_HOST = "127.0.0.1"
DEMO_PORT = 8001
DEV_PORT = 8000
TUNNEL_PORT = 18080
MENU_PORT = 8080
REMOTE_PORT = 8000
SSH = Path(os.environ.get("WINDIR", "C:/Windows")) / "System32/OpenSSH/ssh.exe"


class ConfigurationError(RuntimeError):
    """用户可自行修正的错误；提示中不含口令或令牌。"""


def endpoint(port: int, path: str = "/") -> str:
    if not 1 <= port <= 65535 or not path.startswith("/"):
        raise ConfigurationError("本机监听或路径无效。")
    return f"http://{LOCAL_HOST}:{port}{path}"


class RouteServer:
    """本机菜单使用绝对路径跳转，页面与 DEV 都只能监听回环。"""

    def __init__(self, port: int, modes: tuple[str, ...], *, demo_port: int = DEMO_PORT,
                 dev_port: int = DEV_PORT, open_browser=None, stop=None):
        self.port, self.modes = port, modes
        self.demo_port, self.dev_port = demo_port, dev_port
        self.open_browser = open_browser
        self.stop = stop or threading.Event()
        self.socket = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        try:
            if hasattr(socket, "SO_EXCLUSIVEADDRUSE"):
                self.socket.setsockopt(socket.SOL_SOCKET, socket.SO_EXCLUSIVEADDRUSE, 1)
            self.socket.bind((LOCAL_HOST, port))
            self.socket.listen(8)
            self.port = self.socket.getsockname()[1]
            self.origin = endpoint(self.port).rstrip("/")
        except OSError:
            self.socket.close()
            raise

    def response(self, verb: str, raw_path: str) -> tuple[int, str, dict[str, str], bytes]:
        try:
            target = urlsplit(raw_path)
            if target.scheme or target.netloc or target.query or target.fragment or ".." in target.path:
                raise ValueError
        except ValueError:
            return self.plain(400, "Bad Request")
        for mode, target_port in (("demo", self.demo_port), ("dev", self.dev_port)):
            if target.path == f"/{mode}" and mode in self.modes:
                return 303, "See Other", {"Location": endpoint(target_port)}, b""
        if target.path in {"/", "/index.html"} and self.modes and self.port:
            if self.port in {self.demo_port, self.dev_port} and self.modes != ("dev",):
                return self.plain(409, "本机分流入口与数据端口冲突。")
            return 200, "OK", {"Content-Type": "text/html; charset=utf-8"}, self._menu()
        return self.plain(404, "Not Found")

    @staticmethod
    def plain(status: int, message: str):
        return status, "OK" if status == 200 else "Error", {
            "Content-Type": "text/plain; charset=utf-8"}, message.encode("utf-8")

    def _menu(self) -> bytes:
        cards = []
        for mode, port in (("demo", self.demo_port), ("dev", self.dev_port)):
            if mode not in self.modes:
                continue
            title, note = {
                "demo": ("本机演示", "只读样例。不连接 DEV，不采集或做主动测试。"),
                "dev": ("连接真实 DEV", "DEV 真实数据。写操作仍受授权与服务开关限制。"),
            }[mode]
            cards.append(
                f'<a class="card {mode}" href="/{mode}"><strong>{title}</strong>'
                f'<span>{note}</span><em>{endpoint(port)}</em></a>'
            )
        return (
            '<!doctype html><html lang="zh-CN"><meta charset="utf-8">'
            '<meta name="viewport" content="width=device-width,initial-scale=1">'
            '<title>第 2 组 · 数据来源</title><style>'
            ':root{color-scheme:light;font-family:"Segoe UI","Microsoft YaHei",sans-serif}'
            'body{margin:0;min-height:100vh;display:grid;place-items:center;background:#eef4f8;color:#102c42}'
            'main{box-sizing:border-box;width:min(760px,94vw);padding:36px 28px}h1{margin:0 0 8px;font-size:30px}'
            '.lead{margin:0 0 25px;color:#456076}.cards{display:grid;gap:14px}'
            '.card{display:flex;flex-direction:column;gap:8px;padding:24px 26px;border-radius:15px;'
            'text-decoration:none;color:#fff;box-shadow:0 8px 24px #0e3b5f18;transition:transform .15s}'
            '.card:hover{transform:translateY(-2px);outline:3px solid #829fb7}.demo{background:#08746c}'
            '.dev{background:#0e4e97}.card strong{font-size:21px}.card span{opacity:.94;line-height:1.55}'
            '.card em{font-size:13px;opacity:.8}.foot{color:#4c657b;margin-top:24px;font-size:13px;line-height:1.7}'
            '</style><main><h1>第 2 组 · 网络管理系统</h1>'
            '<p class="lead">选择本次启动中的入口。两种模式使用不同的数据来源。</p>'
            f'<nav class="cards" aria-label="数据来源">{"".join(cards)}</nav>'
            '<p class="foot">如暂未就绪，请等待启动窗口提示。<br>'
            '退出本机启动窗口会停止演示和本机 DEV 转发；DEV 后台不随本机退出。</p></main></html>'
        ).encode("utf-8")

    def serve_one(self, timeout: float = 0.25) -> bool:
        self.socket.settimeout(timeout)
        try:
            stream, _ = self.socket.accept()
        except (TimeoutError, OSError):
            return False
        with stream:
            stream.settimeout(2)
            try:
                buf = b""
                while b"\r\n\r\n" not in buf and len(buf) <= 8192:
                    chunk = stream.recv(8192 + 1 - len(buf))
                    if not chunk:
                        break
                    buf += chunk
                verb, raw_path, version = buf.partition(b"\r\n")[0].decode("ascii").split(" ")
                if len(buf) > 8192 or version != "HTTP/1.1" or verb not in {"GET", "HEAD"}:
                    raise ValueError
                status, reason, headers, body = self.response(verb, raw_path)
            except (ValueError, UnicodeError, OSError):
                status, reason, headers, body = self.plain(400, "Bad Request")
                verb = "GET"
            head = [f"HTTP/1.1 {status} {reason}", "X-Content-Type-Options: nosniff",
                    "X-Frame-Options: DENY", "Cache-Control: no-store", "Connection: close",
                    f"Content-Length: {len(body)}", *(f"{k}: {v}" for k, v in headers.items())]
            try:
                stream.sendall(("\r\n".join(head) + "\r\n\r\n").encode("ascii")
                               + (b"" if verb == "HEAD" else body))
            except OSError:
                pass
        return True

    def serve_until_close(self):
        if self.open_browser:
            try:
                self.open_browser(self.origin + "/")
            except Exception:
                pass  # 仍可手动打开打印的地址。
        while not self.stop.is_set():
            self.serve_one()

    def close(self):
        self.socket.close()


def _parse_env_value(line: str, name: str) -> str | None:
    """解析 .env 的一个具名赋值；不插值，不把值写入环境变量。"""
    stripped = line.strip()
    if not stripped or stripped.startswith("#"):
        return None
    if stripped.startswith("export "):
        stripped = stripped[7:].lstrip()
    key, delimiter, value = stripped.partition("=")
    if not delimiter or key != name:
        return None
    value = value.strip()
    if value[:1] in {'"', "'"}:
        if len(value) < 2 or value[-1] != value[0]:
            raise ConfigurationError(f".env 的 {name} 引号未闭合。")
        return value[1:-1]
    return value.split(" #", 1)[0].rstrip()


def read_token(env_file: Path | None = None) -> str:
    """只读取 DEV_TOKEN；环境变量优先，其次仓库根的 .env。"""
    path = env_file or ENV_FILE
    token = os.environ.get("DEV_TOKEN", "").strip()
    if not token:
        values = []
        try:
            with path.open(encoding="utf-8-sig") as stream:
                for number, line in enumerate(stream, 1):
                    value = _parse_env_value(line, "DEV_TOKEN")
                    if value is not None:
                        values.append((number, value.strip()))
        except (OSError, UnicodeError):
            raise ConfigurationError("无法读取仓库根目录的 .env，请核对文件权限和编码。") from None
        if len(values) > 1:
            raise ConfigurationError(f".env 第 {values[1][0]} 行重复定义 DEV_TOKEN。")
        token = values[0][1] if values else ""
    if __package__:
        from .local_gateway import validate_token
    else:
        try:
            from local_gateway import validate_token
        except ImportError:
            raise ConfigurationError("无法加载本机网关模块，请从 project 目录运行启动器。") from None
    try:
        return validate_token(token)
    except ValueError:
        raise ConfigurationError("DEV_TOKEN 格式无效，请在仓库根目录 .env 配置。") from None


def demo_child_env() -> dict[str, str]:
    """演示子进程不继承 DEV/管理令牌或真实采集开关。"""
    return {key: value for key, value in os.environ.items()
            if not key.upper().startswith(("NMS_", "DEV_"))}


def find_ssh() -> Path:
    if SSH.is_file():
        return SSH
    found = shutil.which("ssh")
    if found:
        return Path(found)
    raise ConfigurationError("未找到 OpenSSH 客户端。请确认 Windows 已安装 OpenSSH 客户端后重试。")


def validate_ssh_target(ssh: Path, target: str) -> None:
    """用 ssh -G 核对别名最终连向课程 DEV，避免把令牌送给别的主机。"""
    if not re.fullmatch(r"[A-Za-z0-9_][A-Za-z0-9_.-]{0,62}", target):
        raise ConfigurationError("SSH 别名无效（只允许字母、数字、点、下划线和连字符）。")
    try:
        resolved = subprocess.run([str(ssh), "-G", target], capture_output=True, text=True,
                                  encoding="utf-8", errors="replace", timeout=10)
    except (OSError, subprocess.TimeoutExpired):
        raise ConfigurationError(f"无法解析 SSH 别名 {target}。请检查 SSH 配置与 OpenSSH 客户端。") from None
    if resolved.returncode != 0:
        raise ConfigurationError(f"SSH 别名 {target} 解析失败。请检查 SSH 配置与 OpenSSH 客户端。")
    hostname = ""
    for line in resolved.stdout.splitlines():
        name, separator, value = line.partition(" ")
        if separator and name.lower() == "hostname":
            hostname = value.strip()
            break
    try:
        normalized = str(ipaddress.IPv6Address(hostname)).lower()
    except ValueError:
        normalized = hostname.lower()
    if normalized != HOST:
        raise ConfigurationError(
            f"SSH 别名 {target} 指向 {hostname or '未知主机'}，不是课程 DEV（{HOST}）。请先核对 SSH 配置。")
    # 连接参数由 OpenSSH 自己按别名读取，启动器不复写密码/口令选项。


def tunnel_argv(ssh: Path, target: str, *, local_port: int = TUNNEL_PORT,
                remote_port: int = REMOTE_PORT) -> list[str]:
    if not 1 <= local_port <= 65535 or not 1 <= remote_port <= 65535:
        raise ConfigurationError("转发端口无效。")
    return [
        str(ssh), "-N", "-T",
        "-o", "BatchMode=yes",
        "-o", "ExitOnForwardFailure=yes",
        "-o", "ConnectTimeout=8",
        "-o", "ServerAliveInterval=20",
        "-o", "ServerAliveCountMax=3",
        "-L", f"{LOCAL_HOST}:{local_port}:{LOCAL_HOST}:{remote_port}",
        target,
    ]


def _port_available(port: int) -> bool:
    probe = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    try:
        if hasattr(socket, "SO_EXCLUSIVEADDRUSE"):
            probe.setsockopt(socket.SOL_SOCKET, socket.SO_EXCLUSIVEADDRUSE, 1)
        probe.bind((LOCAL_HOST, port))
        return True
    except OSError:
        return False
    finally:
        probe.close()


def _require_ports_free(ports: list[tuple[int, str]]) -> None:
    for port, label in ports:
        if not 1 <= port <= 65535:
            raise ConfigurationError(f"{label}端口必须在 1～65535 之间。")
        if not _port_available(port):
            raise ConfigurationError(f"{label}端口 {port} 已被占用，请关闭占用它的窗口或换一个端口。")


def _opener():
    return urllib.request.build_opener(urllib.request.ProxyHandler({}))


def start_demo(port: int) -> subprocess.Popen:
    try:
        return subprocess.Popen(
            [sys.executable, str(ROOT / "run.py"), "--mode", "demo", "--port", str(port)],
            cwd=str(ROOT), env=demo_child_env(), stdin=subprocess.DEVNULL,
        )
    except OSError:
        raise ConfigurationError("无法启动本机演示，请确认项目 .venv 与 run.py 可用。") from None


def wait_for_demo(port: int, process: subprocess.Popen, timeout: float = 25) -> dict:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if process.poll() is not None:
            raise ConfigurationError(f"本机演示启动失败（退出码 {process.returncode}），请查看上方输出。")
        try:
            with _opener().open(endpoint(port, "/api/v1/health"), timeout=1.5) as response:
                body = json.load(response)
            data = body.get("data", {})
            if (body.get("status") == "ok" and data.get("database") == "ok"
                    and data.get("live_enabled") is False):
                return data
        except (OSError, ValueError, TypeError):
            pass
        time.sleep(0.2)
    raise ConfigurationError(f"等待本机演示就绪超时（端口 {port}）。请查看上方启动输出。")


def start_tunnel(ssh: Path, target: str, local_port: int, remote_port: int = REMOTE_PORT) -> subprocess.Popen:
    try:
        return subprocess.Popen(tunnel_argv(ssh, target, local_port=local_port, remote_port=remote_port),
                                stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    except OSError:
        raise ConfigurationError("无法启动 OpenSSH 端口转发，请确认 OpenSSH 客户端可用。") from None


def wait_for_tunnel(port: int, process: subprocess.Popen, timeout: float = 15) -> None:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if process.poll() is not None:
            raise ConfigurationError(
                f"SSH 转发未就绪（退出码 {process.returncode}）。请先确认 `ssh dev` 可免密登录，并检查 IPv6。")
        try:
            with socket.create_connection((LOCAL_HOST, port), timeout=0.25):
                return
        except OSError:
            time.sleep(0.15)
    raise ConfigurationError("等待 SSH 端口转发超时。请确认 `ssh dev` 可免密登录，并检查 IPv6 与端口占用。")


def verify_gateway(port: int) -> dict:
    opener = _opener()
    url = endpoint(port) + "api/v1/"
    for suffix in ("health", "auth/status"):
        request = urllib.request.Request(url + suffix,
                                         headers={"X-NMS-Local-Auth": "1", "Cache-Control": "no-store"})
        try:
            with opener.open(request, timeout=3) as response:
                # 真实契约只有 auth/status 响应带网关标记；health 不带。
                if suffix == "auth/status" and response.headers.get("X-NMS-Local-Gateway") != "1":
                    raise OSError("不是授权网关")
                body = json.load(response)
        except (OSError, ValueError, TypeError):
            raise ConfigurationError("本机网关未就绪，请稍后再试，不要重复填写凭据。") from None
        if body.get("status") != "ok":
            raise ConfigurationError(body.get("error", {}).get("message", "后端健康检查未通过。"))
        data = body.get("data", {})
        if suffix == "health" and not (data.get("database") == "ok" and data.get("live_enabled") is True):
            raise ConfigurationError("DEV 健康检查未通过，或 DEV 未启用 live 模式。")
        if suffix == "auth/status":
            if data.get("authenticated") is not True:
                raise ConfigurationError("DEV 未接受当前令牌。请核对是 DEV_TOKEN，而非本机开发令牌。")
            return data
    raise AssertionError("不会到达")


def _stop_process(process: subprocess.Popen | None) -> None:
    if process is None or process.poll() is not None:
        return
    try:
        process.terminate()
        process.wait(timeout=5)
    except (OSError, subprocess.TimeoutExpired):
        try:
            process.kill()
            process.wait(timeout=5)
        except (OSError, subprocess.TimeoutExpired):
            pass


def _check_children(children: list[tuple[str, subprocess.Popen | None]]) -> None:
    for label, process in children:
        if process is not None and process.poll() is not None:
            raise ConfigurationError(
                f"{label}已退出（退出码 {process.returncode}）。请重新启动本机入口并查看上方启动输出。")


@dataclass
class _Runtime:
    demo: subprocess.Popen | None = None
    tunnel: subprocess.Popen | None = None
    gateway: object | None = None
    gateway_thread: threading.Thread | None = None
    route: RouteServer | None = None


def _cleanup(runtime: _Runtime) -> None:
    try:
        if runtime.route is not None:
            runtime.route.close()
    except OSError:
        pass
    if runtime.gateway is not None:
        if runtime.gateway_thread is not None:
            try:
                runtime.gateway.shutdown()
            except Exception:
                pass
            runtime.gateway_thread.join(timeout=5)
        try:
            runtime.gateway.server_close()
        except Exception:
            pass
    _stop_process(runtime.tunnel)
    _stop_process(runtime.demo)


def _open_browser(url: str) -> None:
    try:
        webbrowser.open(url)
    except Exception:
        print(f"未能自动打开浏览器，请手动打开：{url}", flush=True)


def _validate_options(args: argparse.Namespace) -> None:
    port_values = [args.demo_port, args.dev_port, args.tunnel_port, args.menu_port]
    if len(set(port_values)) != len(port_values):
        raise ConfigurationError("演示、DEV、隧道和菜单端口必须互不相同。")


def run(args: argparse.Namespace) -> int:
    _validate_options(args)
    modes = ("demo", "dev") if args.mode == "both" else (args.mode,)
    runtime = _Runtime()
    try:
        if "demo" in modes:
            _require_ports_free([(args.demo_port, "本机演示")])
            runtime.demo = start_demo(args.demo_port)
            wait_for_demo(args.demo_port, runtime.demo)
        if "dev" in modes:
            token = read_token()
            ssh = find_ssh()
            validate_ssh_target(ssh, args.ssh_target)
            _require_ports_free([(args.tunnel_port, "SSH 转发"), (args.dev_port, "DEV 本机网关")])
            runtime.tunnel = start_tunnel(ssh, args.ssh_target, args.tunnel_port)
            wait_for_tunnel(args.tunnel_port, runtime.tunnel)
            if __package__:
                from .local_gateway import Gateway
            else:
                from local_gateway import Gateway
            try:
                runtime.gateway = Gateway(args.dev_port, args.tunnel_port, token)
            except OSError:
                raise ConfigurationError(f"无法监听 DEV 本机网关端口 {args.dev_port}。") from None
            thread = threading.Thread(target=runtime.gateway.serve_forever, name="nms-local-gateway",
                                      daemon=True)
            thread.start()
            runtime.gateway_thread = thread
            verify_gateway(args.dev_port)
        if args.mode == "both":
            try:
                runtime.route = RouteServer(args.menu_port, ("demo", "dev"), demo_port=args.demo_port,
                                            dev_port=args.dev_port)
            except OSError:
                raise ConfigurationError(f"无法监听菜单端口 {args.menu_port}，请确认端口空闲后重试。") from None
            status, _, _, _ = runtime.route.response("GET", "/")
            if status != 200:
                raise ConfigurationError("本机分流菜单自检未通过。")

        if "demo" in modes:
            print(f"本机演示（只读样例，不连接 DEV）：{endpoint(args.demo_port)}", flush=True)
        if "dev" in modes:
            print(f"真实 DEV（经本机网关，写操作仍受授权限制）：{endpoint(args.dev_port)}", flush=True)
        if runtime.route is not None:
            print(f"数据来源菜单：{runtime.route.origin}/", flush=True)
        print("关闭这个窗口或按 Ctrl+C 会停止本机演示与转发；DEV 后台服务不会停止。", flush=True)

        if args.check:
            print("自检通过：入口、数据来源和本机转发均已就绪。", flush=True)
            return 0
        if not args.no_browser:
            if runtime.route is not None:
                _open_browser(runtime.route.origin + "/")
            elif args.mode == "demo":
                _open_browser(endpoint(args.demo_port) + "/")
            else:
                _open_browser(endpoint(args.dev_port) + "/")

        children = [("本机演示进程", runtime.demo), ("SSH 端口转发进程", runtime.tunnel)]
        if runtime.route is not None:
            while True:
                runtime.route.serve_one()
                _check_children(children)
        while True:
            time.sleep(0.3)
            _check_children(children)
    except KeyboardInterrupt:
        print("\n正在停止本机入口……", flush=True)
        return 0
    finally:
        _cleanup(runtime)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="第 2 组网络管理系统：本机演示与真实 DEV 分流入口")
    parser.add_argument("--mode", choices=("both", "demo", "dev"), default="both",
                        help="both 默认双入口菜单；demo 只读样例；dev 经本机网关访问真实 DEV")
    parser.add_argument("--demo-port", type=int, default=DEMO_PORT, help="本机演示端口（默认 8001）")
    parser.add_argument("--dev-port", type=int, default=DEV_PORT, help="DEV 本机网关端口（默认 8000）")
    parser.add_argument("--tunnel-port", type=int, default=TUNNEL_PORT, help="SSH 转发端口（默认 18080）")
    parser.add_argument("--menu-port", type=int, default=MENU_PORT, help="双入口菜单端口（默认 8080）")
    parser.add_argument("--ssh-target", default="dev", help="SSH 别名（默认读取 ~/.ssh/config 的 dev）")
    parser.add_argument("--check", action="store_true", help="启动并验证入口后立即清理退出")
    parser.add_argument("--no-browser", action="store_true", help="不自动打开浏览器")
    args = parser.parse_args(argv)
    try:
        return run(args)
    except ConfigurationError as exc:
        print(f"启动未完成：{exc}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
