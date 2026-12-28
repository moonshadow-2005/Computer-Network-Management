"""Generate isolated exports through ASGI. The verifier itself uses only the standard library."""
import asyncio
import csv
import json
from zipfile import ZIP_DEFLATED, ZipFile

from httpx import ASGITransport, AsyncClient
import pytest

from app.core.config import Settings
from app.core.db import Database
from app.demo import load_demo
from app.main import create_app
from app.modules.perf_accounting import record_counter
from tools.verify_traffic import main, verify


def at(second):
    return f"2026-10-13T09:00:{second:02d}Z"


def capture(root, start=0, end=10, direction="both"):
    path = root / "demo.sqlite3"
    load_demo(path)
    db = Database(path)
    for second in (20, 30):
        record_counter(db, "sample-router:1", 1, 1, at(second), 2000, 0, "sample")

    async def run():
        app = create_app(Settings(db_path=path))
        params = {"interface_id": "sample-router:1", "from": at(start), "to": at(end), "direction": direction}
        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
            for name in ("traffic", "traffic/export.csv", "metrics", "counter-samples"):
                query = params if name.startswith("traffic") else {"interface_id": params["interface_id"]}
                response = await client.get("/api/v1/" + name, params=query)
                response.raise_for_status()
                (root / name.split("/")[-1]).write_bytes(response.content)

    asyncio.run(run())


def edit(root, name, change):
    path = root / name
    payload = json.loads(path.read_text())
    change(payload["data"])
    path.write_text(json.dumps(payload))


def test_recompute_delta_coverage_reset_and_true_zero(tmp_path, capsys):
    capture(tmp_path, 0, 30)
    result = verify(tmp_path)
    assert (result["state"], result["covered_s"], result["uncovered_s"]) == ("partial", 20, 10)
    assert result["in_bytes"] == "125" and result["out_bytes"] == "250"
    assert result["in_avg_bps"] == 50 and result["out_avg_bps"] == 100
    assert [row["out_bps"] for row in result["intervals"]] == [200, 0]
    assert result["excluded"] == [{"metric_id": 3, "reason": "counter_reset_or_wrap"}]
    assert main([str(tmp_path), "--require-complete"]) == 1
    assert json.loads(capsys.readouterr().out)["state"] == "partial"


@pytest.mark.parametrize("start,end,expected", [(1, 9, ["crosses_window_boundary"]), (31, 44, [])])
def test_no_usable_intervals_are_not_zero(tmp_path, start, end, expected):
    capture(tmp_path, start, end)
    result = verify(tmp_path)
    assert result["state"] == "no_data" and result["out_bytes"] is None
    assert [item["reason"] for item in result["excluded"]] == expected


def test_legacy_single_direction_export(tmp_path, capsys):
    capture(tmp_path, direction="out")
    edit(tmp_path, "traffic", lambda d: [d.pop(k) for k in ("covered_s", "uncovered_s", "in_avg_bps", "out_avg_bps")])
    path = tmp_path / "export.csv"
    with path.open(encoding="utf-8-sig", newline="") as stream:
        rows = list(csv.reader(stream))
    with path.open("w", encoding="utf-8-sig", newline="") as stream:
        csv.writer(stream).writerows(row[:12] for row in rows)
    assert main([str(tmp_path), "--require-complete"]) == 0
    result = json.loads(capsys.readouterr().out)
    assert result["in_bytes"] is None and result["out_bytes"] == "250"
    assert result["intervals"][0]["source_sample_ids"] == [1, 2]


