"""A deployment-defined OAuth client is in no list and changes through no API (#3262).

The client is a system row with no owner and no workspace (written by the
startup sync). Each route that lists or changes OAuth clients is called here
against PostgreSQL, as the client's would-be attacker: an ordinary user, a
system admin and a workspace owner. The row, and the tokens users hold for
it, must come out unchanged.

Routes covered (``/api/v1``):

1. ``GET /oauth/clients``                       - never listed
2. ``POST /oauth/clients``                      - cannot store the marker or pick the id
3. ``GET /oauth/clients/{id}``                  - 403, no field returned
4. ``PUT /oauth/clients/{id}``                  - 403
5. ``POST /oauth/clients/{id}/hide``            - 403
6. ``POST /oauth/clients/{id}/regenerate-secret`` - 403, no secret generated
7. ``DELETE /oauth/clients/{id}``               - 403
8. ``POST /oauth/register`` (DCR)               - generated ``oauth_`` ids, never the marker
9. ``/workspaces/{ws}/members/{user}/credentials/oauth/{hide,regenerate}`` and
   ``DELETE .../credentials/oauth``             - select by member and workspace: 404
10. ``GET /workspaces/{ws}/members``             - app counts select by member and workspace

Plus: the set of route modules that read ``OAuth2Client`` is pinned, so a new
one is looked at.
"""

from __future__ import annotations

import ast
import hashlib
import json
import secrets
from collections.abc import AsyncIterator
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch
from uuid import uuid4

import pytest
import pytest_asyncio
from fastapi import BackgroundTasks, HTTPException
from fastapi.testclient import TestClient
from pydantic import ValidationError
from sqlalchemy import create_engine, delete, select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker
from sqlalchemy.orm import sessionmaker

from api.routes import member_credentials as member_routes
from api.routes import oauth as oauth_routes
from auth.deployment_clients import DEPLOYMENT_PROVIDER, DEPLOYMENT_SECRET_PLACEHOLDER
from auth.history_principal import set_history_principal
from auth.workspace_roles import WorkspaceRole
from config.database import to_sync_database_url
from config.settings import get_settings
from models.auth import OAuth2Client, OAuth2Token, User, Workspace, WorkspaceMember
from models.operation_history import OperationHistory
from services.oauth_deployment_clients import sync_deployment_clients_at_startup
from tests.conftest import TEST_DATABASE_URL
from utils.exceptions import AuthorizationError

pytestmark = pytest.mark.asyncio(loop_scope="session")

CALLBACK = "https://client.example/callback"
SRC = Path(__file__).resolve().parents[2] / "src"

# Every column the routes could change, compared before and after.
_COLUMNS = (
    "client_id",
    "client_secret_hash",
    "client_name",
    "owner_id",
    "workspace_id",
    "redirect_uris",
    "grant_types",
    "response_types",
    "scope",
    "token_endpoint_auth_method",
    "updated_at",
    "hidden_at",
    "visibility_expires_at",
    "plaintext_secret_encrypted",
    "provider",
)


@pytest.fixture
def sync_factory():
    engine = create_engine(to_sync_database_url(TEST_DATABASE_URL))
    yield sessionmaker(engine, expire_on_commit=False)
    engine.dispose()


