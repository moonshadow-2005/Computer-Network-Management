"""Read-only correlation of reachability evidence on the course subnet graph."""
from __future__ import annotations

from collections import defaultdict
from datetime import datetime
from ipaddress import ip_network

from app.core.network_inventory import INVENTORY_AT, NODES
from app.modules.alarm_status import course_network, fresh


def memberships(spec, rows, reference=False):
    """Only course subnets. A registered identity may have multiple interfaces."""
    result = []
    for item in rows:
        try:
            network = ip_network(item["address"] + "/" + item["mask"], strict=False)
            if network.version != 4 or not course_network(network):
                continue
        except (KeyError, TypeError, ValueError):
            continue
        idx = item.get("if_index")
        iface = item.get("interface_id") or (f"{spec['device_id']}:{idx}" if idx else None)
        result.append(dict(node=spec["node_id"], network=str(network), interface=iface,
                           reference=reference))
    return result


def _reachable(graph, excluded=None):
    seen, todo = set(), ["DEV"]
    while todo:
        node = todo.pop()
        if node != excluded and node not in seen:
            seen.add(node)
            todo.extend(graph[node] - seen)
    return seen


def analyze(losses, responses, links, *, eligible=None, basis="single_site", down=None):
    """A cut is a structural clue only. Never count a subnet as a failed machine."""
    nets, adjacency = defaultdict(set), defaultdict(set)
    for link in links:
        nets[link["network"]].add(link["node"])
    for members in nets.values():
        for node in members:
            adjacency[node].update(members - {node})
    losses, responses = set(losses), set(responses)
    eligible = losses if eligible is None else losses.intersection(eligible)
    reachable = _reachable(adjacency)
    # Do not treat a broad loss of visibility as a collection of router faults.
    broad = len(losses - {"DEV"}) >= 2 and not (responses - {"DEV"})
    boundary = sorted(set().union(*(adjacency[n] for n in losses)) & responses)
    candidates, conflicts = [], []
    if basis != "different_paths" and not broad and "DEV" in responses:
        for node in sorted((eligible & reachable) - {"DEV"}):
            separated = reachable - _reachable(adjacency, node) - {node}
            impact = separated & eligible
            if not impact:
                continue
            if separated & responses:
                conflicts.append(dict(node=node, responding=sorted(separated & responses)))
                continue
            candidates.append(dict(node=node, affected=sorted(impact),
                                   responding=sorted(adjacency[node] & responses)))
    candidates.sort(key=lambda x: (-len(x["affected"]), x["node"]))
    ports = []
    for link in links:
        event = (down or {}).get(link["interface"])
        if event and not link["reference"] and link["node"] in responses:
            others = nets[link["network"]] - {link["node"]}
            # A shared LAN does not identify a particular failed branch.
            if len(others) == 1 and others <= losses:
                ports.append(dict(event=event, interface=link["interface"], peer=next(iter(others))))
    if basis == "different_paths":
        kind = "path_disagreement"
    elif "DEV" not in responses or broad:
        kind = "observer"
    elif ports:
        kind = "boundary_port"
    elif not eligible:
        kind = "observation"
    elif candidates:
        kind = "shared_path"
    elif conflicts:
        kind = "contradiction"
    elif len(losses) > 1:
        kind = "simultaneous"
    else:
        kind = "single"
    return dict(kind=kind, candidates=candidates, conflicts=conflicts, boundary=boundary,
                ports=ports, reference=any(x["reference"] and x["node"] != "DEV" for x in links),
                root_cause_confirmed=False)


SIGNALS = {"snmp_uptime_reset", "snmp_unreachable", "route_change",
           "sustained_latency", "sustained_jitter"}


def signal_name(rule):
    if rule.startswith("critical_service_closed_tcp_"):
        return "service_closed"
    if rule.startswith("ip_address_conflict_"):
        return "address_conflict"
    return rule if rule in SIGNALS else None


def enrich(groups, snapshot, nodes, events, risks):
    """Use fresh complete discoveries or explicitly label the fallback inventory."""
    links = []
    for spec in NODES:
        device = spec["device_id"]
        if snapshot.devices.get(device, {}).get("address") != spec["address"]:
            continue
        if snapshot.inventory_ok(device):
            links.extend(memberships(spec, snapshot.addresses.get(device, [])))
        elif snapshot.now >= datetime.fromisoformat(INVENTORY_AT.replace("Z", "+00:00")):
            links.extend(memberships(spec, spec["addresses"], True))
    responses = {k for k, v in nodes.items() if v["state"] == "reply"}
    by_id = {e["event_id"]: e for e in events}
    down = {e["interface_id"]: e["event_id"] for e in snapshot.confirmed
            if e["type"] == "interface_oper_down"}
    for group in groups:
        members = [by_id[i] for i in group["event_ids"]]
        confirmed = {e["node"] for e in members if e["alarm_state"] == "confirmed"}
        group["diagnosis"] = analyze(group["nodes"], responses, links, eligible=confirmed,
                                     basis=group["basis"], down=down)
        group["signals"] = []
        for risk in risks:
            node = snapshot.by_member.get(risk["device_id"], {}).get("node_id")
            kind = signal_name(risk["rule_id"])
            if (kind and node in group["nodes"] and fresh(risk, snapshot.now, "last_seen")
                    and risk["state"] in ("open", "acknowledged")):
                group["signals"].append(dict(node=node, kind=kind, number=risk["risk_id"],
                                             at=risk["last_seen"]))
        for event in members:
            # An interface read before the first loss and one after it are different evidence.
            node = snapshot.by_member.get(event["device_id"])
            if not node:
                continue
            seen = []
            for device in node["member_ids"]:
                inv = snapshot.discoveries.get(device)
                if fresh(inv, snapshot.now) and inv["query_status"] in ("ok", "partial"):
                    seen.append((inv["sampled_at"], "inventory"))
                if snapshot.replied(device):
                    seen.append((snapshot.pings[device][0]["sampled_at"], "ping"))
            seen.extend((row["sampled_at"], "interface") for row in snapshot.interfaces.values()
                        if row["device_id"] in node["member_ids"] and fresh(row, snapshot.now)
                        and row["query_status"] == "ok")
            if seen:
                at, channel = max(seen)
                event["online"] = dict(at=at, channel=channel,
                                       timing=("unknown" if not event["first_failure"] else
                                               "before" if at < event["first_failure"] else "since"))
