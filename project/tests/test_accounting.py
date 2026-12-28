"""Directional accounting against isolated synthetic SQLite snapshots and local exports."""
import asyncio
import json
import sqlite3

import pytest
from httpx import ASGITransport, AsyncClient

from app.core.config import Settings
from app.core.db import Database
from app.demo import load_demo
from app.main import create_app
from app.modules.accounting import Accounting
from app.modules.analytics import epoch, stamp
from app.modules.discovery import store_inventory
from app.modules.perf_accounting import pair_traffic_report, traffic_report

START = "2026-10-13T09:00:00Z"
END = "2026-10-13T09:01:00Z"
CSV = "start,end,src,dst,bytes,flow_id\n"
L, R = "r-0-1:6", "r-0-2:6"


def at(seconds):
    return stamp(epoch(START) + seconds)


@pytest.fixture
def database(tmp_path):
    db = Database(tmp_path / "accounting.sqlite3")
    db.initialize()
    with db.connect() as conn:
        for iface in (L, R, "r-0-5:6", "host-1:6"):
            conn.execute("""INSERT INTO interfaces(interface_id,device_id,if_index,query_status,data_source)
                            VALUES (?,?,6,'ok','live')""", (iface, iface.split(":")[0]))
    return db


def inventory(db, iface, address, second=0, *, status="ok", extra=False, source="live", shared=False):
    row = dict(interface_id=iface, if_index=6, address="192.168.1." + str(address),
               network="192.168.1.0/30", mask="255.255.255.252")
    if shared:
        row.update(network="192.168.1.0/24", mask="255.255.255.0")
    rows = [row, dict(row, address="192.168.1.9", network="192.168.1.8/30")] if extra else [row]
    store_inventory(db, iface.split(":")[0], at(second), rows, status=status, data_source=source)


def metric(db, iface, begin, end, tx, rx=0, *, source="live", valid=True):
    with db.connect() as conn:
        conn.execute("""INSERT INTO metric_samples(interface_id, interval_start, sampled_at, in_delta_bytes,
                        out_delta_bytes, valid, source_sample_ids, data_source) VALUES (?,?,?,?,?,?,'[]',?)""",
                     (iface, at(begin), at(end), str(rx), str(tx), int(valid), source))


def test_link_directions_use_only_sender_and_keep_missing_distinct_from_zero(database):
    inventory(database, L, 1, -30)
    inventory(database, R, 2)
    metric(database, L, -10, 1, 200)  # crosses start
    metric(database, L, 1, 11, 2**64 - 1, 37)
    metric(database, L, 11, 31, 2**53 + 1, 0)
    metric(database, L, 31, 60, 3, 1)
    metric(database, L, 60, 70, 999)
    metric(database, R, 0, 60, 0, 12, valid=False)
    metric(database, R, 0, 60, 0, 12, source="sample")
    report = Accounting(database).read(START, END, "live", "links")
    forward, reverse = sorted(report["items"], key=lambda row: row["src"])
    assert not report["network_total_available"]
    assert forward["src"] == "R1" and forward["dst"] == "R2"
    assert forward["bytes"] == str(2**64 + 2**53 + 3)
    assert forward["peer_bytes"] is None and forward["peer_covered"] == 0
    assert forward["mapped"] == 60 and forward["covered"] == 59 and forward["samples"] == 3
    assert forward["coverage_pct"] == 98.33
    assert reverse["bytes"] is None and reverse["peer_bytes"] == "38"
    metric(database, R, 0, 60, 0, 117)
    first, second = sorted(Accounting(database).read(START, END, "live", "links")["items"],
                           key=lambda r: r["src"])
    assert first["peer_bytes"] == "117" and first["bytes"] == forward["bytes"]
    assert second["bytes"] == "0" and second["coverage_pct"] == 100


