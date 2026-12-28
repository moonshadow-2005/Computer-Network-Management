"""Offline fixtures for per-interface, duration-weighted rates and transient excursions."""
import pytest

from app.core.db import Database
from app.demo import load_demo
from app.modules.analytics import Analysis, epoch, stamp

T = epoch("2026-10-13T09:00:00Z")


@pytest.fixture
def db(tmp_path):
    path = tmp_path / "rates.db"
    load_demo(path)
    database = Database(path)
    with database.connect() as c:
        c.execute("DELETE FROM metric_samples")
    return database


def add(db, start, pairs, step=10, source="sample"):
    with db.connect() as c:
        for i, pair in enumerate(pairs):
            rx, tx = pair or (999_000, 999_000)
            when = T + start + i * step
            c.execute("""INSERT INTO metric_samples(interface_id,interval_start,sampled_at,
                valid,in_delta_bytes,out_delta_bytes,in_rate_bps,out_rate_bps,source_sample_ids,data_source)
                VALUES ('sample-router:1',?,?,?,?,?,?,?,'[]',?)""",
                (stamp(when), stamp(when + step), int(bool(pair)), str(rx*step//8),
                 str(tx*step//8), rx, tx, source))


def read(db, seconds, slots=1):
    return Analysis(db).read(stamp(T), stamp(T+seconds), "sample", slots)["rates"][0]


@pytest.mark.parametrize("slots", [1, 60])
def test_interval_spike_survives_dilution_and_isolated_invalid_neighbor(db, slots):
    add(db, 0, [(2000, 3000)] * 60 + [None, (170_000, 3000)] + [(2000, 3000)] * 298)
    row = read(db, 3600, slots)
    assert row["now"]["rx"] < 2500
    assert row["now"]["covered"] == 3590
    assert sum(p["gap_s"] for p in row["points"]) == 10
    spike, = row["observations"]
    assert (spike["metric"], spike["severity"], spike["basis"]) == ("rx", "high", "interval")
    assert (spike["interval_start"], spike["sampled_at"]) == (stamp(T+610), stamp(T+620))
    assert (spike["value"], spike["baseline"], spike["threshold"]) == (170_000, 2000, 4000)
    assert spike["combined"]["value"] == 173_000
    assert spike["history_count"] == 24 and spike["inbound"] == "212500"


@pytest.mark.parametrize("pair,expected", [
    ((0, 0), []), ((0, 2000), []), ((0, 2400), [("tx","low")]),
    ((0, 4000), [("tx","medium")]), ((1600, 1600), [("rate","low")]),
    ((8000, 4000), [("rx","high"), ("tx","medium")]),
])
def test_zero_baseline_floor_direction_and_combined_dedup(db, pair, expected):
    add(db, 0, [(0, 0)] * 8 + [pair])
    assert [(a["metric"], a["severity"]) for a in read(db, 90)["observations"]] == expected


def test_busy_reverse_direction_does_not_mask_spike(db):
    add(db, 0, [(1000, 100_000)] * 8 + [(6000, 95_000)])
    item, = read(db, 90)["observations"]
    assert item["metric"] == "rx" and "combined" not in item


def test_history_needs_eight_real_prior_intervals_not_invalid_or_other_source(db):
    add(db, -90, [(0, 0)] * 7 + [None])
    add(db, -10, [(0, 0)], source="live")
    add(db, 0, [(12_000, 0)])
    assert read(db, 90)["observations"] == []
    add(db, -10, [(0, 0)])
    item, = read(db, 90)["observations"]
    assert item["history_count"] == 8 and item["consecutive"] == 1


def test_gap_breaks_streak_and_long_gap_discards_stale_reference(db):
    add(db, 0, [(1000, 0)] * 12 + [(40_000, 0)] * 2 + [None, (40_000, 0)])
    add(db, 170, [(40_000, 0)])
    add(db, 1100, [(40_000, 0)])
    row = read(db, 1200, 120)
    assert [p["consecutive"] for p in row["observations"]] == [1, 2, 1, 1]
    assert sum(p["gap_s"] for p in row["points"]) == 1200 - row["now"]["covered"]


def test_noise_and_permanent_step_do_not_create_endless_peaks(db):
    add(db, 0, [(2000, 0), (8000, 0)] * 12 + [(12_000, 0)] + [(80_000, 0)] * 30)
    assert all(25 <= p["slot"] < 40 for p in read(db, 550, 55)["observations"])


def test_missing_time_is_split_but_bytes_are_counted_once_by_end_time(db):
    add(db, 8, [(8000, 4000)], step=18)
    row = read(db, 30, 3)
    assert [p["gap_s"] for p in row["points"]] == [8, 0, 4]
    assert [p.get("inbound") for p in row["points"]] == [None, None, "18000"]
    assert row["points"][2]["rate"] == row["now"]["rate"] == 12000
