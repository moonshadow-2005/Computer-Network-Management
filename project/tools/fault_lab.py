"""Exercise the real collector and snapshot logic on a private Linux veth pair.

Run from project/ with python3 -m tools.fault_lab. No target, credential, or
live database is accepted. The only output is a JSON record on stdout.
"""
from __future__ import annotations

import ipaddress
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile

from app.core.config import Settings
from app.core.db import Database, decode, utc_now
from app.modules.alarm_status import AlarmSnapshot
from app.modules.fault_config import acknowledge_event, diff_snapshots, save_snapshot
from app.service import CollectorService


DEVICE = "lab-peer"
ORIGINAL = "192.0.2.2/30"
ALTERNATE = "198.51.100.2/30"


def require(condition, message):
    if not condition:
        raise RuntimeError(message)


def ip(*args, peer=None):
    prefix = [] if peer is None else ["nsenter", "--target", str(peer), "--net", "--"]
    return subprocess.check_output([*prefix, "ip", *args], text=True, timeout=5)


def snapshot(db, peer):
    """Read actual link, address and connected-route values from the peer."""
    link, = json.loads(ip("-j", "address", "show", "dev", "jh-peer", peer=peer))
    iid = f"{DEVICE}:{link['ifindex']}"
    interface = dict(interface_id=iid, description=link["ifname"],
                     admin_status="up" if "UP" in link["flags"] else "down",
                     oper_status=link["operstate"].lower())
    addresses = []
    for item in link["addr_info"]:
        if item["family"] == "inet":
            net = ipaddress.ip_interface(f"{item['local']}/{item['prefixlen']}").network
            addresses.append(dict(interface_id=iid, address=item["local"],
                                  mask=str(net.netmask), network=str(net)))
    routes = []
    for route in json.loads(ip("-j", "-4", "route", "show", "dev", "jh-peer", peer=peer)):
        net = ipaddress.ip_network(route["dst"])
        routes.append(dict(route_id=f"{DEVICE}:{net}", destination=str(net.network_address),
                           mask=str(net.netmask), next_hop=route.get("gateway", "0.0.0.0"),
                           interface_id=iid))
    require(len(addresses) == len(routes) == 1, "Missing or unexpected peer IPv4 data")
    return save_snapshot(db, DEVICE, utc_now(), [interface], routes, addresses=addresses)


def measure(db, peer):
    with db.connect() as conn:
        conn.execute("""INSERT INTO devices(device_id,label,address,role,identity_status,data_source)
                        VALUES (?, 'Isolated peer', ?, 'test-host', 'isolated', 'live')""",
                     (DEVICE, ORIGINAL.split("/")[0]))
    collector = CollectorService(db, Settings(db_path=db.path, enable_live=True))
    history = []

    def observe(expected_loss, expected_state):
        run = collector.run_once(DEVICE)
        row = db.row("SELECT * FROM ping_samples WHERE device_id=? ORDER BY sample_id DESC LIMIT 1",
                     (DEVICE,))
        # Count replies against the actual transmitted count in ping's summary.
        require(run["state"] == "succeeded" and row["query_status"] == "ok"
                and row["packets_sent"] > 0 and row["loss_pct"] == expected_loss,
                f"Unexpected ping result: {row}")
        event = db.row("SELECT * FROM events WHERE device_id=?", (DEVICE,))
        require((event and event["state"]) == expected_state, "Unexpected event transition")
        history.append({**row, "run_id": run["run_id"], "event_state": expected_state,
                        "event_id": event and event["event_id"],
                        "acknowledged_at": event and event["acknowledged_at"],
                        "confirmed": bool(AlarmSnapshot(db).confirmed)})

    def replace(old, new):
        ip("address", "del", old, "dev", "jh-peer", peer=peer)
        ip("address", "add", new, "dev", "jh-peer", peer=peer)

    before = snapshot(db, peer)
    observe(0, None)
    replace(ORIGINAL, ALTERNATE)
    during = snapshot(db, peer)
    observe(100, None)
    observe(100, None)
    observe(100, "active")
    require(history[-1]["confirmed"], "Threshold did not produce a confirmed alarm")
    event_id = history[-1]["event_id"]
    acknowledged = acknowledge_event(db, event_id)
    require(acknowledged["state"] == "active" and acknowledged["acknowledged_at"],
            "Acknowledgement changed fault state")
    observe(100, "active")
    require(history[-1]["confirmed"] and history[-1]["event_id"] == event_id,
            "Ongoing loss duplicated or cleared the alarm")
    replace(ALTERNATE, ORIGINAL)
    restored = snapshot(db, peer)
    observe(0, "recovered")
    observe(0, "recovered")
    event, = db.rows("SELECT * FROM events WHERE device_id=?", (DEVICE,))
    event["evidence_sample_ids"] = decode(event["evidence_sample_ids"])
    require(event["recovered_at"] == history[-2]["sampled_at"]
            and not history[-1]["confirmed"], "Missing recovery evidence")
    snapshots = db.rows("SELECT * FROM config_snapshots WHERE device_id=? ORDER BY snapshot_id", (DEVICE,))
    for row in snapshots:
        row["content"] = decode(row["content"])
    diffs = [diff_snapshots(db, a, b) for a, b in
             [(before, during), (during, restored), (before, restored)]]
    require(len(snapshots) == 3 and not any(d["incomplete_sections"] for d in diffs)
            and [len(d["changes"]) for d in diffs] == [4, 4, 0], "Incomplete change or rollback")
    return {"environment": "isolated-linux-netns", "course_dev": False,
            "probe": "192.0.2.1/30", "peer_addresses": [ORIGINAL, ALTERNATE, ORIGINAL],
            "samples": history, "event": event, "snapshots": snapshots, "diffs": diffs}


def isolated(parent_net):
    require(os.readlink("/proc/self/ns/net") != parent_net and
            [x["ifname"] for x in json.loads(ip("-j", "link"))] == ["lo"],
            "Expected a fresh isolated network namespace")
    # A pipe keeps the peer alive. EOF also releases it if this process exits.
    with subprocess.Popen(["unshare", "--net", sys.executable, "-I", "-c",
                           "import sys; print('ready', flush=True); sys.stdin.read()"],
                          stdin=subprocess.PIPE, stdout=subprocess.PIPE, text=True) as child:
        require(child.stdout.readline().strip() == "ready", "Peer namespace unavailable")
        peer = child.pid
        require(os.readlink(f"/proc/{peer}/ns/net") != os.readlink("/proc/self/ns/net"),
                "Expected a separate peer namespace")
        ip("link", "add", "jh-probe", "type", "veth", "peer", "name", "jh-peer")
        ip("link", "set", "jh-peer", "netns", str(peer))
        ip("address", "add", "192.0.2.1/30", "dev", "jh-probe")
        ip("link", "set", "jh-probe", "up")
        ip("address", "add", ORIGINAL, "dev", "jh-peer", peer=peer)
        ip("link", "set", "jh-peer", "up", peer=peer)
        with tempfile.TemporaryDirectory() as tmp:
            db = Database(Path(tmp) / "isolated.sqlite3")
            db.initialize()
            result = measure(db, peer)
    print(json.dumps(result, ensure_ascii=False, indent=2))


if __name__ == "__main__":
    require(sys.platform == "linux", "Run under Linux or WSL with iproute2, iputils and util-linux")
    subprocess.run(["unshare", "--user", "--map-root-user", "--net", "--",
                    sys.executable, "-B", "-c",
                    "import sys; from tools.fault_lab import isolated; isolated(sys.argv[1])",
                    os.readlink("/proc/self/ns/net")], check=True, timeout=65)
