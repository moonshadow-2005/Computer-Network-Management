"""Exercise the real worker and accounting path with two offline iperf3 reports."""
import json
import os
import subprocess
import threading
from concurrent.futures import ThreadPoolExecutor
from itertools import permutations
from unittest.mock import Mock

import pytest

from app.core.config import Settings
from app.core.db import Database
from app.modules.iperf_tasks import IperfTaskManager, TaskConflict, TaskUnavailable
from app.modules.perf_accounting import pair_traffic_report


@pytest.fixture
def manager(tmp_path):
    db = Database(tmp_path / "tasks.sqlite3")
    db.initialize()
    return IperfTaskManager(db, Settings(enable_live=True, enable_iperf3=True))


@pytest.fixture
def reports():
    # iperf3 3.1.3 can report different sender/receiver totals, omit
    # retransmits and choose R1's egress address instead of its SSH address.
    def report(local, local_port, remote, remote_port):
        return {
            "start": {
                "connected": [{"local_host": local, "local_port": local_port,
                               "remote_host": remote, "remote_port": remote_port}],
                "test_start": {"protocol": "TCP", "num_streams": 1, "duration": 2, "reverse": 0,
                               "blksize": 4096},
            },
            "end": {
                "sum_sent": {"bytes": 2621440, "bits_per_second": 10485760.0},
                "sum_received": {"bytes": 2486216, "bits_per_second": 9944864.0},
            },
        }
    return (report("192.168.0.1", 40123, "192.168.2.1", 52042),
            report("::ffff:192.168.2.1", 52042, "::ffff:192.168.0.1", 40123))


class Process:
    def __init__(self, report, code=0):
        self.report, self.code = report, code
        self.returncode = None

    def communicate(self, timeout=None):
        if self.returncode is None:
            self.returncode = self.code
        stdout = self.report if isinstance(self.report, str) else json.dumps(self.report)
        return stdout, "sensitive SSH diagnostics"

    def poll(self):
        return self.returncode

    def terminate(self):
        self.returncode = -15


@pytest.fixture
def run_task(manager, monkeypatch):
    workers = []
    monkeypatch.setattr(threading.Thread, "start", lambda worker: workers.append(worker))
    monkeypatch.setattr("app.modules.iperf_tasks.secrets.randbelow", lambda _: 42)
    monkeypatch.setattr(manager, "_wait_for_server_ready", lambda *_: None)

    def run(client, server, sender="host-1", receiver="host-2"):
        start = Mock(side_effect=[server, client])
        monkeypatch.setattr(subprocess, "Popen", start)
        times = iter(["2026-10-13T10:00:00Z", "2026-10-13T10:00:01Z", "2026-10-13T10:00:03Z"])
        monkeypatch.setattr("app.modules.iperf_tasks.utc_now", lambda: next(times))
        task = manager.create(sender, receiver)
        workers.pop().run()
        assert not manager._active and not manager._endpoints
        return manager.get(task["task_id"])

    return run


def counted(manager):
    return pair_traffic_report(manager.database, "2000-01-01T00:00:00Z", "2099-01-01T00:00:00Z")["items"]


@pytest.mark.parametrize("sender,receiver", list(permutations(("host-1", "host-2", "host-3"), 2)))
def test_all_course_directions_keep_ssh_and_egress_distinct(manager, reports, run_task, sender, receiver):
    ssh = {"host-1": "192.168.1.1", "host-2": "192.168.2.1", "host-3": "192.168.3.1"}
    egress = {"host-1": "192.168.0.1", "host-2": "192.168.2.5", "host-3": "192.168.3.9"}
    client, server = reports
    client["start"]["connected"][0].update(local_host=egress[sender], remote_host=ssh[receiver])
    server["start"]["connected"][0].update(local_host="::ffff:" + ssh[receiver],
                                           remote_host="::ffff:" + egress[sender])
    task = run_task(Process(client), Process(server), sender, receiver)
    assert task["task_state"] == "succeeded"
    listener, transfer = (call.args[0] for call in subprocess.Popen.call_args_list)
    assert listener[-2] == "test-user@" + ssh[receiver]
    assert transfer[-2] == "test-user@" + ssh[sender]
    assert f"-c {ssh[receiver]} " in transfer[-1]
    record, = counted(manager)
    assert (record["client_device_id"], record["server_device_id"]) == (sender, receiver)


