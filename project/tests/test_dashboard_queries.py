"""Regression checks for the operations dashboard's latest-only reads."""
import asyncio
import sqlite3
from contextlib import contextmanager
from dataclasses import replace

from httpx import ASGITransport, AsyncClient

from app.core.config import Settings
from app.main import create_app
from app.modules.discovery import store_inventory


FIRST = "2026-10-13T09:00:00Z"
LAST = "2026-10-13T09:01:00Z"


async def _exercise(tmp_path, verify):
    app = create_app(replace(Settings(), db_path=tmp_path / "dashboard.sqlite3",
                             enable_live=False, poll_interval_s=0))
    async with app.router.lifespan_context(app):
        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test/api/v1/") as client:
            await verify(app.state.database, client)


def test_latest_discoveries_and_addresses_keep_ties_failures_and_pagination(tmp_path):
    async def verify(database, client):
        with database.connect() as db:
            db.executemany("""INSERT INTO interfaces(interface_id,device_id,if_index,query_status,data_source)
                              VALUES (?,?,1,'ok','live')""",
                           [(device + ":1", device) for device in ("r-0-1", "r-0-2")])

        def address(device, suffix):
            return {"interface_id": device + ":1", "if_index": 1, "address": f"192.0.2.{suffix}",
                    "mask": "255.255.255.0", "network": "192.0.2.0/24"}

        store_inventory(database, "r-0-1", LAST, [address("r-0-1", 1)])
        failed = store_inventory(database, "r-0-1", LAST, [], status="timeout", issues=["lost"])
        latest = store_inventory(database, "r-0-2", LAST, [address("r-0-2", 3), address("r-0-2", 2)])
        store_inventory(database, "r-0-2", FIRST, [address("r-0-2", 4)])
        data = (await client.get("network-discoveries?latest=true&limit=1")).json()["data"]
        assert data["total"] == 2 and data["items"][0]["discovery_id"] == failed["discovery_id"]
        assert data["items"][0]["issues"] == ["lost"]
        data = (await client.get("network-discoveries?latest=true&device_id=r-0-2")).json()["data"]
        assert data["total"] == 1 and data["items"][0]["discovery_id"] == latest["discovery_id"]
        data = (await client.get("interface-addresses?latest=true&offset=1&limit=1")).json()["data"]
        assert data["total"] == 2 and [row["address"] for row in data["items"]] == ["192.0.2.3"]
        data = (await client.get("interface-addresses?latest=true&device_id=r-0-1")).json()["data"]
        assert data["total"] == 0 and data["items"] == []
        assert (await client.get("interface-addresses")).json()["data"]["total"] == 4

    asyncio.run(_exercise(tmp_path, verify))


def test_latest_reads_do_not_scale_with_discovery_history(tmp_path, monkeypatch):
    async def verify(database, client):
        with database.connect() as db:
            db.execute("""INSERT INTO interfaces(interface_id,device_id,if_index,query_status,data_source)
                          VALUES ('r-0-1:1','r-0-1',1,'ok','live')""")
            db.executemany("""INSERT INTO network_discoveries(device_id,sampled_at,query_status,issues,data_source)
                              VALUES ('r-0-1',?,'ok','[]','live')""", [(FIRST,)] * 5000)
            db.execute("""INSERT INTO interface_addresses
                          (discovery_id,device_id,interface_id,if_index,address,mask,network,sampled_at,data_source)
                          SELECT discovery_id,device_id,'r-0-1:1',1,'192.0.2.1','255.255.255.0',
                                 '192.0.2.0/24',sampled_at,'live' FROM network_discoveries""")
        connect = database.connect

        @contextmanager
        def limited(**kwargs):
            with connect(**kwargs) as db:
                # Abort a table scan using a SQLite instruction budget, not wall time.
                db.set_progress_handler(lambda: 1, 10000)
                yield db

        monkeypatch.setattr(database, "connect", limited)
        for resource in ("network-discoveries", "interface-addresses"):
            data = (await client.get(resource + "?latest=true")).json()["data"]
            assert data["total"] == 1 and data["items"][0]["discovery_id"] == 5000

    asyncio.run(_exercise(tmp_path, verify))


def test_snapshot_summary_omits_content_at_sql_level_and_preserves_filters(tmp_path, monkeypatch):
    async def verify(database, client):
        with database.connect() as db:
            db.executemany("""INSERT INTO config_snapshots(device_id,sampled_at,content,data_source)
                              VALUES (?,?,'{"interfaces":{}}','live')""",
                           [("r-0-1", FIRST), ("r-0-2", FIRST), ("r-0-1", FIRST), ("r-0-1", LAST)])
            assert [r[2] for r in db.execute("PRAGMA index_info(idx_snapshot_device_id)")] == [
                "device_id", "snapshot_id"]
        params = {"device_id": "r-0-1", "limit": 1, "offset": 1, "from": FIRST, "to": LAST}
        full = (await client.get("config-snapshots", params=params)).json()["data"]
        assert full["items"][0].pop("content") == {"interfaces": {}}
        connect = database.connect

        @contextmanager
        def without_content(**kwargs):
            with connect(**kwargs) as db:
                def guard(action, table, column, *_):
                    if action == sqlite3.SQLITE_READ and table == "config_snapshots" and column == "content":
                        return sqlite3.SQLITE_DENY
                    return sqlite3.SQLITE_OK

                db.set_authorizer(guard)
                yield db

        monkeypatch.setattr(database, "connect", without_content)
        short = (await client.get("config-snapshots", params={**params, "summary": True})).json()
        assert short["data_source"] == "live" and short["data"] == full
        assert full["total"] == 2 and full["items"] == [
            {"snapshot_id": 1, "device_id": "r-0-1", "sampled_at": FIRST, "data_source": "live"}]

    asyncio.run(_exercise(tmp_path, verify))
