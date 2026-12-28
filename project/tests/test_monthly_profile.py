"""Observed and projected traffic remain separate on one Beijing calendar month."""
import asyncio
from datetime import datetime, timedelta, timezone
import sqlite3

import pytest
from httpx import ASGITransport, AsyncClient

from app.core.config import Settings
from app.core.db import Database
from app.main import create_app
from app.modules.monthly_profile import monthly_profile
from app.modules.perf_accounting import traffic_report


PORT = "r-0-1:1"
FEB = datetime(2024, 1, 31, 16, tzinfo=timezone.utc)
DAY = 86400
MONTH = 29 * DAY
PATH = "/api/v1/traffic/monthly-profile"


def at(seconds):
    return (FEB + timedelta(seconds=seconds)).isoformat().replace("+00:00", "Z")


@pytest.fixture
def db(tmp_path):
    database = Database(tmp_path / "monthly.sqlite3")
    database.initialize()
    with database.connect() as conn:
        conn.execute("""INSERT INTO interfaces(interface_id,device_id,if_index,query_status,data_source)
                        VALUES(?, 'r-0-1', 1, 'ok', 'live')""", (PORT,))
    return database


def seed(db, rows, source="live"):
    with db.connect() as conn:
        conn.executemany("""INSERT INTO metric_samples(interface_id,interval_start,sampled_at,
            in_delta_bytes,out_delta_bytes,valid,source_sample_ids,data_source)
            VALUES(?,?,?,?,?,1,'[]',?)""",
            ((PORT, at(a), at(b), str(rx), str(tx), source) for a, b, rx, tx in rows))


def profile(db, start, end, direction="both"):
    return monthly_profile(db, PORT, at(start), at(end), direction)


@pytest.mark.parametrize("direction,amount", [("in", 2**53 + 1), ("out", 0), ("both", 2**53 + 1)])
def test_profile_and_traffic_report_agree_on_whole_valid_deltas(db, direction, amount):
    seed(db, [(-1, 1, 9, 8), (1, 10, 2**53 + 1, 0), (10, 71, 12, 3),
              (71, 80, 10, -1), (80, 90, 33, 44), (90, 99, 3, 4)])
    with db.connect() as conn:
        conn.execute("UPDATE metric_samples SET invalid_reason='counter_reset_or_wrap' WHERE metric_id=5")
    traffic = traffic_report(db, PORT, at(0), at(98))
    result = profile(db, 0, 98, direction)
    assert result["sample_bytes"] == str(amount)
    assert result["sample_covered_s"] == traffic["covered_s"] == 9
    assert result["sample_intervals"] == len(traffic["metric_sample_ids"]) == 1
    # The final interval crosses the sample boundary but fits the month.
    assert result["month_intervals"] == 2 and result["month_covered_s"] == 18
    assert result["p95_bps"] is None and result["excess_bytes"] is None


def test_no_double_counting_and_exact_weighted_threshold(db):
    seed(db, [(i, i + 1, 1, 0) for i in range(19)])
    # The same 19 intervals occur in both windows; scaling never creates observations.
    assert profile(db, 0, 19)["p95_bps"] is None
    seed(db, [(19, 20, 10, 0)])
    result = profile(db, 0, 20)
    assert result["month_bytes"] == result["sample_bytes"] == "29"
    assert result["peak_bps"] == 80 and result["p95_bps"] == 8
    assert result["excess_bytes"] == MONTH / 20 * 9
    with db.connect() as conn:
        conn.execute("UPDATE metric_samples SET sampled_at=?,in_delta_bytes='20' WHERE metric_id=20", (at(21),))
    weighted = profile(db, 0, 21)
    assert weighted["p95_bps"] == 80 and weighted["excess_bytes"] == 0


def test_month_with_prior_spike_retains_observations_and_fills_only_gaps(db):
    seed(db, [(0, 10, 1000, 0)] + [(i, i + 1, 1, 2) for i in range(10, 29)])
    result = profile(db, 10, 29)
    assert result["month_intervals"] == 20 and result["sample_intervals"] == 19
    assert result["month_bytes"] == "1057" and result["sample_bytes"] == "57"
    assert result["peak_bps"] == 800 and result["p95_bps"] == 24
    assert result["excess_bytes"] == 970


