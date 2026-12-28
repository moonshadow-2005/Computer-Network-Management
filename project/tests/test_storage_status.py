from types import SimpleNamespace

from app.core.db import Database
from app.modules import analytics


def test_budget_handles_low_space_missing_stats_and_wal(tmp_path, monkeypatch):
    p = tmp_path / "main.sqlite3"
    monkeypatch.setattr(analytics.shutil, "disk_usage", lambda _: SimpleNamespace(free=200))
    assert analytics._storage(p, 100, 10) == {
        "wal_bytes": 0, "free_bytes": 200, "reserve_bytes": 200, "reusable_bytes": 10, "state":"ok"}
    p.with_name(p.name + "-wal").write_bytes(b"abc")
    low = analytics._storage(p, 100, 10)
    assert low["state"] == "low" and low["reserve_bytes"] == 203 and low["wal_bytes"] == 3
    def unavailable(_):
        raise PermissionError
    monkeypatch.setattr(analytics.shutil, "disk_usage", unavailable)
    unknown = analytics._storage(p, 100, 10)
    assert unknown["free_bytes"] is None and unknown["state"] == "unknown"


def test_storage_does_not_disclose_paths_or_write_history(tmp_path):
    db = Database(tmp_path / "health.sqlite3")
    db.initialize()
    result = analytics.monitoring(db, 15)
    storage = result["storage"]
    assert str(tmp_path) not in str(storage)
    assert storage["reserve_bytes"] == 2 * result["database_bytes"] + storage["wal_bytes"]
    assert storage["free_bytes"] >= 0 and 0 <= storage["reusable_bytes"] <= result["database_bytes"]
    assert not result["runs"]
