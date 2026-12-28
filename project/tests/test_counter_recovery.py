"""Long SNMP gaps contribute separately verified volume, never rate observations."""
from datetime import datetime, timedelta, timezone
import sqlite3

import pytest

from app.core.db import Database
from app.modules.monthly_profile import monthly_profile
from app.modules.perf_accounting import UINT64_MAX, record_counter, traffic_report


PORT = "r-0-1:6"
START = datetime(2026, 12, 7, 10, 8, 54, tzinfo=timezone.utc)
END = datetime(2026, 12, 19, 14, 36, 36, tzinfo=timezone.utc)
SPAN = int((END - START).total_seconds())
TICKS = [3776721558, 3882009956]
IDS = [6096886, 6097008]


def at(seconds):
    return (START + timedelta(seconds=seconds)).isoformat().replace("+00:00", "Z")


@pytest.fixture
def db(tmp_path):
    database = Database(tmp_path / "recovery.sqlite3")
    database.initialize()
    with database.connect() as conn:
        conn.executemany("""INSERT INTO interfaces(interface_id,device_id,if_index,query_status,data_source)
                            VALUES(?, 'r-0-1', ?, 'ok', 'live')""", [(PORT, 6), ("other", 7)])
    return database


@pytest.fixture
def gap(db):
    # Reproduce the December gap's endpoints, raw references and uptime using
    # synthetic counters, plus twenty adjacent short samples with one spike.
    with db.connect() as conn:
        conn.execute("INSERT INTO sqlite_sequence(name,seq) VALUES('counter_samples',?)", (IDS[0] - 21,))
    for i in range(-20, 1):
        result = record_counter(db, PORT, 100 + i + (9 if i == 0 else 0), 40, at(i), TICKS[0] + 100 * i, 0)
    assert result["sample_id"] == IDS[0]
    with db.connect() as conn:
        conn.execute("UPDATE sqlite_sequence SET seq=? WHERE name='counter_samples'", (IDS[1] - 1,))
    result = record_counter(db, PORT, 1110, 61, at(SPAN), TICKS[1], 0)
    assert result["sample_id"] == IDS[1] and result["invalid_reason"] == "sample_gap"
    return db


def profile(db, direction="both"):
    return monthly_profile(db, PORT, at(-20), at(SPAN), direction)


@pytest.mark.parametrize("direction,amount", [("in", 1001), ("out", 21), ("both", 1022)])
def test_recovery_only_changes_volume_fields(gap, direction, amount):
    result = profile(gap, direction)
    assert result["recovered_bytes"] == str(amount)
    assert result["recovered_s"] == SPAN and result["recovered_intervals"] == 1
    assert result["recovery_rejections"] == {}
    assert result["recovery_evidence"] == [{
        "interval_start": at(0), "sampled_at": at(SPAN), "seconds": SPAN,
        "bytes": str(amount), "in_bytes": "1001", "out_bytes": "21",
        "source_sample_ids": IDS, "uptime_ticks": TICKS, "discontinuity_ticks": [0, 0],
    }]
    assert sum(int(day["recovered_bytes"]) for day in result["days"]) == amount
    assert sum(day["recovered_s"] for day in result["days"]) == SPAN
    assert result["days"][6]["recovered_s"] == 5 * 3600 + 51 * 60 + 6
    assert int(result["days"][6]["recovered_bytes"]) == amount * result["days"][6]["recovered_s"] // SPAN
    assert all(day["recovered_s"] == 86400 for day in result["days"][7:18])
    assert result["sample_covered_s"] == result["month_covered_s"] == 20
    assert result["sample_intervals"] == result["month_intervals"] == 20
    assert result["month_bytes"] == result["sample_bytes"] == ("0" if direction == "out" else "29")
    assert result["p95_bps"] == (0 if direction == "out" else 8)
    traffic = traffic_report(gap, PORT, at(-20), at(SPAN))
    assert traffic["covered_s"] == 20 and traffic["in_bytes"] == "29" and traffic["out_bytes"] == "0"
    assert [row["reason"] for row in traffic["invalid_intervals"]] == ["sample_gap"]
    with gap.connect() as conn:
        conn.execute("DELETE FROM counter_samples")
    unverified = profile(gap, direction)
    assert unverified["recovery_rejections"] == {"unverified_pair": 1}
    assert unverified["recovered_bytes"] == "0"
    for key in ("peak_bps", "p95_bps", "excess_bytes", "sample_bytes", "month_bytes", "month_covered_s"):
        assert unverified[key] == result[key]


@pytest.mark.parametrize("assignment,reason", [
    ("query_status='timeout'", "unverified_pair"),
    ("invalid_reason='query_failed'", "unverified_pair"),
    ("interface_id='other'", "unverified_pair"),
    ("data_source='sample'", "unverified_pair"),
    ("sampled_at='2026-12-19T14:36:37Z'", "unverified_pair"),
    ("sys_uptime_ticks=NULL", "invalid_ticks"),
    ("sys_uptime_ticks='4294967296'", "invalid_ticks"),
    ("sys_uptime_ticks='2000'", "uptime_mismatch"),
    ("sys_uptime_ticks='3776721558'", "uptime_mismatch"),
    ("sys_uptime_ticks='3882100000'", "uptime_mismatch"),
    ("discontinuity_ticks='1'", "counter_discontinuity"),
    ("discontinuity_ticks=NULL", "invalid_ticks"),
    ("discontinuity_ticks='0.0'", "invalid_ticks"),
    ("in_octets=NULL", "invalid_counter"),
    ("out_octets='18446744073709551616'", "invalid_counter"),
    ("out_octets='1e2'", "invalid_counter"),
    ("in_octets='98'", "counter_reset_or_wrap"),
    ("out_octets='39'", "counter_reset_or_wrap"),
])
def test_both_raw_counters_and_ticks_must_be_sound_even_for_inbound(gap, assignment, reason):
    with gap.connect() as conn:
        conn.execute(f"UPDATE counter_samples SET {assignment} WHERE sample_id=?", (IDS[1],))
    result = profile(gap, "in")
    assert result["recovery_rejections"] == {reason: 1}
    assert result["recovery_evidence"] == []
    assert result["recovered_s"] == result["recovered_intervals"] == 0
    assert result["month_bytes"] == "29"


