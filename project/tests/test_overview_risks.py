"""The global dashboard should not lose older unresolved risks behind history."""
import asyncio

from httpx import ASGITransport, AsyncClient

from app.core.config import Settings
from app.main import create_app


def test_overview_unresolved_independent_of_recent_page(tmp_path):
    async def exercise():
        app = create_app(Settings(db_path=tmp_path / "overview.sqlite3"))
        async with app.router.lifespan_context(app):
            with app.state.database.connect() as conn:
                rows = [("acknowledged", "2026-12-07T00:00:00Z")]
                rows += [("open", f"2026-12-0{day}T00:00:00Z") for day in range(1, 7)]
                rows += [("resolved", "2026-12-08T00:00:00Z")] * 105
                conn.executemany(
                    """INSERT INTO risks(device_id,rule_id,level,state,first_seen,last_seen,evidence,data_source)
                    VALUES ('dev','fixture','warning',?,'2026-12-01T00:00:00Z',?,'{}','sample')""", rows)
            async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
                page = (await client.get("/api/v1/risks")).json()["data"]["items"]
                assert len(page) == 100 and all(r["state"] == "resolved" for r in page)
                overview = (await client.get("/api/v1/overview")).json()["data"]
                assert overview["counts"]["open_risks"] == 6
                assert overview["counts"]["unresolved_risks"] == 7
                recent = overview["recent_unresolved_risks"]
                assert [r["risk_id"] for r in recent] == [1, 7, 6, 5, 4]
                assert recent[0]["state"] == "acknowledged"
                assert all("evidence" not in r for r in recent)

    asyncio.run(exercise())
