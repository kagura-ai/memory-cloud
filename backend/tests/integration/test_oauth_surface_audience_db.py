"""Tokens of listed clients bound to the API+MCP audience, on PostgreSQL (#3360).

The rules are pinned on SQLite (``tests/api/test_device_code_scope_resource.py``,
``test_oauth_authorization_code_flow.py`` and
``test_oauth_google_connected_apps_refresh.py``). These tests pin what needs
the real database: a bound token on the REST API and on MCP, its revocation,
and two concurrent refreshes with one refresh token.
"""

from __future__ import annotations

import asyncio
import secrets
from collections.abc import AsyncIterator, Iterator
from concurrent.futures import ThreadPoolExecutor
from datetime import timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch
from uuid import uuid4

import pytest
from fastapi import Depends, FastAPI
from fastapi.testclient import TestClient
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession, create_async_engine
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import NullPool

from api.main import app
from auth.dependencies import get_user_from_api_key_or_session
from auth.mcp_resource import surface_resource_identifier
from auth.mcp_scopes import DCR_DEFAULT_SCOPE
from auth.oauth_token_storage import hash_oauth_token, token_lookup_values
from config.database import to_async_database_url
from config.settings import get_settings
from db.base import Base, get_db
from mcp_server.auth import authenticate_mcp_request
from models.auth import AuditLog, OAuth2Client, OAuth2DeviceCode, OAuth2Token, User
from tests.conftest import TEST_DATABASE_URL
from tests.integration.test_alembic_migrations import _sync_engine
from tests.integration.test_oauth_google_connected_apps_db import _wait_for_lock_waiters
from utils.datetime import utcnow
from utils.exceptions import InvalidTokenError

pytestmark = pytest.mark.usefixtures("request_limits_reported")

DEVICE_GRANT = "urn:ietf:params:oauth:grant-type:device_code"
KEPT_URI = "https://oauth-redirect.googleusercontent.com/r/example-connected-app"


async def _request_db() -> AsyncIterator[AsyncSession]:
    """A session of its own per request: the tests use several event loops."""
    engine = create_async_engine(to_async_database_url(TEST_DATABASE_URL), poolclass=NullPool)
    try:
        async with AsyncSession(engine, expire_on_commit=False) as db:
            yield db
    finally:
        await engine.dispose()


