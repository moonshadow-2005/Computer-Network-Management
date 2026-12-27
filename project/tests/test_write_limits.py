from __future__ import annotations

import asyncio
from dataclasses import replace

import pytest
from httpx import ASGITransport, AsyncClient

from app.core.config import Settings
from app.core.db import Database
from app.main import create_app
from app.modules.write_limits import WriteLimiter

TOKEN = "test-token"


@pytest.fixture
def database(tmp_path):
    db = Database(tmp_path / "nms.sqlite3")
    db.initialize()
    return db


def _settings(database):
    return replace(Settings(), db_path=database.path)


async def _get_limits(client):
    return await client.get("/api/v1/settings/write-limits", headers={"X-Admin-Token": TOKEN})


def test_write_limits_require_token_and_expose_defaults(database, monkeypatch):
    monkeypatch.setenv("NMS_API_TOKEN", TOKEN)
    settings = _settings(database)

    async def verify():
        app = create_app(settings)
        async with app.router.lifespan_context(app):
            async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
                assert (await client.get("/api/v1/settings/write-limits")).status_code == 401
                response = await _get_limits(client)
                assert response.status_code == 200
                data = response.json()["data"]
                assert data["global_enabled"] is True
                assert data["updated_at"] is None
                scopes = {item["scope"]: item for item in data["scopes"]}
                assert set(scopes) == {"remediation", "events_ack", "risks_ack", "baselines", "probe",
                                       "iperf", "collect", "settings"}
                assert scopes["events_ack"]["limit"] == scopes["events_ack"]["default_limit"] == 30
                assert scopes["events_ack"]["window_s"] == 60
                assert "metadata" in data["persistence"]
                # A wrong token is still rejected before any counter logic runs.
                assert (await client.get("/api/v1/settings/write-limits",
                                         headers={"X-Admin-Token": "wrong"})).status_code == 401

    asyncio.run(verify())


def test_write_limit_returns_429_with_retry_after_and_persists_config(database, monkeypatch):
    monkeypatch.setenv("NMS_API_TOKEN", TOKEN)
    settings = _settings(database)

    async def verify():
        app = create_app(settings)
        async with app.router.lifespan_context(app):
            async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
                tuned = await client.put("/api/v1/settings/write-limits", headers={"X-Admin-Token": TOKEN},
                                         json={"global_enabled": True,
                                               "scopes": {"baselines": {"enabled": True, "limit": 2,
                                                                        "window_s": 60}}})
                assert tuned.status_code == 200
                data = tuned.json()["data"]
                assert data["updated_by"]
                baseline = {"device_id": "host-1", "port": 22, "allowed": True, "note": "test"}
                for _ in range(2):
                    assert (await client.post("/api/v1/service-baselines",
                                              headers={"X-Admin-Token": TOKEN}, json=baseline)).status_code == 200
                blocked = await client.post("/api/v1/service-baselines",
                                            headers={"X-Admin-Token": TOKEN}, json=baseline)
                assert blocked.status_code == 429
                assert blocked.json()["error"]["code"] == "RATE_LIMITED"
                assert int(blocked.headers["Retry-After"]) >= 1
                # Other scopes and other authenticated reads are unaffected.
                assert (await client.get("/api/v1/service-baselines")).status_code == 200
                assert (await client.get("/api/v1/events", params={"limit": 1},
                                         headers={"X-Admin-Token": TOKEN})).status_code == 200
                # The configuration is stored in the metadata table ...
                stored = database.row("SELECT value FROM metadata WHERE key='write_rate_limits'")
                assert stored and '"limit": 2' in stored["value"]
                # ... and a fresh app instance (simulating a restart) reads it
                # back and starts with empty counters.
                restarted = create_app(settings)
                async with restarted.router.lifespan_context(restarted):
                    async with AsyncClient(transport=ASGITransport(app=restarted),
                                           base_url="http://test") as fresh:
                        data = (await _get_limits(fresh)).json()["data"]
                        scopes = {item["scope"]: item for item in data["scopes"]}
                        assert scopes["baselines"]["limit"] == 2
                        assert data["updated_by"]
                        for _ in range(2):
                            assert (await fresh.post("/api/v1/service-baselines",
                                                     headers={"X-Admin-Token": TOKEN},
                                                     json=baseline)).status_code == 200

    asyncio.run(verify())


def test_write_limits_validation_and_disable_switch(database, monkeypatch):
    monkeypatch.setenv("NMS_API_TOKEN", TOKEN)
    settings = _settings(database)

    async def verify():
        app = create_app(settings)
        async with app.router.lifespan_context(app):
            async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
                invalid = await client.put("/api/v1/settings/write-limits", headers={"X-Admin-Token": TOKEN},
                                           json={"scopes": {"not_a_scope": {"limit": 5, "window_s": 60}}})
                assert invalid.status_code == 422
                assert "未知的限流范围" in invalid.json()["error"]["message"]
                too_small = await client.put("/api/v1/settings/write-limits", headers={"X-Admin-Token": TOKEN},
                                             json={"scopes": {"events_ack": {"limit": 0, "window_s": 60}}})
                assert too_small.status_code == 422
                # Disable the per-scope limit: writes keep working past the limit.
                await client.put("/api/v1/settings/write-limits", headers={"X-Admin-Token": TOKEN},
                                 json={"scopes": {"baselines": {"enabled": False, "limit": 1, "window_s": 60}}})
                baseline = {"device_id": "host-1", "port": 22, "allowed": True}
                for _ in range(3):
                    assert (await client.post("/api/v1/service-baselines",
                                              headers={"X-Admin-Token": TOKEN}, json=baseline)).status_code == 200
                # The global switch turns every scope off.
                await client.put("/api/v1/settings/write-limits", headers={"X-Admin-Token": TOKEN},
                                 json={"global_enabled": False,
                                       "scopes": {"baselines": {"enabled": True, "limit": 1, "window_s": 60}}})
                for _ in range(3):
                    assert (await client.post("/api/v1/service-baselines",
                                              headers={"X-Admin-Token": TOKEN}, json=baseline)).status_code == 200

    asyncio.run(verify())


def test_limiter_counts_per_actor_and_scope(database):
    limiter = WriteLimiter(database)
    now = [0.0]
    limiter._clock = lambda: now[0]
    limiter.update({"scopes": {"baselines": {"enabled": True, "limit": 2, "window_s": 10}}}, "actor-a")
    limiter.check("actor-a", "baselines")
    limiter.check("actor-a", "baselines")
    with pytest.raises(Exception) as caught:
        limiter.check("actor-a", "baselines")
    assert getattr(caught.value, "retry_after", 0) == 10
    # Other actor and other scope have their own counters.
    limiter.check("actor-b", "baselines")
    limiter.check("actor-a", "events_ack")
    now[0] = 10.5
    limiter.check("actor-a", "baselines")
