"""A deployment-defined OAuth client end to end, on PostgreSQL (#3262).

The client is defined in ``OAUTH_DEPLOYMENT_CLIENTS`` and written as a
system row by the startup sync; it belongs to no user and no workspace. Users
A (workspace WA) and B (workspace WB) each:

- see the consent page name the configured client, consent, exchange the
  code and get a token that is theirs (the MCP bearer check answers them, a
  tool sees only their workspace);
- refresh under rotation.

Also pinned: client authentication (wrong secret, no secret, the other
method), exact redirect URIs, PKCE, the resource indicator, revocation and
introspection, the device authorization endpoint, the audit rows, Connected
apps, a secret rotation, a removal and a re-addition in the settings, the
row's survival of a member's removal, a workspace's deletion and a user's
erasure or deletion (through the services themselves), and that neither the secret nor its digest reaches a
log line or a response.

Every database session is on the test database: the OAuth routes' sync
session and ``db.base.get_db`` are pointed at it.
"""

from __future__ import annotations

import asyncio
import hashlib
import json
import secrets
from collections.abc import AsyncIterator
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch
from urllib.parse import parse_qs, urlencode, urlsplit
from uuid import uuid4

import pytest
import pytest_asyncio
from authlib.oauth2.rfc7636 import create_s256_code_challenge
from fastapi.testclient import TestClient
from sqlalchemy import create_engine, delete, select, update
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker
from sqlalchemy.orm import sessionmaker

from api.routes import oauth as oauth_routes
from auth.consent_csrf import consent_csrf_token
from auth.deployment_clients import DEPLOYMENT_PROVIDER
from auth.history_principal import set_history_principal
from auth.oauth2_server import _OAuthUser
from auth.workspace_roles import WorkspaceRole
from config.database import to_sync_database_url
from config.settings import get_settings
from models.auth import (
    AuditLog,
    Context,
    OAuth2AuthorizationCode,
    OAuth2Client,
    OAuth2DeviceCode,
    OAuth2Token,
    OAuthGrantSetting,
    User,
    Workspace,
    WorkspaceMember,
)
from services.audit_log_catalog import OAUTH_TOKEN_ISSUED_ACTION
from services.credential_default_context import list_grants
from services.oauth_deployment_clients import sync_deployment_clients_at_startup
from tests.conftest import TEST_DATABASE_URL
from tests.integration.test_account_erasure_integration import (  # noqa: F401 - fixture
    patched_external_stores,
)
from utils.exceptions import AuthenticationError

pytestmark = pytest.mark.asyncio(loop_scope="session")

FRONTEND = "https://memory.example.test"
CALLBACK = "https://client.example/callback"
CLIENT_NAME = "Example Connector"
SESSION_ID = "sid-deployment-client"
METHODS = pytest.mark.parametrize("method", ["client_secret_post", "client_secret_basic"])


def _digest(secret: str) -> str:
    return hashlib.sha256(secret.encode()).hexdigest()


@pytest.fixture
def sync_factory():
    engine = create_engine(to_sync_database_url(TEST_DATABASE_URL))
    yield sessionmaker(engine, expire_on_commit=False)
    engine.dispose()


@pytest_asyncio.fixture(loop_scope="session")
async def world(async_engine) -> AsyncIterator[SimpleNamespace]:
    """Users A and B, each the owner of their own workspace; no client yet."""
    factory = async_sessionmaker(async_engine, class_=AsyncSession, expire_on_commit=False)
    tag = uuid4().hex[:8]
    a, b = f"dep-a-{tag}", f"dep-b-{tag}"
    wa, wb = uuid4(), uuid4()
    ca, cb = uuid4(), uuid4()
    client_id = f"example-connector-{tag}"
    async with factory() as s:
        users = {
            uid: User(user_id=uid, email=f"{uid}@example.test", name=uid, role="user")
            for uid in (a, b)
        }
        s.add_all(users.values())
        await s.flush()
        for wid, owner in ((wa, a), (wb, b)):
            s.add(
                Workspace(
                    id=wid,
                    name=f"dep-{owner}",
                    plan_name="pro",
                    owner_user_id=owner,
                    daily_api_limit=50000,
                    weekly_api_limit=250000,
                )
            )
        await s.flush()
        users[a].current_workspace_id = wa
        users[b].current_workspace_id = wb
        s.add_all(
            [
                WorkspaceMember(workspace_id=wa, user_id=a, role=WorkspaceRole.OWNER),
                WorkspaceMember(workspace_id=wb, user_id=b, role=WorkspaceRole.OWNER),
                Context(id=ca, workspace_id=wa, name=f"a-ctx-{tag}", created_by=a),
                Context(id=cb, workspace_id=wb, name=f"b-ctx-{tag}", created_by=b),
            ]
        )
        await s.commit()
    set_history_principal("session")
    try:
        yield SimpleNamespace(
            factory=factory, a=a, b=b, wa=wa, wb=wb, ca=ca, cb=cb, client_id=client_id, tag=tag
        )
    finally:
        set_history_principal()
        async with factory() as s:
            for stmt in (
                update(User).where(User.user_id.in_([a, b])).values(current_workspace_id=None),
                delete(OAuth2Token).where(OAuth2Token.user_id.in_([a, b])),
                delete(OAuth2AuthorizationCode).where(OAuth2AuthorizationCode.user_id.in_([a, b])),
                delete(OAuthGrantSetting).where(OAuthGrantSetting.user_id.in_([a, b])),
                delete(AuditLog).where(AuditLog.user_id.in_([a, b])),
                delete(OAuth2Client).where(OAuth2Client.client_id.like(f"%-{tag}")),
                delete(Context).where(Context.id.in_([ca, cb])),
                delete(WorkspaceMember).where(WorkspaceMember.workspace_id.in_([wa, wb])),
                delete(Workspace).where(Workspace.id.in_([wa, wb])),
                delete(User).where(User.user_id.in_([a, b])),
            ):
                await s.execute(stmt)
            await s.commit()


