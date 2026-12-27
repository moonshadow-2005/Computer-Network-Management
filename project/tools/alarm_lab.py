"""One local veth fault and one local service baseline drill, with zero ping.

Run python3 -m tools.alarm_lab under Linux/WSL. There are no target, token or
database arguments. All interfaces, TCP sockets and credentials live only in
the isolated child. The stdout record contains the evidence returned by the app.
"""
from __future__ import annotations

import asyncio
import json
import os
from pathlib import Path
import secrets
import socket
import subprocess
import sys
import tempfile

from tools.fault_lab import ip, require

DRILL_DEVICE = "isolated-link"
LOOP_DEVICE = "isolated-loopback"
ADDRESS = "192.168.3.253"
LINK = "alarm-test"
PEER = "alarm-peer"


async def interface_drill(app, api):
    """Read actual kernel state through the same local interface collector as DEV."""
    db = app.state.database
    device = db.row("SELECT * FROM devices WHERE device_id=?", (DRILL_DEVICE,))
    ip("link", "add", LINK, "type", "veth", "peer", "name", PEER)
    ip("address", "add", ADDRESS + "/30", "dev", LINK)
    ip("link", "set", LINK, "up")
    steps = []
    for index, (peer, expected_edge, expected_node) in enumerate([
        ("up", "healthy", "healthy"),
        ("down", "unknown", "healthy"),
        ("down", "unknown", "healthy"),
        ("down", "critical", "warning"),
        ("down", "critical", "warning"),
        ("up", "healthy", "healthy"),
    ]):
        if index:
            await asyncio.sleep(1.05)  # Collection timestamps are recorded in whole seconds.
        if index in (0, 1, 5):
            ip("link", "set", PEER, peer)
        raw, = json.loads(ip("-j", "link", "show", "dev", LINK))
        app.state.collector._local_interfaces(device)
        graph = (await api("GET", "topology"))["machine_graph"]
        node, = [n for n in graph["nodes"] if n["node_id"] == DRILL_DEVICE]
        end, = [e for link in graph["edges"] for e in link["endpoints"] if e["node_id"] == DRILL_DEVICE]
        iface = end["interface"]
        events = (await api("GET", "events?device_id=" + DRILL_DEVICE))["items"]
        counts = (await api("GET", "overview"))["counts"]
        step = dict(at=iface["sampled_at"], peer=peer, kernel=raw["operstate"], admin=iface["admin_status"], oper=iface["oper_status"],
                    node=node["health"]["state"], link=end["health"]["state"],
                    confirmed=counts["confirmed_alarms"], event=events[0]["state"] if events else None,
                    acknowledged=bool(events and events[0]["acknowledged_at"]))
        require((step["admin"], step["oper"]) == ("up", peer), f"Unexpected kernel state: {step}")
        require((step["link"], step["node"]) == (expected_edge, expected_node), f"Wrong topology: {step}")
        require(len(events) == int(index >= 3) and step["confirmed"] == int(index in (3, 4))
                and counts["ping_samples"] == counts["unresolved_risks"] == 0, f"Unexpected event: {step}")
        if index == 3:
            event_id = events[0]["event_id"]
            await api("POST", f"events/{event_id}/acknowledge")
        elif index in (4, 5):
            require(step["acknowledged"] and events[0]["event_id"] == event_id
                    and step["event"] == ("active" if index == 4 else "recovered"), "Bad transition")
        steps.append(step)
    evidence = await api("GET", f"events/{event_id}/evidence")
    require([s["sampled_at"] for s in reversed(evidence["items"])] == [s["at"] for s in steps[1:]],
            "Lost trigger or recovery samples")
    return {"steps": steps, "event_id": event_id, "evidence_count": evidence["total"]}


