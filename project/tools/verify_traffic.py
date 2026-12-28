"""Recompute one interface window from saved JSON API responses and the CSV export.

Pass the downloaded evidence ZIP directly, or store traffic, metrics and
counter-samples (optional .json suffix) plus export.csv in one directory.
Use untruncated pages, including the predecessor counter and
the first reading after the window if a right-boundary exclusion is reported.
Checks internal consistency only. Does not establish provenance or subnet ownership.
"""
import argparse
import csv
from datetime import datetime
from io import StringIO
from itertools import islice
import json
from math import isclose
from pathlib import Path
import stat
from zipfile import BadZipFile, ZIP_DEFLATED, ZIP_STORED, ZipFile
import zlib


MEMBERS = {"traffic.json", "counter-samples.json", "metrics.json", "export.csv"}
MAX_BYTES = 16 * 1024 * 1024


def check(condition, message):
    if not condition:
        raise ValueError(message)


def files(path):
    if path.is_dir():
        items = {}
        for name in MEMBERS:
            plain = path / name.removesuffix(".json")
            items[name] = (plain if plain.exists() else path / name).read_text(encoding="utf-8-sig")
        return items
    check(path.is_file() and path.stat().st_size <= MAX_BYTES + 1024 * 1024, "ZIP 文件无效或过大")
    try:
        with ZipFile(path) as archive:
            entries = archive.infolist()
            check(len(entries) == len(MEMBERS) and {e.orig_filename for e in entries} == MEMBERS,
                  "ZIP 文件缺失、重复或包含额外成员")
            check(sum(e.file_size for e in entries) <= MAX_BYTES, "ZIP 解压后超过 16 MiB")
            items = {}
            for e in entries:
                check(e.compress_type in (ZIP_STORED, ZIP_DEFLATED) and not e.flag_bits & 1
                      and stat.S_IFMT(e.external_attr >> 16) in (0, stat.S_IFREG), "不支持此 ZIP 成员")
                # Read each member in memory with a hard ceiling, never extract it.
                with archive.open(e) as stream:
                    raw = stream.read(e.file_size + 1)
                check(len(raw) == e.file_size, "ZIP 成员长度异常")
                items[e.filename] = raw.decode("utf-8-sig")
            return items
    except (BadZipFile, EOFError, RuntimeError, zlib.error) as exc:
        raise ValueError("ZIP 文件损坏或格式不支持") from exc


def read(contents, name):
    data = json.loads(contents[name + ".json"])
    check(data["status"] == "ok", f"{name}: API 请求失败")
    body = data["data"]
    if name == "traffic":
        check(data["data_source"] == body["data_source"] in ("sample", "live"), "需使用单一来源")
        return body
    rows = body["items"]
    check(body["offset"] == 0 and len(rows) == body["total"], f"{name}: 分页不完整")
    check(all(r["data_source"] == data["data_source"] for r in rows), f"{name}: 来源不一致")
    return sorted(rows, key=lambda r: r["sampled_at"])


def instant(text):
    check(len(text) == 20, "时间应精确到 UTC 秒")
    return datetime.strptime(text, "%Y-%m-%dT%H:%M:%SZ")


def uint(value):
    check(type(value) in (str, int) and str(value).isascii() and str(value).isdecimal()
          and len(str(value)) <= 20 and int(value) < 2**64, "无效的无符号计数")
    return int(value)


def invalid_reason(a, b, seconds):
    def usable(r):
        return (r and r["query_status"] == "ok" and r["invalid_reason"] is None
                and r["in_octets"] is not None and r["out_octets"] is not None)

    if not usable(b):
        return "query_failed"
    if not usable(a):
        return "first_or_previous_invalid_sample"
    if seconds > 60:
        return "sample_gap"
    for field, reason in (("sys_uptime_ticks", "agent_restarted"), ("discontinuity_ticks", "counter_discontinuity")):
        x, y = a.get(field), b.get(field)
        if x is None or y is None:
            continue
        before, after = uint(x), uint(y)
        if (after < before if field == "sys_uptime_ticks" else after != before):
            return reason
    if any(uint(a[k]) > uint(b[k]) for k in ("in_octets", "out_octets")):
        return "counter_reset_or_wrap"


