"""The two bearer-token namespaces stay apart, on live credentials (#3362).

OAuth access tokens and API keys authenticate the general REST routes and the
MCP endpoint; identity-provider access tokens authenticate the identity
routes. Every credential here is live in its own namespace (the first test
proves it), so a refusal below is a refusal of the namespace and not of an
unknown value.
"""

from __future__ import annotations

import json
import secrets
import time
from collections.abc import AsyncIterator
from datetime import timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock
from uuid import uuid4

import pytest
import pytest_asyncio
from fastapi import Depends, FastAPI
from httpx import ASGITransport, AsyncClient, Response
from sqlalchemy import create_engine, delete
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker
from sqlalchemy.orm import sessionmaker

from api.routes import me_workspaces, oidc
from auth import oidc_limits
from auth.api_keys import APIKeyManager
from auth.dependencies import get_user_from_api_key_or_session
from auth.oauth_token_storage import hash_oauth_token
from auth.oidc_server import credential_hash
from config.database import to_sync_database_url
from config.settings import get_settings
from db.base import get_db
from mcp_server.auth import authenticate_mcp_request
from mcp_server.transport import mcp_asgi_app
from models.auth import APIKey, OAuth2Client, OAuth2Token, User
from models.oidc import OIDCClient, OIDCGrant, OIDCToken
from tests.conftest import TEST_DATABASE_URL
from utils.datetime import utcnow

pytestmark = [
    pytest.mark.asyncio(loop_scope="session"),
    pytest.mark.usefixtures("request_limits_reported"),
]

GENERAL_ROUTE = "/_t/general"
WORKSPACES_ROUTE = "/api/v1/me/workspaces"
IDENTITY_ROUTES = pytest.mark.parametrize("path", [WORKSPACES_ROUTE, "/oidc/userinfo"])


@pytest_asyncio.fixture(loop_scope="session")
async def world(async_engine, monkeypatch) -> AsyncIterator[SimpleNamespace]:
    """One user with a live identity token, a live OAuth token and a live API key."""
    factory = async_sessionmaker(async_engine, class_=AsyncSession, expire_on_commit=False)
    sync_engine = create_engine(to_sync_database_url(TEST_DATABASE_URL))
    tag = f"namespace-{uuid4().hex[:12]}"
    identity_token = "kmc_oidc_at_" + secrets.token_urlsafe(32)
    oauth_token = secrets.token_urlsafe(32)
    async with factory() as db:
        db.add(User(user_id=tag, email=f"{tag}@example.test", role="user"))
        db.add_all(
            [
                OIDCClient(
                    client_id=tag,
                    client_name="Identity client",
                    client_secret_hash="unused-verifier",
                    redirect_uris=["https://client.example.test/callback"],
                    scope="openid workspaces:read",
                ),
                OAuth2Client(
                    client_id=tag,
                    client_name="OAuth client",
                    client_secret_hash="unused",
                    redirect_uris=["https://client.example.test/callback"],
                    grant_types=["authorization_code"],
                    response_types=["code"],
                    scope="memory:read memory:write",
                    provider="custom",
                ),
            ]
        )
        await db.flush()
        grant = OIDCGrant(
            client_id=tag,
            user_id=tag,
            scope="openid workspaces:read",
            nonce=uuid4().hex,
            auth_time=int(time.time()),
            expires_at=utcnow() + timedelta(hours=8),
        )
        db.add(grant)
        await db.flush()
        db.add_all(
            [
                OIDCToken(
                    grant_id=grant.id,
                    access_token_hash=credential_hash(identity_token),
                    refresh_token_hash=credential_hash(secrets.token_urlsafe(32)),
                    scope="openid workspaces:read",
                    issued_at=int(time.time()),
                    expires_in=300,
                ),
                OAuth2Token(
                    client_id=tag,
                    user_id=tag,
                    access_token=hash_oauth_token(oauth_token),
                    scope="memory:read memory:write",
                    issued_at=utcnow(),
                    expires_in=3600,
                ),
            ]
        )
        api_key, _ = await APIKeyManager(db).create_key(name="own", user_id=tag)
        await db.commit()

    monkeypatch.setattr(get_settings(), "oidc_enabled", True)
    monkeypatch.setattr(oidc_limits, "increment_counter", AsyncMock(return_value=1))
    monkeypatch.setattr(oidc, "get_sync_session", sessionmaker(sync_engine))

    async def request_db() -> AsyncIterator[AsyncSession]:
        async with factory() as db:
            yield db

    # MCP authentication reads the database through ``db.base.get_db``.
    monkeypatch.setattr("db.base.get_db", request_db)

    app = FastAPI()
    app.include_router(me_workspaces.router, prefix="/api/v1")
    app.include_router(oidc.router, prefix="/oidc")

    @app.get(GENERAL_ROUTE)
    async def general(user: dict = Depends(get_user_from_api_key_or_session)) -> dict:
        return {"user_id": user["user_id"]}

    app.dependency_overrides[get_db] = request_db
    try:
        yield SimpleNamespace(
            app=app, user_id=tag, identity=identity_token, oauth=oauth_token, api_key=api_key
        )
    finally:
        sync_engine.dispose()
        async with factory() as db:
            await db.execute(delete(APIKey).where(APIKey.user_id == tag))
            await db.execute(delete(OAuth2Client).where(OAuth2Client.client_id == tag))
            await db.execute(delete(OIDCClient).where(OIDCClient.client_id == tag))
            await db.execute(delete(User).where(User.user_id == tag))
            await db.commit()