def _configure(monkeypatch, client: SimpleNamespace | None, **overrides) -> None:
    entries = []
    if client is not None:
        entry = {
            "client_id": client.id,
            "client_name": CLIENT_NAME,
            "redirect_uris": [CALLBACK],
            "token_endpoint_auth_method": client.method,
            "client_secret_sha256": _digest(client.secret),
        }
        entry.update(overrides)
        entries.append(entry)
    monkeypatch.setattr(get_settings(), "oauth_deployment_clients", json.dumps(entries))


async def _deployment_client(world, monkeypatch, method: str) -> SimpleNamespace:
    """Configure the client and run the startup step, as a start of the API does."""
    client = SimpleNamespace(id=world.client_id, secret=secrets.token_urlsafe(32), method=method)
    _configure(monkeypatch, client)
    await sync_deployment_clients_at_startup(world.factory)
    async with world.factory() as s:
        row = (
            await s.execute(select(OAuth2Client).where(OAuth2Client.client_id == client.id))
        ).scalar_one()
        assert row.owner_id is None and row.workspace_id is None
        assert row.provider == DEPLOYMENT_PROVIDER
    return client


class _Browser:
    """The OAuth endpoints as one user's browser and the client's token store see them.

    Every response body is kept in ``bodies`` for the secret checks.
    """

    def __init__(self, user_id: str, sync_factory, monkeypatch, bodies: list[str]) -> None:
        monkeypatch.setenv("FRONTEND_URL", FRONTEND)
        monkeypatch.delenv("MCP_BASE_PATH", raising=False)
        self.bodies = bodies
        self.user = _OAuthUser(
            user_id=user_id, email=f"{user_id}@example.test", session_id=SESSION_ID
        )
        self.patches = [
            patch.object(oauth_routes, "get_sync_session", sync_factory),
            patch.object(oauth_routes, "get_current_user_from_session", return_value=self.user),
            patch("auth.oauth2_server.browser_session_is_live", return_value=True),
            patch.object(oauth_routes, "_save_consent_default_context", AsyncMock()),
            patch.object(
                oauth_routes,
                "_consent_default_context_choices",
                AsyncMock(return_value=([], None)),
            ),
            patch.object(oauth_routes, "schedule_security_notification"),
        ]

    def __enter__(self) -> _Browser:
        started = [p.start() for p in self.patches]
        self.notices = started[-1]  # schedule_security_notification
        from api.main import app

        self.api = TestClient(app, base_url="https://testserver")
        return self

    def __exit__(self, *exc) -> None:
        for p in reversed(self.patches):
            p.stop()

    def _kept(self, response):
        self.bodies.append(response.text)
        self.bodies.append(json.dumps(dict(response.headers)))
        return response

    def get(self, url: str, **kwargs):
        return self._kept(self.api.get(url, **kwargs))

    def post(self, url: str, **kwargs):
        return self._kept(self.api.post(url, **kwargs))


def _authorize_params(client, verifier: str | None, **overrides) -> dict:
    params = {
        "response_type": "code",
        "client_id": client.id,
        "redirect_uri": CALLBACK,
        "state": "client-state",
        "scope": "memory:read memory:write",
    }
    if verifier is not None:
        params["code_challenge"] = create_s256_code_challenge(verifier)
        params["code_challenge_method"] = "S256"
    params.update(overrides)
    return params


def _consent(browser: _Browser, params: dict):
    return browser.post(
        f"/api/v1/oauth/authorize?{urlencode(params)}",
        data={"confirm": "yes", "csrf_token": consent_csrf_token(SESSION_ID)},
        follow_redirects=False,
    )


def _code(browser: _Browser, client, verifier: str | None = None, **overrides) -> str:
    approved = _consent(browser, _authorize_params(client, verifier, **overrides))
    assert approved.status_code == 303, approved.text[:300]
    location = approved.headers["location"]
    assert location.startswith(CALLBACK + "?"), location
    query = {k: v[0] for k, v in parse_qs(urlsplit(location).query).items()}
    assert query["state"] == "client-state"
    return query["code"]


def _token(browser: _Browser, client, form: dict, *, secret=None, method=None):
    """``POST /token`` authenticated by ``method`` (the client's by default)."""
    secret = client.secret if secret is None else secret
    method = method or client.method
    if method == "client_secret_basic":
        return browser.post("/api/v1/oauth/token", data=form, auth=(client.id, secret))
    if method == "none":
        return browser.post("/api/v1/oauth/token", data={**form, "client_id": client.id})
    return browser.post(
        "/api/v1/oauth/token", data={**form, "client_id": client.id, "client_secret": secret}
    )


def _exchange_form(code: str, verifier: str | None) -> dict:
    form = {"grant_type": "authorization_code", "code": code, "redirect_uri": CALLBACK}
    if verifier is not None:
        form["code_verifier"] = verifier
    return form


