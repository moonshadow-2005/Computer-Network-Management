"""Bounded, in-memory exports for independent traffic reconciliation."""
from __future__ import annotations

import csv
import io
import zipfile

from app.core.db import decode

MAX_INTERVALS = 4096


class ExportLimit(Exception):
    pass


def csv_bytes(report):
    file = io.StringIO()
    writer = csv.writer(file)
    attribution = report["attribution"]
    writer.writerow(["interface_id", "from", "to", "direction", "bytes", "coverage_pct", "complete", "data_source",
                     "device_id", "networks", "mapping_status", "exact_host_pair",
                     "covered_s", "uncovered_s", "valid_intervals", "invalid_intervals", "avg_bps"])
    direction = report["direction"]
    for selected in (("in", "out") if direction == "both" else (direction,)):
        writer.writerow([report["interface_id"], report["from"], report["to"], selected, report[f"{selected}_bytes"],
                         report["coverage_pct"], report["complete"], report["data_source"],
                         attribution["device_id"], ";".join(attribution["networks"]),
                         attribution["mapping_status"], attribution["exact_host_pair"],
                         report["covered_s"], report["uncovered_s"],
                         len(report["metric_sample_ids"]), len(report["invalid_intervals"]),
                         report[f"{selected}_avg_bps"]])
    return file.getvalue().encode("utf-8-sig")


def sample_pages(db, interface, start, end):
    """Read complete pages from the same snapshot, including boundary evidence."""
    metrics = [dict(r) for r in db.execute("""
        SELECT * FROM metric_samples WHERE interface_id=? AND sampled_at>? AND sampled_at<=?
        ORDER BY sampled_at,metric_id LIMIT ?""", (interface, start, end, MAX_INTERVALS+1))]
    after = db.execute("""SELECT * FROM metric_samples WHERE interface_id=? AND sampled_at>?
                          ORDER BY sampled_at,metric_id LIMIT 1""", (interface, end)).fetchone()
    if after and after["interval_start"] and after["interval_start"] < end:
        metrics.append(dict(after))
    if len(metrics) > MAX_INTERVALS:
        raise ExportLimit
    for row in metrics:
        row["source_sample_ids"] = decode(row["source_sample_ids"], [])
        row["valid"] = row["valid"] == 1
    before = db.execute("""SELECT * FROM counter_samples WHERE interface_id=? AND sampled_at<=?
                           ORDER BY sampled_at DESC,sample_id DESC LIMIT 1""", (interface, start)).fetchone()
    counters = [dict(before)] if before and metrics else []
    last = max(end, metrics[-1]["sampled_at"]) if metrics else end
    counters.extend(dict(r) for r in db.execute("""
        SELECT * FROM counter_samples WHERE interface_id=? AND sampled_at>? AND sampled_at<=?
        ORDER BY sampled_at,sample_id LIMIT ?""", (interface, start, last, MAX_INTERVALS+2)))
    if len(counters) > MAX_INTERVALS+1:
        raise ExportLimit
    return {"metrics": metrics, "counter-samples": counters}


def bundle(report, pages, reply):
    """Use the normal API envelopes and CSV formatter without further DB reads."""
    source = report["data_source"]
    if source not in ("live", "sample") or any(
            r["data_source"] != source for page in pages.values() for r in page):
        raise ValueError("仅支持同一来源的实网或样例记录。")
    files = {"traffic.json": reply(report, data_source=source).body, "export.csv": csv_bytes(report)}
    for name, items in pages.items():
        page = dict(items=items, total=len(items), limit=len(items), offset=0)
        files[name+".json"] = reply(page, data_source=source).body
    if sum(map(len, files.values())) > 16 * 1024 * 1024:
        raise ExportLimit
    out = io.BytesIO()
    with zipfile.ZipFile(out, "w", compression=zipfile.ZIP_DEFLATED, compresslevel=3) as archive:
        for name, value in files.items():
            archive.writestr(name, value)
    return out.getvalue()
