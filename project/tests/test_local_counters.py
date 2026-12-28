import json
import subprocess
from datetime import datetime, timezone, timedelta
from types import SimpleNamespace

import pytest

from app.collectors import local
from app.core.config import Settings
from app.core.db import Database
from app.service import CollectorService


def adapter(ip="192.168.0.100", index=3, rx=1200, tx=400):
    return dict(ifindex=index, ifname=f"ens{index+1}", operstate="UP", flags=["UP"],
                addr_info=[{"local": ip, "family": "inet", "prefixlen": 24}],
                stats64={"rx": {"bytes": rx}, "tx": {"bytes": tx}})


@pytest.fixture
def live(tmp_path, monkeypatch):
    db = Database(tmp_path / "counter.sqlite3")
    db.initialize()
    device = db.row("SELECT * FROM devices WHERE device_id='dev'")
    collector = CollectorService(db, Settings(enable_live=True, poll_interval_s=15, snmp_community="fixture"))
    rows = [adapter(), adapter("192.168.0.101", 2)]
    def read(cmd, **kwargs):
        assert cmd == ["ip", "-j", "-s", "address", "show", "to", "192.168.0.100/32"]
        return SimpleNamespace(stdout=json.dumps(rows))
    monkeypatch.setattr(subprocess, "run", read)
    monkeypatch.setattr(local.time, "CLOCK_BOOTTIME", 7, raising=False)
    monkeypatch.setattr(local.time, "clock_gettime_ns", lambda _: 123_000_000_000, raising=False)
    now = datetime.now(timezone.utc).replace(microsecond=0)
    timestamps = [(now-timedelta(seconds=s)).isoformat().replace("+00:00","Z") for s in (55, 30, 27, 5)]
    monkeypatch.setattr("app.service.utc_now", iter(timestamps).__next__)
    return db, device, collector, rows


def test_local_both_lanes_observe_matching_lab_interface_only(live):
    db, device, collector, rows = live
    assert collector._local_interfaces(device)
    rows[0] = adapter(rx=2200, tx=900)
    collector._sample_rates()
    collector._sample_rates()  # within 8 s, suppressed
    rows[0] = adapter(rx=3, tx=6)
    collector._sample_rates()
    assert db.rows("SELECT interface_id FROM interfaces") == [{"interface_id":"dev:3"}]
    samples = db.rows("SELECT * FROM counter_samples ORDER BY sample_id")
    assert len(samples) == 3 and all(r["discontinuity_ticks"] is None for r in samples)
    first, second, reset = db.rows("SELECT * FROM metric_samples ORDER BY metric_id")
    assert not first["valid"] and not reset["valid"] and reset["invalid_reason"] == "counter_reset_or_wrap"
    assert second["valid"] and second["in_rate_bps"] == 320 and second["out_rate_bps"] == 160
    assert second["in_util_pct"] is None and second["data_source"] == "live"


def test_local_skip_missing_ambiguous_or_stale_evidence(live, monkeypatch):
    db, device, collector, rows = live
    del rows[0]["stats64"]
    assert collector._local_interfaces(device)
    rows[0] = adapter(index=4)
    collector._sample_rates()
    rows.append(adapter())
    collector._sample_rates()
    rows[0] = adapter("192.168.0.102")
    rows[2]["ifname"] = "other"
    collector._sample_rates()
    monkeypatch.setattr(local, "interfaces", lambda *_: (_ for _ in ()).throw(subprocess.TimeoutExpired("ip",3)))
    collector._sample_rates()
    assert not db.rows("SELECT * FROM counter_samples")


def test_local_never_reads_unregistered_or_sample_devices(live, monkeypatch):
    db, device, collector, rows = live
    monkeypatch.setattr(subprocess, "run", lambda *args, **kwargs: pytest.fail("unexpected ip request"))
    for fields in (dict(address="192.168.0.101"), dict(device_id="other"), dict(data_source="sample"), dict(role="test-host")):
        assert local.interfaces({**device, **fields}) == []
    for value in (None, -1, True, 2**64, "12"):
        assert local.counters(adapter(rx=value)) is None
    assert local.counters({**adapter(), "operstate":"DOWN"}) is None