@pytest_asyncio.fixture(loop_scope="session")
async def world(async_engine, monkeypatch) -> AsyncIterator[SimpleNamespace]:
    """User A owns WA; S is a system admin; the deployment client holds A's token."""
    factory = async_sessionmaker(async_engine, class_=AsyncSession, expire_on_commit=False)
    tag = uuid4().hex[:8]
    a, admin = f"imm-a-{tag}", f"imm-s-{tag}"
    wa = uuid4()
    client_id = f"example-connector-{tag}"
    secret = secrets.token_urlsafe(32)
    monkeypatch.setattr(
        get_settings(),
        "oauth_deployment_clients",
        json.dumps(
            [
                {
                    "client_id": client_id,
                    "client_name": "Example Connector",
                    "redirect_uris": [CALLBACK],
                    "client_secret_sha256": hashlib.sha256(secret.encode()).hexdigest(),
                }
            ]
        ),
    )
    async with factory() as s:
        s.add_all(
            [
                User(user_id=a, email=f"{a}@example.test", name=a, role="user"),
                User(user_id=admin, email=f"{admin}@example.test", name=admin, role="admin"),
            ]
        )
        await s.flush()
        s.add(
            Workspace(
                id=wa,
                name=f"imm-{tag}",
                plan_name="pro",
                owner_user_id=a,
                daily_api_limit=50000,
                weekly_api_limit=250000,
            )
        )
        await s.flush()
        s.add_all(
            [
                WorkspaceMember(workspace_id=wa, user_id=a, role=WorkspaceRole.OWNER),
                WorkspaceMember(workspace_id=wa, user_id=admin, role=WorkspaceRole.ADMIN),
            ]
        )
        await s.commit()
    await sync_deployment_clients_at_startup(factory)
    async with factory() as s:
        s.add(
            OAuth2Token(
                client_id=client_id,
                user_id=a,
                token_type="Bearer",
                access_token=f"at-{tag}",
                refresh_token=f"rt-{tag}",
                scope="memory:read",
                expires_in=3600,
            )
        )
        await s.commit()
    set_history_principal("session")
    try:
        yield SimpleNamespace(
            factory=factory, a=a, admin=admin, wa=wa, client_id=client_id, secret=secret, tag=tag
        )
    finally:
        set_history_principal()
        async with factory() as s:
            for stmt in (
                delete(OAuth2Token).where(OAuth2Token.client_id == client_id),
                delete(OAuth2Client).where(OAuth2Client.owner_id.in_([a, admin])),
                delete(OAuth2Client).where(OAuth2Client.client_id == client_id),
                delete(OperationHistory).where(OperationHistory.workspace_id == wa),
                delete(WorkspaceMember).where(WorkspaceMember.workspace_id == wa),
                delete(Workspace).where(Workspace.id == wa),
                delete(User).where(User.user_id.in_([a, admin])),
            ):
                await s.execute(stmt)
            await s.commit()


async def _snapshot(world) -> tuple:
    async with world.factory() as s:
        row = (
            await s.execute(select(OAuth2Client).where(OAuth2Client.client_id == world.client_id))
        ).scalar_one()
        tokens = (
            await s.execute(
                select(
                    OAuth2Token.id,
                    OAuth2Token.revoked,
                    OAuth2Token.access_token_revoked_at,
                    OAuth2Token.refresh_token_revoked_at,
                ).where(OAuth2Token.client_id == world.client_id)
            )
        ).all()
    return tuple(getattr(row, c) for c in _COLUMNS), tuple(tokens)


def _request(user_id: str) -> SimpleNamespace:
    return SimpleNamespace(
        client=SimpleNamespace(host="203.0.113.9"),
        headers={"user-agent": "pytest-ua"},
        cookies={},
        query_params={},
        state=SimpleNamespace(user={"user_id": user_id}),
    )


def _user(world, user_id: str, *, workspace=True) -> dict:
    user = {"user_id": user_id}
    if workspace:
        user["current_workspace_id"] = world.wa
    if user_id == world.admin:
        user["role"] = "admin"
    return user


@pytest.fixture
def routes(sync_factory):
    import utils.encryption

    with (
        patch.object(oauth_routes, "get_sync_session", sync_factory),
        patch.object(
            utils.encryption,
            "get_encryptor",
            lambda: SimpleNamespace(encrypt=lambda value: "enc", decrypt=lambda value: "x"),
        ),
    ):
        yield


@pytest.fixture(params=["user", "admin"])
def caller(request, world) -> str:
    return world.a if request.param == "user" else world.admin


# ------------------------------------------------------------------ 1. list