async def _get(world: SimpleNamespace, path: str, credential: str) -> Response:
    async with AsyncClient(
        transport=ASGITransport(app=world.app), base_url="https://testserver"
    ) as client:
        return await client.get(path, headers={"Authorization": f"Bearer {credential}"})


async def _mcp(credential: str) -> tuple[int, dict[bytes, bytes], dict]:
    """``initialize`` on the MCP endpoint: status, headers and body."""
    messages: list[dict] = []
    body = json.dumps({"jsonrpc": "2.0", "id": 1, "method": "initialize"}).encode()

    async def receive() -> dict:
        return {"type": "http.request", "body": body, "more_body": False}

    async def send(message: dict) -> None:
        messages.append(message)

    scope = {
        "type": "http",
        "method": "POST",
        "path": "/mcp/",
        "query_string": b"",
        "headers": [(b"authorization", f"Bearer {credential}".encode())],
    }
    await mcp_asgi_app(scope, receive, send)
    payload = b"".join(message.get("body", b"") for message in messages[1:])
    return messages[0]["status"], dict(messages[0]["headers"]), json.loads(payload)


async def test_each_credential_is_live_in_its_own_namespace(world):
    assert (await _get(world, WORKSPACES_ROUTE, world.identity)).status_code == 200
    userinfo = await _get(world, "/oidc/userinfo", world.identity)
    assert userinfo.status_code == 200
    assert userinfo.json()["sub"] == world.user_id

    for credential in (world.oauth, world.api_key):
        general = await _get(world, GENERAL_ROUTE, credential)
        assert general.status_code == 200
        assert general.json() == {"user_id": world.user_id}
        assert (await authenticate_mcp_request(f"Bearer {credential}"))[0] == world.user_id


async def test_identity_token_is_401_on_a_general_rest_route(world):
    response = await _get(world, GENERAL_ROUTE, world.identity)
    assert response.status_code == 401
    assert response.json() == {"detail": "Invalid or expired Bearer token"}


async def test_identity_token_is_401_invalid_token_on_mcp(world):
    status, headers, body = await _mcp(world.identity)
    assert status == 401
    assert body["error"] == "invalid_token"
    assert b'error="invalid_token"' in headers[b"www-authenticate"]


@IDENTITY_ROUTES
async def test_oauth_token_is_401_on_identity_routes(world, path):
    response = await _get(world, path, world.oauth)
    assert response.status_code == 401
    assert response.headers["www-authenticate"].startswith("Bearer")


@IDENTITY_ROUTES
async def test_oauth_token_is_404_while_the_provider_is_disabled(world, monkeypatch, path):
    monkeypatch.setattr(get_settings(), "oidc_enabled", False)
    assert (await _get(world, path, world.oauth)).status_code == 404
    # The identity token itself is refused the same way: no route is there.
    assert (await _get(world, path, world.identity)).status_code == 404


@IDENTITY_ROUTES
async def test_api_key_is_401_on_identity_routes(world, path):
    response = await _get(world, path, world.api_key)
    assert response.status_code == 401
    assert response.headers["www-authenticate"].startswith("Bearer")
