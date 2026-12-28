"""Round trip dashboard exports through the independent offline verifier."""
import asyncio
import io
import json
from zipfile import ZipFile

import pytest
from httpx import ASGITransport, AsyncClient

from app.core.config import Settings
from app.core.db import Database
from app.demo import load_demo
from app.main import create_app
from app.modules import traffic_export
from app.modules.perf_accounting import record_counter
from tools.verify_traffic import verify


def at(second):
    return f"2026-10-13T09:00:{second:02}Z"


@pytest.fixture
def dashboard(tmp_path):
    path = tmp_path / "sample.sqlite3"
    load_demo(path)
    app = create_app(Settings(db_path=path))

    async def get(name="evidence.zip", *, start=0, end=10, interface="sample-router:1", direction="both"):
        params = {"from": at(start), "to": at(end), "interface_id": interface, "direction": direction}
        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
            return await client.get("/api/v1/traffic/" + name, params=params)

    return lambda *a, **kw: asyncio.run(get(*a, **kw)), Database(path)


@pytest.mark.parametrize("start,end,direction,state", [
    (0, 10, "both", "complete"), (0, 11, "in", "partial"), (1, 7, "out", "no_data"),
    (0, 6, "both", "no_data"), (10, 11, "both", "no_data"), (0, 20, "both", "partial"),
])
def test_http_zip_exact_csv_and_recomputed_counts(tmp_path, dashboard, start, end, direction, state):
    get, db = dashboard
    record_counter(db, "sample-router:1", 1, 2, at(20), 1010, 0, "sample")
    response = get(start=start, end=end, direction=direction)
    assert response.status_code == 200 and response.headers["content-type"] == "application/zip"
    assert response.headers["cache-control"] == "no-store"
    with ZipFile(io.BytesIO(response.content)) as archive:
        assert archive.read("export.csv") == get("export.csv", start=start, end=end, direction=direction).content
    path = tmp_path / "evidence.zip"
    path.write_bytes(response.content)
    result = verify(path)
    assert result["state"] == state
    assert result["direction"] == direction


def test_new_samples_cannot_split_export_snapshot(dashboard, tmp_path, monkeypatch):
    get, db = dashboard
    read = traffic_export.sample_pages

    def concurrent_read(*args):
        result = read(*args)
        record_counter(db, "sample-router:1", 1, 1, at(15), 1100, 0, "sample")
        return result

    monkeypatch.setattr(traffic_export, "sample_pages", concurrent_read)
    response = get(end=20)
    path = tmp_path / "evidence.zip"
    path.write_bytes(response.content)
    assert verify(path)["excluded"] == []
    assert db.row("SELECT count(*) AS n FROM metric_samples")["n"] == 3
    with ZipFile(path) as archive:
        assert json.loads(archive.read("metrics.json"))["data"]["total"] == 1


def test_export_rejects_invalid_or_excessive_requests(dashboard, monkeypatch):
    get, _ = dashboard
    assert get(start=10).status_code == 422
    assert get(direction="total").status_code == 422
    assert get(interface="unknown").status_code == 404
    monkeypatch.setattr(traffic_export, "MAX_INTERVALS", 0)
    assert get().status_code == 422
    assert get("export.csv").status_code == 200