def _connect(browser: _Browser, client) -> dict:
    verifier = secrets.token_urlsafe(48)
    code = _code(browser, client, verifier)
    token = _token(browser, client, _exchange_form(code, verifier))
    assert token.status_code == 200, token.text
    return token.json()


def _refresh(browser: _Browser, client, refresh_token: str, **kwargs):
    return _token(
        browser, client, {"grant_type": "refresh_token", "refresh_token": refresh_token}, **kwargs
    )


@pytest.fixture
def test_db(world):
    """``db.base.get_db`` on the test database, as the MCP auth and tools read it."""

    async def get_db() -> AsyncIterator[AsyncSession]:
        async with world.factory() as session:
            yield session

    with patch("db.base.get_db", get_db):
        yield


async def _mcp_user(access_token: str) -> tuple:
    from mcp_server.auth import authenticate_mcp_request

    return await authenticate_mcp_request(f"Bearer {access_token}")


async def _listed_contexts(user_id: str) -> set[str]:
    from mcp_server.tools import execute_tool_call

    with patch("mcp_server.tools._check_rate_limit", AsyncMock(return_value=(True, 0, 1000))):
        result = await execute_tool_call("list_contexts", {}, user_id, None)
    payload = json.loads(result[0].text)
    assert payload["status"] == "success", payload
    return {item["id"] for item in payload["contexts"]}


async def _token_rows(world, user_id: str) -> int:
    async with world.factory() as s:
        return len(
            (
                await s.execute(
                    select(OAuth2Token.id).where(
                        OAuth2Token.user_id == user_id, OAuth2Token.client_id == world.client_id
                    )
                )
            ).all()
        )


def _authorized_notices(browser: _Browser) -> int:
    """How many new-authorization notices the browser's consents scheduled."""
    from services.security_notification_service import SecurityEvent

    return sum(
        1
        for call in browser.notices.call_args_list
        if call.kwargs.get("event") == SecurityEvent.OAUTH_CLIENT_AUTHORIZED
    )


def _assert_invalid_client(response) -> None:
    assert response.status_code in (400, 401), response.text
    assert response.json()["error"] == "invalid_client"


# ------------------------------------------------------------------ the flow


@METHODS
async def test_users_of_two_workspaces_connect_call_and_refresh(
    world, sync_factory, test_db, monkeypatch, method
):
    client = await _deployment_client(world, monkeypatch, method)
    bodies: list[str] = []

    for user_id, own, other in ((world.a, world.ca, world.cb), (world.b, world.cb, world.ca)):
        with _Browser(user_id, sync_factory, monkeypatch, bodies) as browser:
            page = await asyncio.to_thread(
                browser.get,
                f"/api/v1/oauth/authorize?{urlencode(_authorize_params(client, 'v' * 43))}",
            )
            assert page.status_code == 200, page.text[:300]
            assert CLIENT_NAME in page.text
            assert "client.example" in page.text

            tokens = await asyncio.to_thread(_connect, browser, client)
            assert await _mcp_user(tokens["access_token"]) == (user_id, None, None)
            listed = await _listed_contexts(user_id)
            assert str(own) in listed
            assert str(other) not in listed

            refreshed = await asyncio.to_thread(_refresh, browser, client, tokens["refresh_token"])
            assert refreshed.status_code == 200, refreshed.text
            rotated = refreshed.json()
            assert rotated["refresh_token"] != tokens["refresh_token"]
            assert await _mcp_user(rotated["access_token"]) == (user_id, None, None)
            with pytest.raises(AuthenticationError):
                await _mcp_user(tokens["access_token"])
            replayed = await asyncio.to_thread(_refresh, browser, client, tokens["refresh_token"])
            assert replayed.status_code == 400
            assert replayed.json()["error"] == "invalid_grant"
            again = await asyncio.to_thread(_refresh, browser, client, rotated["refresh_token"])
            assert again.status_code == 200, again.text

    # Connected apps: each user's grant, by the configured name.
    async with world.factory() as s:
        for user_id in (world.a, world.b):
            grants = await list_grants(s, user_id=user_id)
            assert [(g.client_id, g.client_name, g.client_name_source) for g in grants] == [
                (client.id, CLIENT_NAME, "deployment")
            ]

    # Audit: the exchange and the refreshes name the client.
    async with world.factory() as s:
        rows = (
            (
                await s.execute(
                    select(AuditLog).where(
                        AuditLog.user_id.in_([world.a, world.b]),
                        AuditLog.action == OAUTH_TOKEN_ISSUED_ACTION,
                    )
                )
            )
            .scalars()
            .all()
        )
    assert len(rows) == 6
    for row in rows:
        assert row.resource == f"oauth_client:{client.id}"
        assert row.user_metadata["client_id"] == client.id
    assert sorted(row.user_metadata["grant_type"] for row in rows).count("refresh_token") == 4

    joined = "\n".join(bodies)
    assert client.secret not in joined
    assert _digest(client.secret) not in joined


