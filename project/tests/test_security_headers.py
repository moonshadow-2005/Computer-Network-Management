from __future__ import annotations

import asyncio
import re
from dataclasses import replace
from html import escape

from httpx import ASGITransport, AsyncClient

from app.core.config import Settings
from app.main import create_app


def test_security_headers_cache_and_compression(tmp_path):
    settings = replace(Settings(), db_path=tmp_path / "headers.sqlite3",
                       enable_live=False, poll_interval_s=0)

    async def verify():
        app = create_app(settings)
        async with app.router.lifespan_context(app):
            async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
                page = await client.get("/")
                assert page.status_code == 200
                assert page.headers["x-content-type-options"] == "nosniff"
                assert page.headers["referrer-policy"] == "no-referrer"
                assert page.headers["x-frame-options"] == "DENY"
                assert "frame-ancestors 'none'" in page.headers["content-security-policy"]
                assert page.headers["cache-control"] == "no-store"
                # The page must not rely on inline script/style under this policy.
                assert "<style" not in page.text and "onclick=" not in page.text

                api = await client.get("/api/v1/health")
                assert api.headers["x-content-type-options"] == "nosniff"
                assert api.headers["cache-control"] == "no-store"

                # The topology and dashboard must coexist after navigation changes.
                # Immutable assets need the release version to invalidate old browsers.
                version = api.json()["data"]["version"]
                ids = re.findall(r' id="([^"]+)"', page.text)
                assert len(ids) == len(set(ids))
                assert {"view-overview", "machine-topology", "machine-list", "dash-risks",
                        "dash-events", "config-tab-topology", "topology-detail"} <= set(ids)
                missing = await client.get("/events/999999")
                assert missing.status_code == 404
                assert missing.headers["x-content-type-options"] == "nosniff"
                for document, assets in (
                    (page, ("auth.js", "topology.js", "app.js", "views.js", "style.css", "assistant.js", "assistant.css",
                            "accounting.js", "pricing.css", "pricing-model.js", "pricing-data.js", "pricing.js", "performance-map.css", "performance-map.js", "iperf-evidence.js", "iperf-evidence.css")),
                    (missing, ("auth.js", "alert-detail.js", "style.css")),
                ):
                    for asset in assets:
                        url = f"/static/{asset}?v={version}"
                        assert f'"{escape(url)}"' in document.text
                        assert (await client.get(url)).status_code == 200

                static = await client.get("/static/app.js")
                assert static.headers["cache-control"] == "public, max-age=31536000, immutable"
                assert "default-src 'self'" in static.headers["content-security-policy"]

                compressed = await client.get("/static/app.js", headers={"accept-encoding": "gzip"})
                assert compressed.headers.get("content-encoding") == "gzip"
                # httpx decodes the body, so the asset must still be intact.
                assert "function table(" in compressed.text

                icon = await client.get("/favicon.ico")
                assert icon.status_code == 204

    asyncio.run(verify())