@pytest.mark.parametrize("reason", [
    "same_node", "same_ip", "third_port", "broadcast", "multi_address", "foreign_index",
    "other_source", "different_port_source", "partial", "stale", "future",
])
def test_unreliable_assignment_never_creates_a_link(database, reason):
    inventory(database, L, 1, extra=reason == "multi_address")
    inventory(database, "host-1:6" if reason == "same_node" else R,
              {"same_ip": 1, "broadcast": 3}.get(reason, 2), {"stale": -300, "future": 60}.get(reason, 0),
              source="sample" if reason == "other_source" else "live",
              status="partial" if reason == "partial" else "ok")
    if reason == "third_port":
        inventory(database, "r-0-5:6", 1)
    with database.connect() as db:
        if reason == "foreign_index":
            db.execute("UPDATE interface_addresses SET if_index=3 WHERE interface_id=?", (R,))
        if reason == "different_port_source":
            db.execute("UPDATE interfaces SET data_source='sample' WHERE interface_id=?", (R,))
    metric(database, L, 0, 60, 10)
    assert not Accounting(database).read(START, END, "live", "links")["items"]


@pytest.mark.parametrize("claim", [{"extra": True}, {"status": "partial"}, {"shared": True}])
def test_conflicting_address_cannot_hide_behind_an_ineligible_port(database, claim):
    inventory(database, L, 1)
    inventory(database, R, 2)
    # A third interface also claims 192.168.1.2 for the middle 30 seconds.
    # Its own counters cannot be attributed, but the address still conflicts.
    inventory(database, "r-0-5:6", 2, 15, **claim)
    inventory(database, "r-0-5:6", 5, 45, shared=True)
    for begin, end, amount in ((0, 14, 10), (14, 16, 111), (16, 45, 222), (45, 60, 33)):
        metric(database, L, begin, end, amount)
    report = Accounting(database).read(START, END, "live", "links")
    row = next(r for r in report["items"] if r["src"] == "R1")
    assert (row["bytes"], row["covered"], row["mapped"]) == ("43", 29, 30)


def test_duplicate_address_expires_and_other_sources_do_not_block_a_link(database):
    inventory(database, L, 1)
    inventory(database, R, 2)
    inventory(database, "r-0-5:6", 2, -280, extra=True)  # expires at t=20
    inventory(database, "host-1:6", 2, 30, source="sample")
    metric(database, L, 0, 20, 111)
    metric(database, L, 20, 60, 22)
    report = Accounting(database).read(START, END, "live", "links")
    row = next(r for r in report["items"] if r["src"] == "R1")
    assert (row["bytes"], row["covered"], row["mapped"]) == ("22", 40, 40)


@pytest.mark.parametrize("conflict", [False, True])
def test_sample_inventory_cannot_close_a_live_mapping_or_clear_a_live_conflict(database, conflict):
    inventory(database, L, 1)
    inventory(database, R, 2)
    if conflict:
        inventory(database, "r-0-5:6", 2, status="partial")
    # A sample round on the same device ID must not end a live interval.
    inventory(database, "r-0-5:6" if conflict else R, 5, 20, source="sample", shared=True)
    metric(database, L, 20, 60, 42)
    report = Accounting(database).read(START, END, "live", "links")
    if conflict:
        assert report["items"] == []
    else:
        row = next(r for r in report["items"] if r["src"] == "R1")
        assert (row["bytes"], row["covered"], row["mapped"]) == ("42", 40, 60)


def test_coverage_only_while_both_mappings_hold(database):
    inventory(database, L, 1, -120, shared=True)
    inventory(database, L, 1, -30)
    inventory(database, R, 2, -280)  # expires at t=20
    inventory(database, R, 2, 25)
    inventory(database, L, 1, 40, status="unavailable")
    inventory(database, L, 1, 45)
    inventory(database, L, 1, 48)  # unchanged membership must not split an interval
    for begin, end, amount in ((0, 20, 101), (20, 26, 999), (26, 36, 102), (36, 45, 999), (45, 60, 103)):
        metric(database, L, begin, end, amount)
    report = Accounting(database).read(START, END, "live", "links")
    item = next(row for row in report["items"] if row["src"] == "R1")
    assert item["mapped"] == 50 and item["covered"] == 45 and item["coverage_pct"] == 75
    assert item["bytes"] == "306" and item["samples"] == 3
    assert not report["shared_networks"]
    inventory(database, R, 2, 45, shared=True)
    assert Accounting(database).read(START, END, "live", "links")["shared_networks"] == ["192.168.1.0/24"]