def test_cross_month_sample_can_fill_an_unobserved_month(db):
    seed(db, [(-20, -10, 0, 0), (-10, 3, 13, 0)])
    prior = profile(db, -20, 0)
    assert prior["month_to"] == at(0) and len(prior["days"]) == 31
    assert prior["sample_bytes"] == "0" and prior["peak_bps"] == 0
    current = profile(db, -20, 3)
    assert current["sample_bytes"] == "13" and current["sample_covered_s"] == 23
    assert current["month_bytes"] == "0" and current["month_covered_s"] == 0
    assert current["peak_bps"] == 8 and len(current["days"]) == 29


def test_earlier_monthly_observations_cannot_silently_change_sample_source(db):
    seed(db, [(0, 10, 1, 1)], "sample")
    seed(db, [(10, 20, 1, 1)])
    with pytest.raises(ValueError, match="同一来源"):
        profile(db, 10, 20)


def test_scan_ceiling_is_explicit_even_when_some_rows_are_invalid(db, monkeypatch):
    monkeypatch.setattr("app.modules.monthly_profile._MAX_ROWS", 2)
    seed(db, [(0, 1, 1, 2), (1, 2, 1, 2)])
    assert profile(db, 0, 2)["sample_intervals"] == 2
    seed(db, [(2, 3, 1, -1)])
    with pytest.raises(ValueError, match="上限"):
        profile(db, 0, 2)


def test_midnight_split_keeps_integer_remainder_and_daily_coverage(db):
    seed(db, [(DAY - 2, DAY + 3, 11, 0)])
    result = profile(db, DAY - 2, DAY + 3)
    assert result["days"][:2] == [
        {"bytes": "4", "covered_s": 2, "recovered_bytes": "0", "recovered_s": 0},
        {"bytes": "7", "covered_s": 3, "recovered_bytes": "0", "recovered_s": 0},
    ]
    assert sum(int(day["bytes"]) for day in result["days"]) == int(result["month_bytes"])
    assert sum(day["covered_s"] for day in result["days"]) == result["month_covered_s"]


def test_fully_observed_leap_month_ignores_prior_sample_spike(db):
    seed(db, [(-10, 0, 100000, 0)])
    seed(db, ((i, i + 60, 60, 0) for i in range(0, MONTH, 60)))
    result = profile(db, -10, 60)
    assert (result["month_from"], result["month_to"]) == (at(0), at(MONTH))
    assert result["sample_bytes"] == "100060"
    assert result["month_covered_s"] == MONTH and result["month_bytes"] == str(MONTH)
    assert result["peak_bps"] == result["p95_bps"] == 8
    assert result["excess_bytes"] == 0
    assert result["days"] == [
        {"bytes": str(DAY), "covered_s": DAY, "recovered_bytes": "0", "recovered_s": 0}
    ] * 29


def test_http_contract_and_snapshot(db, monkeypatch):
    seed(db, [(0, 5, 1, 2)])
    app = create_app(Settings(db_path=db.path))
    sql = []
    original = sqlite3.connect

    def traced(*args, **kwargs):
        conn = original(*args, **kwargs)
        conn.set_trace_callback(sql.append)
        return conn

    monkeypatch.setattr(sqlite3, "connect", traced)

    async def check():
        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
            params = {"interface_id": PORT, "from": "2024-02-01T00:00:00+08:00", "to": at(5)}

            async def request(**updates):
                return await client.get(PATH, params={**params, **updates})

            response = await request()
            assert response.status_code == 200
            data = response.json()["data"]
            assert response.json()["data_source"] == data["data_source"] == "live"
            assert data["from"] == at(0) and data["to"] == at(5)
            assert data["sample_bytes"] == "3" and data["direction"] == "both"
            assert "metric_sample_ids" not in data
            assert sql.count("BEGIN") == sql.count("PRAGMA query_only=ON") == 1
            assert sum("FROM metric_samples" in s for s in sql) == 1
            assert (await request(interface_id="absent")).status_code == 404
            assert (await request(direction="sum")).status_code == 422
            assert (await request(to=at(62 * DAY + 1))).status_code == 422
            assert (await request(to=at(0))).status_code == 422
            assert (await request(to=at(2))).status_code == 422
            seed(db, [(5, 10, 1, 2)], "sample")
            assert (await request(to=at(10))).status_code == 422
            assert (await request()).status_code == 422  # mixed month beyond sample
            with db.connect() as conn:
                conn.execute("UPDATE metric_samples SET data_source='live', interval_start=? WHERE metric_id=2",
                             (at(4),))
            assert (await request()).status_code == 503
    asyncio.run(check())