async def service_drill(api):
    """A bare loopback listener exercises both the policy and TCP/23 hint."""
    body = {"device_id": LOOP_DEVICE, "port": 23}
    await api("POST", "service-baselines", {**body, "allowed": False, "note": "isolated drill"})
    steps = []

    async def check(expected, pending, unresolved):
        result = await api("POST", "security/probe", body)
        counts = (await api("GET", "overview"))["counts"]
        require(result["state"] == expected and counts["open_risks"] == pending
                and counts["unresolved_risks"] == unresolved and counts["confirmed_alarms"] == 0
                and counts["ping_samples"] == 0, f"Unexpected TCP observation: {result} {counts}")
        steps.append(dict(observed=expected, change=result["change_type"], pending=pending, unresolved=unresolved))

    await check("closed", 0, 0)
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as listener:
        listener.bind(("127.0.0.1", 23))
        listener.listen(4)  # No protocol server, login, or credentials.
        await check("open", 2, 2)
        risks = (await api("GET", "risks?device_id=" + LOOP_DEVICE))["items"]
        require({r["rule_id"] for r in risks} == {"possible_telnet_service_tcp_23", "unexpected_open_tcp_23"},
                "Expected two distinct policy findings")
        for risk in risks:
            await api("POST", f"risks/{risk['risk_id']}/acknowledge")
        await check("open", 0, 2)
    await check("closed", 0, 0)
    trail = {}
    for risk in risks:
        detail = await api("GET", f"risks/{risk['risk_id']}")
        trail[risk["rule_id"]] = [e["action"] for e in detail["events"]]
        require(detail["state"] == "resolved" and trail[risk["rule_id"]] ==
                ["created", "acknowledged", "resolved"], "Unexpected risk history")
    require([s["change"] for s in steps] == ["first_observed", "opened", None, "closed"],
            "Service transitions missing or duplicated")
    return {"steps": steps, "risk_events": trail}


async def isolated(parent_net):
    # Fail closed if invoked without a freshly-created, empty network namespace.
    require(os.readlink("/proc/self/ns/net") != parent_net and
            [x["ifname"] for x in json.loads(ip("-j", "link"))] == ["lo"],
            "Expected a new isolated Linux network namespace")
    from httpx import ASGITransport, AsyncClient
    from app.core.config import Settings
    from app.main import create_app

    ip("link", "set", "lo", "up")
    with tempfile.TemporaryDirectory(prefix="nms-alarm-") as tmp:
        settings = Settings(db_path=Path(tmp) / "drill.sqlite3", enable_live=True, enable_service_probe=True)
        token = secrets.token_hex(24)
        os.environ["NMS_API_TOKEN"] = token
        app = create_app(settings)
        async with app.router.lifespan_context(app), AsyncClient(
                transport=ASGITransport(app=app), base_url="http://isolated",
                headers={"X-Admin-Token": token}) as client:
            with app.state.database.connect() as db:
                db.executemany("""INSERT INTO devices(device_id,label,address,role,identity_status,data_source)
                    VALUES (?, 'isolated lab', ?, ?, 'isolated', 'live')""",
                    [(DRILL_DEVICE, ADDRESS, "dev"), (LOOP_DEVICE, "127.0.0.1", "test-host")])

            async def api(method, path, body=None):
                response = await client.request(method, "/api/v1/" + path, json=body)
                response.raise_for_status()
                return response.json()["data"]

            report = {"environment": "isolated-linux-netns", "course_dev": False, "version": (await api("GET", "health"))["version"],
                      "interface": await interface_drill(app, api), "service": await service_drill(api),
                      "ping_samples": (await api("GET", "overview"))["counts"]["ping_samples"]}
    print(json.dumps(report, ensure_ascii=False, indent=2))


if __name__ == "__main__":
    require(sys.platform == "linux" and len(sys.argv) == 1, "Use python3 -m tools.alarm_lab on Linux or WSL")
    subprocess.run(["unshare", "--user", "--map-root-user", "--net", "--",
                    sys.executable, "-B", "-c",
                    "import sys, asyncio; from tools.alarm_lab import isolated; asyncio.run(isolated(sys.argv[1]))",
                    os.readlink("/proc/self/ns/net")], check=True, timeout=40,
                   env={k: v for k, v in os.environ.items() if not k.startswith("NMS_")})
