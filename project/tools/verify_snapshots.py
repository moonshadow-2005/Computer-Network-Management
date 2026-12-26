"""Compare one completed collector run with the last stored snapshots, offline."""
from __future__ import annotations

import argparse
from datetime import datetime
import json
from pathlib import Path

from app.modules.fault_config import compare_snapshot_content, snapshot_content


def _instant(value):
    if not isinstance(value, str):
        raise ValueError("缺少采集时间")
    stamp = datetime.fromisoformat(value.replace("Z", "+00:00"))
    if stamp.tzinfo is None:
        raise ValueError("采集时间缺少时区")
    return stamp


def compare_router(run, detail, discoveries, interfaces, routes, addresses, snapshots):
    """Refuse partial pages and mixed collection rounds before calculating a diff."""
    if (run["state"] != "succeeded" or run["data_source"] != "live"
            or detail["status"] != "ok" or detail.get("problems")):
        raise ValueError("采集轮次或设备任务不完整")
    device = detail["device_id"]
    discovery = detail["network_discovery"]
    rows = [item for item in discoveries if item["device_id"] == device]
    if (len(rows) != 1 or rows[0]["discovery_id"] != discovery["discovery_id"]
            or rows[0]["query_status"] != "ok" or discovery["query_status"] != "ok"
            or rows[0]["data_source"] != "live"):
        raise ValueError(f"{device} 地址发现与指定轮次不符")
    at = rows[0]["sampled_at"]
    started = _instant(run["started_at"])
    if not started <= _instant(at) <= _instant(run["finished_at"]):
        raise ValueError(f"{device} 观测时刻超出采集轮次")
    groups = [[x for x in table if x["device_id"] == device]
              for table in (interfaces, routes, addresses)]
    sizes = [detail["interfaces"], detail["routes"], discovery["address_count"]]
    if not all(sizes) or [len(group) for group in groups] != sizes:
        raise ValueError(f"{device} 接口、路由或地址条数不完整")
    if any(x["sampled_at"] != at or x["data_source"] != "live" for group in groups for x in group):
        raise ValueError(f"{device} 同一设备混入其他时间或来源的记录")
    if (any(x["query_status"] != "ok" for x in groups[0])
            or any(x["discovery_id"] != discovery["discovery_id"] for x in groups[2])):
        raise ValueError(f"{device} 接口状态或地址来源不完整")
    current = snapshot_content(*groups)
    if [len(current[k]) for k in ("interfaces", "routes", "addresses")] != sizes:
        raise ValueError(f"{device} 记录标识重复")
    # The collector can save a changed configuration during this very run.
    # Only a snapshot predating the run is independent evidence.
    candidates = []
    for snapshot in snapshots:
        if snapshot["device_id"] != device or snapshot["data_source"] != "live":
            continue
        stamp = _instant(snapshot["sampled_at"])
        if stamp < started:
            candidates.append((stamp, snapshot))
    if not candidates:
        raise ValueError(f"{device} 缺少本轮开始前的历史实测快照")
    _, prior = max(candidates, key=lambda item: (item[0], item[1]["snapshot_id"]))
    diff = compare_snapshot_content(prior["content"], current)
    return dict(device_id=device, snapshot_id=prior["snapshot_id"], sampled_at=at,
                discovery_id=discovery["discovery_id"], counts=sizes,
                changes=len(diff["changes"]), incomplete_sections=diff["incomplete_sections"])


def review(folder):
    def read(name):
        packet = json.loads((folder / f"{name}.json").read_text(encoding="utf-8-sig"))
        page = packet["data"]
        if len(page["items"]) != page["total"]:
            raise ValueError(f"{name} 导出未包含全部记录")
        return page["items"]

    # The run export is intentionally restricted to the selected round.
    run, = json.loads((folder / "stable-run.json").read_text(encoding="utf-8-sig"))["data"]["items"]
    tables = [read("stable-" + name) for name in
              ("network-discoveries", "interfaces", "routes", "interface-addresses")]
    snapshots = read("snapshot-content")
    details = [d for d in run["details"] if d.get("network_discovery")]
    if not details or {d["device_id"] for d in details} != {
            s["device_id"] for s in snapshots if s["data_source"] == "live"}:
        raise ValueError("本轮路由采集对象与已有实测快照的设备集合不一致")
    return {"run_id": run["run_id"], "routers": [
        compare_router(run, detail, *tables, snapshots) for detail in details
    ]}


def main():
    parser = argparse.ArgumentParser(description="用同一轮只读导出核对本轮开始前的最近实测快照")
    parser.add_argument("folder", type=Path, help="存放本地验收 JSON 的目录")
    try:
        result = review(parser.parse_args().folder)
    except (OSError, ValueError, TypeError, KeyError) as exc:
        parser.error(str(exc))
    print(json.dumps(result, ensure_ascii=False, indent=2))
    return int(any(r["changes"] or r["incomplete_sections"] for r in result["routers"]))


if __name__ == "__main__":
    raise SystemExit(main())
