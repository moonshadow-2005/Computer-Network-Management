"""Offline checks for directed speed-test coverage and whole SNMP intervals."""
import asyncio

import pytest
from httpx import ASGITransport, AsyncClient

from app.core.config import Settings
from app.core.db import Database, encode
from app.demo import load_demo
from app.main import create_app
from app.modules.iperf_evidence import coverage, evidence
from app.modules.perf_accounting import record_counter


def at(second):
    return f"2026-10-13T09:00:{second:02d}Z"


def add_task(db, key, state="succeeded", *, second=10, client="host-1", server="host-2",
             source="live", **result):
    with db.connect() as conn:
        conn.execute("""INSERT INTO tasks(task_id,type,task_state,client_device_id,server_device_id,
            params,created_at,started_at,finished_at,result,error,data_source)
            VALUES (?,'iperf3',?,?,?,?,?,?,?,?,?,?)""",
            (key, state, client, server, encode(dict(duration_s=2, target_bps=1000)),
             at(second), at(second), at(second+2),
             encode(dict({"received_bytes": 250, "received_bps": 1000}, **result)),
             encode({"message": "private diagnostic"}), source))


@pytest.fixture
def db(tmp_path):
    database = Database(tmp_path / "tests.sqlite3")
    database.initialize()
    with database.connect() as conn:
        for device in ("r-0-1", "host-2", "r-0-2"):
            conn.execute("""INSERT INTO interfaces(interface_id, device_id, if_index, query_status,
                          data_source) VALUES (?,?,3,'ok','live')""", (device + ":3", device))
    add_task(database, "ok")
    return database


def test_retained_history_vs_present_allowlist(db):
    for i in range(12):
        add_task(db, f"failure-{i}", "failed", second=20+i)
    add_task(db, "cancelled", "cancelled")
    add_task(db, "waiting", "pending")
    add_task(db, "ongoing", "running")
    add_task(db, "bad", received_bytes=False)
    add_task(db, "sample", source="sample")
    add_task(db, "unrelated", client="dev")
    settings = Settings(enable_live=True, enable_iperf3=True, iperf_allowed_devices=("host-2", "host-3"))
    report = coverage(db, settings, "live")
    assert (report["covered"], report["total"], report["excluded"]) == (1, 6, 1)
    pairs = {(p["client_node"], p["server_node"]): p for p in report["items"]}
    assert {key for key, p in pairs.items() if p["enabled"]} == {("R6", "R9"), ("R9", "R6")}
    pair = pairs["R1", "R6"]
    assert [pair[k] for k in ("succeeded", "failed", "cancelled", "unfinished", "unverified")] == [1, 12, 1, 2, 1]
    assert pair["latest_success"]["task_id"] == "ok"
    assert pair["latest_attempt"]["task_id"] == "failure-11"
    assert pair["latest_attempt"]["received_bytes"] is None
    assert pairs["R6", "R1"]["latest_attempt"] is None
    assert "private diagnostic" not in str(report)


def test_changed_ssh_address_disables_both_directions_without_erasing_history(db):
    settings = Settings(enable_live=True, enable_iperf3=True)
    assert all(p["enabled"] for p in coverage(db, settings, "live")["items"])
    with db.connect() as conn:
        conn.execute("UPDATE devices SET address='192.168.2.5' WHERE device_id='host-2'")
    report = coverage(db, settings, "live")
    assert (report["total"], report["covered"]) == (6, 1)
    enabled = {(p["client_device_id"], p["server_device_id"]) for p in report["items"] if p["enabled"]}
    assert enabled == {("host-1", "host-3"), ("host-3", "host-1")}