@pytest.fixture
def store(monkeypatch: pytest.MonkeyPatch) -> Iterator[SimpleNamespace]:
    """One user, a listed device client and a listed client that keeps its refresh token."""
    monkeypatch.setenv("FRONTEND_URL", "https://memory.example.test")
    monkeypatch.delenv("MCP_BASE_PATH", raising=False)
    engine = _sync_engine()
    Base.metadata.create_all(engine)
    factory = sessionmaker(engine, expire_on_commit=False)
    tag = uuid4().hex[:12]
    user_id, device_client, kept_client = f"surface-user-{tag}", f"cli-{tag}", f"kept-{tag}"
    with engine.begin() as conn:
        conn.execute(
            text(
                "INSERT INTO oauth_token_storage (id, mode) VALUES (1, 'hashed') "
                "ON CONFLICT (id) DO NOTHING"
            )
        )
    common = {
        "client_secret_hash": "",
        "scope": DCR_DEFAULT_SCOPE,
        "token_endpoint_auth_method": "none",
    }
    with factory() as db:
        db.add(User(user_id=user_id, email=f"{user_id}@example.test", role="user"))
        db.add_all(
            [
                OAuth2Client(
                    client_id=device_client,
                    client_name="Device client",
                    redirect_uris=[],
                    grant_types=[DEVICE_GRANT, "refresh_token"],
                    response_types=[],
                    provider="custom",
                    **common,
                ),
                OAuth2Client(
                    client_id=kept_client,
                    client_name="Kept refresh token",
                    redirect_uris=[KEPT_URI],
                    grant_types=["authorization_code", "refresh_token"],
                    response_types=["code"],
                    provider="google_connected_apps",
                    **common,
                ),
            ]
        )
        db.commit()

    settings = get_settings()
    monkeypatch.setattr(settings, "google_connected_apps_redirect_uris", KEPT_URI)
    monkeypatch.setattr(
        settings, "oauth_surface_audience_clients", f"{device_client},{kept_client}"
    )
    monkeypatch.setattr("db.base.get_db", _request_db)
    rest = FastAPI()
    rest.dependency_overrides[get_db] = _request_db

    @rest.api_route("/_t/probe", methods=["GET", "POST"])
    async def probe(user: dict = Depends(get_user_from_api_key_or_session)) -> dict:
        return {"user_id": user["user_id"]}

    user = {"user_id": user_id, "email": f"{user_id}@example.test"}
    with (
        patch("api.routes.oauth.increment_counter", AsyncMock(return_value=1)),
        patch("api.routes.oauth.get_sync_session", side_effect=factory),
        patch("api.routes.oauth._get_user_from_session", return_value=user),
        patch("api.routes.oauth.browser_session_is_live", return_value=True),
    ):
        yield SimpleNamespace(
            engine=engine,
            factory=factory,
            rest=TestClient(rest),
            user_id=user_id,
            device_client=device_client,
            kept_client=kept_client,
            surface=surface_resource_identifier(),
        )
    with factory() as db:
        for client_id in (device_client, kept_client):
            for model in (OAuth2Token, OAuth2DeviceCode, OAuth2Client):
                db.query(model).filter_by(client_id=client_id).delete()
        db.query(AuditLog).filter_by(user_id=user_id).delete()
        db.query(User).filter_by(user_id=user_id).delete()
        db.commit()
    engine.dispose()


def _post(path: str, **data: str):
    # A client per call: the concurrent refreshes run in threads.
    return TestClient(app, base_url="https://testserver").post(f"/api/v1/oauth/{path}", data=data)


def _device_token(store) -> dict:
    """An approved device flow without ``resource``."""
    grant = _post("device/authorize", client_id=store.device_client, scope=DCR_DEFAULT_SCOPE)
    assert grant.status_code == 200, grant.text
    approved = TestClient(app, base_url="https://testserver").post(
        "/api/v1/oauth/device/confirm",
        json={"user_code": grant.json()["user_code"], "approve": True},
    )
    assert approved.status_code == 200, approved.text
    with store.factory() as db:
        row = db.query(OAuth2DeviceCode).filter_by(client_id=store.device_client).one()
        row.last_polled_at = utcnow() - timedelta(seconds=grant.json()["interval"] + 1)
        db.commit()
    token = _post(
        "token",
        grant_type=DEVICE_GRANT,
        device_code=grant.json()["device_code"],
        client_id=store.device_client,
    )
    assert token.status_code == 200, token.text
    return token.json()


def _refresh(client_id: str, refresh_token: str):
    return _post(
        "token", grant_type="refresh_token", refresh_token=refresh_token, client_id=client_id
    )


def _audience(store, access_token: str) -> str | None:
    with store.factory() as db:
        return (
            db.query(OAuth2Token)
            .filter(OAuth2Token.access_token.in_(token_lookup_values(access_token)))
            .one()
            .resource
        )


def _assert_works_on_rest_and_mcp(store, access_token: str) -> None:
    headers = {"Authorization": f"Bearer {access_token}"}
    for method in ("GET", "POST"):
        response = store.rest.request(method, "/_t/probe", headers=headers)
        assert response.status_code == 200, response.text
        assert response.json() == {"user_id": store.user_id}
    assert asyncio.run(authenticate_mcp_request(f"Bearer {access_token}"))[0] == store.user_id


def _assert_refused_on_rest_and_mcp(store, access_token: str) -> None:
    headers = {"Authorization": f"Bearer {access_token}"}
    assert store.rest.get("/_t/probe", headers=headers).status_code == 401
    with pytest.raises(InvalidTokenError):
        asyncio.run(authenticate_mcp_request(f"Bearer {access_token}"))