@METHODS
async def test_client_authentication_is_that_of_a_confidential_client(
    world, sync_factory, test_db, monkeypatch, method
):
    client = await _deployment_client(world, monkeypatch, method)
    other = "client_secret_basic" if method == "client_secret_post" else "client_secret_post"
    with _Browser(world.b, sync_factory, monkeypatch, []) as browser:
        verifier = secrets.token_urlsafe(48)
        code = await asyncio.to_thread(_code, browser, client, verifier)
        form = _exchange_form(code, verifier)
        for kwargs in (
            {"secret": "not-the-secret"},
            {"method": "none"},
            {"method": other},
            {"secret": _digest(client.secret)},
        ):
            refused = await asyncio.to_thread(_token, browser, client, form, **kwargs)
            _assert_invalid_client(refused)
        assert await _token_rows(world, world.b) == 0

        # The code is still good for the client itself.
        token = await asyncio.to_thread(_token, browser, client, form)
        assert token.status_code == 200, token.text
        refresh_token = token.json()["refresh_token"]
        for kwargs in ({"secret": "not-the-secret"}, {"method": "none"}, {"method": other}):
            refused = await asyncio.to_thread(_refresh, browser, client, refresh_token, **kwargs)
            _assert_invalid_client(refused)
        kept = await asyncio.to_thread(_refresh, browser, client, refresh_token)
        assert kept.status_code == 200, kept.text


@pytest.mark.parametrize(
    "near_miss",
    [
        CALLBACK + "/",
        CALLBACK + "/extra",
        CALLBACK + "?x=1",
        "https://client.example/callbacks",
        "https://client.example/Callback",
        "https://client.example:443/callback",
        "http://client.example/callback",
        "https://other.example/callback",
    ],
)
async def test_near_miss_redirect_uris_get_no_code(
    world, sync_factory, test_db, monkeypatch, near_miss
):
    client = await _deployment_client(world, monkeypatch, "client_secret_post")
    with _Browser(world.a, sync_factory, monkeypatch, []) as browser:
        params = _authorize_params(client, None, redirect_uri=near_miss)
        page = await asyncio.to_thread(
            browser.get, f"/api/v1/oauth/authorize?{urlencode(params)}", follow_redirects=False
        )
        assert page.status_code == 400
        assert "location" not in page.headers
        assert CLIENT_NAME not in page.text

        posted = await asyncio.to_thread(_consent, browser, params)
        location = posted.headers.get("location", "")
        assert not location.startswith(near_miss), location
        assert "code=" not in location
    async with world.factory() as s:
        codes = (
            await s.execute(
                select(OAuth2AuthorizationCode).where(
                    OAuth2AuthorizationCode.client_id == client.id
                )
            )
        ).all()
    assert codes == []


async def test_pkce_is_that_of_a_confidential_client(world, sync_factory, test_db, monkeypatch):
    client = await _deployment_client(world, monkeypatch, "client_secret_post")
    with _Browser(world.a, sync_factory, monkeypatch, []) as browser:
        # Without a challenge: accepted, as for any confidential client.
        code = await asyncio.to_thread(_code, browser, client, None)
        token = await asyncio.to_thread(_token, browser, client, _exchange_form(code, None))
        assert token.status_code == 200, token.text

        # With S256: the wrong verifier is refused, the right one accepted.
        verifier = secrets.token_urlsafe(48)
        code = await asyncio.to_thread(_code, browser, client, verifier)
        wrong = await asyncio.to_thread(
            _token, browser, client, _exchange_form(code, secrets.token_urlsafe(48))
        )
        assert wrong.status_code == 400
        assert wrong.json()["error"] == "invalid_grant"

        code = await asyncio.to_thread(_code, browser, client, verifier)
        right = await asyncio.to_thread(_token, browser, client, _exchange_form(code, verifier))
        assert right.status_code == 200, right.text


async def test_the_resource_indicator_is_checked(world, sync_factory, test_db, monkeypatch):
    client = await _deployment_client(world, monkeypatch, "client_secret_post")
    with _Browser(world.a, sync_factory, monkeypatch, []) as browser:
        ours = f"{FRONTEND}/mcp"
        code = await asyncio.to_thread(_code, browser, client, None, resource=ours)
        token = await asyncio.to_thread(_token, browser, client, _exchange_form(code, None))
        assert token.status_code == 200, token.text

        params = _authorize_params(client, None, resource="https://other.example/mcp")
        page = await asyncio.to_thread(
            browser.get, f"/api/v1/oauth/authorize?{urlencode(params)}", follow_redirects=False
        )
        assert page.status_code == 400
        posted = await asyncio.to_thread(_consent, browser, params)
        assert "code=" not in posted.headers.get("location", "")


@METHODS
async def test_revocation_and_introspection(world, sync_factory, test_db, monkeypatch, method):
    client = await _deployment_client(world, monkeypatch, method)
    with _Browser(world.a, sync_factory, monkeypatch, []) as browser:
        tokens = await asyncio.to_thread(_connect, browser, client)

        def _call(path: str, token: str, secret: str | None = None):
            form = {"token": token}
            if method == "client_secret_basic":
                return browser.post(path, data=form, auth=(client.id, secret or client.secret))
            return browser.post(
                path,
                data={**form, "client_id": client.id, "client_secret": secret or client.secret},
            )

        bad = await asyncio.to_thread(
            _call, "/api/v1/oauth/introspect", tokens["access_token"], "not-the-secret"
        )
        assert bad.status_code == 401
        active = await asyncio.to_thread(_call, "/api/v1/oauth/introspect", tokens["access_token"])
        assert active.status_code == 200, active.text
        assert active.json()["active"] is True
        assert active.json()["client_id"] == client.id

        bad = await asyncio.to_thread(
            _call, "/api/v1/oauth/revoke", tokens["access_token"], "not-the-secret"
        )
        assert bad.status_code == 401
        revoked = await asyncio.to_thread(_call, "/api/v1/oauth/revoke", tokens["access_token"])
        assert revoked.status_code == 200, revoked.text
        with pytest.raises(AuthenticationError):
            await _mcp_user(tokens["access_token"])
        after = await asyncio.to_thread(_call, "/api/v1/oauth/introspect", tokens["access_token"])
        assert after.json()["active"] is False