def test_read_only_endpoints_keep_demo_separate(db):
    load_demo(db.path)
    app = create_app(Settings(db_path=db.path))

    async def check():
        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
            url = "/api/v1/iperf/coverage"
            assert (await client.get(url+"?source=mixed")).status_code == 422
            live = (await client.get(url)).json()["data"]
            assert live["covered"] == 1 and live["total"] == 6
            assert not any(item["enabled"] for item in live["items"])
            demo = (await client.get(url+"?source=sample")).json()["data"]
            assert demo["covered"] == 1 and demo["total"] == 2
            assert (await client.get("/api/v1/tasks/missing/evidence")).status_code == 404
            result = (await client.get("/api/v1/tasks/sample-iperf-1/evidence")).json()
            assert result["data_source"] == "sample"
            assert result["data"]["task"]["received_bytes"] == "2300000"
            ref, = result["data"]["observations"]
            assert (ref["role"], ref["in_bytes"], ref["out_bytes"]) == ("reference", "125", "250")

    asyncio.run(check())


@pytest.mark.parametrize("fields", [
    {"state": "failed"}, {"received_bytes": True}, {"received_bytes": str(2**64)},
    {"received_bps": float("nan")}, {"sent_bytes": 249}, {"server_bytes": 251},
    {"server_device_id": "host-3"}, {"client": "host-2"}, {"client": "dev"}, {"source": "sample"},
])
def test_unverifiable_tasks_never_expose_measurements(db, fields):
    add_task(db, "bad", **fields)
    data = evidence(db, "bad")
    if {"client", "source"} & fields.keys():
        assert data is None
    else:
        assert data["task"]["reason"] and data["task"]["received_bytes"] is None
        assert not data["observations"]


@pytest.mark.parametrize("end", [None, at(10), "2026-10-13T09:02:11Z", "unavailable"])
def test_invalid_task_window_never_queries_counter_history(db, end):
    with db.connect() as conn:
        conn.execute("UPDATE tasks SET finished_at=?", (end,))
    data = evidence(db, "ok")
    assert data["task"]["reason"] == "invalid_window"
    assert not data["observations"]


def client_observation(db):
    result = evidence(db, "ok")
    assert result["network_total_available"] is False
    ports = {o["interface_id"]: o for o in result["observations"]}
    assert set(ports) == {"r-0-1:3", "host-2:3"}
    assert ports["host-2:3"]["reason"] == "no_samples"
    assert ports["r-0-1:3"]["role"] == "client"
    return ports["r-0-1:3"]


@pytest.mark.parametrize("finish", ["2026-10-13T09:01:08Z", "2026-10-14T03:00:00Z"])
def test_gap_spanning_entire_test_keeps_its_reason(db, finish):
    for when in (at(5), finish):
        record_counter(db, "r-0-1:3", 0, 40, when, 1)
    obs = client_observation(db)
    assert obs["reason"] == "sample_gap" and obs["out_bytes"] is None


def test_exact_touch_is_excluded_but_straddling_intervals_are_kept_whole(db):
    big = 2**53 + 1
    for second, total in [(2, 0), (10, 5), (11, big), (15, big+25), (20, big+80)]:
        record_counter(db, "r-0-1:3", 0, total, at(second), second)
    obs = client_observation(db)
    assert (obs["start"], obs["end"]) == (at(10), at(15))
    assert [i["source_sample_ids"] for i in obs["intervals"]] == [[2, 3], [3, 4]]
    assert (obs["in_bytes"], obs["out_bytes"]) == ("0", str(big+20))
    assert obs["before"]["out_bytes"] == "5" and obs["after"]["out_bytes"] == "55"
    assert obs["before"]["end"] == obs["start"] and obs["after"]["start"] == obs["end"]


def test_never_skip_over_broken_intervals_to_find_comparisons(db):
    for second, total in [(1, 1), (3, 2), (7, 0), (14, 0), (18, 10), (20, 12)]:
        record_counter(db, "r-0-1:3", total, total, at(second), second)
    with db.connect() as conn:
        conn.execute("UPDATE metric_samples SET interval_start=? WHERE sampled_at=?", (at(15), at(18)))
    obs = client_observation(db)
    assert obs["out_bytes"] == "0" and obs["before"] is None and obs["after"] is None