def test_reassigned_endpoints_exclude_crossing_interval(database):
    inventory(database, L, 1)
    inventory(database, R, 2)
    inventory(database, L, 2, 30)
    inventory(database, R, 1, 30)
    metric(database, L, 0, 20, 15)
    metric(database, L, 20, 40, 200)
    metric(database, L, 40, 60, 35)
    result = Accounting(database).read(START, END, "live", "links")
    first, _ = sorted(result["items"], key=lambda row: row["src"])
    assert first["samples"] == 2 and first["bytes"] == "50" and first["covered"] == 40


def test_mapping_change_limit_releases_capacity(database, monkeypatch):
    inventory(database, L, 1)
    inventory(database, R, 2)
    inventory(database, R, 2, 10, status="partial")
    inventory(database, R, 2, 15)
    monkeypatch.setattr("app.modules.accounting.MAX_LINK_WINDOWS", 1)
    reports = Accounting(database)
    with pytest.raises(TimeoutError, match="缩短时段"):
        reports.read(START, END, "live", "links")
    assert len(reports.read(at(20), END, "live", "links")["items"]) == 2


def test_busy_database_does_not_lock_out_future_reports(database, monkeypatch):
    reports = Accounting(database)

    def busy(*, read_only):
        assert read_only
        raise sqlite3.OperationalError("database is locked")

    with monkeypatch.context() as patch:
        patch.setattr(database, "connect", busy)
        with pytest.raises(TimeoutError, match="稍后"):
            reports.read(START, END, "live", "interfaces")
    assert reports.read(START, END, "live", "interfaces")["items"]


def test_interface_avoids_overlap_and_invalid_values(database):
    metric(database, L, 0, 10, 33, 0)
    for n, invalid in enumerate([2**64, "-5", "", "invalid", "9" * 5000], 1):
        metric(database, L, 10 * n, 10 * n + 10, invalid)
    report = Accounting(database).read(START, END, "live", "interfaces")
    row = next(item for item in report["items"] if item["interface"] == L)
    assert row["outbound"] == "33" and row["inbound"] == "0" and row["samples"] == 1
    metric(database, L, 5, 11, 1)  # overlaps despite low overall coverage
    with pytest.raises(TimeoutError, match="重叠"):
        Accounting(database).read(START, END, "live", "interfaces")


@pytest.mark.parametrize("bad_delta", ["12\x00x", b"12", b"invalid"])
def test_malformed_delta_excludes_the_whole_interval(database, bad_delta):
    inventory(database, L, 1)
    inventory(database, R, 2)
    metric(database, L, 0, 10, 33, 7)
    metric(database, L, 10, 20, 90, 91)
    metric(database, L, 20, 30, 92, 93)
    with database.connect() as db:
        db.execute("UPDATE metric_samples SET in_delta_bytes=? WHERE sampled_at=?", (bad_delta, at(20)))
        db.execute("UPDATE metric_samples SET out_delta_bytes=? WHERE sampled_at=?", (bad_delta, at(30)))

    reports = Accounting(database)
    ports = reports.read(START, END, "live", "interfaces")["items"]
    links = reports.read(START, END, "live", "links")["items"]
    port = next(row for row in ports if row["interface"] == L)
    link = next(row for row in links if row["interface"] == L)
    assert port["outbound"] == link["bytes"] == "33"
    assert port["inbound"] == "7"
    assert port["covered"] == link["covered"] == 10
    assert port["samples"] == link["samples"] == 1