@pytest.mark.parametrize("name,change", [
    ("metrics", lambda d: d.update(offset=1)),
    ("counter-samples", lambda d: d.update(total=1000)),
    ("counter-samples", lambda d: d["items"][-1].update(invalid_reason="counter_reset_or_wrap")),
    ("counter-samples", lambda d: d["items"][-2].update(invalid_reason="query_failed")),
    ("counter-samples", lambda d: d["items"][-1].update(out_octets="9007199254741994")),
    ("counter-samples", lambda d: d["items"][-1].update(data_source="live")),
    ("metrics", lambda d: d["items"][-2].update(in_rate_bps=99.999)),
    ("metrics", lambda d: d["items"][-2].update(source_sample_ids=[2, 1])),
    ("traffic", lambda d: d.update(coverage_pct=99.99)),
    ("traffic", lambda d: d.update(in_avg_bps=107)),
    ("traffic", lambda d: d.update(metric_sample_ids=[999])),
])
def test_unverifiable_or_disagreeing_inputs_are_nonzero(tmp_path, capsys, name, change):
    capture(tmp_path)
    edit(tmp_path, name, change)
    assert main([str(tmp_path)]) == 1
    assert not json.loads(capsys.readouterr().out)["ok"]


@pytest.mark.parametrize("before,after", [(b",250,", b",251,"), (b",200.0", b",201.0")])
def test_bad_and_missing_csv(tmp_path, before, after):
    capture(tmp_path)
    path = tmp_path / "export.csv"
    path.write_bytes(path.read_bytes().replace(before, after))
    with pytest.raises(ValueError, match="CSV"):
        verify(tmp_path)
    path.unlink()
    assert main([str(tmp_path)]) == 1


def test_missing_predecessor_in_otherwise_complete_page(tmp_path):
    capture(tmp_path)

    def omit_start(page):
        page["items"].pop()
        page["total"] -= 1

    edit(tmp_path, "counter-samples", omit_start)
    with pytest.raises(ValueError, match="原始计数缺失"):
        verify(tmp_path)


def test_verified_zero_is_exported_numerically(tmp_path):
    capture(tmp_path, 20, 30)
    data = verify(tmp_path)
    assert data["complete"] and data["in_bytes"] == data["out_bytes"] == "0"
    assert data["in_avg_bps"] == data["out_avg_bps"] == 0


def test_zip_and_directory_match_without_extraction(tmp_path, capsys):
    page = tmp_path / "separate"
    page.mkdir()
    capture(page)
    path = tmp_path / "evidence.zip"
    with ZipFile(path, "w", compression=ZIP_DEFLATED) as archive:
        for name in ("metrics", "counter-samples", "traffic"):
            archive.write(page / name, name + ".json")
        archive.write(page / "export.csv", "export.csv")
    assert main([str(path), "--require-complete"]) == 0
    assert json.loads(capsys.readouterr().out) == verify(page)
    assert set(tmp_path.iterdir()) == {page, path}


@pytest.mark.parametrize("member", [None, "extra.txt", "subdir/traffic.json", "../traffic.json", "metrics.json"])
def test_zip_requires_four_unique_root_members(tmp_path, member):
    path = tmp_path / "evidence.zip"
    with ZipFile(path, "w") as archive:
        for name in ("metrics.json", "counter-samples.json", "export.csv"):
            archive.writestr(name, "")
        if member == "metrics.json":
            with pytest.warns(UserWarning, match="Duplicate"):
                archive.writestr(member, "")
        elif member:
            archive.writestr(member, "")
    with pytest.raises(ValueError, match="ZIP 文件缺失"):
        verify(path)


def test_zip_total_size_checked_before_read(tmp_path, monkeypatch):
    path = tmp_path / "evidence.zip"
    with ZipFile(path, "w", compression=ZIP_DEFLATED) as archive:
        for name in ("metrics.json", "counter-samples.json", "traffic.json", "export.csv"):
            archive.writestr(name, b" " * (4 * 1024 * 1024 + 1))
    monkeypatch.setattr(ZipFile, "open", lambda *_: pytest.fail("oversized archive opened"))
    with pytest.raises(ValueError, match="16 MiB"):
        verify(path)


def test_truncated_zip_fails_cleanly(tmp_path, capsys):
    path = tmp_path / "truncated.zip"
    path.write_bytes(b"PK")
    assert main([str(path)]) == 1
    data = json.loads(capsys.readouterr().out)
    assert not data["ok"] and "ZIP" in data["error"]
