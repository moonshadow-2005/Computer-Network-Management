"""Operator handoff on the pinned Windows loopback gateway only.

The web interface cannot supply a host, account, command, stdin or SSH options.
The local SSH client, if opened, always requires a separate interactive login.
"""
from __future__ import annotations

import ctypes
import json
import os
from pathlib import Path
import re
import subprocess
import threading
import time

BASE = Path(__file__).resolve().parent
ROOT = BASE.parent
URL = "/local/terminal"
FILES = {URL: ("terminal.html", "text/html"),
         URL + ".js": ("terminal.js", "text/javascript"),
         URL + ".css": ("terminal.css", "text/css")}
LINK = ('<p class="rm-actions"><a href="/local/terminal" target="_blank" rel="noopener noreferrer" '
        'class="rm-tag" title="在独立窗口检查 DEV 或转到本机 SSH">›_ 排障终端 ↗</a>'
        '<span class="footer-note">检查 DEV 服务和采集记录，或转到本机 SSH。</span></p>').encode()
# Constant input, with no browser-supplied substitutions. The HTTP service may
# be offline. Never read environment files, command lines, packet data or logs.
SUMMARY = b"""import json,shutil,sqlite3,subprocess,time
from contextlib import closing
from pathlib import Path
p=Path('/var/lib/nms-team2/nms.sqlite3')
usage=shutil.disk_usage(p.parent)
out=dict(total=usage.total,free=usage.free,db_bytes=p.stat().st_size if p.is_file() else None,
         uptime=int(float(Path('/proc/uptime').read_text().split()[0])),at=int(time.time()))
for key,unit in [('app','nms-team2.service'),('sensor','nms-scan-sensor.service')]:
 out[key]=subprocess.run(['/usr/bin/systemctl','is-active',unit],stdout=subprocess.PIPE,
                         stderr=subprocess.DEVNULL,text=True,timeout=3).stdout.strip()
out['runs']=None
try:
 with closing(sqlite3.connect(p.as_uri()+'?mode=ro',uri=True,timeout=3)) as db:
  db.execute('PRAGMA query_only=ON')
  out['runs']=db.execute("SELECT run_id,state,started_at,finished_at FROM collector_runs ORDER BY run_id DESC LIMIT 5").fetchall()
except sqlite3.Error:
 pass
print(json.dumps(out))
"""


def sanitize(data):
    def number(n):
        if type(n) is not int or not 0 <= n < 2**53:
            raise ValueError("Invalid counter")
        return n

    out = {k: number(data[k]) for k in ("total", "free", "uptime", "at")}
    out["db_bytes"] = None if data["db_bytes"] is None else number(data["db_bytes"])
    for key in ("app", "sensor"):
        out[key] = data[key] if data[key] in ("active", "inactive", "failed", "activating",
                                             "deactivating", "reloading") else "unknown"
    out["runs"] = None
    if data["runs"] is not None:
        out["runs"] = []
        for run, state, begin, finish in data["runs"][:5]:
            if state not in ("running", "succeeded", "partial", "failed"):
                raise ValueError("Invalid run state")
            for t in (begin, finish):
                if t is not None and not re.fullmatch(r"[0-9]{4}-[0-9]{2}-[0-9]{2}T[0-9]{2}:[0-9]{2}:[0-9]{2}Z", t):
                    raise ValueError("Invalid timestamp")
            out["runs"].append([number(run), state, begin, finish])
    return out


def read_summary(transport):
    """Borrow one channel from the authenticated gateway. No interactive PTY."""
    if not transport or not transport.is_authenticated():
        raise OSError("Disconnected")
    with transport.open_session(timeout=5) as channel:
        channel.settimeout(8)
        channel.exec_command("/usr/bin/python3 -I -B -")
        channel.sendall(SUMMARY)
        channel.shutdown_write()
        buf = bytearray()
        deadline = time.monotonic() + 12
        while time.monotonic() < deadline:
            if channel.recv_ready():
                buf.extend(channel.recv(4096))
                if len(buf) > 4096:
                    raise ValueError("Response too long")
            elif channel.exit_status_ready() and not channel.recv_ready():
                if channel.recv_exit_status() != 0:
                    raise OSError("Check failed")
                return sanitize(json.loads(buf))
            else:
                time.sleep(.04)
        raise TimeoutError("Check timed out")