@pytest.mark.parametrize("assignment,reason", [
    ("valid=1", "invalid_gap"),
    ("in_delta_bytes='0'", "invalid_gap"),
    ("out_rate_bps=0", "invalid_gap"),
    ("source_sample_ids='{'", "invalid_gap"),
    ("source_sample_ids='[true,6097008]'", "invalid_gap"),
    ("source_sample_ids='[6096886,9223372036854775808]'", "invalid_gap"),
    ("source_sample_ids='[6097008,6096886]'", "invalid_gap"),
    ("source_sample_ids='[6096886,6097007,6097008]'", "invalid_gap"),
    ("source_sample_ids='[6096885,6097008]'", "unverified_pair"),
    ("data_source='sample'", "source_mismatch"),
    ("interval_start='2026-12-19T14:35:36Z'", "invalid_gap"),
    ("interval_start='2026-12-19T14:35:34+00:00'", "invalid_gap"),
    ("interval_start='2026-11-30T15:59:59Z'", "month_boundary"),
])
def test_metric_integrity(gap, assignment, reason):
    with gap.connect() as conn:
        conn.execute(f"UPDATE metric_samples SET {assignment} WHERE invalid_reason='sample_gap'")
    result = profile(gap)
    assert result["recovery_rejections"] == {reason: 1}
    assert result["recovered_bytes"] == "0"


@pytest.mark.parametrize("raw_id,when", [(IDS[1] + 1, 10), (IDS[1] + 1, 0), (IDS[1] + 1, SPAN), (IDS[0] + 1, -55)])
def test_failed_or_out_of_order_intervening_sample(gap, raw_id, when):
    with gap.connect() as conn:
        conn.execute("""INSERT INTO counter_samples(sample_id,interface_id,sampled_at,query_status,data_source)
                        VALUES(?,?,?,'failed','sample')""", (raw_id, PORT, at(when)))
    assert profile(gap)["recovery_rejections"] == {"unverified_pair": 1}


@pytest.mark.parametrize("begin,finish", [(1, 2), (SPAN - 1, SPAN + 1)])
def test_long_gap_cannot_overlap_any_measured_delta(gap, begin, finish):
    with gap.connect() as conn:
        conn.execute("""INSERT INTO metric_samples(interface_id,interval_start,sampled_at,
                       in_delta_bytes,out_delta_bytes,valid,source_sample_ids,data_source)
                       VALUES(?,?,?,'9','8',1,'[]','live')""", (PORT, at(begin), at(finish)))
    result = profile(gap)
    assert result["recovery_rejections"] == {"overlap": 1}
    assert result["month_bytes"] == "46" and result["recovered_s"] == 0


def test_duplicate_long_gap_quarantines_both_copies(gap):
    with gap.connect() as conn:
        conn.execute("""INSERT INTO metric_samples(interface_id,interval_start,sampled_at,valid,
                       invalid_reason,source_sample_ids,data_source)
                       SELECT interface_id,interval_start,sampled_at,valid,invalid_reason,source_sample_ids,data_source
                       FROM metric_samples WHERE invalid_reason='sample_gap'""")
    assert profile(gap)["recovery_rejections"] == {"overlap": 2}


def test_zero_and_sum_above_uint64_are_exact(db):
    for second, value in [(-5, 0), (0, 0), (61, 0), (122, UINT64_MAX)]:
        record_counter(db, PORT, value, value, at(second), 5000 + second * 100, 0)
    result = profile(db)
    assert result["recovered_intervals"] == 2 and result["recovered_s"] == 122
    assert result["recovered_bytes"] == result["days"][6]["recovered_bytes"] == str(2 * UINT64_MAX)
    assert result["peak_bps"] == 0 and result["p95_bps"] is None


def test_adjacent_gaps_batched_and_longest_evidence_bounded(db, monkeypatch):
    record_counter(db, PORT, 0, 0, at(-1), 9900, 0)
    record_counter(db, PORT, 1, 0, at(0), 10000, 0)
    elapsed = 0
    for i in range(201):
        elapsed += 61 + i
        record_counter(db, PORT, i + 2, i, at(elapsed), 10000 + elapsed * 100, 0)
    sql, original = [], sqlite3.connect

    def traced(*args, **kwargs):
        conn = original(*args, **kwargs)
        conn.set_trace_callback(sql.append)
        return conn

    monkeypatch.setattr(sqlite3, "connect", traced)
    result = monthly_profile(db, PORT, at(-1), at(0), "in")
    assert result["recovered_s"] == elapsed and result["recovered_bytes"] == "201"
    assert result["recovered_intervals"] == 201 and result["month_covered_s"] == 1
    assert [gap["seconds"] for gap in result["recovery_evidence"]] == [261, 260, 259, 258, 257]
    assert sum("counter_samples" in s for s in sql) == 2
    assert sql.count("BEGIN") == sql.count("PRAGMA query_only=ON") == 1