def test_links_and_bills_apply_the_same_validity_rules_as_interface_reports(database):
    inventory(database, L, 1)
    inventory(database, R, 2)
    for port, tx, rx in [(L, 17, 9), (R, 10, 16)]:
        metric(database, port, 0, 60, tx, rx)  # exactly the maximum gap
        metric(database, port, 60, 121, 100, 200)  # stale valid flag
        metric(database, port, 121, 130, 500, 600)
        metric(database, port, 130, 135, 700, 800, valid=False)
    with database.connect() as db:
        db.execute("UPDATE metric_samples SET invalid_reason='counter_discontinuity' WHERE sampled_at=?",
                   (at(130),))

    reports = Accounting(database)
    single = traffic_report(database, L, START, at(135))
    ports = reports.read(START, at(135), "live", "interfaces")["items"]
    links = reports.read(START, at(135), "live", "links")["items"]
    interface = next(row for row in ports if row["interface"] == L)
    link = next(row for row in links if row["interface"] == L)
    assert single["out_bytes"] == interface["outbound"] == link["bytes"] == "17"
    assert single["in_bytes"] == interface["inbound"] == "9"
    assert link["peer_bytes"] == "16" and link["difference_bytes"] == "1"
    assert single["covered_s"] == interface["covered"] == link["covered"] == link["peer_covered"] == 60
    assert interface["samples"] == link["samples"] == 1

    missing = reports.read(at(60), at(135), "live", "links")["items"]
    assert len(missing) == 2 and all(r["bytes"] is None and r["peer_bytes"] is None for r in missing)


def test_remote_export_groups_known_aliases_only_and_deduplicates_ids(database, tmp_path):
    path = tmp_path / "export.csv"
    path.write_text(CSV + f"""{START},{END},host-1,host-2,9007199254740993,a
{START},{END},host-1,host-2,9007199254740993,a
2026-10-13T17:00:00+08:00,{END},192.168.0.1,192.168.2.1,5,b
{START},{END},R6,R1,0,c
{START},{END},r-0-1,host-1,17,d
{START},{END},unknown-endpoint,R1,19,e
{at(-1)},{END},R1,R2,707,f
{END},{END},R1,R2,707,g
2026-10-13T09:00:00,{END},R1,R2,4,h
{START},{END},R1,R2,1.0,i
{START},{END},R1,R2,1,
""", encoding="utf-8-sig")
    report = Accounting(database, path).read(START, END, "live", "flows")
    assert report["counts"] == dict(invalid=3, outside=2, unknown=1, duplicate=1, internal=1, used=3)
    assert report["has_ids"] and report["configured"] and "unknown-endpoint" not in json.dumps(report)
    assert report["items"] == [dict(src="R1", dst="R6", bytes="9007199254740998", samples=2),
                               dict(src="R6", dst="R1", bytes="0", samples=1)]
    path.write_text("flowStartMilliseconds,flowEndMilliseconds,sourceIPv4Address,"
                    "destinationIPv4Address,octetDeltaCount\n"
                    f"{epoch(START)*1000},{epoch(END)*1000},192.168.0.1,192.168.2.1,5\n", encoding="utf-8")
    fresh = Accounting(database, path).read(START, END, "live", "flows")
    assert not fresh["has_ids"] and fresh["items"][0]["bytes"] == "5"


def test_csv_checks_flow_ids_across_billing_windows(database, tmp_path):
    path = tmp_path / "export.csv"
    first = f"{START},{END},R1,R6,17,a\n"
    second = f"{END},{at(120)},R1,R6,108,a\n"
    reports = Accounting(database, path)
    for body in (first + second, second + first):
        path.write_text(CSV + body, encoding="utf-8")
        for begin, finish in [(START, END), (END, at(120)), (at(120), at(180))]:
            with pytest.raises(TimeoutError, match="流记录不可用"):
                reports.read(begin, finish, "live", "flows")
    path.write_text(CSV + first * 2 + second.replace(",a", ",b") * 2, encoding="utf-8")
    result = reports.read(START, END, "live", "flows")
    assert result["items"][0]["bytes"] == "17"
    assert result["counts"] == dict(invalid=0, outside=2, unknown=0, duplicate=1, internal=0, used=1)


