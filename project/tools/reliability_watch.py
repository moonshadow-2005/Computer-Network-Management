"""Independent watchdog for a local NMS or an existing loopback SSH tunnel."""
import argparse
import json
import os
from pathlib import Path
import tempfile
import time
from datetime import datetime, timezone
from urllib.request import HTTPRedirectHandler, ProxyHandler, build_opener


class NoRedirect(HTTPRedirectHandler):
    def redirect_request(self, *args, **kwargs):
        return None


def read(port):
    with build_opener(ProxyHandler({}), NoRedirect).open(
        f"http://127.0.0.1:{port}/api/v1/monitor/heartbeat", timeout=5
    ) as response:
        return json.loads(response.read(16384))["data"]


def export(path, data):
    # Local summary for optional trusted transport. Never write to the NMS API.
    payload = {k: data[k] for k in ("observer", "state", "at", "nodes", "seq")}
    with tempfile.NamedTemporaryFile(dir=path.parent, delete=False) as f:
        f.write(json.dumps(payload).encode())
    try:
        os.replace(f.name, path)
    finally:
        Path(f.name).unlink(missing_ok=True)


class Watch:
    def __init__(self):
        self.misses = 0
        self.last = None
        self.changed = time.monotonic()

    def assess(self, data):
        if data is None:
            self.misses += 1
            return "unreachable" if self.misses >= 3 else "retry"
        self.misses = 0
        if data["state"] not in ("ok", "partial"):
            return data["state"]
        token = (data["observer"], data["seq"])
        if token != self.last:
            self.changed = time.monotonic()
            self.last = token
        if time.monotonic() - self.changed > data["deadline_s"]:
            return "frozen"
        return "inventory_late" if data.get("inventory_late") else data["state"]


def main():
    parser = argparse.ArgumentParser(description="独立核对本机或 SSH 转发的网管心跳，默认每 10 秒检查一次")
    parser.add_argument("--port", type=int, default=18000)
    parser.add_argument("--once", action="store_true")
    parser.add_argument("--export", type=Path, help="可选，写出供另一观测点核对的专用 JSON 快照")
    args = parser.parse_args()
    if not 1 <= args.port <= 65535:
        parser.error("invalid loopback port")
    watch, previous = Watch(), None
    while True:
        try:
            data = read(args.port)
            status = watch.assess(data)
        except (OSError, ValueError, KeyError, TypeError):
            status = watch.assess(None)
        else:
            if args.export and status in ("ok", "partial", "inventory_late"):
                export(args.export, data)
        if args.once or previous != status:
            print(datetime.now(timezone.utc).isoformat(timespec="seconds"),
                  "OK" if status == "ok" else "ALERT" if status not in ("retry", "starting") else "WAIT",
                  status, flush=True)
        previous = status
        if args.once:
            return int(status != "ok")
        time.sleep(10)


if __name__ == "__main__":
    raise SystemExit(main())
