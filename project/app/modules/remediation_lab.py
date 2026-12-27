"""Two disposable, fixed Linux links. No host-side network operation or command API.

Constructing RemediationLab has no side effects. Only an explicit start() can
launch the worker. The worker has its own user and network namespaces, plus a
second network namespace for the peers. Closing its pipe releases both.
"""
from __future__ import annotations

import json
import os
from pathlib import Path
import re
import secrets
import selectors
import subprocess
import sys
import threading
import time
from typing import NamedTuple


class LabUnavailable(RuntimeError):
    """No working isolated executor. Do not fall back to host operations."""


class LabConflict(RuntimeError):
    """A stale, foreign or invalid snapshot cannot authorize a mutation."""


class _Pair(NamedTuple):
    monitor: str
    peer: str
    source: str
    desired: str


_PAIRS = {
    "lab_link": _Pair("lab-link", "peer-link", "192.0.2.1/30", "192.0.2.2/30"),
    "lab_address": _Pair("lab-config", "peer-config", "192.0.2.5/30", "192.0.2.6/30"),
}
_DRIFT = "198.51.100.6/30"
_ROUTES = {"192.0.2.2/30": "192.0.2.0/30", "192.0.2.6/30": "192.0.2.4/30", _DRIFT: "198.51.100.4/30"}
_UNSHARE, _IP, _ENTER, _PING = "/usr/bin/unshare", "/usr/sbin/ip", "/usr/bin/nsenter", "/usr/bin/ping"
_SCRIPT = [sys.executable, "-I", "-B", "-u", "-S", str(Path(__file__).resolve())]
_ENV = {"LC_ALL": "C", "PATH": "/usr/sbin:/usr/bin:/sbin:/bin"}
_TIMEOUT = 12
_LIMIT = 4096
_UNAVAILABLE = "隔离演练不可用。请检查 Linux 用户与网络命名空间、iproute2、util-linux 和 ping。"


def _read(stream, timeout):
    deadline = time.monotonic() + timeout
    line = bytearray()
    with selectors.DefaultSelector() as selector:
        selector.register(stream, selectors.EVENT_READ)
        while not line.endswith(b"\n"):
            if not selector.select(max(0, deadline - time.monotonic())):
                raise TimeoutError("lab worker timeout")
            chunk = os.read(stream.fileno(), _LIMIT)
            if not chunk or len(line) + len(chunk) > _LIMIT:
                raise OSError("bad lab response")
            line.extend(chunk)
    return json.loads(line)


def _stop(proc):
    if proc is None:
        return
    try:
        proc.stdin.close()
    except OSError:
        pass
    try:
        proc.wait(timeout=1)
    except subprocess.TimeoutExpired:
        proc.kill()
        proc.wait(timeout=2)
    finally:
        proc.stdout.close()


def _spawn(args):
    return subprocess.Popen([_UNSHARE, *args], env=_ENV, cwd="/", stdin=subprocess.PIPE,
                            stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, bufsize=0)


class RemediationLab:
    """Thread-safe synchronous RPC. Each session is relative to one running worker."""

    def __init__(self):
        self._lock = threading.RLock()
        self._proc = None
        self._session = None

    @property
    def available(self):
        with self._lock:
            return self._proc is not None and self._proc.poll() is None and self._session is not None

    @property
    def session(self):
        with self._lock:
            return self._session if self.available else None

    def close(self):
        with self._lock:
            proc, self._proc, self._session = self._proc, None, None
            _stop(proc)

    def start(self):
        with self._lock:
            if self.available:
                return {"available": True, "session": self._session}
            self.close()
            if sys.platform != "linux" or not all(os.access(p, os.X_OK) for p in (_UNSHARE, _IP, _ENTER, _PING)):
                raise LabUnavailable(_UNAVAILABLE)
            try:
                parent = [os.readlink("/proc/self/ns/" + ns) for ns in ("user", "net")]
                self._proc = _spawn(["--user", "--map-root-user", "--net", "--", *_SCRIPT, "worker", *parent])
                result = _read(self._proc.stdout, _TIMEOUT)
                if not isinstance(result, dict) or not result.get("available") or not result.get("session"):
                    raise OSError("bad lab start")
                self._session = result["session"]
                return result
            except (OSError, ValueError, subprocess.SubprocessError):
                self.close()
                raise LabUnavailable(_UNAVAILABLE) from None

    def _call(self, action, kind, expected=None):
        if not isinstance(kind, str) or kind not in _PAIRS:
            raise LabConflict("不支持的演练对象。")
        payload = (json.dumps([action, kind, expected], separators=(",", ":")) + "\n").encode()
        if len(payload) > _LIMIT:
            raise LabConflict("备份格式无效。")
        with self._lock:
            if not self.available:
                raise LabUnavailable("隔离演练未启动或已退出。")
            try:
                if self._proc.stdin.write(payload) != len(payload):
                    raise OSError("partial lab request")
                response = _read(self._proc.stdout, _TIMEOUT)
                if "conflict" in response:
                    raise LabConflict(response["conflict"])
                return response["result"]
            except (OSError, ValueError, KeyError, TypeError, subprocess.SubprocessError):
                self.close()
                raise LabUnavailable("隔离演练进程无响应或状态异常，已停止本次演练。") from None

    def observe(self, kind):
        return self._call("observe", kind)

    def inject(self, kind):
        return self._call("inject", kind)

    def repair(self, kind, backup):
        return self._call("repair", kind, backup)

    def rollback(self, kind, backup):
        return self._call("rollback", kind, backup)

    def verify(self, kind, expected=True):
        return self._call("verify", kind, expected)