@pytest.mark.parametrize("sql", [
    "DELETE FROM counter_samples WHERE sample_id=1",
    "UPDATE counter_samples SET data_source='sample' WHERE sample_id=1",
    "UPDATE counter_samples SET out_octets='999' WHERE sample_id=2",
    "UPDATE counter_samples SET sys_uptime_ticks=1 WHERE sample_id=2",
    "UPDATE counter_samples SET discontinuity_ticks=4 WHERE sample_id=2",
    "UPDATE metric_samples SET source_sample_ids='[true,2]' WHERE valid=1",
    "UPDATE metric_samples SET data_source='sample' WHERE valid=1",
    "UPDATE counter_samples SET invalid_reason='query_failed' WHERE sample_id=1",
    "UPDATE metric_samples SET invalid_reason='counter_discontinuity' WHERE valid=1",
    "UPDATE metric_samples SET valid=2 WHERE valid=1",
    "UPDATE metric_samples SET valid=0,invalid_reason='counter_reset_or_wrap' WHERE valid=1",
    "UPDATE tasks SET finished_at='2026-10-13T09:00:18Z'",
    """INSERT INTO metric_samples(interface_id,interval_start,sampled_at,in_delta_bytes,out_delta_bytes,
       valid,source_sample_ids,data_source) SELECT interface_id,interval_start,sampled_at,in_delta_bytes,
       out_delta_bytes,valid,source_sample_ids,data_source FROM metric_samples WHERE valid=1""",
])
def test_missing_corrupt_or_overlapping_evidence_is_not_zero(db, sql):
    for second in (5, 15):
        record_counter(db, "r-0-1:3", second, second*3, at(second), second, 0)
    with db.connect() as conn:
        conn.execute(sql)
    obs = client_observation(db)
    assert obs["reason"] and obs["in_bytes"] is None and obs["out_bytes"] is None


def test_other_tests_use_whole_intervals_not_task_window_or_adjacent_references(db):
    # The inspected task is 10–12. Its two interfaces are polled at different times.
    for interface, times in (("r-0-1:3", [1, 5, 11, 19, 22]), ("host-2:3", [10, 12])):
        for second in times:
            record_counter(db, interface, 0, second*1000, at(second), second)
    add_task(db, "before", second=6, client="host-3")
    add_task(db, "after", second=17, client="host-2", server="host-1")
    add_task(db, "both", second=10)
    add_task(db, "left-touch", second=3)
    add_task(db, "right-touch", second=19)
    add_task(db, "other-source", second=10, source="sample")
    add_task(db, "failed", state="failed", second=10)
    add_task(db, "no-receipt", second=10, received_bytes=False)
    add_task(db, "unknown-endpoint", second=10, client="dev")
    result = evidence(db, "ok")
    overlaps = result["overlapping_tasks"]
    assert [t["task_id"] for t in overlaps] == ["before", "both", "after"]
    assert all(set(t) == {"task_id", "client_device_id", "server_device_id", "started_at", "finished_at"}
               for t in overlaps)
    ports = {o["role"]: o for o in result["observations"]}
    assert ports["client"]["overlapping_task_ids"] == ["before", "both", "after"]
    assert [p["overlapping_task_ids"] for p in ports["client"]["intervals"]] == [
        ["before", "both"], ["both", "after"]]
    assert ports["client"]["out_bytes"] == "14000"
    assert ports["server"]["overlapping_task_ids"] == ["both"]


def test_no_other_tests_is_distinct_from_unavailable_overlap_evidence(db):
    for second in [5, 19]:
        record_counter(db, "r-0-1:3", 0, 0, at(second), second)
    result = evidence(db, "ok")
    assert result["overlapping_tasks"] == []
    ports = {o["role"]: o for o in result["observations"]}
    assert ports["server"]["overlapping_task_ids"] is None
    assert ports["client"]["overlapping_task_ids"] == []