def test_csv_compares_fractional_seconds_without_truncation(database, tmp_path):
    path = tmp_path / "export.csv"
    millis = epoch(START) * 1000 + 120
    path.write_text(CSV + f"""{START},2026-10-13T09:01:00.000100Z,R1,R6,100,a
{START},2026-10-13T09:01:00.000000001Z,R1,R6,100,b
{START},2026-10-13T09:01:00.000000000Z,R1,R6,1,c
2026-10-13T17:00+08,2026-10-13T17:00:59.999999999+0800,R1,R6,2,d
2026-10-13 17:00:00.1200+08:00,{millis},R1,R6,4,e
2026-10-13T09:00:00.120000001Z,{millis},R1,R6,100,f
2026-10-13T10:00:00+00:60,{END},R1,R6,100,g
""", encoding="utf-8")
    result = Accounting(database, path).read(START, END, "live", "flows")
    assert result["items"] == [dict(src="R1", dst="R6", bytes="7", samples=3)]
    assert result["counts"] == dict(invalid=2, outside=2, unknown=0, duplicate=0, internal=0, used=3)


@pytest.mark.parametrize("body", [
    "missing-header\n", CSV.rstrip() + ",flow_id\n",
    CSV + f"{START},{END},R1,R6,17,id\n{START},{END},R1,R6,18,id\n",
    CSV + f"{START},{END},R1,R6,17,id\n{START},{END},unknown,R6,17,id\n",
    CSV + f'{START},{END},R1,R6,17,"broken\n',
])
def test_invalid_export_fails_closed_without_path_or_raw_record(database, tmp_path, body):
    path = tmp_path / "private-export.csv"
    path.write_text(body, encoding="utf-8")
    report = Accounting(database, path)
    with pytest.raises(TimeoutError) as error:
        report.read(START, END, "live", "flows")
    assert str(path) not in str(error.value) and body not in str(error.value)
    assert report.read(START, END, "live", "interfaces")["kind"] == "interfaces"


@pytest.mark.parametrize("limit", ["MAX_EXPORT_BYTES", "MAX_FLOW_ROWS"])
def test_export_limits_cannot_issue_a_partial_bill(database, tmp_path, monkeypatch, limit):
    path = tmp_path / "export.csv"
    path.write_text(CSV + f"{START},{END},R1,R6,42,id\n{START},{END},R1,R6,67,id2\n", encoding="utf-8")
    monkeypatch.setattr("app.modules.accounting." + limit, 1)
    with pytest.raises(TimeoutError):
        Accounting(database, path).read(START, END, "live", "flows")


def test_test_transfers_merge_logical_aliases_without_sample_leakage(database):
    with database.connect() as conn:
        for n, (src, dest, source) in enumerate([("r-0-1", "host-2", "live"), ("host-1", "host-2", "live"),
                                                ("host-1", "r-0-1", "live"), ("host-1", "host-2", "sample")]):
            conn.execute("""INSERT INTO tasks(task_id,type,task_state,client_device_id,server_device_id,
                         params,created_at,started_at,finished_at,result,data_source)
                         VALUES (?,'iperf3','succeeded',?,?,'{}',?,?,?,?,?)""",
                         (str(n), src, dest, START, START, END, json.dumps(dict(received_bytes=2**n)), source))
    r = Accounting(database).read(START, END, "live", "tests")
    assert r["items"] == [dict(src="R1", dst="R6", bytes="3", samples=2)]


def test_matrix_and_pairs_share_validated_receipts_and_one_snapshot(database, monkeypatch):
    def finish(task, **result):
        # Simulate a task worker committing over a different WAL connection.
        with Database(database.path).connect() as conn:
            conn.execute("""INSERT INTO tasks(task_id,type,task_state,client_device_id,server_device_id,
                         params,created_at,started_at,finished_at,result,data_source)
                         VALUES (?,'iperf3','succeeded','host-1','host-2','{}',?,?,?,?,'live')""",
                         (task, START, START, END, json.dumps(result)))

    finish("mismatch", received_bytes=111, server_bytes=112)
    finish("invalid", received_bytes=True)
    finish("first", received_bytes=17, server_bytes=17, sent_bytes=23)

    def after_catalog(db, start, end):
        finish("second", received_bytes=25, server_bytes=25, sent_bytes=31)
        return pair_traffic_report(db, start, end)

    matrix = Accounting(database)
    with monkeypatch.context() as patch:
        patch.setattr("app.modules.accounting.pair_traffic_report", after_catalog)
        first = matrix.read(START, END, "live", "tests")
    assert first["items"] == [dict(src="R1", dst="R6", bytes="17", samples=1)]
    pair, = pair_traffic_report(database, START, END)["items"]
    assert pair["received_bytes"] == "42" and pair["task_count"] == 2
    second = matrix.read(START, END, "live", "tests")
    assert second["items"] == [dict(src="R1", dst="R6", bytes="42", samples=2)]