@METHODS
async def test_revocation_and_introspection_take_either_method(
    world, sync_factory, test_db, monkeypatch, method
):
    """Revocation and introspection authenticate a deployment client as every
    confidential client: its secret by HTTP Basic or in the form, whichever
    method the entry configures for the token endpoint."""
    client = await _deployment_client(world, monkeypatch, method)
    other = "client_secret_basic" if method == "client_secret_post" else "client_secret_post"
    with _Browser(world.a, sync_factory, monkeypatch, []) as browser:
        tokens = await asyncio.to_thread(_connect, browser, client)

        def _call(path: str, token: str):
            form = {"token": token}
            if other == "client_secret_basic":
                return browser.post(path, data=form, auth=(client.id, client.secret))
            return browser.post(
                path, data={**form, "client_id": client.id, "client_secret": client.secret}
            )

        active = await asyncio.to_thread(_call, "/api/v1/oauth/introspect", tokens["access_token"])
        assert active.status_code == 200, active.text
        assert active.json()["active"] is True
        revoked = await asyncio.to_thread(_call, "/api/v1/oauth/revoke", tokens["access_token"])
        assert revoked.status_code == 200, revoked.text
        with pytest.raises(AuthenticationError):
            await _mcp_user(tokens["access_token"])


@pytest.mark.parametrize("configured", [True, False])
async def test_the_device_authorization_endpoint_refuses_the_client(
    world, sync_factory, test_db, monkeypatch, configured
):
    """The client's grant types are the code and refresh grants only, so
    ``/device/authorize`` issues it no user code (``unauthorized_client``),
    configured or removed from the settings."""
    client = await _deployment_client(world, monkeypatch, "client_secret_post")
    if not configured:
        _configure(monkeypatch, None)
    with (
        _Browser(world.a, sync_factory, monkeypatch, []) as browser,
        patch.object(oauth_routes, "_device_flow_rate_limited", AsyncMock(return_value=False)),
    ):
        refused = await asyncio.to_thread(
            browser.post,
            "/api/v1/oauth/device/authorize",
            data={"client_id": client.id, "scope": "memory:read"},
        )
    assert refused.status_code == 400, refused.text
    assert refused.json()["error"] == "unauthorized_client"
    assert "user_code" not in refused.json()
    async with world.factory() as s:
        rows = (
            await s.execute(
                select(OAuth2DeviceCode.id).where(OAuth2DeviceCode.client_id == client.id)
            )
        ).all()
    assert rows == []


async def test_a_rotation_and_a_removal_in_the_settings(world, sync_factory, test_db, monkeypatch):
    client = await _deployment_client(world, monkeypatch, "client_secret_post")
    with _Browser(world.a, sync_factory, monkeypatch, []) as browser:
        tokens = await asyncio.to_thread(_connect, browser, client)

        async with world.factory() as s:
            before = (
                await s.execute(select(OAuth2Client).where(OAuth2Client.client_id == client.id))
            ).scalar_one()

        # Rotation: the new digest in the setting, a restart; nothing written.
        old_secret = client.secret
        client.secret = secrets.token_urlsafe(32)
        _configure(monkeypatch, client)
        await sync_deployment_clients_at_startup(world.factory)
        async with world.factory() as s:
            after = (
                await s.execute(select(OAuth2Client).where(OAuth2Client.client_id == client.id))
            ).scalar_one()
        assert after.updated_at == before.updated_at

        refused = await asyncio.to_thread(
            _refresh, browser, client, tokens["refresh_token"], secret=old_secret
        )
        _assert_invalid_client(refused)
        rotated = await asyncio.to_thread(_refresh, browser, client, tokens["refresh_token"])
        assert rotated.status_code == 200, rotated.text

        # Removal: the client stops authenticating; the grant stays listed.
        _configure(monkeypatch, None)
        gone = await asyncio.to_thread(_refresh, browser, client, rotated.json()["refresh_token"])
        _assert_invalid_client(gone)
        page = await asyncio.to_thread(
            browser.get,
            f"/api/v1/oauth/authorize?{urlencode(_authorize_params(client, None))}",
            follow_redirects=False,
        )
        assert page.status_code == 400
        assert "location" not in page.headers
        posted = await asyncio.to_thread(_consent, browser, _authorize_params(client, None))
        assert "code=" not in posted.headers.get("location", "")

        async with world.factory() as s:
            grants = await list_grants(s, user_id=world.a)
        # Still listed, by the name the operator wrote (#3381).
        assert [(g.client_id, g.client_name_source) for g in grants] == [(client.id, "deployment")]

        # The removal revoked nothing: the same client_id configured again
        # refreshes the stored refresh token without a new consent.
        _configure(monkeypatch, client)
        await sync_deployment_clients_at_startup(world.factory)
        back = await asyncio.to_thread(_refresh, browser, client, rotated.json()["refresh_token"])
        assert back.status_code == 200, back.text


