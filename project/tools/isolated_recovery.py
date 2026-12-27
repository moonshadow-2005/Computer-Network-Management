"""End-to-end Linux test of independent fault detection and fixed-plan repair.

Run python3 -m tools.isolated_recovery. This requires unprivileged user namespaces.
It never starts a listener or accepts a device, command, database or token argument.
"""
from __future__ import annotations

import asyncio
from contextlib import ExitStack
import json
import os
from pathlib import Path
import secrets
import subprocess
import sys
import tempfile
import time
from urllib.parse import urlsplit


CLEAN = {"PATH": "/usr/sbin:/usr/bin:/bin", "LC_ALL": "C", "PYTHONDONTWRITEBYTECODE": "1"}
PEERS = {"lab_link": "192.0.2.2", "lab_address": "192.0.2.6"}


def require(ok, reason):
    if not ok:
        raise RuntimeError(reason)


def namespace(name):
    return os.readlink("/proc/self/ns/" + name)


# Runs in the test worker's private monitor namespace. The collector receives only
# a test endpoint and the path to a disposable database, never the fault state.
PROBE = r"""
import json, os, sys, subprocess
from pathlib import Path
def check(b):
    if not b:
        raise RuntimeError("Unexpected probe scope")
def ip(*args):
    return json.loads(subprocess.check_output(['/usr/sbin/ip','-j',*args], timeout=2))
check(os.readlink('/proc/self/ns/net')==sys.argv[2])
check({r['ifname'] for r in ip('link')}=={'lo','lab-link','lab-config'})
check(not ip('-4','route','show','default') and not ip('-6','route','show','default'))
for iface,addr in [('lab-link','192.0.2.1'),('lab-config','192.0.2.5')]:
    link,=ip('-4','address','show','dev',iface)
    a,=link['addr_info']
    check(a['local']==addr and a['prefixlen']==30)
sys.path[:0]=[str(Path.cwd()/'vendor'),str(Path.cwd())]
from app.core.config import Settings
from app.core.db import Database
from app.service import CollectorService
path=Path(sys.argv[1])
check(path.name=='drill.sqlite3' and path.parent.name.startswith('nms-veth-'))
db=Database(path)
collector=CollectorService(db,Settings(db_path=path,ping_timeout_s=2))
out={}
for target, addr in [('lab_link','192.0.2.2'),('lab_address','192.0.2.6')]:
    device=db.row("SELECT * FROM devices WHERE device_id=?", (target,))
    check(device["address"]==addr)
    result=collector._host(device)
    out[target]=db.row('''SELECT sample_id,sampled_at,query_status,packets_sent,packets_received
        FROM ping_samples WHERE sample_id=?''',(result['ping_sample_id'],))
print(json.dumps(out))
"""


def measure(network, path):
    # Pin the namespaces using file descriptors; don't resolve a process id again
    # after checking the worker. The parent network itself has only loopback.
    require(network.available, "Private worker missing")
    proc = network._proc
    with ExitStack() as stack:
        def pin(what):
            fd = os.open(f"/proc/{proc.pid}/ns/{what}", os.O_RDONLY)
            stack.callback(os.close, fd)
            name = f"/proc/self/fd/{fd}"
            require(os.readlink(name) != namespace(what), "Probe is not isolated")
            return fd, name
        user, user_path = pin("user")
        net, net_path = pin("net")
        require(proc.poll() is None, "Private worker exited")
        result = subprocess.run(
            ["/usr/bin/nsenter", "--preserve-credentials", "--user="+user_path, "--net="+net_path,
             "--", sys.executable, "-I", "-B", "-", str(path), os.readlink(net_path)],
            pass_fds=(user, net), input=PROBE, text=True, capture_output=True, env=CLEAN, timeout=12)
        require(result.returncode == 0, "Private independent probe failed: " + result.stderr[-220:])
        return json.loads(result.stdout)