def test_matrix_api_scope_windows_and_configured_path_only(tmp_path):
    path = tmp_path / "sample.sqlite3"
    load_demo(path)
    file = tmp_path / "private-export.csv"
    file.write_text(CSV + f"{START},{END},R1,R6,20,abc\n", encoding="utf-8")

    async def check():
        for configured in (None, file):
            app = create_app(Settings(db_path=path, flow_csv=configured))
            async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as api:
                async def get(status=200, **query):
                    response = await api.get("/api/v1/traffic/matrix", params={"from": START, "to": END, **query})
                    assert response.status_code == status, response.text
                    return response.json().get("data")
                assert (await get())["items"] == []
                assert (await get(source="sample", kind="interfaces"))["items"][0]["outbound"] == "250"
                assert (await get(source="sample", kind="tests"))["items"][0]["bytes"] == "2300000"
                assert (await get(kind="tests"))["items"] == []
                result = await get(kind="flows", path=str(file))
                assert result["configured"] is bool(configured)
                assert bool(result["items"]) is bool(configured)
                assert "private-export" not in json.dumps(result)
                for query in ({"source": "sample", "kind": "flows"}, {"kind": "bad"}, {"source": "both"},
                              {"to": START}, {"to": at(31 * 86400 + 1)}):
                    await get(422, **query)
                assert (await get(to=at(31 * 86400)))["items"] == []
                if configured:
                    file.write_text("wrong header", encoding="utf-8")
                    await get(503, kind="flows")
    asyncio.run(check())


@pytest.mark.parametrize("other,expected", [
    ([(0, 10), (10, 30)], "aligned"),
    ([(1, 31)], "unaligned"),  # same duration shifted one second
    ([(0, 10), (11, 30)], "unaligned"),
    ([], "missing"),
])
def test_differences_require_the_same_continuous_time_span(database, other, expected):
    inventory(database, L, 1)
    inventory(database, R, 2)
    metric(database, L, 0, 30, 70)
    for begin, end in other:
        metric(database, R, begin, end, 0, rx=40)
    report = Accounting(database).read(START, END, "live", "links")
    row = next(r for r in report["items"] if r["src"] == "R1")
    assert row["comparison"] == expected
    assert row["difference_bytes"] == ("-10" if expected == "aligned" else None)


def test_inventory_whole_windows_missing_replies_and_limited_detail(database):
    reports = Accounting(database)
    assert reports.read(START, END, "live", "inventory")["items"] == []
    with pytest.raises(ValueError):
        reports.read(START, END, "sample", "inventory")
    with database.connect() as db:
        for i in range(32):
            db.execute("""INSERT INTO collector_runs VALUES (?,?,?,'partial','[]')""",
                       (i, at(i-1), at(i*2)))
            db.execute("INSERT INTO inventory_traffic VALUES (?,?,?,?,2,1,175,85)", (i, "R1", at(i-1), at(i*2)))
        db.execute("INSERT INTO inventory_traffic VALUES (1,'R2',?,?,1,0,40,0)", (START, START))
    report = reports.read(START, END, "live", "inventory")
    assert not report["network_total_available"]
    inv = report["inventory"]
    assert (inv["observations"], inv["requests"], inv["replies"]) == (30, 59, 29)
    assert len(inv["recent"]) == 24 and inv["recent"][0]["run_id"] == 29
    assert {(r["src"], r["dst"]): r["bytes"] for r in report["items"]} == {
        ("DEV", "R1"): str(29*175), ("R1", "DEV"): str(29*85), ("DEV", "R2"): "40", ("R2", "DEV"): None}
    assert reports.read(START, END, "live", "flows")["configured"] is False
    assert not reports.read(START, END, "live", "links")["items"]


