"""Short, bounded iperf3 experiments between the three documented hosts."""

from __future__ import annotations

from contextlib import contextmanager
import ipaddress
import json
import re
import selectors
import secrets
import subprocess
import threading
import time
from dataclasses import dataclass, field
from uuid import uuid4

from app.core.config import Settings
from app.core.network_inventory import NODES
from app.core.db import DOCUMENT_DEVICES, Database, decode, encode, utc_now
from app.modules.perf_accounting import UINT64_MAX

# The 3.1.3 default 128 KiB TCP writes allow large initial bursts in short tests.
TCP_BLOCK_BYTES = 4096
_TEST_ADDRESSES = {key: address for key, _, address, role in DOCUMENT_DEVICES if role == "test-host"}


def is_course_host(device: dict) -> bool:
    """Pin SSH destinations. A different egress IP is valid only in the data reports."""
    return (device["role"] == "test-host" and device["data_source"] != "sample"
            and _TEST_ADDRESSES.get(device["device_id"]) == device["address"])


class TaskConflict(Exception):
    pass


class TaskUnavailable(Exception):
    pass


class TaskCancelled(Exception):
    pass


@dataclass
class IperfTaskManager:
    database: Database
    settings: Settings
    _lock: threading.Lock = field(default_factory=threading.Lock)
    _active: dict[str, threading.Event] = field(default_factory=dict)
    _endpoints: set[str] = field(default_factory=set)

    def _device(self, device_id: str) -> dict:
        device = self.database.row("SELECT * FROM devices WHERE device_id=? AND role='test-host'", (device_id,))
        if not device:
            raise ValueError("iperf3 target must be a documented test host")
        if not is_course_host(device):
            raise TaskConflict("测速端点与课程登记不符，请核对设备和地址。")
        return device

    def create(self, client_device_id: str, server_device_id: str,
               duration_s: int = 2, target_bps: int = 10_000_000) -> dict:
        if not self.settings.enable_live or not self.settings.enable_iperf3:
            raise TaskUnavailable("iperf3 tasks are disabled on this server")
        if client_device_id == server_device_id:
            raise ValueError("client and server must differ")
        if not {client_device_id, server_device_id}.issubset(self.settings.iperf_allowed_devices):
            raise TaskUnavailable("iperf3 SSH is not configured for the selected endpoint")
        if not 1 <= duration_s <= 3 or not 1 <= target_bps <= 10_000_000:
            raise ValueError("allowed test range: 1–3 seconds, at most 10 Mbit/s")
        if not re.fullmatch(r"[a-z_][a-z0-9_-]*", self.settings.iperf_ssh_user):
            raise TaskUnavailable("invalid SSH user configuration")
        client = self._device(client_device_id)
        server = self._device(server_device_id)
        task_id = str(uuid4())
        parameters = {"duration_s": duration_s, "target_bps": target_bps,
                      "protocol": "tcp", "block_bytes": TCP_BLOCK_BYTES}
        with self._lock:
            if client_device_id in self._endpoints or server_device_id in self._endpoints:
                raise TaskConflict("an iperf3 endpoint is already in use")
            self._endpoints.update((client_device_id, server_device_id))
            cancellation = threading.Event()
            self._active[task_id] = cancellation
            try:
                with self.database.connect() as db:
                    db.execute(
                        """INSERT INTO tasks(task_id,type,task_state,client_device_id,
                           server_device_id,params,created_at,data_source)
                           VALUES (?,'iperf3','pending',?,?,?,?,'live')""",
                        (task_id, client_device_id, server_device_id, encode(parameters), utc_now()),
                    )
                worker = threading.Thread(
                    target=self._worker, args=(task_id, client, server, parameters, cancellation),
                    name=f"iperf3-{task_id[:8]}", daemon=True,
                )
                try:
                    worker.start()
                except RuntimeError as exc:
                    self._state(task_id, "failed", error={
                        "code": "IPERF_FAILED", "message": "测速线程启动失败，未执行传输。",
                    })
                    raise TaskUnavailable("iperf3 worker could not start") from exc
            except BaseException:
                self._active.pop(task_id, None)
                self._endpoints.difference_update((client_device_id, server_device_id))
                raise
        return self.get(task_id)

    def get(self, task_id: str) -> dict | None:
        task = self.database.row("SELECT * FROM tasks WHERE task_id=?", (task_id,))
        if task:
            for name in ("params", "result", "error"):
                task[name] = decode(task[name])
        return task

    def cancel(self, task_id: str) -> dict | None:
        task = self.get(task_id)
        if task is None:
            return None
        with self._lock:
            cancellation = self._active.get(task_id)
            if cancellation:
                cancellation.set()
        return self.get(task_id)

    def _state(self, task_id: str, state: str, result: dict | None = None,
               error: dict | None = None) -> None:
        with self.database.connect() as db:
            if state == "running":
                db.execute("UPDATE tasks SET task_state='running',started_at=? WHERE task_id=?",
                           (utc_now(), task_id))
            else:
                db.execute(
                    """UPDATE tasks SET task_state=?,finished_at=?,result=?,error=?
                       WHERE task_id=?""",
                    (state, utc_now(), encode(result) if result else None,
                     encode(error) if error else None, task_id),
                )

    def _worker(self, task_id: str, client: dict, server: dict,
                params: dict, cancellation: threading.Event) -> None:
        try:
            if cancellation.is_set():
                raise TaskCancelled()
            self._state(task_id, "running")
            result = self._execute(client, server, params, cancellation)
            if cancellation.is_set():
                raise TaskCancelled()
            self._state(task_id, "succeeded", result=result)
        except TaskCancelled:
            self._state(task_id, "cancelled", error={"code": "CANCELLED", "message": "任务已取消"})
        except Exception as exc:
            self._state(task_id, "failed", error={"code": "IPERF_FAILED", "message": str(exc)[:220]})
        finally:
            with self._lock:
                self._active.pop(task_id, None)
                self._endpoints.difference_update((client["device_id"], server["device_id"]))

    def _ssh(self, address: str, remote_command: str) -> list[str]:
        command = ["ssh", "-o", "BatchMode=yes", "-o", "StrictHostKeyChecking=yes",
                   "-o", "ConnectTimeout=5", "-o", "ConnectionAttempts=1",
                   "-o", "GSSAPIAuthentication=no"]
        if self.settings.iperf_ssh_key:
            command += ["-o", "IdentitiesOnly=yes", "-i", str(self.settings.iperf_ssh_key)]
        return command + [f"{self.settings.iperf_ssh_user}@{address}", remote_command]

    @staticmethod
    def _server_command(port: int) -> str:
        port_hex = f"{port:04X}"
        return (
            # A pre-existing listener must not make a failed bind look ready.
            # No active connection probe: it would consume a one-shot server.
            "port_state() { "
            "set -- /proc/net/tcp; "
            "if [ -e /proc/net/tcp6 ]; then set -- \"$@\" /proc/net/tcp6; fi; "
            f"awk -v port={port_hex} "
            "'$2 ~ (\":\" port \"$\") && $4 == \"0A\" {print 1; exit}' \"$@\" 2>/dev/null; "
            "}; "
            "listening=$(port_state) || exit 1; "
            "[ -z \"$listening\" ] || exit 1; "
            "server_pid=; "
            "cleanup_server() { "
            "if [ -n \"$server_pid\" ] && kill -0 \"$server_pid\" 2>/dev/null; then "
            "kill \"$server_pid\" 2>/dev/null || :; "
            "fi; "
            "if [ -n \"$server_pid\" ]; then wait \"$server_pid\" 2>/dev/null || :; fi; "
            "}; "
            "trap cleanup_server EXIT; trap 'exit 129' HUP; trap 'exit 130' INT; trap 'exit 143' TERM; "
            f"timeout 15s iperf3 -s -1 -J -p {port} & server_pid=$!; "
            "attempt=0; "
            "while [ \"$attempt\" -lt 50 ]; do "
            "if ! kill -0 \"$server_pid\" 2>/dev/null; then wait \"$server_pid\"; exit 1; fi; "
            "listening=$(port_state) || exit 1; "
            "if [ -n \"$listening\" ] && kill -0 \"$server_pid\" 2>/dev/null; then "
            "printf 'NMS_IPERF_READY\\n'; wait \"$server_pid\"; exit $?; "
            "fi; "
            "attempt=$((attempt + 1)); sleep 0.1; "
            "done; exit 1"
        )

    def _wait_for_server_ready(self, server_proc: subprocess.Popen,
                               cancellation: threading.Event, timeout_s: float = 5.0) -> None:
        if server_proc.stdout is None:
            raise RuntimeError("iperf3 server readiness channel is unavailable")
        deadline = time.monotonic() + timeout_s
        line = ""
        with selectors.DefaultSelector() as ready:
            ready.register(server_proc.stdout, selectors.EVENT_READ)
            while True:
                if cancellation.is_set():
                    raise TaskCancelled()
                if server_proc.poll() is not None:
                    raise RuntimeError("server SSH exited before iperf3 became ready")
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    raise TimeoutError("iperf3 server readiness timed out")
                if not ready.select(min(0.2, remaining)):
                    continue
                # Read only the available byte. readline() can block past the
                # deadline on a partial SSH line or buffer the subsequent JSON.
                char = server_proc.stdout.read(1)
                if not char:
                    raise RuntimeError("server SSH closed before iperf3 became ready")
                if isinstance(char, bytes):
                    char = char.decode("ascii", errors="replace")
                if char == "\n":
                    if line.strip() == "NMS_IPERF_READY":
                        return
                    line = ""
                elif len(line) >= 4096:
                    raise RuntimeError("iperf3 readiness line too long")
                else:
                    line += char

    @contextmanager
    def reserve_exercise(self, devices):
        with self._lock:
            if self._endpoints.intersection(devices):
                raise TaskConflict("测速端点正在使用中。")
            self._endpoints.update(devices)
        try:
            yield
        finally:
            with self._lock:
                self._endpoints.difference_update(devices)

    @staticmethod
    def client_command(server: dict, params: dict, port: int) -> str:
        return (f"iperf3 -c {server['address']} -J -t {params['duration_s']} "
                f"-b {params['target_bps']} -l {TCP_BLOCK_BYTES} -p {port}")

    @staticmethod
    def _read_report(proc: subprocess.Popen, role: str, duration_s: int,
                     timeout_s: float, cancellation: threading.Event) -> dict:
        deadline = time.monotonic() + timeout_s
        while True:
            if cancellation.is_set():
                raise TaskCancelled()
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise TimeoutError(f"iperf3 {role} timed out")
            try:
                stdout, _ = proc.communicate(timeout=min(0.2, remaining))
                break
            except subprocess.TimeoutExpired:
                continue
        if cancellation.is_set():
            raise TaskCancelled()
        if proc.returncode != 0:
            # SSH diagnostics can contain private key paths. Never persist them.
            raise RuntimeError(f"iperf3 {role} exited with status {proc.returncode}")
        try:
            report = json.loads(stdout)
            test = report["start"]["test_start"]
            if (report.get("error") or test["protocol"] != "TCP" or test["reverse"] != 0
                    or type(test["num_streams"]) is not int or test["num_streams"] != 1
                    or test["blksize"] != TCP_BLOCK_BYTES
                    or type(test["duration"]) is not int or test["duration"] != duration_s):
                raise ValueError
        except (KeyError, TypeError, ValueError) as exc:
            raise ValueError(f"invalid iperf3 {role} report or test parameters") from exc
        return report

    def _execute(self, client: dict, server: dict, params: dict,
                 cancellation: threading.Event, *, exercise_port: int | None = None) -> dict:
        port = exercise_port if exercise_port is not None else 52000 + secrets.randbelow(1000)
        if type(port) is not int or not 52000 <= port < 53000:
            raise ValueError("invalid test port")
        server_command = self._server_command(port)
        client_command = self.client_command(server, params, port)
        server_proc = subprocess.Popen(self._ssh(server["address"], server_command),
                                       stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, bufsize=0)
        client_proc = None
        try:
            self._wait_for_server_ready(server_proc, cancellation)
            if cancellation.is_set():
                raise TaskCancelled()
            client_proc = subprocess.Popen(self._ssh(client["address"], client_command),
                                           stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, text=True)
            duration = params["duration_s"]
            parsed = self._read_report(client_proc, "client", duration, duration + 18, cancellation)
            receiver = self._read_report(server_proc, "server", duration, 5, cancellation)
            verified = self.verify_receiver(parsed, receiver, client, server, port)
            sent, received = parsed["end"]["sum_sent"], parsed["end"]["sum_received"]
            rate = sent.get("bits_per_second")
            retransmits = sent.get("retransmits")
            if type(rate) not in (int, float) or not 0 < rate <= UINT64_MAX:
                raise ValueError("invalid iperf3 sender rate")
            if retransmits is not None and (type(retransmits) is not int or not 0 <= retransmits <= UINT64_MAX):
                raise ValueError("invalid iperf3 retransmission count")
            return {
                **verified,
                "client_device_id": client["device_id"],
                "server_device_id": server["device_id"],
                "duration_s": params["duration_s"], "target_bps": params["target_bps"],
                "sent_bytes": sent["bytes"], "received_bytes": received["bytes"],
                "sent_bps": rate, "received_bps": received["bits_per_second"],
                "retransmits": retransmits,
                "note": "短时测试的实测速率可能高于目标值，不能据此推断链路最大容量。",
            }
        finally:
            for proc in (client_proc, server_proc):
                if proc is None:
                    continue
                if proc.poll() is None:
                    proc.terminate()
                try:
                    proc.communicate(timeout=2)
                except subprocess.TimeoutExpired:
                    proc.kill()
                    proc.communicate()

    @staticmethod
    def verify_receiver(report, receiver, client, server, port):
        if any(not isinstance(item, dict) or item.get("error") for item in (report, receiver)):
            raise ValueError("invalid transfer report")
        try:
            peer, = receiver["start"]["connected"]
            remote, = report["start"]["connected"]
            sent = report["end"]["sum_sent"]["bytes"]
            received = report["end"]["sum_received"]["bytes"]
            measured = receiver["end"]["sum_received"]["bytes"]
            bps = report["end"]["sum_received"]["bits_per_second"]
            # The router can select a different egress address from its SSH alias.
            # Both reports must still describe the very same TCP data connection.
            def host(value):
                return str(ipaddress.IPv4Address(value.removeprefix("::ffff:")))

            allowed = {client["address"]}
            for node in NODES:
                if client.get("device_id") in node["test_roles"]:
                    allowed.update(item["address"] for item in node["addresses"])
            source = host(remote["local_host"])
            # iperf 3.1 can queue more bytes than the receiver counted by the
            # test deadline. Compare the two reports of received bytes.
            ports = (peer["remote_port"], peer["local_port"], remote["local_port"], remote["remote_port"])
            if (any(type(p) is not int or not 1 <= p <= 65535 for p in ports)
                    or source not in allowed or host(peer["remote_host"]) != source
                    or host(peer["local_host"]) != server["address"]
                    or peer["local_port"] != port or host(remote["remote_host"]) != server["address"]
                    or remote["remote_port"] != port or peer["remote_port"] != remote["local_port"]
                    or any(type(x) is not int or not 0 < x <= UINT64_MAX for x in (sent, received, measured))
                    or not sent >= received == measured or type(bps) not in (int, float)
                    or not 0 < bps <= UINT64_MAX):
                raise ValueError("transfer not verified")
            return {"server_bytes": measured}
        except (AttributeError, TypeError, KeyError) as exc:
            raise ValueError("incomplete transfer report") from exc