async def test_a_narrowed_scope_applies_to_codes_and_refreshes(
    world, sync_factory, test_db, monkeypatch
):
    """The entry's scope caps every token issued after the restart.

    A refresh keeps only the scopes the entry still lists, a requested scope
    outside it is refused, and a grant with no memory scope left must be
    authorized again. A code issued before the change is exchanged under the
    new scope too.
    """
    every = "memory:read memory:write memory:delete"
    client = await _deployment_client(world, monkeypatch, "client_secret_post")
    _configure(monkeypatch, client, scope=every)
    await sync_deployment_clients_at_startup(world.factory)

    def _introspected(browser: _Browser, access_token: str) -> dict:
        response = browser.post(
            "/api/v1/oauth/introspect",
            data={"token": access_token, "client_id": client.id, "client_secret": client.secret},
        )
        assert response.status_code == 200, response.text
        return response.json()

    with _Browser(world.a, sync_factory, monkeypatch, []) as browser:
        verifier = secrets.token_urlsafe(48)
        code = await asyncio.to_thread(_code, browser, client, verifier, scope=every)
        exchanged = await asyncio.to_thread(_token, browser, client, _exchange_form(code, verifier))
        assert exchanged.status_code == 200, exchanged.text
        tokens = exchanged.json()
        assert tokens["scope"] == every
        pending_verifier = secrets.token_urlsafe(48)
        pending = await asyncio.to_thread(_code, browser, client, pending_verifier, scope=every)

        # The operator makes the client read-only and restarts.
        _configure(monkeypatch, client, scope="memory:read")
        await sync_deployment_clients_at_startup(world.factory)

        late = await asyncio.to_thread(
            _token, browser, client, _exchange_form(pending, pending_verifier)
        )
        assert late.status_code == 200, late.text
        assert late.json()["scope"] == "memory:read"

        refreshed = await asyncio.to_thread(_refresh, browser, client, tokens["refresh_token"])
        assert refreshed.status_code == 200, refreshed.text
        narrowed = refreshed.json()
        assert narrowed["scope"] == "memory:read"
        seen = await asyncio.to_thread(_introspected, browser, narrowed["access_token"])
        assert seen["active"] is True
        assert seen["scope"] == "memory:read"

        # A scope the entry no longer lists cannot be asked back.
        wider = await asyncio.to_thread(
            _token,
            browser,
            client,
            {
                "grant_type": "refresh_token",
                "refresh_token": narrowed["refresh_token"],
                "scope": "memory:write memory:delete",
            },
        )
        assert wider.status_code == 400, wider.text
        assert wider.json()["error"] == "invalid_scope"

        # No memory scope of the grant left: the user authorizes again.
        _configure(monkeypatch, client, scope="memory:write")
        await sync_deployment_clients_at_startup(world.factory)
        stale = await asyncio.to_thread(_refresh, browser, client, narrowed["refresh_token"])
        assert stale.status_code == 400, stale.text
        assert stale.json()["error"] == "invalid_grant"
        again = await asyncio.to_thread(_connect, browser, client)
        assert again["scope"] == "memory:write"


ACTING_ADMIN = "dep-client-admin"


@pytest.mark.usefixtures("patched_external_stores", "vectors")
@pytest.mark.parametrize("departure", ["erasure", "admin_deletion"])
async def test_the_row_survives_member_removal_workspace_deletion_and_account_removal(
    world, sync_factory, test_db, monkeypatch, acting_accounts, departure
):
    """The services themselves, not a copy of their statements: B's removal
    from A's workspace (``WorkspaceService.remove_member``, which runs
    ``cleanup_member_credentials``), the deletion of A's workspace
    (``WorkspaceService.delete_workspace``), then A's account erased
    (``AccountErasureService.admin_force_erase``) or deleted by an admin
    (``DELETE /api/v1/admin/users/{user_id}``, ``delete_user_rows``). The
    ownerless client row and B's grant outlive all of it."""
    from api.routes.admin import delete_user
    from models.erasure import REASON_USER_REQUEST_VIA_SUPPORT, STATUS_COMPLETE, ErasureRequest
    from models.operation_history import OperationHistory
    from services.account_erasure_service import AccountErasureService
    from services.erasure_details import erasure_pseudonym
    from services.workspace_service import WorkspaceService

    client = await _deployment_client(world, monkeypatch, "client_secret_post")
    with _Browser(world.a, sync_factory, monkeypatch, []) as browser:
        a_tokens = await asyncio.to_thread(_connect, browser, client)
    with _Browser(world.b, sync_factory, monkeypatch, []) as browser:
        b_tokens = await asyncio.to_thread(_connect, browser, client)

    async def _client_row() -> OAuth2Client | None:
        async with world.factory() as s:
            return (
                await s.execute(select(OAuth2Client).where(OAuth2Client.client_id == client.id))
            ).scalar_one_or_none()

    async def _b_still_connected() -> None:
        row = await _client_row()
        assert row is not None
        assert row.provider == DEPLOYMENT_PROVIDER
        assert row.owner_id is None and row.workspace_id is None
        assert await _token_rows(world, world.b) == 1
        assert await _mcp_user(b_tokens["access_token"]) == (world.b, None, None)

    await acting_accounts(ACTING_ADMIN)
    try:
        async with world.factory() as s:
            s.add(
                WorkspaceMember(workspace_id=world.wa, user_id=world.b, role=WorkspaceRole.MEMBER)
            )
            await s.commit()
        async with world.factory() as s:
            await WorkspaceService(s).remove_member(world.wa, world.b, actor_user_id=world.a)
        await _b_still_connected()

        async with world.factory() as s:
            await WorkspaceService(s).delete_workspace(world.wa, deleted_by=world.a)
        await _b_still_connected()
        assert await _token_rows(world, world.a) == 1

        async with world.factory() as s:
            if departure == "erasure":
                request = await AccountErasureService(s).admin_force_erase(
                    target_user_id=world.a,
                    initiator_user_id=ACTING_ADMIN,
                    reason_code=REASON_USER_REQUEST_VIA_SUPPORT,
                    reason_detail="integration test (#3262)",
                )
                assert request.status == STATUS_COMPLETE
            else:
                await delete_user(world.a, {"user_id": ACTING_ADMIN}, s)

        async with world.factory() as s:
            assert await s.scalar(select(User.user_id).where(User.user_id == world.a)) is None
        await _b_still_connected()
        if departure == "erasure":
            with pytest.raises(AuthenticationError):
                await _mcp_user(a_tokens["access_token"])
            assert await _token_rows(world, world.a) == 0
    finally:
        pseudonym = erasure_pseudonym(world.a)
        async with world.factory() as s:
            for stmt in (
                delete(AuditLog).where(AuditLog.user_id.in_([pseudonym, ACTING_ADMIN])),
                delete(AuditLog).where(
                    AuditLog.resource.in_([f"workspace:{world.wa}", f"user:{world.a}"])
                ),
                delete(ErasureRequest).where(ErasureRequest.user_id.in_([world.a, pseudonym])),
                delete(OperationHistory).where(
                    OperationHistory.workspace_id.in_([world.wa, world.wb])
                ),
            ):
                await s.execute(stmt)
            await s.commit()