@pytest.mark.parametrize("in_workspace", [True, False])
async def test_1_the_client_list_never_shows_it(world, routes, caller, in_workspace):
    listed = await oauth_routes.list_oauth2_clients(
        _request(caller), _user(world, caller, workspace=in_workspace)
    )
    assert world.client_id not in {c.client_id for c in listed}


# ------------------------------------------------------------------ 2. create


def test_2_creation_refuses_the_marker():
    with pytest.raises(ValidationError):
        oauth_routes.OAuth2ClientCreateRequest(
            client_name="x", redirect_uris=[CALLBACK], provider=DEPLOYMENT_PROVIDER
        )


async def test_2_creation_cannot_pick_the_id(world, routes):
    data = oauth_routes.OAuth2ClientCreateRequest.model_validate(
        {"client_name": "Look-alike", "redirect_uris": [CALLBACK], "client_id": world.client_id}
    )
    created = await oauth_routes.create_oauth2_client(
        _request(world.a), BackgroundTasks(), data, _user(world, world.a)
    )
    assert created.client_id != world.client_id
    assert created.client_id.startswith("oauth_")
    assert created.provider == "custom"
    assert created.owner_id == world.a


# ------------------------------------------------------------------ 3-7. by id


async def _by_id(handler: str, world, caller: str):
    request = _request(caller)
    user = _user(world, caller)
    if handler == "get":
        return await oauth_routes.get_oauth2_client(request, world.client_id, user)
    if handler == "update":
        return await oauth_routes.update_oauth2_client(
            request,
            world.client_id,
            oauth_routes.OAuth2ClientUpdateRequest(
                client_name="Taken over",
                redirect_uris=["https://attacker.example/cb"],
                token_endpoint_auth_method="client_secret_basic",
            ),
            user,
        )
    if handler == "hide":
        return await oauth_routes.hide_oauth2_client_secret(request, world.client_id, user)
    if handler == "regenerate":
        return await oauth_routes.regenerate_oauth2_client_secret(
            request, BackgroundTasks(), world.client_id, user
        )
    return await oauth_routes.delete_oauth2_client(request, world.client_id, user)


@pytest.mark.parametrize("handler", ["get", "update", "hide", "regenerate", "delete"])
async def test_3_to_7_every_route_by_id_refuses(world, routes, caller, handler):
    before = await _snapshot(world)
    with pytest.raises(AuthorizationError):
        await _by_id(handler, world, caller)
    after = await _snapshot(world)
    assert after == before
    assert after[0][1] == DEPLOYMENT_SECRET_PLACEHOLDER


async def test_3_to_7_over_http_answer_403_with_no_field(world, sync_factory):
    """Through the app: 403 bodies name no client field and no secret."""
    from api.main import app
    from auth.dependencies import require_session_auth

    app.dependency_overrides[require_session_auth] = lambda: _user(world, world.a)
    try:
        with (
            patch.object(oauth_routes, "get_sync_session", sync_factory),
            patch.object(oauth_routes, "get_current_user_id", return_value=world.a),
        ):
            api = TestClient(app, base_url="https://testserver")
            base = f"/api/v1/oauth/clients/{world.client_id}"
            responses = [
                api.get(base),
                api.put(base, json={"client_name": "Taken over"}),
                api.post(f"{base}/hide"),
                api.post(f"{base}/regenerate-secret"),
                api.delete(base),
            ]
    finally:
        app.dependency_overrides.pop(require_session_auth, None)
    for response in responses:
        assert response.status_code == 403, (response.request.method, response.text)
        body = response.text
        assert "Example Connector" not in body
        assert CALLBACK not in body
        assert "client_secret" not in body
        assert world.secret not in body


# ------------------------------------------------------------------ 8. DCR