def ssh_arguments():
    if __package__:
        from .direct_dashboard import HOST
    else:
        from direct_dashboard import HOST
    # The working directory is the trusted local project, never a URL parameter.
    return ["-F", "none", "-o", "UserKnownHostsFile=data/known_hosts_windows",
            "-o", "GlobalKnownHostsFile=none", "-o", "StrictHostKeyChecking=yes",
            "-o", "UpdateHostKeys=no", "-o", "ForwardAgent=no", "-o", "ClearAllForwardings=yes",
            "-o", "PubkeyAuthentication=no", "-o", "PreferredAuthentications=password",
            "-o", "ConnectTimeout=12", "-o", "NumberOfPasswordPrompts=1", f"root@{HOST}"]


def open_console():
    if os.name != "nt":
        raise OSError("Windows only")
    client = Path(os.environ["SystemRoot"]) / "System32/OpenSSH/ssh.exe"
    if not client.is_file() or not (ROOT / "data/known_hosts_windows").is_file():
        raise OSError("Missing pinned SSH configuration")
    # The local Windows user must consent outside the originating web page.
    # Yes/No, default No. A web request can neither click Yes nor send keystrokes.
    decision = ctypes.windll.user32.MessageBoxW(
        None, "要在本机打开 DEV 的独立 SSH 登录窗口吗？\n\n"
              "目标为第 2 组 DEV，账号为 root。请只在 Windows SSH 窗口输入课程口令。"
              "网页无法查看或控制该会话。\n\n如果并非本人操作，请选择“否”。",
        "第 2 组 · 确认本机登录", 0x04 | 0x30 | 0x100 | 0x10000)
    if decision != 6:
        return "cancelled"
    os.startfile(str(client), "open", subprocess.list2cmdline(ssh_arguments()), str(ROOT))
    return "opened"


class Terminal:
    def __init__(self, transport):
        self.transport = transport
        self.locks = {k: threading.Lock() for k in ("check", "open")}
        self.after = {"check": 0.0, "open": 0.0}

    def perform(self, action):
        if action not in self.after:
            raise ValueError("Unknown operation")
        if not self.locks[action].acquire(blocking=False):
            return {"state": "busy"}
        try:
            if time.monotonic() < self.after[action]:
                return {"state": "busy"}
            self.after[action] = time.monotonic() + (2 if action == "check" else 15)
            if action == "open":
                return {"state": open_console()}
            return {"state": "ok", "report": read_summary(self.transport())}
        except Exception:
            return {"state": "unavailable"}
        finally:
            self.locks[action].release()


def decorate(page):
    for anchor in (b'<div id="rm-message"', "<h3>手动采集</h3>".encode()):
        page = page.replace(anchor, LINK + anchor, 1)
    return page


def serve(handler, size):
    name = handler.path
    if name in FILES and handler.command == "GET":
        filename, mime = FILES[name]
        data = (BASE / filename).read_bytes()
    elif name in (URL + "/check", URL + "/open") and handler.command == "POST":
        if (size or handler.headers.get_all("X-NMS-Local-Auth", []) != ["1"]
                or handler.headers.get_all("Origin", []) != [handler.server.origin]
                or handler.headers.get_all("Sec-Fetch-Site", []) != ["same-origin"]
                or handler.headers.get_all("Referer", []) != [handler.server.origin + URL]):
            return handler.reject(403, "Open the local diagnostic page first.")
        action = name.rsplit("/", 1)[-1]
        mime = "application/json"
        result = handler.server.terminal.perform(action)
        print("Local diagnostic: %s %s" % (action, result["state"]), flush=True)
        data = json.dumps(result).encode()
    else:
        return handler.reject(404, "Unknown local operation.")
    handler.send_response(200)
    for key, value in {
        "Cache-Control": "no-store", "X-Content-Type-Options": "nosniff",
        "X-Frame-Options": "DENY", "Referrer-Policy": "same-origin",
        "Cross-Origin-Resource-Policy": "same-origin",
        "Content-Security-Policy": "default-src 'none'; style-src 'self'; script-src 'self'; connect-src 'self'; frame-ancestors 'none'; form-action 'none'; base-uri 'none'",
        "Content-Type": mime + "; charset=utf-8", "Content-Length": str(len(data)),
    }.items():
        handler.send_header(key, value)
    handler.end_headers()
    handler.wfile.write(data)