async def test_the_secret_is_in_no_log_line_or_response(
    world, sync_factory, test_db, monkeypatch, capfd, caplog
):
    client = await _deployment_client(world, monkeypatch, "client_secret_basic")
    digest = _digest(client.secret)
    bodies: list[str] = []
    with _Browser(world.a, sync_factory, monkeypatch, bodies) as browser:
        tokens = await asyncio.to_thread(_connect, browser, client)
        await asyncio.to_thread(_refresh, browser, client, tokens["refresh_token"])
        await asyncio.to_thread(
            _refresh, browser, client, tokens["refresh_token"], secret="not-the-secret"
        )
        await asyncio.to_thread(
            _refresh, browser, client, tokens["refresh_token"], method="client_secret_post"
        )
        await asyncio.to_thread(
            lambda: browser.post(
                "/api/v1/oauth/token",
                data={"grant_type": "refresh_token", "refresh_token": "x"},
                headers={"Authorization": "Basic !!not-base64!!"},
            )
        )
        await asyncio.to_thread(
            lambda: browser.post(
                "/api/v1/oauth/introspect",
                data={"token": tokens["access_token"]},
                auth=(client.id, client.secret),
            )
        )
    out, err = capfd.readouterr()
    logged = "\n".join([out, err, caplog.text])
    # The capture holds the flow's log lines (they name the client id).
    assert client.id in logged
    for text in (logged, "\n".join(bodies)):
        assert client.secret not in text
        assert digest not in text


# ------------------------------------------------------------------ disconnect


async def test_a_user_disconnects_their_own_grant(world, sync_factory, test_db, monkeypatch):
    """``DELETE /api/v1/me/oauth/grants/{client_id}`` ends the caller's grant of
    this client only: B's grant and A's grant of another client stay."""
    from api.routes.me_oauth_grants import disconnect_oauth_grant
    from utils.exceptions import MemoryCloudException

    client = await _deployment_client(world, monkeypatch, "client_secret_post")
    with _Browser(world.a, sync_factory, monkeypatch, []) as browser:
        a_tokens = await asyncio.to_thread(_connect, browser, client)
        await asyncio.to_thread(_code, browser, client, None)  # a pending code
    # The first consent is new; the second, same scope, is not.
    assert _authorized_notices(browser) == 1
    with _Browser(world.b, sync_factory, monkeypatch, []) as browser:
        b_tokens = await asyncio.to_thread(_connect, browser, client)

    other_client = f"oauth_other-{world.tag}"
    async with world.factory() as s:
        s.add(
            OAuth2Client(
                client_id=other_client,
                client_secret_hash=_digest("other"),
                client_name="Other App",
                owner_id=world.a,
                workspace_id=world.wa,
                redirect_uris=["https://other.example/cb"],
                grant_types=["authorization_code", "refresh_token"],
                response_types=["code"],
                scope="memory:read",
                token_endpoint_auth_method="client_secret_post",
            )
        )
        await s.flush()
        s.add_all(
            [
                OAuth2Token(
                    client_id=other_client,
                    user_id=world.a,
                    access_token=f"other-at-{world.tag}",
                    refresh_token=f"other-rt-{world.tag}",
                    scope="memory:read",
                ),
                OAuthGrantSetting(
                    user_id=world.a, client_id=client.id, default_context_id=world.ca
                ),
                OAuthGrantSetting(
                    user_id=world.b, client_id=client.id, default_context_id=world.cb
                ),
            ]
        )
        await s.commit()

    async with world.factory() as s:
        assert await disconnect_oauth_grant(client.id, {"user_id": world.a}, s) is None

    with pytest.raises(AuthenticationError):
        await _mcp_user(a_tokens["access_token"])
    with _Browser(world.a, sync_factory, monkeypatch, []) as browser:
        refused = await asyncio.to_thread(_refresh, browser, client, a_tokens["refresh_token"])
        assert refused.status_code == 400
        assert refused.json()["error"] == "invalid_grant"

    async with world.factory() as s:
        a_codes = (
            await s.execute(
                select(OAuth2AuthorizationCode).where(
                    OAuth2AuthorizationCode.user_id == world.a,
                    OAuth2AuthorizationCode.client_id == client.id,
                )
            )
        ).all()
        a_grants = await list_grants(s, user_id=world.a)
        b_grants = await list_grants(s, user_id=world.b)
        settings = (
            await s.execute(
                select(OAuthGrantSetting.user_id).where(OAuthGrantSetting.client_id == client.id)
            )
        ).all()
        client_row = (
            await s.execute(select(OAuth2Client).where(OAuth2Client.client_id == client.id))
        ).scalar_one_or_none()
    assert a_codes == []
    assert [g.client_id for g in a_grants] == [other_client]
    assert [(g.client_id, g.default_context_id) for g in b_grants] == [(client.id, world.cb)]
    assert [row.user_id for row in settings] == [world.b]
    assert client_row is not None
    assert await _mcp_user(b_tokens["access_token"]) == (world.b, None, None)
    # A's token rows for the app are gone, so no earlier grant of the pair is
    # left; B's stay.
    assert await _token_rows(world, world.a) == 0
    assert await _token_rows(world, world.b) == 1

    async with world.factory() as s:
        with pytest.raises(MemoryCloudException) as excinfo:
            await disconnect_oauth_grant(client.id, {"user_id": world.a}, s)
    assert excinfo.value.status_code == 404
    async with world.factory() as s:
        with pytest.raises(MemoryCloudException):
            await disconnect_oauth_grant(other_client, {"user_id": world.b}, s)

    # Connecting again after the disconnect is a new authorization: the
    # new-authorization notice goes out again.
    with _Browser(world.a, sync_factory, monkeypatch, []) as browser:
        again = await asyncio.to_thread(_connect, browser, client)
    assert _authorized_notices(browser) == 1
    assert await _mcp_user(again["access_token"]) == (world.a, None, None)