def test_8_registration_cannot_store_the_marker():
    assert DEPLOYMENT_PROVIDER not in oauth_routes._DCR_ALLOWED_PROVIDERS
    assert DEPLOYMENT_PROVIDER not in set(oauth_routes._NATIVE_SCHEME_EXACT_URIS.values())
    for name in ("deployment", "Example Connector"):
        assert oauth_routes.detect_dcr_provider(CALLBACK, name) != DEPLOYMENT_PROVIDER


def test_8_registration_generates_its_ids():
    """Both creation routes generate ``oauth_`` ids, which the settings refuse."""
    source = (SRC / "api" / "routes" / "oauth.py").read_text()
    tree = ast.parse(source)
    # Every ``client_id = f"..."`` (a generated id) starts with ``oauth_``;
    # the other assignments read the request.
    generated = [
        node.value
        for node in ast.walk(tree)
        if isinstance(node, ast.Assign)
        and any(isinstance(t, ast.Name) and t.id == "client_id" for t in node.targets)
        and isinstance(node.value, ast.JoinedStr)
    ]
    assert len(generated) == 2
    for value in generated:
        first = value.values[0]
        assert isinstance(first, ast.Constant) and first.value == "oauth_"


# ------------------------------------------------------------------ 9. member credentials


@pytest.mark.parametrize("action", ["hide", "regenerate", "delete"])
async def test_9_member_credential_routes_cannot_reach_it(world, action):
    """The workspace owner acting on their own (empty) OAuth app slot gets 404:
    the routes select by member and workspace, which the row has neither of."""
    before = await _snapshot(world)
    user = {"user_id": world.a, "current_workspace_id": world.wa}
    async with world.factory() as db:
        with pytest.raises(HTTPException) as excinfo:
            if action == "hide":
                await member_routes.hide_oauth_app(world.wa, world.a, user, db)
            elif action == "regenerate":
                await member_routes.regenerate_oauth_secret(
                    world.wa, world.a, _request(world.a), BackgroundTasks(), user, db
                )
            else:
                await member_routes.delete_oauth_app(world.wa, world.a, user, db)
    assert excinfo.value.status_code == 404
    assert await _snapshot(world) == before


def _oauth_client_statements(path: Path) -> list[ast.Call]:
    """Every ``select(OAuth2Client...)`` / ``delete(OAuth2Client)`` call in ``path``."""
    calls = []
    for node in ast.walk(ast.parse(path.read_text())):
        if (
            isinstance(node, ast.Call)
            and isinstance(node.func, ast.Name)
            and node.func.id in {"select", "delete"}
            and node.args
            and isinstance(node.args[0], ast.Name)
            and node.args[0].id == "OAuth2Client"
        ):
            calls.append(node)
    return calls


@pytest.mark.parametrize(
    "relative",
    [
        "api/routes/member_credentials.py",
        "api/routes/workspaces.py",
        "services/member_credentials_service.py",
    ],
)
def test_9_10_member_and_workspace_statements_select_by_owner_and_workspace(relative):
    """Each statement on whole client rows in these modules filters on
    ``owner_id ==`` and ``workspace_id ==``, which an ownerless,
    workspace-less row never matches."""
    path = SRC / relative
    source = path.read_text()
    calls = _oauth_client_statements(path)
    assert calls, relative
    for call in calls:
        # The statement is the enclosing expression chain; take its source line span.
        segment = "\n".join(source.splitlines()[call.lineno - 1 : call.lineno + 8])
        assert "OAuth2Client.owner_id ==" in segment, (relative, call.lineno)
        assert "OAuth2Client.workspace_id ==" in segment, (relative, call.lineno)


# ------------------------------------------------------------------ the route set


def test_the_route_modules_reading_oauth_clients_are_pinned():
    """A new route module that reads OAuth2Client must be checked for this row."""
    readers = sorted(
        path.stem
        for path in (SRC / "api" / "routes").glob("*.py")
        if "OAuth2Client" in path.read_text()
    )
    assert readers == ["member_credentials", "oauth", "workspaces"]