def client(app, token):
    """Drive the actual HTTP handlers, including validation and auth, in-process."""
    async def request(route, body=None, *, authorize=True, status=200):
        parts = urlsplit(route)
        payload = json.dumps(body).encode() if body is not None else b""
        headers = [(b"host", b"isolated.test"), (b"content-type", b"application/json")]
        if body is not None and authorize:
            headers.append((b"x-admin-token", token.encode()))
        messages = []
        delivered = False

        async def receive():
            nonlocal delivered
            if delivered:
                await asyncio.Event().wait()
            delivered = True
            return {"type": "http.request", "body": payload, "more_body": False}

        async def send(message):
            messages.append(message)

        path = "/api/v1/" + parts.path
        await app({"type":"http", "asgi":{"version":"3.0","spec_version":"2.4"},
                   "http_version":"1.1", "scheme":"http", "method":"GET" if body is None else "POST",
                   "path":path, "raw_path":path.encode(), "root_path":"", "query_string":parts.query.encode(),
                   "client":("127.0.0.1", 1), "server":("127.0.0.1", 80), "headers":headers}, receive, send)
        start, = [m for m in messages if m["type"] == "http.response.start"]
        require(start["status"] == status, f"{parts.path}: expected {status}, got {start['status']}")
        return json.loads(b"".join(m["body"] for m in messages if m["type"]=="http.response.body"))["data"]
    return request


async def drill(app, api, path, kind):
    network = app.state.center.network
    control, = [k for k in PEERS if k != kind]
    steps = []
    jobs = len((await api("remediation"))["jobs"])

    async def sample(phase, expected, alarm):
        rows = measure(network, path)
        target, other = rows[kind], rows[control]
        require(all(r["query_status"]=="ok" and r["packets_sent"]>0 for r in rows.values()), "Unknown probe")
        require(other["packets_received"] == other["packets_sent"], "Control link lost packets")
        graph = (await api("topology"))["machine_graph"]
        states = {n["node_id"]: n["health"]["state"] for n in graph["nodes"]}
        event_list = (await api("events?device_id="+kind))["items"]
        count = (await api("overview"))["counts"]["confirmed_alarms"]
        require(len(event_list) <= 1, "Duplicate incident")
        event = event_list[0] if event_list else {}
        row = dict(phase=phase, at=target["sampled_at"], sample=target["sample_id"],
                   sent=target["packets_sent"], received=target["packets_received"],
                   control_sent=other["packets_sent"], control_received=other["packets_received"],
                   color=states[kind], confirmed=count, incident=event.get("event_id"),
                   state=event.get("state"), acknowledged=bool(event.get("acknowledged_at")))
        require(states[kind]==expected and states[control]=="healthy" and count==alarm, f"Unexpected state {row}")
        require(row["received"] == (row["sent"] if expected=="healthy" else 0), "Wrong packet outcome")
        steps.append(row)
        return event

    require(not await sample("baseline","healthy",0), "Unexpected initial event")
    # Change the kernel endpoint only. Do not call /inject or write any alert,
    # plan, repair record or probe result in the fault injection step.
    start = time.monotonic()
    network.inject(kind)
    require(len((await api("remediation"))["jobs"])==jobs and
            not (await api("events?device_id="+kind))["items"], "Injection pre-created an answer")
    for n in (1,2):
        require(not await sample(f"loss-{n}", "unknown", 0), "Alarm too early")
    event = await sample("loss-3","critical",1)
    detect_s = round(time.monotonic()-start, 2)
    require(event["type"]=="ping_unreachable" and event["alarm_state"]=="confirmed", "No real incident")
    event_id = event["event_id"]
    await api(f"events/{event_id}/acknowledge", {})
    again = await sample("after-ack","critical",1)
    require(again["event_id"]==event_id and again["acknowledged_at"], "Acknowledgement closed the alert")
    require(len((await api("remediation"))["jobs"])==jobs, "Unexpected auto repair")

    # The operator selects the fixed adapter for the observed test endpoint.
    plan = await api("remediation/preview", {"kind":event["device_id"]})
    require(plan["state"]=="preview" and plan["diagnosis"]["ping_ok"] is False, "Missing diagnosis")
    url = "remediation/"+plan["id"]+"/confirm"
    await api(url, {"approved":True}, authorize=False, status=401)
    require(not network.observe(kind)["healthy"], "Unauthorized repair")
    begin = time.monotonic()
    done = await api(url, {"approved":True})
    repair_s = round(time.monotonic()-begin,2)
    require(done["state"]=="succeeded" and done["verification"]["ping_ok"], "Repair failed")
    await api(url, {"approved":True}, status=409)
    require((await api(f"events/{event_id}"))["state"]=="active", "Repair report prematurely cleared event")
    recovered = await sample("after-repair","healthy",0)
    require(recovered["event_id"]==event_id and recovered["state"]=="recovered", "Missing recovery")
    clear_s = round(time.monotonic()-begin,2)
    await sample("steady","healthy",0)
    evidence = await api(f"events/{event_id}/evidence")
    require([i["sample_id"] for i in reversed(evidence["items"])] ==
            [s["sample"] for s in steps[1:6]], "Evidence mismatch")
    timeline = [e["state"] for e in (await api("remediation/"+plan["id"]))["history"]]
    require(timeline==["detected","preview","applying","verifying","succeeded"], "Invalid audit")
    field = "admin" if kind=="lab_link" else "address"
    return dict(kind=kind, event=event_id, job=plan["id"][:8], timeline=timeline, steps=steps,
                before=plan["before"][field], after=done["after"][field], evidence=evidence["total"],
                detect_s=detect_s, repair_s=repair_s, clear_s=clear_s, unauthorized=401, duplicate=409)