async def test_an_approval_not_yet_collected_can_be_disconnected(
    world, sync_factory, test_db, monkeypatch
):
    """An app the caller approved but that has not collected its token yet (a
    pending authorization code, an approved device code) is something to
    disconnect: the codes go, and a later exchange or poll gets no token.
    Another user's approval of the same app stays."""
    from datetime import timedelta

    from api.routes.me_oauth_grants import disconnect_oauth_grant
    from utils.datetime import utcnow

    client = await _deployment_client(world, monkeypatch, "client_secret_post")
    verifier = secrets.token_urlsafe(48)
    with _Browser(world.a, sync_factory, monkeypatch, []) as browser:
        code = await asyncio.to_thread(_code, browser, client, verifier)

    # A device-flow app (the deployment client has no device grant).
    device_app = SimpleNamespace(
        id=f"oauth_device-{world.tag}", secret="device-secret", method="client_secret_post"
    )
    device_codes = {world.a: f"dc-a-{world.tag}", world.b: f"dc-b-{world.tag}"}
    async with world.factory() as s:
        s.add(
            OAuth2Client(
                client_id=device_app.id,
                client_secret_hash=_digest(device_app.secret),
                client_name="Device App",
                owner_id=world.a,
                workspace_id=world.wa,
                redirect_uris=[],
                grant_types=["urn:ietf:params:oauth:grant-type:device_code", "refresh_token"],
                response_types=[],
                scope="memory:read",
                token_endpoint_auth_method="client_secret_post",
            )
        )
        await s.flush()
        for user_id, device_code in device_codes.items():
            s.add(
                OAuth2DeviceCode(
                    device_code=device_code,
                    user_code=secrets.token_hex(4).upper(),
                    client_id=device_app.id,
                    user_id=user_id,
                    scope="memory:read",
                    expires_at=utcnow() + timedelta(minutes=10),
                    authorized_at=utcnow(),
                )
            )
        await s.commit()

    try:
        async with world.factory() as s:
            assert await list_grants(s, user_id=world.a) == []  # nothing listed yet
            assert await disconnect_oauth_grant(client.id, {"user_id": world.a}, s) is None
        async with world.factory() as s:
            assert await disconnect_oauth_grant(device_app.id, {"user_id": world.a}, s) is None

        def _poll(user_id: str):
            return _token(
                browser,
                device_app,
                {
                    "grant_type": "urn:ietf:params:oauth:grant-type:device_code",
                    "device_code": device_codes[user_id],
                },
            )

        with _Browser(world.a, sync_factory, monkeypatch, []) as browser:
            exchanged = await asyncio.to_thread(
                _token, browser, client, _exchange_form(code, verifier)
            )
            polled_a = await asyncio.to_thread(_poll, world.a)
            polled_b = await asyncio.to_thread(_poll, world.b)
        assert exchanged.status_code == 400, exchanged.text
        assert "access_token" not in exchanged.json()
        assert polled_a.status_code == 400, polled_a.text
        assert "access_token" not in polled_a.json()
        assert polled_b.status_code == 200, polled_b.text  # B's approval stays
        assert await _token_rows(world, world.a) == 0

        # Nothing left to disconnect: 404 again.
        from utils.exceptions import MemoryCloudException

        for client_id in (client.id, device_app.id):
            async with world.factory() as s:
                with pytest.raises(MemoryCloudException) as excinfo:
                    await disconnect_oauth_grant(client_id, {"user_id": world.a}, s)
            assert excinfo.value.status_code == 404
    finally:
        async with world.factory() as s:
            await s.execute(
                delete(OAuth2DeviceCode).where(OAuth2DeviceCode.client_id == device_app.id)
            )
            await s.execute(delete(OAuth2Token).where(OAuth2Token.client_id == device_app.id))
            await s.commit()