@pytest.mark.parametrize("sender,receiver", [("host-3", "host-2"), ("host-1", "host-3")])
def test_changed_destination_rejected_before_launch(manager, monkeypatch, sender, receiver):
    # A known egress address is still not an approved SSH target.
    with manager.database.connect() as db:
        db.execute("UPDATE devices SET address='192.168.3.9' WHERE device_id='host-3'")
    launch = Mock()
    monkeypatch.setattr(subprocess, "Popen", launch)
    with pytest.raises(TaskConflict):
        manager.create(sender, receiver)
    launch.assert_not_called()
    assert not manager.database.rows("SELECT * FROM tasks")
    assert not manager._active and not manager._endpoints


def test_ordinary_task_records_both_reports_and_counts_only_received_bytes(manager, reports, run_task):
    client, server = reports
    server["end"]["sum_received"]["bits_per_second"] = 9933000  # independent clocks
    task = run_task(Process(client), Process(server))
    assert task["task_state"] == "succeeded"
    assert task["params"]["block_bytes"] == 4096
    result = task["result"]
    assert result["server_bytes"] == result["received_bytes"] == 2486216
    assert result["sent_bytes"] == 2621440 and result["retransmits"] is None
    assert result["received_bps"] == 9944864.0
    assert counted(manager)[0]["received_bytes"] == "2486216"


@pytest.mark.parametrize("side,path,value", [
    (0, "end", {}),
    (0, "end.sum_sent.bits_per_second", float("inf")),
    (0, "end.sum_sent.bytes", 5),
    (0, "end.sum_sent.bytes", 2**64),
    (0, "end.sum_sent.retransmits", -1),
    (0, "end.sum_received.bits_per_second", float("nan")),
    (0, "end.sum_received.bytes", True),
    (0, "start.test_start.reverse", 1),
    (0, "start.test_start.protocol", "UDP"),
    (0, "start.test_start.duration", 5),
    (0, "start.test_start.num_streams", True),
    (1, "start.test_start.blksize", 131072),
    (1, "error", "truncated transfer"),
    (1, "start.connected", []),
    (1, "end.sum_received.bytes", 2486215),
])
def test_inconsistent_reports_never_count_as_transfers(manager, reports, run_task, side, path, value):
    obj = reports[side]
    *keys, field = path.split(".")
    for key in keys:
        obj = obj[key]
    obj[field] = value
    task = run_task(*map(Process, reports))
    assert task["task_state"] == "failed" and task["result"] is None
    assert task["finished_at"] and task["error"]["code"] == "IPERF_FAILED"
    assert counted(manager) == []


@pytest.mark.parametrize("side", [0, 1])
def test_failed_ssh_exit_cannot_be_overridden_by_valid_json(reports, run_task, side):
    procs = list(map(Process, reports))
    procs[side].code = 255
    task = run_task(*procs)
    assert task["task_state"] == "failed"
    assert "sensitive SSH diagnostics" not in task["error"]["message"]
    assert all(proc.poll() is not None for proc in procs)


def test_cancel_after_readiness_does_not_launch_client(manager, reports, run_task, monkeypatch):
    monkeypatch.setattr(manager, "_wait_for_server_ready", lambda proc, cancel: cancel.set())
    client, server = map(Process, reports)
    task = run_task(client, server)
    assert task["task_state"] == "cancelled"
    assert server.poll() == -15 and client.poll() is None