def _ip(*args, peer=None):
    prefix = [] if peer is None else [_ENTER, f"--net=/proc/self/fd/{peer}", "--"]
    return subprocess.check_output([*prefix, _IP, *args], text=True, timeout=2,
                                   pass_fds=() if peer is None else (peer,))


def _guard(condition):
    if not condition:
        raise RuntimeError("isolation or kernel state check failed")


def _send(value):
    print(json.dumps(value, separators=(",", ":")), flush=True)


def _peer():
    # Bind the peer namespace to an open descriptor rather than a reusable PID.
    holder = _spawn(["--net", "--", *_SCRIPT, "hold"])
    try:
        _guard(_read(holder.stdout, 3) == "ready")
        ns = f"/proc/{holder.pid}/ns/net"
        _guard(os.readlink(ns) != os.readlink("/proc/self/ns/net"))
        fd = os.open(ns, os.O_RDONLY)
        _guard([r["ifname"] for r in json.loads(_ip("-j", "link", peer=fd))] == ["lo"])
        for pair in _PAIRS.values():
            _ip("link", "add", pair.monitor, "type", "veth", "peer", "name", pair.peer)
            _ip("link", "set", pair.peer, "netns", str(holder.pid))
            _ip("address", "add", pair.source, "dev", pair.monitor)
            _ip("link", "set", pair.monitor, "up")
            _ip("address", "add", pair.desired, "dev", pair.peer, peer=fd)
            _ip("link", "set", pair.peer, "up", peer=fd)
        return fd
    finally:
        _stop(holder)


def _candidate(kind, healthy):
    if kind == "lab_link":
        return ("up" if healthy else "down"), _PAIRS[kind].desired
    return "up", _PAIRS[kind].desired if healthy else _DRIFT


def _ping(pair):
    # Only a fixed, directly connected peer in the second namespace is reachable.
    result = subprocess.run([_PING, "-4", "-n", "-c", "1", "-W", "1",
                             "-I", pair.monitor, pair.desired.split("/")[0]],
                            timeout=3, capture_output=True, text=True)
    counts = re.search(r"(\d+) packets transmitted,\s*(\d+) (?:packets )?received", result.stdout)
    if counts and result.returncode in (0, 1):
        sent, received = map(int, counts.groups())
        if sent == 1 and received in (0, 1):
            return {"ping_ok": received == 1, "sent": sent, "received": received}
    if result.returncode == 2 and "Network is unreachable" in result.stderr:
        return {"ping_ok": False, "sent": 0, "received": 0}
    return {"ping_ok": None, "sent": None, "received": None}


