"""One-interface reports over a fixed synthetic clock. No polling or live data."""
import asyncio
import csv
from datetime import datetime, timedelta, timezone
from io import StringIO
import sqlite3

from httpx import ASGITransport, AsyncClient
import pytest

from app.core.config import Settings
from app.core.db import Database, encode
from app.demo import load_demo
from app.main import create_app
from app.modules.discovery import store_inventory
from app.modules.perf_accounting import pair_traffic_report, record_counter, traffic_report


PORT = "sample-router:1"
ROUTER = "sample-router"


def at(seconds):
    value = datetime(2026, 10, 13, 9, tzinfo=timezone.utc) + timedelta(seconds=seconds)
    return value.isoformat().replace("+00:00", "Z")


@pytest.fixture
def database(tmp_path):
    path = tmp_path / "traffic.sqlite3"
    load_demo(path)
    return Database(path)


def report(database, start, end):
    return traffic_report(database, PORT, at(start), at(end))


@pytest.mark.parametrize("start,end", [(0, 5), (1, 10), (2, 8)])
def test_interval_crossing_either_or_both_boundaries_is_explained_once(database, start, end):
    result = report(database, start, end)
    assert result["invalid_intervals"] == [{"metric_id": 2, "reason": "crosses_window_boundary"}]
    assert result["in_bytes"] is None and result["out_bytes"] is None
    assert result["covered_s"] == 0 and result["uncovered_s"] == end - start
    assert not result["complete"] and not result["metric_sample_ids"]


def test_intervals_merely_touching_the_window_do_not_count(database):
    # The first sample ends at 0. The next usable interval is (0,10].
    assert report(database, -2, -1)["invalid_intervals"] == []
    assert report(database, 10, 11)["invalid_intervals"] == []
    one = report(database, 0, 10)
    assert one["complete"] and one["invalid_intervals"] == []
    assert (one["in_bytes"], one["out_bytes"]) == ("125", "250")
    assert one["metric_sample_ids"] == [2] and one["source_sample_ids"] == [1, 2]
    assert one["covered_s"] == 10 and one["uncovered_s"] == 0


def test_missing_tail_is_distinct_from_a_known_bad_interval_and_measured_zero(database):
    partial = report(database, 0, 20)
    assert partial["invalid_intervals"] == [] and partial["uncovered_s"] == 10
    assert partial["coverage_pct"] == 50 and not partial["complete"]
    bad = record_counter(database, PORT, 1, 1, at(85), 9000, data_source="sample")
    record_counter(database, PORT, 1, 1, at(95), 10000, data_source="sample")
    gap = report(database, 20, 60)
    assert gap["invalid_intervals"] == [{"metric_id": bad["metric_id"], "reason": "sample_gap"}]
    assert gap["uncovered_s"] == 40 and gap["in_bytes"] is None
    zero = report(database, 85, 95)
    assert zero["in_bytes"] == zero["out_bytes"] == "0" and zero["complete"]
    all_rows = report(database, 0, 95)
    assert (all_rows["covered_s"], all_rows["uncovered_s"]) == (20, 75)
    assert all_rows["source_sample_ids"] == [1, 2, 3, 4]


def inventory(database, when, *, source="sample", status="ok", empty=False, addresses=("192.0.2.10",)):
    records = [{"interface_id": PORT, "if_index": 1, "address": ip,
                "network": "192.0.2.0/24", "mask": "255.255.255.0"} for ip in addresses]
    store_inventory(database, ROUTER, at(when), [] if empty else records, status=status, data_source=source)


@pytest.mark.parametrize("changes", [
    {"empty": True}, {"status": "partial"}, {"source": "live"},
    {"addresses": ("192.0.2.10", "192.0.2.15")}, {"addresses": ("192.0.2.19",)},
])
def test_later_inconsistent_or_missing_address_never_assigns_a_subnet(database, changes):
    inventory(database, 5, **changes)
    inventory(database, 9)
    item = report(database, 0, 10)
    assert item["complete"] and item["in_bytes"] == "125"
    assert item["attribution"]["networks"] == []
    assert item["attribution"]["mapping_status"] == "changed_or_incomplete"


def test_address_evidence_expires_within_the_window_even_if_it_later_recovers(database):
    assert report(database, 0, 300)["attribution"]["mapping_status"] == "observed"
    assert report(database, 0, 301)["attribution"]["mapping_status"] == "stale"
    inventory(database, 302)
    assert report(database, 0, 303)["attribution"]["mapping_status"] == "stale"
    inventory(database, 150)
    assert report(database, 0, 303)["attribution"]["mapping_status"] == "observed"


