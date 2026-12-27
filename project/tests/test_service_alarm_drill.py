"""Service and access-policy tests use an isolated database and never open a socket."""
import pytest

from app.core.db import Database, decode
from app.modules.risk_audit import risk_events
from app.modules.security import record_service_check, record_snmp_access_risk, record_utilization_risk
from app.modules.perf_accounting import record_counter


@pytest.fixture
def db(tmp_path):
    database = Database(tmp_path / "services.db")
    database.initialize()
    with database.connect() as conn:
        conn.execute("INSERT INTO service_baselines(device_id,port,allowed) VALUES ('host-1',23,0)")
    return database


def test_controlled_tcp_observations_keep_sample_checks_out_of_live_history(db):
    steps = [("closed", "first_observed"), ("open", "opened"), ("open", None), ("closed", "closed")]
    for index, (observed, change) in enumerate(steps):
        result = record_service_check(db, "host-1", 23, observed)
        assert result["change_type"] == change
        if index == 1:
            before = db.rows("SELECT * FROM risks ORDER BY risk_id")
            assert len(before) == 2 and all(r["state"] == "open" for r in before)
            sample = record_service_check(db, "host-1", 23, "closed", data_source="sample")
            assert sample["change_type"] == "first_observed"
            assert db.rows("SELECT * FROM risks ORDER BY risk_id") == before
        if index == 2:
            result = record_service_check(db, "host-1", 23, "unavailable")
            assert result["change_type"] == "unavailable"
            assert len(db.rows("SELECT * FROM risks WHERE state='open'")) == 2
            record_service_check(db, "host-1", 23, "open", data_source="sample")
    records = db.rows("SELECT * FROM risks ORDER BY risk_id")
    assert len(records) == 4
    for row in records:
        live = row["data_source"] == "live"
        assert row["state"] == ("resolved" if live else "open")
        assert [e["action"] for e in risk_events(db, row["risk_id"])] == (
            ["created", "resolved"] if live else ["created"])
        if live and row["rule_id"] == "possible_telnet_service_tcp_23":
            evidence = decode(row["evidence"])
            assert "已关闭" in evidence["summary"] and not evidence["vulnerability_confirmed"]


def test_allowing_a_service_does_not_remove_an_independent_protocol_hint(db):
    record_service_check(db, "host-1", 23, "open")
    with db.connect() as conn:
        conn.execute("UPDATE service_baselines SET allowed=1 WHERE device_id='host-1' AND port=23")
    record_service_check(db, "host-1", 23, "open")
    assert {r["rule_id"]: r["state"] for r in db.rows("SELECT * FROM risks")} == {
        "unexpected_open_tcp_23": "resolved", "possible_telnet_service_tcp_23": "open"}
    record_service_check(db, "host-1", 23, "closed")
    assert not db.rows("SELECT * FROM risks WHERE state!='resolved'")


def test_live_default_access_and_utilization_never_reuse_sample_risks(db):
    with db.connect() as conn:
        conn.execute("""INSERT INTO interfaces(interface_id,device_id,if_index,query_status,data_source)
                        VALUES ('r-0-1:2','r-0-1',2,'ok','live')""")
        conn.executemany("""INSERT INTO risks(device_id,rule_id,level,state,first_seen,last_seen,evidence,data_source)
                            VALUES ('r-0-1',?,'warning','open','2026-12-26T08:00:00Z','2026-12-26T08:00:00Z','{}','sample')""",
                         [("snmp_common_default_read_access",), ("high_utilization_r-0-1:2",)])
    before = db.rows("SELECT * FROM risks ORDER BY risk_id")
    assert record_snmp_access_risk(db, "r-0-1", "2026-12-26T08:01:00Z", False) is None
    risk = record_snmp_access_risk(db, "r-0-1", "2026-12-26T08:01:01Z", True)
    assert record_snmp_access_risk(db, "r-0-1", "2026-12-26T08:01:02Z", False) == risk
    for index, value in enumerate((0, 1_000_000, 2_000_000, 3_000_000, 3_000_005)):
        metric = record_counter(db, "r-0-1:2", value, 0, f"2026-12-26T08:01:{index * 10:02d}Z",
                                index * 1000, reference_speed_bps=1_000_000)
        record_utilization_risk(db, "r-0-1", "r-0-1:2", metric["metric_id"])
    assert db.rows("SELECT * FROM risks WHERE data_source='sample' ORDER BY risk_id") == before
    assert {r["rule_id"]: r["state"] for r in db.rows("SELECT * FROM risks WHERE data_source='live'")} == {
        "snmp_common_default_read_access": "open", "high_utilization_r-0-1:2": "resolved"}