class _Network:
    """Internal child-only state. No user-provided input is ever used as an ip argument."""

    def __init__(self, parent_user, parent_net):
        _guard(os.readlink("/proc/self/ns/user") != parent_user and
               os.readlink("/proc/self/ns/net") != parent_net and
               [r["ifname"] for r in json.loads(_ip("-j", "link"))] == ["lo"])
        self.peer = _peer()
        self.session = secrets.token_hex(12)
        self.versions = dict.fromkeys(_PAIRS, 0)
        self.backups = {}
        for kind in _PAIRS:
            _guard(self.verify(kind, True)["ok"])

    def observe(self, kind):
        pair = _PAIRS[kind]
        local, = json.loads(_ip("-j", "address", "show", "dev", pair.monitor))
        source, = [a for a in local["addr_info"] if a["family"] == "inet"]
        _guard(f"{source['local']}/{source['prefixlen']}" == pair.source)
        remote, = json.loads(_ip("-j", "address", "show", "dev", pair.peer, peer=self.peer))
        addr, = [a for a in remote["addr_info"] if a["family"] == "inet"]
        address = f"{addr['local']}/{addr['prefixlen']}"
        routes = json.loads(_ip("-j", "-4", "route", "show", "dev", pair.peer, peer=self.peer))
        admin = "up" if "UP" in remote["flags"] else "down"
        monitor_oper, oper = local["operstate"].lower(), remote["operstate"].lower()
        healthy = (admin, address) == _candidate(kind, True)
        _guard((admin, address) == _candidate(kind, healthy) and "UP" in local["flags"])
        if admin == "up":
            _guard(oper == monitor_oper == "up" and [r["dst"] for r in routes] == [_ROUTES[address]])
        else:
            _guard(oper == "down" and monitor_oper in ("down", "lowerlayerdown") and not routes)
        return {"kind": kind, "session": self.session, "generation": self.versions[kind],
                "healthy": healthy, "interface": pair.monitor, "peer": pair.peer,
                "monitor_oper": monitor_oper, "admin": admin, "oper": oper, "address": address,
                "desired_address": pair.desired, "route": routes[0]["dst"] if routes else None}

    def verify(self, kind, expected):
        observed = self.observe(kind)
        if type(expected) is bool:
            matches = observed["healthy"] is expected
        elif isinstance(expected, dict) and expected.get("session") == self.session and expected.get("kind") == kind:
            matches = observed == {**expected, "generation": observed["generation"]}
        else:
            raise LabConflict("复测要求已失效。")
        # Neighbour discovery can still be pending on a newly raised veth.
        # Retry only the isolated read-back, never the configuration change.
        attempts = []
        for attempt in range(3 if matches and observed["healthy"] else 1):
            if attempt:
                time.sleep(0.25)
            probe = _ping(_PAIRS[kind])
            attempts.append(probe)
            if probe["ping_ok"] is not False:
                break
        return {"ok": matches and probe["ping_ok"] is observed["healthy"],
                "healthy": observed["healthy"], "observed": observed, "attempts": attempts, **probe}

    def apply(self, action, kind, expected):
        if kind not in _PAIRS or action not in ("observe", "inject", "repair", "rollback", "verify"):
            raise LabConflict("操作不在隔离演练白名单中。")
        if action in ("repair", "rollback") and (
                not isinstance(expected, dict) or type(expected.get("generation")) is not int
                or expected.get("healthy") is not False):
            raise LabConflict("只允许使用当前故障的原始备份。")
        if action == "verify":
            return self.verify(kind, expected)
        before = self.observe(kind)
        if action == "observe" or (action == "inject" and not before["healthy"]):
            return before
        if action == "repair" and (before["healthy"] or before != expected):
            raise LabConflict("当前故障与处置前备份不一致，请重新诊断。")
        if action == "rollback" and (not before["healthy"] or kind not in self.backups
                                     or expected != self.backups[kind]):
            raise LabConflict("找不到本次修复对应的有效回滚备份。")
        target = action == "repair"
        try:
            self._change(kind, target)
        except (OSError, subprocess.SubprocessError):
            # If no change was made (or we successfully reverted a partial
            # change), retain this session. Never reuse an ambiguous state.
            _guard(self.observe(kind) == before)
            raise LabConflict("隔离操作失败，已复核操作前配置保持不变。") from None
        self.versions[kind] += 1
        if target:
            self.backups[kind] = before
        else:
            self.backups.pop(kind, None)
        after = self.observe(kind)
        _guard(after["healthy"] is target)
        return after

    def _change(self, kind, target):
        pair = _PAIRS[kind]
        admin, address = _candidate(kind, target)
        if kind == "lab_link":
            _ip("link", "set", pair.peer, admin, peer=self.peer)
            return
        # Add before removing. On a failed removal, discard the new address
        # and let apply() confirm the original snapshot before allowing a retry.
        previous = _candidate(kind, not target)[1]
        _ip("address", "add", address, "dev", pair.peer, peer=self.peer)
        try:
            _ip("address", "del", previous, "dev", pair.peer, peer=self.peer)
        except (OSError, subprocess.SubprocessError):
            _ip("address", "del", address, "dev", pair.peer, peer=self.peer)
            raise


def _worker(parent_user, parent_net):
    network = _Network(parent_user, parent_net)
    _send({"available": True, "session": network.session})
    try:
        for line in sys.stdin.buffer:
            _guard(len(line) <= _LIMIT)
            action, kind, expected = json.loads(line)
            try:
                _send({"result": network.apply(action, kind, expected)})
            except LabConflict as exc:
                _send({"conflict": str(exc)})
    finally:
        os.close(network.peer)


if __name__ == "__main__":
    if sys.argv[1:] == ["hold"]:
        _send("ready")
        sys.stdin.buffer.read(1)
    elif len(sys.argv) == 4 and sys.argv[1] == "worker":
        _worker(*sys.argv[2:])
    else:
        raise SystemExit("Only the in-process remediation center can start this worker.")
