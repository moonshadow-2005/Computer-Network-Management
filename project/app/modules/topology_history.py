"""Rebuild topology and a time-ordered evidence track within the analysis read transaction."""
from __future__ import annotations

from datetime import datetime, timezone
from functools import lru_cache

from app.core.db import decode
from app.core.network_inventory import INVENTORY_AT, NODES
from app.modules.incidents import analyze, memberships, signal_name
from app.modules.iperf_drill import KEY as DRILL_KEY


def _stamp(seconds):
    return datetime.fromtimestamp(seconds, timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _epoch(at):
    return int(datetime.fromisoformat(at.replace("Z", "+00:00")).timestamp())


def _tables(db):
    return {r[0] for r in db.execute("SELECT name FROM sqlite_master WHERE type='table'")}


def _markers(db, data, tables):
    start, end = data["start"], data["end"]
    markers = []
    risk_count = 0

    def add(at, kind, device=None, number=None, status=None):
        if at and start <= at < end:
            markers.append(dict(at=at, slot=(_epoch(at) - data["origin"]) // data["step"],
                                kind=kind, device=device, number=number, status=status))

    for e in data["events"]:
        device, number = e["device_id"], e["event_id"]
        if data["source"] == "live" and "reachability_marks" in tables:
            mark = db.execute("SELECT first_failure,confirmed_at FROM reachability_marks WHERE event_id=?",
                              (number,)).fetchone()
            if mark:
                add(mark[0], "loss", device, number)
                add(mark[1], "confirmed", device, number)
        for name, kind in (("first_seen", "event"), ("acknowledged_at", "ack"), ("recovered_at", "recovery")):
            add(e[name], kind, device, number, e["type"])
    for config in data["configs"]:
        for change in config["diffs"]:
            add(change["at"], "config", config["device"], change["after"])
    if data["source"] == "live":
        for number, device, rule, at, action in db.execute("""SELECT risk_id,device_id,rule_id,at,action
                FROM risk_events JOIN risks USING(risk_id)
                WHERE risks.data_source='live' AND at>=? AND at<?
                AND action IN ('created','acknowledged','resolved') ORDER BY at DESC LIMIT 301""", (start, end)):
            risk_count += 1
            signal = signal_name(rule)
            if signal:
                add(at, "risk_" + action, device, number, signal)
        if "reachability_gaps" in tables:
            for seq, at, seconds in db.execute("""SELECT seq,resumed_at,seconds FROM reachability_gaps
                    WHERE resumed_at>=? AND resumed_at<? ORDER BY resumed_at DESC LIMIT 101""", (start, end)):
                add(at, "gap", number=seq, status=seconds)
        if "remediation_log" in tables and "remediation_jobs" in tables:
            for r in db.execute("""SELECT l.seq,l.at,l.state FROM remediation_log l JOIN remediation_jobs j
                    ON j.id=l.job_id WHERE j.kind='collector' AND l.at>=? AND l.at<?
                    AND json_extract(j.doc,'$.lab')=0 ORDER BY l.seq DESC LIMIT 101""", (_epoch(start), _epoch(end))):
                add(_stamp(r[1]), "collector", "dev", r[0], r[2])
        drill = db.execute("SELECT value FROM metadata WHERE key=?", (DRILL_KEY,)).fetchone()
        if drill:
            for job in decode(drill[0], [])[:20]:
                for step in job["history"][:16]:
                    add(step["at"], "exercise", "host-2", status=step["state"])
    order = {"loss": 0, "event": 1, "confirmed": 2, "ack": 3, "recovery": 4}
    markers.sort(key=lambda m: (m["at"], order.get(m["kind"], 5)))
    return markers, risk_count > 300


def build_replay(db, data):
    """A frame ends strictly before its upper time bound. Never read the current topology."""
    sample = data["source"] == "sample"
    pings = {row["id"]: row["points"] for row in data["pings"]}
    devices = {r[0]: r[1] for r in db.execute("SELECT device_id,address FROM devices")}
    catalog = [n for n in NODES if n["device_id"] in pings and devices.get(n["device_id"]) == n["address"]]
    nodes = [dict(node=n["node_id"], device=n["device_id"], label=n["label"]) for n in catalog]
    if sample:
        nodes = [dict(node=k, device=k, label=name) for k, name in
                 (("sample-router", "路由"), ("sample-host-1", "A"), ("sample-host-2", "B")) if k in pings]

    @lru_cache(maxsize=128)
    def addresses(did, device):
        return [dict(r) for r in db.execute("""SELECT interface_id,address,mask FROM interface_addresses
            WHERE discovery_id=? AND device_id=? AND data_source='live' ORDER BY address_id LIMIT 64""",
                                          (did, device))]

    frames, layouts, indices = [], [], {}
    for i in range(data["slots"]):
        stop = min(_stamp(data["origin"] + (i + 1) * data["step"]), data["end"])
        links, missing, stamps = [], [], {}
        for spec in catalog:
            device, node = spec["device_id"], spec["node_id"]
            if node == "DEV" and stop > INVENTORY_AT:
                links.extend(memberships(spec, spec["addresses"], True))
                continue
            # Use the device/time index even on multi-million row archives.
            row = db.execute("""SELECT discovery_id,sampled_at,query_status FROM network_discoveries
                WHERE device_id=? AND sampled_at<? AND sampled_at>=? AND data_source='live'
                ORDER BY sampled_at DESC, discovery_id DESC LIMIT 1""",
                             (device, stop, _stamp(_epoch(stop) - 180))).fetchone()
            if not row or row[2] != "ok":
                missing.append(node)
                continue
            stamps[node] = row[1]
            links.extend(memberships(spec, addresses(row[0], device)))
        if sample:
            # Explicit teaching diagram, never paired with inventory or live events.
            links = [dict(node=n["node"], network="构造样例", reference=True,
                          interface="sample-router:1" if n["node"] == "sample-router" else None)
                     for n in nodes]
        key = tuple((link["node"], link["interface"], link["network"]) for link in links)
        if key not in indices:
            indices[key] = len(layouts)
            layouts.append(links)
        replying, lost = [], []
        for n in nodes:
            point = pings[n["device"]][i]
            if point["good"] and point["n"] == point["good"]:
                if point["loss"] == 100:
                    lost.append(n["node"])
                elif point["loss"] == 0:
                    replying.append(n["node"])
        # Long aggregates and incomplete maps cannot establish an incident boundary.
        diagnosis = None
        if lost and not sample and data["step"] <= 60 and not missing:
            diagnosis = analyze(lost, replying, links)
        frames.append(dict(layout=indices[key], missing=missing, observed=stamps, lost=lost,
                           diagnosis=diagnosis, stop=stop))
    marks, risk_limit = _markers(db, data, _tables(db))
    truncated = (risk_limit or data["truncated"] or any(c["truncated"] for c in data["configs"]) or len(marks) > 300
                 or any(sum(m["kind"] == kind for m in marks) > 100 for kind in ("gap", "collector")))
    return dict(nodes=nodes, frames=frames, layouts=layouts, markers=marks[:300], truncated=truncated)
