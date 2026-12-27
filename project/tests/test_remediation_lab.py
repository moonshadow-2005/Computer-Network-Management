"""Safety checks and real, throw-away veth repairs without any course targets."""

from concurrent.futures import ThreadPoolExecutor
import json
import os
import subprocess
import sys

import pytest

from app.modules import remediation_lab as lab


def test_inert_until_explicitly_started_and_unsupported_platform(monkeypatch):
    def never(*args, **kwargs):
        pytest.fail("attempted to spawn an unisolated command")

    monkeypatch.setattr(lab, "_spawn", never)
    monkeypatch.setattr(lab, "_ip", never)
    monkeypatch.setattr(lab.sys, "platform", "win32")
    worker = lab.RemediationLab()
    assert not worker.available and worker.session is None
    for action in (worker.start, lambda: worker.observe("lab_link"), lambda: worker.inject("lab_address")):
        with pytest.raises(lab.LabUnavailable):
            action()
    for bad in ("r-0-1", "lab_link extra", "", [], None):
        with pytest.raises(lab.LabConflict):
            worker.inject(bad)
    worker.close()
    worker.close()


@pytest.mark.skipif(sys.platform != "linux", reason="Linux pipes required")
def test_timeout_closes_command_pipe_and_reaps_worker(monkeypatch):
    worker = lab.RemediationLab()
    # No namespaces needed to exercise a stalled private pipe.
    with subprocess.Popen([sys.executable, "-I", "-c", "import sys; sys.stdin.buffer.read()"],
                          stdin=subprocess.PIPE, stdout=subprocess.PIPE, bufsize=0) as child:
        worker._proc, worker._session = child, "timeout"
        monkeypatch.setattr(lab, "_TIMEOUT", 0.1)
        with pytest.raises(lab.LabUnavailable):
            worker.observe("lab_link")
        assert not worker.available and worker.session is None
        assert child.poll() is not None and child.stdin.closed and child.stdout.closed


def test_worker_rejects_host_namespace_before_ip(monkeypatch):
    monkeypatch.setattr(lab.os, "readlink", lambda path: "host")
    monkeypatch.setattr(lab, "_ip", lambda *a: pytest.fail("ran ip on host"))
    with pytest.raises(RuntimeError, match="isolation"):
        lab._Network("host", "host")
    with pytest.raises(RuntimeError, match="isolation"):
        lab._Network("different-user", "host")


def test_partial_address_failure_removes_new_address_and_preserves_backup(monkeypatch):
    network = object.__new__(lab._Network)
    network.peer = 5
    network.backups = {}
    network.versions = {"lab_address": 1}
    original = {"kind": "lab_address", "healthy": False, "generation": 1}
    addresses = {"198.51.100.6/30"}

    def fake_ip(operation, verb, address, dev, name, *, peer):
        assert operation == "address" and dev == "dev" and name == "peer-config" and peer == 5
        if verb == "add":
            addresses.add(address)
        elif address == "198.51.100.6/30":
            raise subprocess.CalledProcessError(1, "ip")
        else:
            addresses.remove(address)

    def observe(kind):
        assert addresses == {"198.51.100.6/30"}
        return dict(original)

    monkeypatch.setattr(lab, "_ip", fake_ip)
    monkeypatch.setattr(network, "observe", observe)
    with pytest.raises(lab.LabConflict, match="保持不变"):
        network.apply("repair", "lab_address", original)
    assert network.versions == {"lab_address": 1} and not network.backups


@pytest.fixture
def worker():
    if sys.platform != "linux" or not all(os.access(p, os.X_OK) for p in (lab._UNSHARE, lab._IP, lab._ENTER, lab._PING)):
        pytest.skip("integration requires Linux, util-linux, iproute2 and iputils")
    probe = subprocess.run([lab._UNSHARE, "--user", "--map-root-user", "--net", "--", "/bin/true"],
                           capture_output=True, timeout=4)
    if probe.returncode:
        pytest.skip("kernel or sandbox prohibits isolated user/network namespaces")
    parent_net = os.readlink("/proc/self/ns/net")
    worker = lab.RemediationLab()
    try:
        assert worker.start() == worker.start() == {"available": True, "session": worker.session}
        assert os.readlink(f"/proc/{worker._proc.pid}/ns/net") != parent_net
        yield worker
    finally:
        worker.close()
        assert not worker.available and os.readlink("/proc/self/ns/net") == parent_net


@pytest.mark.parametrize("kind", ["lab_link", "lab_address"])
def test_isolated_fault_preview_repair_verify_rollback_and_repair(worker, kind):
    other = "lab_address" if kind == "lab_link" else "lab_link"
    unchanged = worker.observe(other)
    initial = worker.observe(kind)
    assert initial["healthy"] and initial["generation"] == 0
    backup = worker.inject(kind)
    assert worker.inject(kind) == backup == worker.observe(kind)
    assert not backup["healthy"] and backup["generation"] == 1
    if kind == "lab_address":
        assert backup["address"] == "198.51.100.6/30" and backup["route"] == "198.51.100.4/30"
        assert backup["monitor_oper"] == backup["oper"] == "up"
    else:
        assert backup["admin"] == "down" and backup["monitor_oper"] in {"down", "lowerlayerdown"}
        assert backup["route"] is None
    failure = worker.verify(kind, True)
    assert failure["ok"] is False and failure["ping_ok"] is False and failure["received"] == 0
    for invalid in (None, initial, unchanged, {**backup, "generation": True},
                    {**backup, "address": "192.0.2.18/30"}, {**backup, "session": "stale"}):
        with pytest.raises(lab.LabConflict):
            worker.repair(kind, invalid)
    assert worker.observe(kind) == backup

    def attempt():
        try:
            return worker.repair(kind, json.loads(json.dumps(backup)))
        except lab.LabConflict:
            return None

    with ThreadPoolExecutor(max_workers=2) as pool:
        results = [pool.submit(attempt) for _ in range(2)]
        repaired, = [f.result() for f in results if f.result()]
    assert repaired == {**initial, "generation": 2}
    verified = worker.verify(kind, True)
    assert verified["observed"] == repaired and verified["ok"] and verified["ping_ok"]
    assert verified["sent"] == verified["received"] == 1
    with pytest.raises(lab.LabConflict):
        worker.rollback(kind, {**backup, "address": "192.0.2.18/30"})
    rolled = worker.rollback(kind, backup)
    assert rolled == {**backup, "generation": 3}
    reverted = worker.verify(kind, backup)
    assert reverted["ok"] and not reverted["healthy"] and reverted["ping_ok"] is False
    assert reverted["received"] == 0
    for operation in (worker.repair, worker.rollback):
        with pytest.raises(lab.LabConflict):
            operation(kind, backup)
    worker.repair(kind, rolled)
    assert worker.verify(kind, True)["ok"]
    assert worker.observe(other) == unchanged


def test_new_worker_never_inherits_old_approval_or_backup(worker):
    backup = worker.inject("lab_link")
    previous = worker._proc
    worker.close()
    assert previous.poll() is not None
    worker.start()
    updated = worker.inject("lab_link")
    assert backup["session"] != updated["session"]
    with pytest.raises(lab.LabConflict):
        worker.repair("lab_link", backup)
    worker.repair("lab_link", updated)
    with pytest.raises(lab.LabConflict):
        worker.rollback("lab_link", backup)
