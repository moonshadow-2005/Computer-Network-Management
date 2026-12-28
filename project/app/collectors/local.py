"""Read only the registered lab-facing DEV adapter. Never inspect packet contents."""
from __future__ import annotations

import json
import subprocess
import time

from app.core.network_inventory import NODES

_DEV = next(node for node in NODES if node["node_id"] == "DEV")


def registered_dev(device: dict) -> bool:
    return (device.get("role") == "dev" and device.get("data_source") in ("document", "live")
            and all(device.get(k) == _DEV[k] for k in ("device_id", "address")))


def interfaces(device: dict) -> list[dict]:
    if not registered_dev(device):
        return []
    raw = subprocess.run(["ip", "-j", "-s", "address", "show", "to", device["address"] + "/32"],
                         capture_output=True, text=True, timeout=3, check=True)
    rows = json.loads(raw.stdout)
    if not isinstance(rows, list):
        raise ValueError("invalid DEV address inventory")
    return [row for row in rows if isinstance(row, dict) and type(row.get("ifindex")) is int
            and row["ifindex"] > 0 and row.get("ifname") and "LOOPBACK" not in row.get("flags", [])
            and any(a.get("family") == "inet" and a.get("local") == device["address"]
                    for a in row.get("addr_info", []))]


def counters(row: dict) -> tuple[int, int, int] | None:
    """Linux exposes 64-bit byte counters and uptime, no IF-MIB discontinuity marker."""
    if "UP" not in row.get("flags", []) or row.get("operstate") != "UP":
        return None
    try:
        rx, tx = (row["stats64"][side]["bytes"] for side in ("rx", "tx"))
        if not all(type(v) is int and 0 <= v < 2**64 for v in (rx, tx)):
            return None
        uptime = time.clock_gettime_ns(time.CLOCK_BOOTTIME) // 10_000_000
    except (KeyError, TypeError, AttributeError, OSError):
        return None
    return uptime, rx, tx
