"""Reviewed course node identities from the 2026-11-17 read-only discovery.
Stable management IDs preserve existing measurements, events and test roles.
This catalog is historical identity evidence, never live health evidence.
"""
from __future__ import annotations

INVENTORY_AT = "2026-11-17T06:12:48Z"
INVENTORY_BASIS = "2026-11-17 完整 SNMP 地址表、回环地址与系统信息核对（非物理机证明）"
NODES = [{'node_id': 'R1',
  'device_id': 'r-0-1',
  'label': 'R1',
  'address': '192.168.0.1',
  'aliases': ['host-1'],
  'test_roles': ['host-1'],
  'loopback': '1.1.1.1',
  'addresses': [{'address': '192.168.0.1', 'mask': '255.255.255.0', 'if_index': 3},
                {'address': '192.168.1.1', 'mask': '255.255.255.252', 'if_index': 6},
                {'address': '192.168.1.9', 'mask': '255.255.255.252', 'if_index': 4}]},
 {'node_id': 'R2',
  'device_id': 'r-0-2',
  'label': 'R2',
  'address': '192.168.0.2',
  'aliases': [],
  'test_roles': [],
  'loopback': '2.2.2.2',
  'addresses': [{'address': '192.168.0.2', 'mask': '255.255.255.0', 'if_index': 3},
                {'address': '192.168.1.2', 'mask': '255.255.255.252', 'if_index': 6},
                {'address': '192.168.1.13', 'mask': '255.255.255.252', 'if_index': 4}]},
 {'node_id': 'R3',
  'device_id': 'r-1-5',
  'label': 'R3',
  'address': '192.168.1.5',
  'aliases': [],
  'test_roles': [],
  'loopback': '3.3.3.3',
  'addresses': [{'address': '192.168.1.5', 'mask': '255.255.255.252', 'if_index': 5},
                {'address': '192.168.1.10', 'mask': '255.255.255.252', 'if_index': 4}]},
 {'node_id': 'R4',
  'device_id': 'r-1-6',
  'label': 'R4',
  'address': '192.168.1.6',
  'aliases': [],
  'test_roles': [],
  'loopback': '4.4.4.4',
  'addresses': [{'address': '192.168.1.6', 'mask': '255.255.255.252', 'if_index': 5},
                {'address': '192.168.1.14', 'mask': '255.255.255.252', 'if_index': 4}]},
 {'node_id': 'R5',
  'device_id': 'r-0-5',
  'label': 'R5',
  'address': '192.168.0.5',
  'aliases': [],
  'test_roles': [],
  'loopback': '5.5.5.5',
  'addresses': [{'address': '192.168.0.5', 'mask': '255.255.255.0', 'if_index': 3},
                {'address': '192.168.2.6', 'mask': '255.255.255.252', 'if_index': 5},
                {'address': '192.168.2.10', 'mask': '255.255.255.252', 'if_index': 4}]},
 {'node_id': 'R6',
  'device_id': 'host-2',
  'label': 'R6',
  'address': '192.168.2.1',
  'aliases': [],
  'test_roles': ['host-2'],
  'loopback': '6.6.6.6',
  'addresses': [{'address': '192.168.2.1', 'mask': '255.255.255.252', 'if_index': 3},
                {'address': '192.168.2.5', 'mask': '255.255.255.252', 'if_index': 5}]},
 {'node_id': 'R7',
  'device_id': 'r-2-2',
  'label': 'R7',
  'address': '192.168.2.2',
  'aliases': [],
  'test_roles': [],
  'loopback': '7.7.7.7',
  'addresses': [{'address': '192.168.2.2', 'mask': '255.255.255.252', 'if_index': 3},
                {'address': '192.168.2.9', 'mask': '255.255.255.252', 'if_index': 4}]},
 {'node_id': 'R8',
  'device_id': 'r-0-8',
  'label': 'R8',
  'address': '192.168.0.8',
  'aliases': [],
  'test_roles': [],
  'loopback': '8.8.8.8',
  'addresses': [{'address': '192.168.0.8', 'mask': '255.255.255.0', 'if_index': 7},
                {'address': '192.168.3.3', 'mask': '255.255.255.248', 'if_index': 4}]},
 {'node_id': 'R9',
  'device_id': 'host-3',
  'label': 'R9',
  'address': '192.168.3.1',
  'aliases': [],
  'test_roles': ['host-3'],
  'loopback': '9.9.9.9',
  'addresses': [{'address': '192.168.3.1', 'mask': '255.255.255.248', 'if_index': 4},
                {'address': '192.168.3.9', 'mask': '255.255.255.252', 'if_index': 3}]},
 {'node_id': 'R10',
  'device_id': 'r-3-2',
  'label': 'R10',
  'address': '192.168.3.2',
  'aliases': [],
  'test_roles': [],
  'loopback': '10.10.10.10',
  'addresses': [{'address': '192.168.3.2', 'mask': '255.255.255.248', 'if_index': 4},
                {'address': '192.168.3.10', 'mask': '255.255.255.252', 'if_index': 3}]},
 {'node_id': 'DEV',
  'device_id': 'dev',
  'label': 'DEV',
  'address': '192.168.0.100',
  'aliases': [],
  'test_roles': [],
  'addresses': [{'address': '192.168.0.100', 'mask': '255.255.255.0', 'if_index': None}]}]


def registered_nodes(devices):
    by_id = {d["device_id"]: d for d in devices}
    result, used = [], set()
    for spec in NODES:
        primary = by_id.get(spec["device_id"])
        if not primary or primary["address"] != spec["address"]:
            continue
        members = [spec["device_id"]]
        for alias in spec["aliases"]:
            row = by_id.get(alias)
            if row and row["address"] in {a["address"] for a in spec["addresses"]}:
                members.append(alias)
        basis = ("课程 DEV 登记与 2026-11-17 管理地址核对（非 SNMP 身份核实）"
                 if spec["node_id"] == "DEV" else INVENTORY_BASIS)
        result.append({**spec, "member_ids": members, "identity_basis": basis})
        used.update(members)
    for row in devices:
        if row["device_id"] not in used:
            result.append({"node_id": row["device_id"], "device_id": row["device_id"],
                           "label": row["label"], "address": row["address"],
                           "member_ids": [row["device_id"]], "addresses": [], "test_roles": [],
                           "identity_basis": "未归并的登记对象"})
    return result


def router_capable(device):
    return device["role"] == "router-candidate" or any(
        n["node_id"] != "DEV" and n["device_id"] == device["device_id"]
        and n["address"] == device["address"] for n in NODES)