def verify(root):
    contents = files(Path(root))
    report = read(contents, "traffic")
    raw, metrics = read(contents, "counter-samples"), read(contents, "metrics")
    scope = {k: report[k] for k in ("interface_id", "data_source", "from", "to")}
    start, end = instant(report["from"]), instant(report["to"])
    window = (end - start).total_seconds()
    modern = "covered_s" in report
    check(window > 0 and report["observation_point"] == report["interface_id"], "接口或时间窗无效")
    for rows, key in ((raw, "sample_id"), (metrics, "metric_id")):
        ids = [row[key] for row in rows]
        check(all(type(i) is int and i > 0 for i in ids) and len(set(ids)) == len(ids), f"{key} 无效或重复")
        check(all(row["interface_id"] == scope["interface_id"] and row["data_source"] == scope["data_source"]
                  for row in rows), f"{key} 接口或来源不符")
        check(len({r["sampled_at"] for r in rows}) == len(rows), f"{key} 同一时刻存在多条记录")

    def overlaps(begin, finish):
        # Releases up to 0.13.0 did not report a reading after the end boundary.
        when = instant(finish)
        return start < when <= end or (modern and when > end and begin and instant(begin) < end)

    pairs = {b["sampled_at"]: (a, b) for a, b in zip([None] + raw, raw)
             if overlaps(a and a["sampled_at"], b["sampled_at"])}
    relevant = [m for m in metrics if overlaps(m["interval_start"], m["sampled_at"])]
    check(list(pairs) == [m["sampled_at"] for m in relevant], "指标与计数器未配对，请检查下载时段")
    included, excluded = [], []
    for m in relevant:
        a, b = pairs[m["sampled_at"]]
        ids = [r["sample_id"] for r in (a, b) if r]
        label = f"指标 {m['metric_id']}"
        check(m["source_sample_ids"] == ids and all(type(i) is int for i in m["source_sample_ids"])
              and m["interval_start"] == (a and a["sampled_at"]),
              label + " 的相邻原始计数缺失或编号不符")
        seconds = (instant(b["sampled_at"]) - instant(a["sampled_at"])).total_seconds() if a else 0
        reason = invalid_reason(a, b, seconds)
        check(m["valid"] is (reason is None) and m["invalid_reason"] == reason, label + " 有效性不符")
        interval = dict(metric_id=m["metric_id"], source_sample_ids=ids, seconds=seconds,
                        start=m["interval_start"], end=m["sampled_at"])
        for d in ("in", "out"):
            delta, rate = m[d+"_delta_bytes"], m[d+"_rate_bps"]
            if reason:
                check(delta is None and rate is None, label + " 无效区间仍有数值")
                continue
            count = uint(b[d+"_octets"]) - uint(a[d+"_octets"])
            bps = count * 8 / seconds
            check(uint(delta) == count and type(rate) in (int, float) and isclose(rate, bps, rel_tol=1e-12),
                  label + " 的 " + d + " 字节或速率不符")
            interval[d+"_bytes"], interval[d+"_bps"] = str(count), bps
        if reason or instant(a["sampled_at"]) < start or instant(b["sampled_at"]) > end:
            excluded.append(dict(metric_id=m["metric_id"], reason=reason or "crosses_window_boundary"))
        else:
            included.append(interval)

    covered = sum((i["seconds"] for i in included), 0.0)
    quality = dict(coverage_pct=round(100 * covered / window, 2), complete=covered == window and not excluded)
    times = dict(covered_s=covered, uncovered_s=window-covered)
    evidence = dict(metric_sample_ids=[i["metric_id"] for i in included], invalid_intervals=excluded,
                    source_sample_ids=list(dict.fromkeys(k for i in included for k in i["source_sample_ids"])))
    directions = {"both": ("in", "out"), "in": ("in",), "out": ("out",)}[report["direction"]]
    totals = {d+"_bytes": str(sum(int(i[d+"_bytes"]) for i in included)) if included and d in directions
              else None for d in ("in", "out")}
    averages = {d+"_avg_bps": int(totals[d+"_bytes"]) * 8 / covered if covered and d in directions
                else None for d in ("in", "out")}
    expected = {**quality, **evidence, **totals}
    if modern:
        expected.update(times, **averages)
    for key, value in expected.items():
        check(report[key] == value, "traffic." + key + " 不符，请检查文件和采样边界")

    with StringIO(contents["export.csv"], newline="") as stream:
        reader = csv.DictReader(stream, strict=True)
        rows = list(islice(reader, 3))  # At most two directions and one unexpected row.
        check(reader.fieldnames and len(set(reader.fieldnames)) == len(reader.fieldnames), "CSV 表头为空或列重复")
    check(len(rows) == len(directions) and {row["direction"] for row in rows} == set(directions), "CSV 方向不符")
    meta = report["attribution"]
    fields = dict(**scope, **quality, device_id=meta["device_id"], networks=";".join(meta["networks"]),
                  mapping_status=meta["mapping_status"], exact_host_pair=False)
    check(meta["exact_host_pair"] is False, "接口不能认定主机对")
    if modern:
        fields.update(times, valid_intervals=len(included), invalid_intervals=len(excluded))
    for row in rows:
        fields["bytes"] = totals[row["direction"]+"_bytes"] or ""
        if modern:
            fields["avg_bps"] = averages[row["direction"]+"_avg_bps"] if covered else ""
        check(set(row) == set(fields) | {"direction"}, "CSV 表头与报告版本不符")
        for key, value in fields.items():
            check(row[key] == str(value), "CSV " + key + " 不符")
    state = "complete" if quality["complete"] else "partial" if included else "no_data"
    return dict(ok=True, scope=scope, direction=report["direction"], state=state, **totals, **times, **quality, **averages,
                intervals=included, excluded=excluded)


def main(argv=None):
    parser = argparse.ArgumentParser(description="离线核对单接口的 traffic、metrics、counter-samples 与 export.csv")
    parser.add_argument("path", type=Path, help="接口流量证据 ZIP 或四个原始文件所在目录")
    parser.add_argument("--require-complete", action="store_true", help="覆盖不完整时也返回非零退出码")
    args = parser.parse_args(argv)
    try:
        result = verify(args.path)
        if args.require_complete and not result["complete"]:
            result.update(ok=False, error="数据核对一致，但有效采样未覆盖完整窗口")
    except (OSError, ValueError, KeyError, TypeError, AttributeError, OverflowError, RecursionError, csv.Error) as exc:
        result = dict(ok=False, error=str(exc))
    print(json.dumps(result, ensure_ascii=False, indent=2))
    return int(not result["ok"])


if __name__ == "__main__":
    raise SystemExit(main())