def test_device_token_and_its_refreshes_work_on_rest_and_mcp(store):
    tokens = _device_token(store)
    for _ in range(3):
        assert _audience(store, tokens["access_token"]) == store.surface
        assert tokens["scope"] == DCR_DEFAULT_SCOPE
        _assert_works_on_rest_and_mcp(store, tokens["access_token"])
        refreshed = _refresh(store.device_client, tokens["refresh_token"])
        assert refreshed.status_code == 200, refreshed.text
        _assert_refused_on_rest_and_mcp(store, tokens["access_token"])
        tokens = refreshed.json()


def test_a_bound_token_is_revoked_like_any_other(store):
    tokens = _device_token(store)
    revoked = _post("revoke", token=tokens["refresh_token"], client_id=store.device_client)
    assert revoked.status_code == 200, revoked.text
    _assert_refused_on_rest_and_mcp(store, tokens["access_token"])
    refused = _refresh(store.device_client, tokens["refresh_token"])
    assert (refused.status_code, refused.json()["error"]) == (400, "invalid_grant")


def test_emptying_the_list_does_not_affect_a_bound_token(store, monkeypatch):
    tokens = _device_token(store)
    monkeypatch.setattr(get_settings(), "oauth_surface_audience_clients", "")
    _assert_works_on_rest_and_mcp(store, tokens["access_token"])
    refreshed = _refresh(store.device_client, tokens["refresh_token"])
    assert refreshed.status_code == 200, refreshed.text
    assert _audience(store, refreshed.json()["access_token"]) == store.surface
    _assert_works_on_rest_and_mcp(store, refreshed.json()["access_token"])


def _unbound_token(store, client_id: str) -> str:
    """A stored token pair without an audience; its refresh token."""
    refresh_token = secrets.token_urlsafe(32)
    with store.factory() as db:
        db.add(
            OAuth2Token(
                client_id=client_id,
                user_id=store.user_id,
                access_token=hash_oauth_token(secrets.token_urlsafe(32)),
                refresh_token=hash_oauth_token(refresh_token),
                scope=DCR_DEFAULT_SCOPE,
                expires_in=3600,
            )
        )
        db.commit()
    return refresh_token


def _refresh_twice_at_once(store, client_id: str, refresh_token: str) -> list:
    with store.factory() as holder, ThreadPoolExecutor(max_workers=2) as executor:
        holder.query(OAuth2Token).filter_by(client_id=client_id).with_for_update().one()
        futures = [executor.submit(_refresh, client_id, refresh_token) for _ in range(2)]
        _wait_for_lock_waiters(store, 2)
        holder.commit()
        return [future.result(timeout=30) for future in futures]


def _rows(store, client_id: str) -> list[OAuth2Token]:
    with store.factory() as db:
        return db.query(OAuth2Token).filter_by(client_id=client_id).order_by(OAuth2Token.id).all()


def test_concurrent_refreshes_bind_one_new_row(store):
    refresh_token = _unbound_token(store, store.device_client)

    responses = _refresh_twice_at_once(store, store.device_client, refresh_token)

    assert sorted(r.status_code for r in responses) == [200, 400], [r.text for r in responses]
    refreshed, new = _rows(store, store.device_client)
    assert (refreshed.resource, refreshed.is_refresh_token_active()) == (None, False)
    assert (new.resource, new.is_refresh_token_active()) == (store.surface, True)


def test_concurrent_refreshes_of_a_kept_token_bind_its_one_row(store):
    refresh_token = _unbound_token(store, store.kept_client)

    responses = _refresh_twice_at_once(store, store.kept_client, refresh_token)

    assert [r.status_code for r in responses] == [200, 200], [r.text for r in responses]
    (row,) = _rows(store, store.kept_client)
    assert row.resource == store.surface
    assert row.is_refresh_token_active()