def test_course_port_scope_keeps_missing_indices_and_all_bytes(database):
    with database.connect() as db:
        db.execute("""INSERT INTO interfaces(interface_id,device_id,if_index,description,query_status,data_source)
                      VALUES ('r-0-1:2','r-0-1',2,'ens3','ok','live')""")
    metric(database, L, 0, 60, 23)
    metric(database, "r-0-1:2", 0, 10, 0, 29965)
    result = Accounting(database).read(START, END, "live", "interfaces")
    assert result["course_indices"]["R1"] == [3, 4, 6]  # 3 and 4 have no samples or inventory
    assert "DEV" not in result["course_indices"]  # reviewed address has no verified ifIndex
    ports = {r["interface"]: r for r in result["items"]}
    assert ports[L]["if_index"] == 6 and ports[L]["device_coverage_exclusion"] is None
    assert ports["r-0-1:2"]["device_coverage_exclusion"] == "not_mapped"
    assert ports["r-0-1:2"]["inbound"] == "29965" and ports["r-0-1:2"]["covered"] == 10
    assert Accounting(database).read(START, END, "sample", "interfaces")["course_indices"] == {}


def test_unverified_identity_retains_missing_ports_and_uses_period_status(database):
    with database.connect() as db:
        # A reused device ID does not prove a course identity.
        db.execute("UPDATE devices SET address='192.168.0.199' WHERE device_id='r-0-1'")
        db.execute("""UPDATE interfaces SET description='ens7', admin_status='down',oper_status='down'
                      WHERE interface_id=?""", (L,))
        db.executemany("""INSERT INTO interface_status_samples
            (interface_id,sampled_at,admin_status,oper_status,query_status,data_source) VALUES (?,?,?,?,?,?)""",
            [(L, at(-1), "down", "down", "ok", "live"),
             (L, END, "down", "down", "ok", "live"),
             (L, START, "down", "down", "ok", "sample")])

    def reason():
        report = Accounting(database).read(START, END, "live", "interfaces")
        assert "R1" not in report["course_indices"]
        return next(r["device_coverage_exclusion"] for r in report["items"] if r["interface"] == L)

    assert reason() is None  # No in-window live evidence. Do not drop a missing port.
    with database.connect() as db:
        db.execute("""INSERT INTO interface_status_samples
            (interface_id,sampled_at,admin_status,oper_status,query_status,data_source)
            VALUES (?,?,'down','down','ok','live')""", (L, START))
    assert reason() == "admin_down"
    with database.connect() as db:
        db.execute("""INSERT INTO interface_status_samples
            (interface_id,sampled_at,admin_status,oper_status,query_status,data_source)
            VALUES (?,?,'up','down','ok','live')""", (L, at(10)))
    assert reason() is None  # admin-up / oper-down is a fault
    with database.connect() as db:
        db.execute("UPDATE interface_status_samples SET admin_status='down',query_status='failed' WHERE sampled_at=?",
                   (at(10),))
    assert reason() is None


@pytest.mark.parametrize("label", ["lo", "Loopback0", "virbr0", "NULL0", "Virtual-Template1"])
def test_unmapped_virtual_ports_with_any_traffic_stay_in_scope(database, label):
    with database.connect() as db:
        db.execute("UPDATE devices SET address='192.168.0.199' WHERE device_id='r-0-1'")
        db.execute("UPDATE interfaces SET description=? WHERE interface_id=?", (label, L))

    def port():
        rows = Accounting(database).read(START, END, "live", "interfaces")["items"]
        return next(row for row in rows if row["interface"] == L)

    metric(database, L, 0, 10, 0)
    assert port()["device_coverage_exclusion"] == "idle_virtual"
    assert port()["covered"] == 10 and port()["inbound"] == "0"
    metric(database, L, 10, 20, 0, 1)
    assert port()["device_coverage_exclusion"] is None
    assert port()["covered"] == 20 and port()["inbound"] == "1"