def test_cancel_during_receiver_wait_reaps_server(manager, reports, run_task):
    client, server = map(Process, reports)
    def wait(timeout):
        if server.poll() is None:
            next(iter(manager._active.values())).set()
            raise subprocess.TimeoutExpired("ssh", timeout)
        return "", ""
    server.communicate = wait
    task = run_task(client, server)
    assert task["task_state"] == "cancelled" and task["result"] is None
    assert server.poll() == -15 and client.poll() == 0


def test_receiver_timeout_reaps_server_and_never_counts_client_result(manager, reports, run_task, monkeypatch):
    client, server = map(Process, reports)
    clock = Mock()
    clock.monotonic.side_effect = [0, 0, 0, 0, 6]
    monkeypatch.setattr("app.modules.iperf_tasks.time", clock)

    def wait(timeout):
        if server.poll() is None:
            raise subprocess.TimeoutExpired("ssh", timeout)
        return "", ""

    server.communicate = wait
    task = run_task(client, server)
    assert task["task_state"] == "failed"
    assert "server timed out" in task["error"]["message"]
    assert server.poll() == -15 and client.poll() == 0
    assert counted(manager) == []


def test_worker_start_failure_is_terminal(manager, monkeypatch):
    def fail(_worker):
        raise RuntimeError("cannot start thread")
    monkeypatch.setattr(threading.Thread, "start", fail)
    with pytest.raises(TaskUnavailable):
        manager.create("host-1", "host-2")
    row = manager.database.row("SELECT * FROM tasks")
    assert row["task_state"] == "failed" and row["finished_at"]
    assert not row["started_at"] and not row["result"]
    assert not manager._active and not manager._endpoints


@pytest.mark.skipif(os.name != "posix", reason="remote command requires a POSIX shell")
@pytest.mark.parametrize("occupied", ["tcp", "tcp6", "missing", None])
def test_preflight_rejects_existing_listeners_before_launch(manager, tmp_path, occupied):
    # Substitute /proc and the timeout wrapper. Never run iperf or open a socket.
    for name, address in (("tcp", "0100007F"), ("tcp6", "0" * 32)):
        if name == "tcp" and occupied == "missing":
            continue
        state = "0A" if occupied == name else "06"  # LISTEN vs TIME_WAIT
        (tmp_path / name).write_text(f"0: {address}:CB4A 00000000:0000 {state}\n")
    command = manager._server_command(52042).replace("/proc/net/tcp", "tcp")
    fake = """timeout() {
        echo started > launched
        echo '1: 00000000:CB4A 00000000:0000 0A' >> tcp
        sleep 0.4
    }
    """
    result = subprocess.run(["sh", "-c", fake + command], cwd=tmp_path,
                            capture_output=True, text=True, timeout=3)
    if occupied is None:
        assert result.returncode == 0 and result.stdout == "NMS_IPERF_READY\n"
    else:
        assert result.returncode != 0 and "NMS_IPERF_READY" not in result.stdout
        assert not (tmp_path / "launched").exists()


@pytest.mark.skipif(os.name != "posix", reason="select on a pipe requires POSIX")
def test_readiness_wait_needs_newline_and_preserves_report(manager):
    reader, writer = os.pipe()
    with os.fdopen(reader, "rb", buffering=0) as stream, ThreadPoolExecutor(1) as pool, \
            os.fdopen(writer, "wb", buffering=0) as remote:
        proc = Mock(stdout=stream)
        proc.poll.return_value = None
        remote.write(b"NMS_IPERF_READY")
        # Keep the pipe open. A blocking readline would outlast the deadline.
        wait = pool.submit(manager._wait_for_server_ready, proc, threading.Event(), 0.05)
        assert isinstance(wait.exception(timeout=2), TimeoutError)
        remote.write(b"banner\nNMS_IPERF_READY\n{}")
        manager._wait_for_server_ready(proc, threading.Event(), 1)
        assert stream.read(2) == b"{}"
