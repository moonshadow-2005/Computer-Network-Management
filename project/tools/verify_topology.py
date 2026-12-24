"""Compare the machine graph to the independently recorded course subnet table."""
from __future__ import annotations

import argparse
from collections import Counter, defaultdict
from datetime import datetime
import ipaddress
import json
from pathlib import Path
import re
import tempfile

from app.core.config import ROOT
from app.core.db import Database
from app.core.network_inventory import NODES
from app.modules.alarm_status import fresh
from app.modules.discovery import topology


REPORT = ROOT / "docs" / "主机发现与身份核对_2026-11-17.md"


def reference():
    """Read the original table, not the production graph's list of addresses."""
    table = REPORT.read_text(encoding="utf-8").split("## 接口子网关系", 1)[1].split("\n## ", 1)[0]
    members = {}
    for line in table.splitlines():
        if not line.startswith("| 192.168."):
            continue
        _, cidr, cells, _ = line.split("|")
        net = ipaddress.IPv4Network(cidr.strip())
        for cell in cells.strip().split("；"):
            node, addr = cell.split("：")
            if (not re.fullmatch(r"R(?:10|[1-9])|DEV", node)
                    or ipaddress.IPv4Address(addr) not in net or (node, str(net)) in members):
                raise ValueError(f"原始子网表条目异常 {cell}")
            members[node, str(net)] = addr
    if len(members) != 24 or len(set(members.values())) != 24:
        raise ValueError("未能从 2026-11-17 的子网表读出 24 个独立地址")
    return members


def check_graph(graph, *, historical=False):
    """Compare addresses, grouping, endpoints and provenance independently of health."""
    expected = reference()
    specs = {n["node_id"]: n for n in NODES}
    issues = []
    unverified = set()
    nodes = {n["node_id"]: n for n in graph["nodes"]}
    if (len(nodes) != len(graph["nodes"]) or set(nodes) != {key[0] for key in expected}
            or graph["registered_address_count"] != 12 or graph["machine_count"] != 11):
        issues.append("登记数或逻辑节点集合不一致")
    for name, spec in specs.items():
        node = nodes.get(name, {})
        if (node.get("device_id") != spec["device_id"] or node.get("address") != spec["address"]
                or sorted(node.get("member_ids", [])) != sorted([spec["device_id"], *spec["aliases"]])):
            issues.append(f"{name} 管理地址或别名不一致")

    subnets = defaultdict(list)
    for name, net in sorted(expected):
        subnets[net].append(name)
    buses = {f"subnet:{net}": group for net, group in subnets.items() if len(group) > 2}
    if (len(graph["buses"]) != len(buses)
            or {b["bus_id"]: sorted(b["members"]) for b in graph["buses"]} != buses):
        issues.append("多点子网的节点归属不一致")
    links = Counter()
    for net, group in subnets.items():
        if len(group) == 2:
            links[net, "shared_subnet", group[0], group[1]] += 1
        else:
            for name in group:
                links[net, "subnet_attachment", name, f"subnet:{net}"] += 1
    actual = Counter()
    addresses = Counter()
    at = datetime.fromisoformat(graph["generated_at"].replace("Z", "+00:00"))
    for edge in graph["edges"]:
        net, src, dst = edge["network"], edge["source"], edge["target"]
        actual[net, edge["kind"], src, dst] += 1
        ends = edge["endpoints"]
        names = [src, dst] if edge["kind"] == "shared_subnet" else [src]
        if (sorted(e["node_id"] for e in ends) != sorted(names)
                or edge.get("physical_link_confirmed") is not False):
            issues.append(f"{net} 端点与连线不符或错误认定物理直连")
        for end in ends:
            name, addr = end["node_id"], end["address"]
            addresses[name, net, addr] += 1
            spec = specs.get(name)
            if spec:
                index = next((a["if_index"] for a in spec["addresses"] if a["address"] == addr), None)
                if index is not None and end["interface_id"] != f"{spec['device_id']}:{index}":
                    issues.append(f"{name} {addr} 的接口索引与清单不一致")
            if str(ipaddress.IPv4Interface(f"{addr}/{end['mask']}").network) != net:
                issues.append(f"{name} {addr} 掩码与子网不一致")
            if historical:
                if end["data_source"] != "inventory" or edge["health"]["state"] != "unknown":
                    issues.append(f"{name} 历史清单被当成当前观测")
            else:
                inv = nodes.get(name, {}).get("health", {}).get("discovery")
                if (not fresh(end, at) or not fresh(inv, at) or inv["query_status"] != "ok"
                        or inv["device_id"] != nodes[name]["device_id"]
                        or end["sampled_at"] != inv["sampled_at"]):
                    unverified.add(name)
    for key in links - actual:
        issues.append("缺少连接 " + " ".join(key))
    for key in actual - links:
        issues.append("新增或重复连接 " + " ".join(key))
    wanted = Counter((name, net, addr) for (name, net), addr in expected.items())
    for key in wanted - addresses:
        issues.append("缺少地址 " + " ".join(key))
    for key in addresses - wanted:
        issues.append("新增或重复地址 " + " ".join(key))
    return dict(scope="历史清单与程序输出" if historical else "导出时的地址采样与历史清单",
                reference_date="2026-11-17", observed_at=None if historical else graph["generated_at"],
                nodes=len(nodes), addresses=addresses.total(), subnets=len({k[1] for k in addresses}),
                links=actual.total(), buses=len(graph["buses"]), issues=issues,
                insufficient_evidence=sorted(unverified), ok=not issues and not unverified)


def historical_graph():
    with tempfile.TemporaryDirectory() as tmp:
        db = Database(Path(tmp) / "baseline.sqlite3")
        db.initialize()
        return topology(db)["machine_graph"]


def main():
    parser = argparse.ArgumentParser(description="逐项核对课程逻辑拓扑，不检查物理直连")
    parser.add_argument("--export", type=Path, help="nmsctl topology 或 /api/v1/topology 的 JSON")
    args = parser.parse_args()
    if args.export:
        try:
            payload = json.loads(args.export.read_text(encoding="utf-8-sig"))
            result = check_graph(payload["data"]["machine_graph"])
        except (OSError, KeyError, ValueError, TypeError, AttributeError) as exc:
            parser.error(f"无法核对拓扑，请检查导出文件及字段格式（{exc}）")
    else:
        result = check_graph(historical_graph(), historical=True)
    print(json.dumps(result, ensure_ascii=False, indent=2))
    return 0 if result["ok"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
