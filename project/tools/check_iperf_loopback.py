"""Rehearse the iperf3 task on Linux in a loopback-only network namespace.

Uses the normal server/client commands and result checks, replacing SSH with
a local shell. No inventory, service settings, credentials or database required.
"""
from __future__ import annotations

import json
import os
from pathlib import Path
import shutil
import socket
import subprocess
import sys
import threading

from app.core.config import Settings
from app.modules.iperf_tasks import IperfTaskManager, TaskCancelled


HOST = "127.0.0.1"
CLIENT = {"device_id": "loop-client", "address": HOST}
SERVER = {"device_id": "loop-server", "address": HOST}


class Loopback(IperfTaskManager):
    def _ssh(self, address, remote_command):
        if address != HOST:
            raise RuntimeError("only loopback is allowed")
        return ["sh", "-c", remote_command]


def counters():
    for line in Path("/proc/net/dev").read_text().splitlines():
        name, _, data = line.partition(":")
        if name.strip() == "lo":
            fields = data.split()
            return int(fields[0]), int(fields[8])
    raise RuntimeError("no loopback counters")


def check_environment():
    if (sys.platform != "linux" or os.geteuid() == 0
            or [name for _, name in socket.if_nameindex()] != ["lo"]):
        raise SystemExit("需用普通用户在只有 lo 的独立 Linux 网络命名空间内运行。")
    for tool in ("sh", "awk", "timeout", "iperf3"):
        if not shutil.which(tool):
            raise SystemExit(f"缺少 {tool}")


def main():
    check_environment()
    manager = Loopback(None, Settings())
    version = subprocess.check_output(["iperf3", "--version"], text=True, timeout=3).splitlines()[0]
    print(json.dumps({"version": version, "scope": "loopback", "transport": "local shell"}))
    for i, (duration, target) in enumerate(((1, 1_000_000), (1, 2_000_000), (2, 10_000_000))):
        params = dict(duration_s=duration, target_bps=target)
        before = counters()
        result = manager._execute(CLIENT, SERVER, params, threading.Event(), exercise_port=52750+i)
        after = counters()
        rx, tx = (b-a for a, b in zip(before, after))
        if min(rx, tx) < result["received_bytes"]:
            raise RuntimeError("loopback byte delta smaller than reported application bytes")
        print(json.dumps(dict(result, lo_rx_bytes=rx, lo_tx_bytes=tx), ensure_ascii=False))

    # A cancelled task should free its listener for a later task.
    port = 52753
    cancel = threading.Event()
    timer = threading.Timer(0.7, cancel.set)
    timer.start()
    try:
        manager._execute(CLIENT, SERVER, dict(duration_s=3, target_bps=1_000_000),
                         cancel, exercise_port=port)
    except TaskCancelled:
        pass
    else:
        raise RuntimeError("cancellation was ignored")
    finally:
        timer.cancel()
        timer.join()
    with socket.socket() as probe:
        probe.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        probe.bind((HOST, port))
        probe.listen(1)
        check = subprocess.run(["sh", "-c", manager._server_command(port)], capture_output=True, timeout=4)
        if not check.returncode or b"NMS_IPERF_READY" in check.stdout:
            raise RuntimeError("occupied port incorrectly marked ready")
    print(json.dumps({"cancelled": True, "port_reused": True, "occupied_rejected": True}))


if __name__ == "__main__":
    main()
