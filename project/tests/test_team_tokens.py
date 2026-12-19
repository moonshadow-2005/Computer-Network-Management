"""Independent DEV web administrators, using only ASGI and a temporary database."""
import asyncio
from contextlib import asynccontextmanager
import hashlib
import os
import secrets

import pytest
from httpx import ASGITransport, AsyncClient

from app.core.config import Settings
from app.main import create_app
from app.modules import team_auth


pytestmark = pytest.mark.skipif(os.name != "posix", reason="DEV admin registry requires POSIX file protections")
PRIMARY = "fixture-primary"
STATUS = "/api/v1/auth/status"
LIMITS = "/api/v1/settings/write-limits"
BASELINES = "/api/v1/service-baselines"
RULE = {"device_id": "host-1", "port": 22, "allowed": True}


def _headers(token):
    return {"X-Admin-Token": token}


def _digest(token):
    return hashlib.sha256(token.encode("ascii")).hexdigest()


@pytest.fixture
def team(tmp_path, monkeypatch):
    path = tmp_path / "admins.sha256"
    tokens = ["nms2_" + secrets.token_urlsafe(32) for _ in range(3)]
    path.write_text("".join(f"member-{i} {_digest(t)}\n" for i, t in enumerate(tokens, 1)), encoding="ascii")
    path.chmod(0o600)
    monkeypatch.setattr(team_auth, "DEFAULT_REGISTRY", path)
    monkeypatch.setenv("NMS_API_TOKEN", PRIMARY)
    return path, tokens


@asynccontextmanager
async def _client(tmp_path, live=True):
    app = create_app(Settings(db_path=tmp_path / "team.sqlite3", enable_live=live, poll_interval_s=0))
    async with app.router.lifespan_context(app):
        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
            yield client


def test_admins_share_permissions_but_have_independent_write_limits(tmp_path, team):
    _, tokens = team

    async def verify():
        async with _client(tmp_path) as client:
            # A teammate can also change the settings used by all four administrators.
            policy = {"scopes": {"baselines": {"limit": 1, "window_s": 60}}}
            assert (await client.put(LIMITS, headers=_headers(tokens[0]), json=policy)).status_code == 200
            for token in [PRIMARY, *tokens]:
                headers = _headers(token)
                status = await client.get(STATUS, headers=headers)
                assert status.json()["data"]["authenticated"] is True
                assert (await client.get(LIMITS, headers=headers)).status_code == 200
                assert (await client.post(BASELINES, headers=headers, json=RULE)).status_code == 200
                assert (await client.post(BASELINES, headers=headers, json=RULE)).status_code == 429

    asyncio.run(verify())


def test_registry_revocation_applies_to_reads_and_writes_without_restart(tmp_path, team):
    path, tokens = team

    async def verify():
        async with _client(tmp_path) as client:
            first, second = map(_headers, tokens[:2])
            assert (await client.get(STATUS, headers=first)).status_code == 200
            path.write_text(f"member-2 {_digest(tokens[1])}\n", encoding="ascii")
            assert (await client.get(STATUS, headers=first)).status_code == 401
            assert (await client.post(BASELINES, headers=first, json=RULE)).status_code == 401
            assert (await client.get(STATUS, headers=second)).status_code == 200
            path.unlink()
            assert (await client.get(LIMITS, headers=second)).status_code == 401
            assert (await client.get(STATUS, headers=_headers(PRIMARY))).status_code == 200

    asyncio.run(verify())


def test_registry_rejects_hash_as_token_and_invalid_files(tmp_path, team):
    path, tokens = team

    async def verify():
        async with _client(tmp_path) as client:
            for invalid in (_digest(tokens[0]), "nms2_" + secrets.token_urlsafe(32), "member-1", ""):
                assert (await client.get(STATUS, headers=_headers(invalid))).status_code == 401
            assert (await client.get(STATUS)).status_code == 401
            original = path.read_bytes()
            for extra in (b"\n", b"member-1 malformed\n", b"\xff\xfe",
                          f"member-1 {_digest('different')}\n".encode(),
                          f"member-4 {_digest(tokens[0])}\n".encode()):
                # A valid leading record must not bypass a later configuration error.
                path.write_bytes(original + extra)
                assert (await client.get(STATUS, headers=_headers(tokens[0]))).status_code == 401
                assert (await client.get(STATUS, headers=_headers(PRIMARY))).status_code == 200

    asyncio.run(verify())


def test_registry_rejects_unprotected_files_and_symbolic_links(team):
    path, tokens = team
    for permissions in (0o660, 0o644):
        path.chmod(permissions)
        assert not team_auth.team_admin(tokens[0])
    path.chmod(0o640)
    assert team_auth.team_admin(tokens[0])
    target = path.rename(path.with_suffix(".original"))
    path.symlink_to(target)
    assert not team_auth.team_admin(tokens[0])


@pytest.mark.parametrize("live, configured, expected", [(False, True, 401), (True, False, 503)])
def test_registry_needs_live_mode_and_primary_token(tmp_path, team, monkeypatch, live, configured, expected):
    _, tokens = team
    if not configured:
        monkeypatch.delenv("NMS_API_TOKEN")

    async def verify():
        async with _client(tmp_path, live) as client:
            headers = _headers(tokens[0])
            assert (await client.get(STATUS, headers=headers)).status_code == expected
            assert (await client.post(BASELINES, headers=headers, json=RULE)).status_code == expected
            assert (await client.get(STATUS, headers=_headers(PRIMARY))).status_code == (200 if configured else 503)

    asyncio.run(verify())