async def isolated():
    links = json.loads(subprocess.check_output(["/usr/sbin/ip", "-j", "link"], timeout=3))
    require([r["ifname"] for r in links] == ["lo"], "Outer namespace must be empty")
    from app.core.config import Settings
    from app.main import create_app
    token = secrets.token_hex(32)
    os.environ["NMS_API_TOKEN"] = token
    with tempfile.TemporaryDirectory(prefix="nms-veth-") as folder:
        path = Path(folder)/"drill.sqlite3"
        app = create_app(Settings(db_path=path, remediation_lab=True))
        api = client(app,token)
        async with app.router.lifespan_context(app):
            with app.state.database.connect() as db:
                db.executemany("""INSERT INTO devices(device_id,address,label,role,identity_status,data_source)
                    VALUES (?,?,'private peer','test-host','isolated','live')""", PEERS.items())
            center = app.state.center
            require(center.lab and not center.auto and not app.state.collector.settings.enable_live, "Unsafe settings")
            center.network.start()
            report = dict(version=(await api("health"))["version"], environment="isolated-linux-netns",
                          source="real-icmp", formal_database=False, scenarios=[])
            for kind in PEERS:
                report["scenarios"].append(await drill(app,api,path,kind))
            report["active_after"] = (await api("overview"))["counts"]["confirmed_alarms"]
        require(not center.network.available, "Worker remains")
    require(not path.parent.exists(), "Temporary store remains")
    report["cleaned"] = True
    return report


def main():
    require(sys.platform=="linux" and len(sys.argv)==1, "Run without arguments on Linux")
    root = Path.cwd()
    require((root/"app/modules/remediation.py").is_file(), "Run from the project directory")
    script = Path(__file__).read_text() if __file__ != "<stdin>" else None
    require(script is not None, "Use the local module entry point")
    process = subprocess.run(["/usr/bin/unshare","--user","--map-root-user","--net","--",
                              sys.executable,"-I","-B","-",namespace("user"),namespace("net")],
                             input=script, text=True, env=CLEAN, timeout=105)
    require(process.returncode==0, "Private network unavailable or drill incomplete")


if __name__ == "__main__":
    if __file__ == "<stdin>":
        require(len(sys.argv)==3 and namespace("user")!=sys.argv[1] and namespace("net")!=sys.argv[2],
                "Missing namespace boundary")
        sys.path[:0] = [str(Path.cwd()/p) for p in ("vendor","data/vendor",".") if (Path.cwd()/p).is_dir()]
        print(json.dumps(asyncio.run(isolated()), indent=2))
    else:
        main()