def test_address_history_is_checked_in_one_read_snapshot(database, monkeypatch):
    for second in range(1, 41):
        inventory(database, second)
    statements = []
    connections = []
    connect = sqlite3.connect

    def tracked(*args, **kwargs):
        connection = connect(*args, **kwargs)
        connections.append(connection)
        connection.set_trace_callback(statements.append)
        return connection

    monkeypatch.setattr(sqlite3, "connect", tracked)
    assert report(database, 0, 41)["attribution"]["mapping_status"] == "observed"
    assert len(connections) == 1 and "BEGIN" in statements
    assert "PRAGMA query_only=ON" in statements
    assert sum("SELECT" in sql.upper() for sql in statements) < 10


@pytest.mark.parametrize("direction,expected", [("in", ["125"]), ("out", ["250"]), ("both", ["125", "250"])])
def test_api_and_csv_preserve_the_same_window_and_exact_coverage(database, direction, expected):
    async def check():
        app = create_app(Settings(db_path=database.path))
        params = {"interface_id": PORT, "direction": direction,
                  "from": "2026-10-13T17:00:00+08:00", "to": at(11)}
        async with app.router.lifespan_context(app), AsyncClient(
                transport=ASGITransport(app=app), base_url="http://test") as client:
            result = (await client.get("/api/v1/traffic", params=params)).json()["data"]
            response = await client.get("/api/v1/traffic/export.csv", params=params)
            rows = list(csv.DictReader(StringIO(response.text.lstrip("\ufeff"))))
            assert [row["bytes"] for row in rows] == expected
            for row in rows:
                assert row["bytes"] == result[row["direction"] + "_bytes"]
                assert row["from"] == result["from"] == at(0)
                assert row["to"] == result["to"] == at(11)
                assert float(row["coverage_pct"]) == result["coverage_pct"] == 90.91
                assert float(row["covered_s"]) == result["covered_s"] == 10
                assert float(row["uncovered_s"]) == result["uncovered_s"] == 1
                assert int(row["valid_intervals"]) == len(result["metric_sample_ids"]) == 1
                assert int(row["invalid_intervals"]) == len(result["invalid_intervals"]) == 0
                assert float(row["avg_bps"]) == result[row["direction"] + "_avg_bps"] == int(row["bytes"]) * 8 / 10
                if direction != "both":
                    assert result["out_avg_bps" if direction == "in" else "in_avg_bps"] is None
                assert row["complete"] == "False" and not result["complete"]
                assert row["data_source"] == result["data_source"] == "sample"
    asyncio.run(check())


def test_overlapping_intervals_cannot_cancel_a_gap_and_claim_complete_coverage(database):
    with database.connect() as db:
        db.execute("UPDATE metric_samples SET sampled_at=? WHERE valid=1", (at(4),))
        db.executemany("""INSERT INTO metric_samples(interface_id,interval_start,sampled_at,
            in_delta_bytes,out_delta_bytes,valid,source_sample_ids,data_source)
            VALUES(?,?,?,'5','7',1,'[]','sample')""", [(PORT, at(1), at(5)), (PORT, at(8), at(10))])

    async def check():
        app = create_app(Settings(db_path=database.path))
        params = {"interface_id": PORT, "from": at(0), "to": at(10)}
        async with app.router.lifespan_context(app), AsyncClient(
                transport=ASGITransport(app=app), base_url="http://test") as client:
            for suffix in ("", "/export.csv"):
                response = await client.get("/api/v1/traffic" + suffix, params=params)
                assert response.status_code == 503
                assert "重叠" in response.json()["error"]["message"]
    asyncio.run(check())


@pytest.mark.parametrize("change", [
    "UPDATE interface_addresses SET if_index=2",
    "UPDATE interface_addresses SET network='192.0.2.128/25'",
    "UPDATE interfaces SET data_source='live'",
    "UPDATE interface_addresses SET mask='255.0.255.0'",
])
def test_inconsistent_identity_keeps_bytes_but_drops_subnet(database, change):
    with database.connect() as db:
        db.execute(change)
    data = report(database, 0, 10)
    assert data["in_bytes"] == "125" and not data["attribution"]["networks"]


def test_bad_secondary_address_cannot_be_hidden_by_join(database):
    inventory(database, 5, addresses=("192.0.2.10", "192.0.2.11"))
    with database.connect() as db:
        db.execute("UPDATE interface_addresses SET data_source='live' WHERE address='192.0.2.11'")
    assert report(database, 0, 10)["attribution"]["mapping_status"] == "changed_or_incomplete"


@pytest.mark.parametrize("bad_delta", [None, "-1", "1.2", "²", str(2**64)])
def test_invalid_counter_delta_is_unknown_not_zero(database, bad_delta):
    with database.connect() as db:
        db.execute("UPDATE metric_samples SET out_delta_bytes=? WHERE valid=1", (bad_delta,))
    result = report(database, 0, 10)
    assert result["invalid_intervals"] == [{"metric_id": 2, "reason": "invalid_delta"}]
    assert result["in_bytes"] is None and result["out_bytes"] is None
    assert not result["complete"] and result["uncovered_s"] == 10


def test_one_corrupt_transfer_cannot_invalidate_or_inflate_other_receipts(database):
    with database.connect() as db:
        for key, payload in [
            ("huge", encode({"received_bytes": str(2**64-1)})),
            ("truncated", "{"),
            ("sent", encode({"received_bytes": 51, "sent_bytes": 50})),
            ("server", encode({"received_bytes": 100, "server_bytes": 99})),
            ("client", encode({"received_bytes": 5, "client_device_id": "host-2"})),
            ("nondecimal", encode({"received_bytes": "²"})),
            ("overflow", encode({"received_bytes": str(2**64)})),
        ]:
            db.execute("""INSERT INTO tasks(task_id,type,task_state,client_device_id,server_device_id,
                         params,created_at,started_at,finished_at,result,data_source)
                         VALUES (?,'iperf3','succeeded','sample-host-1','sample-host-2','{}',?,?,?,?,'sample')""",
                       (key, at(4), at(4), at(6), payload))
    result = pair_traffic_report(database, at(0), at(10))
    item, = result["items"]
    assert item["received_bytes"] == str(2**64-1 + 2300000)
    assert item["task_ids"] == ["sample-iperf-1", "huge"]
    reasons = {r["task_id"]: r["reason"] for r in result["excluded_tasks"]}
    assert reasons["server"] == "receiver_mismatch" and reasons["client"] == "endpoint_mismatch"
    assert reasons["sent"] == "invalid_result"
    for key in ("truncated", "nondecimal", "overflow"):
        assert reasons[key] == "received_bytes_unavailable"


def test_weighted_rate_uses_measured_seconds_and_keeps_real_zero(database):
    # Initial demo interval: 125 B in 10 s. Next: 25 B in 2 s.
    record_counter(database, PORT, 9007199254741143, 9007199254742243, at(12), 1100, 0, "sample")
    window = report(database, 0, 20)
    assert window["covered_s"] == 12 and window["uncovered_s"] == 8
    assert window["in_avg_bps"] == 150 * 8 / 12
    assert report(database, 10, 12)["out_avg_bps"] == 0
    assert report(database, 12, 20)["out_avg_bps"] is None


def test_impossible_zero_duration_not_counted(database):
    with database.connect() as db:
        db.execute("UPDATE tasks SET finished_at=started_at")
    pairs = pair_traffic_report(database, at(0), at(5))
    assert pairs["items"] == []
    assert pairs["excluded_tasks"] == [{"task_id": "sample-iperf-1", "reason": "invalid_window"}]


@pytest.mark.parametrize("value", [False, True, 0.5, "125", -1, 2**64])
def test_raw_counter_rejects_non_integer_or_out_of_range_input(database, value):
    with pytest.raises(ValueError, match="unsigned 64-bit"):
        record_counter(database, PORT, value, 0, at(20), 2000, data_source="sample")


@pytest.mark.parametrize("column, value", [
    ("invalid_reason", "counter_reset_or_wrap"), ("in_octets", "bad"), ("out_octets", "-1"),
    ("sys_uptime_ticks", "unknown"), ("discontinuity_ticks", "1.2"),
])
def test_bad_previous_reading_does_not_poison_future_intervals(database, column, value):
    with database.connect() as db:
        db.execute(f"UPDATE counter_samples SET {column}=? WHERE sample_id=2", (value,))
    first = record_counter(database, PORT, 20, 30, at(20), 2000, data_source="sample")
    assert first["invalid_reason"] == "first_or_previous_invalid_sample"
    second = record_counter(database, PORT, 30, 35, at(30), 3000, data_source="sample")
    assert second["valid"] and second["in_rate_bps"] == 8 and second["out_rate_bps"] == 4


def test_overlong_interval_is_discarded_before_overlap_check(database):
    item = record_counter(database, PORT, 25, 90, at(75), 8500, data_source="sample")
    with database.connect() as db:
        db.execute("""UPDATE metric_samples SET interval_start=?,valid=1,invalid_reason=NULL,
                      in_delta_bytes='42',out_delta_bytes='84' WHERE metric_id=?""", (at(5), item["metric_id"]))
    result = report(database, 0, 75)
    assert result["invalid_intervals"] == [{"metric_id": item["metric_id"], "reason": "sample_gap"}]
    assert result["covered_s"] == 10 and result["out_bytes"] == "250" and not result["complete"]
