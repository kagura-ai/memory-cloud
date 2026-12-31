"""Rows of another host profile at every OAuth route, on PostgreSQL (#3405).

``PRESENTATIONS`` holds one request per way a client, a code, a device code or
a token reaches the application: every OAuth route that reads one, the REST
Bearer check and the MCP endpoint. Each request is sent with a row that carries
the host profile ``second``.

- On the default profile, with no entry and with a listed one, the request is
  answered as the same request with a value that no row carries, it runs the
  same statements and Redis commands, and no stored row changes.
- On the host of ``second`` the OAuth routes are closed: they answer as a path
  that does not exist and read nothing.

Nothing of the application is replaced but what ``oauth_world`` replaces.

Run on a private database only (``REQUIRE_TEST_DATABASE=1 TEST_DATABASE_URL=...``).
"""

from __future__ import annotations

import base64
import hashlib
import secrets
from collections.abc import AsyncIterator, Callable
from dataclasses import dataclass
from datetime import timedelta
from types import SimpleNamespace
from typing import Any
from uuid import UUID, uuid4

import pytest
import pytest_asyncio
from authlib.oauth2.rfc7636 import create_s256_code_challenge
from sqlalchemy import delete, select, text, update

import mcp_server.auth as mcp_auth
import utils.encryption
from auth.mcp_resource import profile_mcp_resource_identifier
from auth.oauth_token_storage import hash_oauth_token
from models.auth import (
    OAuth2AuthorizationCode,
    OAuth2Client,
    OAuth2DeviceCode,
    OAuth2Token,
)
from tests.api._route_inventory import _iter_routes
from tests.api.test_profile_oauth_surface import CLOSED, _filled, _unknown
from tests.auth._host_profiles import LISTED, SECOND, use_profiles
from tests.integration._oauth_profile_pins import (
    CALLBACK,
    CLIENT_SECRET,
    DEVICE_GRANT,
    KEPT_CALLBACK,
    MEMORY_SCOPE,
    OTHER_SCOPE,
    REST_PATH,
    STATES,
    UNKNOWN_CLIENT,
    UNKNOWN_USER_CODE,
    UNKNOWN_VALUE,
    VERIFIER,
    Recorded,
    World,
    expected,
    oauth_world,
)
from tests.integration.test_oauth_client_profile_pins_db import (
    CLIENT_ROUTES,
    clients,
    configure,
    deployment_entry,
    start,
)
from tests.integration.test_oauth_client_profile_pins_db import (
    expected as expected_of_a_client_route,
)
from tests.mcp_server.test_mcp_host_profile_pins import era
from utils.datetime import utcnow

pytestmark = [pytest.mark.asyncio(loop_scope="session"), pytest.mark.timeout(120)]

#: Shared fixtures.
__all__ = ["clients", "world"]

SECOND_HOST = "second.example.org"
ROLES = ("web", "kept", "device", "secret", "basic")
TABLES = (
    "oauth_clients",
    "oauth_authorization_codes",
    "oauth_device_codes",
    "oauth_tokens",
)
ROW_MODELS = (OAuth2AuthorizationCode, OAuth2DeviceCode, OAuth2Token)


@dataclass(frozen=True)
class Presented:
    """What a request presents: a client per role, and one value per kind of row."""

    clients: dict[str, str]
    values: dict[str, str]


#: Values that no row carries, in place of those of ``Presented.values``.
UNKNOWN_VALUES = {
    **dict.fromkeys(
        (
            *("code", "access", "refresh", "kept_refresh", "device_refresh", "narrow_access"),
            *("secret_access", "basic_refresh", "device_code", "approved_device_code"),
        ),
        UNKNOWN_VALUE,
    ),
    "user_code": UNKNOWN_USER_CODE,
}

Request = tuple[str, str, dict[str, Any]]


@dataclass(frozen=True)
class Presentation:
    """One request, and the recorded answers to an unknown row and an unknown client.

    ``client`` and ``row`` say which of the two the request presents; a literal is
    named where one is recorded.
    """

    endpoint: str
    build: Callable[[World, Presented], Request]
    client: bool = True
    row: bool = True
    unknown_row: str | None = None
    unknown_client: str | None = None


def _token(role: str, grant_type: str, field: str, kind: str, **fixed: str) -> Any:
    def build(_world: World, shown: Presented) -> Request:
        form = {
            "grant_type": grant_type,
            "client_id": shown.clients[role],
            field: shown.values[kind],
            **fixed,
        }
        return "POST", "/api/v1/oauth/token", {"data": form}

    return build


def _basic_refresh(_world: World, shown: Presented) -> Request:
    credentials = f"{shown.clients['basic']}:{CLIENT_SECRET}".encode()
    form = {"grant_type": "refresh_token", "refresh_token": shown.values["basic_refresh"]}
    headers = {"authorization": f"Basic {base64.b64encode(credentials).decode()}"}
    return "POST", "/api/v1/oauth/token", {"data": form, "headers": headers}


def _confirm(approve: bool) -> Any:
    def build(world: World, shown: Presented) -> Request:
        body = {"user_code": shown.values["user_code"], "approve": approve}
        return (
            "POST",
            "/api/v1/oauth/device/confirm",
            {"headers": world.cookie, "json": body},
        )

    return build


def _revoke(kind: str) -> Any:
    def build(_world: World, shown: Presented) -> Request:
        form = {"client_id": shown.clients["web"], "token": shown.values[kind]}
        return "POST", "/api/v1/oauth/revoke", {"data": form}

    return build


def _introspect(_world: World, shown: Presented) -> Request:
    form = {
        "client_id": shown.clients["secret"],
        "client_secret": CLIENT_SECRET,
        "token": shown.values["secret_access"],
    }
    return "POST", "/api/v1/oauth/introspect", {"data": form}


def _bearer(kind: str, *, mcp: bool) -> Any:
    def build(_world: World, shown: Presented) -> Request:
        headers = {"authorization": f"Bearer {shown.values[kind]}"}
        if mcp:
            return "POST", "/mcp", {"json": era("session")[0], "headers": headers}
        return "GET", REST_PATH, {"headers": headers}

    return build


def _client_route(route: str) -> Any:
    def build(world: World, shown: Presented) -> Request:
        method, path, kwargs = CLIENT_ROUTES[route]
        url = f"/api/v1/oauth/clients/{shown.clients['web']}{path}"
        return method, url, {"headers": world.cookie, **kwargs}

    return build


_EXCHANGE = {"redirect_uri": CALLBACK, "code_verifier": VERIFIER}

PRESENTATIONS: dict[str, Presentation] = {
    "authorize_page": Presentation(
        "oauth_authorize_get",
        lambda world, shown: (
            "GET",
            world.authorize_url(shown.clients["web"]),
            {"headers": world.cookie},
        ),
        row=False,
        unknown_client="authorize_page_unknown_client",
    ),
    "consent": Presentation(
        "oauth_authorize_post",
        lambda world, shown: (
            "POST",
            world.authorize_url(shown.clients["web"]),
            world.consent_form(),
        ),
        row=False,
        unknown_client="consent_unknown_client",
    ),
    "code": Presentation(
        "oauth_token",
        _token("web", "authorization_code", "code", "code", **_EXCHANGE),
        unknown_row="code_exchange_unknown_code",
        unknown_client="code_exchange_unknown_client",
    ),
    "refresh": Presentation(
        "oauth_token",
        _token("web", "refresh_token", "refresh_token", "refresh"),
        unknown_row="refresh_unknown_token",
        unknown_client="code_exchange_unknown_client",
    ),
    "refresh_kept": Presentation(
        "oauth_token",
        _token("kept", "refresh_token", "refresh_token", "kept_refresh"),
        unknown_row="refresh_unknown_token",
        unknown_client="code_exchange_unknown_client",
    ),
    "refresh_of_the_device_flow": Presentation(
        "oauth_token",
        _token("device", "refresh_token", "refresh_token", "device_refresh"),
        unknown_row="refresh_unknown_token",
        unknown_client="code_exchange_unknown_client",
    ),
    "refresh_with_basic_credentials": Presentation(
        "oauth_token", _basic_refresh, unknown_row="refresh_unknown_token"
    ),
    "device_poll_pending": Presentation(
        "oauth_token",
        _token("device", DEVICE_GRANT, "device_code", "device_code"),
        unknown_row="device_poll_unknown_code",
        unknown_client="code_exchange_unknown_client",
    ),
    "device_poll_approved": Presentation(
        "oauth_token",
        _token("device", DEVICE_GRANT, "device_code", "approved_device_code"),
        unknown_row="device_poll_unknown_code",
        unknown_client="code_exchange_unknown_client",
    ),
    "device_authorize": Presentation(
        "device_authorize",
        lambda _world, shown: (
            "POST",
            "/api/v1/oauth/device/authorize",
            {"data": {"client_id": shown.clients["device"]}},
        ),
        row=False,
        unknown_client="device_authorize_unknown_client",
    ),
    "device_verify": Presentation(
        "device_verify",
        lambda _world, shown: (
            "POST",
            "/api/v1/oauth/device/verify",
            {"json": {"user_code": shown.values["user_code"]}},
        ),
        client=False,
        unknown_row="device_verify_unknown_code",
    ),
    "device_approve": Presentation(
        "device_confirm",
        _confirm(True),
        client=False,
        unknown_row="device_confirm_unknown_code",
    ),
    "device_deny": Presentation("device_confirm", _confirm(False), client=False),
    "revoke_access": Presentation(
        "oauth_revoke",
        _revoke("access"),
        unknown_row="revoke_unknown_token",
        unknown_client="revoke_unknown_client",
    ),
    "revoke_refresh": Presentation(
        "oauth_revoke",
        _revoke("refresh"),
        unknown_row="revoke_unknown_token",
        unknown_client="revoke_unknown_client",
    ),
    "introspect": Presentation(
        "introspect_token",
        _introspect,
        unknown_row="introspect_unknown_token",
        unknown_client="introspect_unknown_client",
    ),
    "rest": Presentation(
        "", _bearer("access", mcp=False), client=False, unknown_row="rest_bearer_unknown"
    ),
    "rest_no_memory_scope": Presentation(
        "", _bearer("narrow_access", mcp=False), client=False, unknown_row="rest_bearer_unknown"
    ),
    "mcp": Presentation(
        "", _bearer("access", mcp=True), client=False, unknown_row="mcp_bearer_unknown"
    ),
    "mcp_no_memory_scope": Presentation(
        "", _bearer("narrow_access", mcp=True), client=False, unknown_row="mcp_bearer_unknown"
    ),
    **{
        f"client_{route}": Presentation(
            endpoint, _client_route(route), row=False, unknown_client=f"UNKNOWN_ID[{route}]"
        )
        for route, endpoint in {
            "get": "get_oauth2_client",
            "update": "update_oauth2_client",
            "hide": "hide_oauth2_client_secret",
            "regenerate": "regenerate_oauth2_client_secret",
            "delete": "delete_oauth2_client",
        }.items()
    },
}

#: The OAuth routes that read no client, code or token by a value of the request.
READ_NOTHING_BY_VALUE = frozenset(
    {
        "list_oauth2_clients",
        "create_oauth2_client",
        "dynamic_client_registration",
        "list_oauth2_providers",
        "device_audit_unauth",
    }
)

PRESENTS_A_ROW = sorted(name for name, shown in PRESENTATIONS.items() if shown.row)
PRESENTS_A_CLIENT = sorted(name for name, shown in PRESENTATIONS.items() if shown.client)


# --- the rows -------------------------------------------------------------------------------


@pytest_asyncio.fixture(loop_scope="session")
async def world(async_engine, monkeypatch) -> AsyncIterator[World]:
    monkeypatch.setattr(
        utils.encryption,
        "get_encryptor",
        lambda: SimpleNamespace(
            encrypt=lambda value: f"sealed:{value}",
            decrypt=lambda value: value.removeprefix("sealed:"),
        ),
    )
    async with oauth_world(async_engine, monkeypatch) as built:
        yield built


@dataclass
class Walk:
    """The clients and the rows of the walk, beside those of ``world``."""

    world: World
    #: Role -> a client of the profile ``second``, owned by the account.
    second: dict[str, str]
    #: Role -> a client of the default profile.
    default: dict[str, str]

    async def rows(self, owners: dict[str, str], profile: str | None) -> dict[str, str]:
        """One row of each kind, of the clients ``owners``, that carries ``profile``."""
        world = self.world
        values: dict[str, str] = {}
        resource = None if profile is None else profile_mcp_resource_identifier(profile)
        rows: list[Any] = []

        def token(role: str, scope: str = MEMORY_SCOPE) -> tuple[str, str]:
            access, refresh = secrets.token_urlsafe(32), secrets.token_urlsafe(32)
            rows.append(
                OAuth2Token(
                    client_id=owners[role],
                    user_id=world.user_id,
                    access_token=hash_oauth_token(access),
                    refresh_token=hash_oauth_token(refresh),
                    scope=scope,
                    issued_at=utcnow(),
                    expires_in=3600,
                    resource=resource,
                )
            )
            return access, refresh

        def device(*, approved: bool) -> tuple[str, str]:
            code, user_code = secrets.token_urlsafe(32), secrets.token_hex(4).upper()
            rows.append(
                OAuth2DeviceCode(
                    device_code=code,
                    user_code=user_code,
                    client_id=owners["device"],
                    scope=MEMORY_SCOPE,
                    expires_at=utcnow() + timedelta(minutes=10),
                    user_id=world.user_id if approved else None,
                    authorized_at=utcnow() if approved else None,
                )
            )
            return code, user_code

        values["access"], values["refresh"] = token("web")
        values["narrow_access"], _ = token("web", OTHER_SCOPE)
        _, values["kept_refresh"] = token("kept")
        _, values["device_refresh"] = token("device")
        values["secret_access"], _ = token("secret")
        _, values["basic_refresh"] = token("basic")
        values["device_code"], values["user_code"] = device(approved=False)
        values["approved_device_code"], _ = device(approved=True)
        values["code"] = secrets.token_urlsafe(36)
        rows.append(
            OAuth2AuthorizationCode(
                code=values["code"],
                client_id=owners["web"],
                user_id=world.user_id,
                redirect_uri=CALLBACK,
                scope=MEMORY_SCOPE,
                code_challenge=create_s256_code_challenge(VERIFIER),
                code_challenge_method="S256",
                resource=resource,
                auth_time=utcnow(),
                expires_at=utcnow() + timedelta(minutes=10),
            )
        )
        for row in rows:
            row.host_profile = profile
            row.grant_id = uuid4()
        async with world.maker() as session:
            session.add_all(rows)
            await session.commit()
        assert set(values) == set(UNKNOWN_VALUES)
        return values

    async def stored(self) -> dict[str, list[dict[str, Any]]]:
        """Every client of the walk and every code and token of the account, whole."""
        ids = [*self.second.values(), *self.default.values()]
        found = {}
        async with self.world.maker() as session:
            for table in TABLES:
                rows = await session.execute(
                    text(f"SELECT * FROM {table} WHERE client_id = ANY(:ids) ORDER BY id"),
                    {"ids": ids},
                )
                found[table] = [dict(row) for row in rows.mappings()]
        return found

    async def become(self, profile: str | None) -> None:
        """Make every client and row of ``second`` one of ``profile``."""
        ids = list(self.second.values())
        async with self.world.maker() as session:
            for model in (OAuth2Client, *ROW_MODELS):
                await session.execute(
                    update(model).where(model.client_id.in_(ids)).values(host_profile=profile)
                )
            await session.commit()

    async def send(self, name: str, shown: Presented, host: str | None = None) -> Recorded:
        """The presentation ``name``, recorded; its counters start at zero."""
        await self.world.redis.fake.flushall()
        method, url, kwargs = PRESENTATIONS[name].build(self.world, shown)
        if host is not None:
            kwargs["headers"] = {**kwargs.get("headers", {}), "host": host}
        return await self.world.record(method, url, **kwargs)


def _client(role: str, client_id: str, owner_id: str) -> OAuth2Client:
    digest = hashlib.sha256(CLIENT_SECRET.encode()).hexdigest()
    columns: dict[str, dict[str, Any]] = {
        "web": {},
        "kept": {"provider": "google_connected_apps", "redirect_uris": [KEPT_CALLBACK]},
        "device": {"grant_types": [DEVICE_GRANT, "refresh_token"]},
        "secret": {
            "client_secret_hash": digest,
            "token_endpoint_auth_method": "client_secret_post",
        },
        "basic": {
            "client_secret_hash": digest,
            "token_endpoint_auth_method": "client_secret_basic",
        },
    }
    return OAuth2Client(
        **{
            "client_id": client_id,
            "client_name": "OAuth client",
            "client_secret_hash": "",
            "redirect_uris": [CALLBACK],
            "grant_types": ["authorization_code", "refresh_token"],
            "response_types": ["code"],
            "scope": MEMORY_SCOPE,
            "token_endpoint_auth_method": "none",
            "provider": "custom",
            "owner_id": owner_id,
            **columns[role],
        }
    )


@pytest_asyncio.fixture(loop_scope="session")
async def walk(world: World, monkeypatch) -> AsyncIterator[Walk]:
    tag = uuid4().hex[:12]
    second = {role: f"{role}-second-{tag}" for role in ROLES}
    default = {role: f"{role}-default-{tag}" for role in ROLES}
    async with world.maker() as session:
        for ids, profile in ((second, "second"), (default, None)):
            for role, client_id in ids.items():
                row = _client(role, client_id, world.user_id)
                row.host_profile = profile
                session.add(row)
        await session.commit()
    # A client of ``second`` and an id without a row are compared in one recording.
    world.names.update(dict.fromkeys(second.values(), UNKNOWN_CLIENT))
    world.names.update({client_id: f"<{role}>" for role, client_id in default.items()})
    try:
        yield Walk(world, second, default)
    finally:
        ids = [*second.values(), *default.values()]
        async with world.maker() as session:
            await session.execute(
                delete(OAuth2AuthorizationCode).where(OAuth2AuthorizationCode.client_id.in_(ids))
            )
            await session.execute(delete(OAuth2Client).where(OAuth2Client.client_id.in_(ids)))
            await session.commit()


# --- the walk covers the routes ---------------------------------------------------------------


async def test_every_oauth_route_is_walked_or_reads_nothing_by_value() -> None:
    routes = {
        route.endpoint.__name__
        for _method, _path, route, _extra in _iter_routes()
        if route.endpoint.__module__ == "api.routes.oauth"
    }
    walked = {shown.endpoint for shown in PRESENTATIONS.values() if shown.endpoint}
    assert walked.isdisjoint(READ_NOTHING_BY_VALUE)
    assert routes == walked | READ_NOTHING_BY_VALUE


# --- on the default profile -------------------------------------------------------------------


@pytest.mark.parametrize("state", STATES)
@pytest.mark.parametrize("name", PRESENTS_A_ROW)
async def test_a_row_of_another_profile_is_an_unknown_one(
    walk: Walk, monkeypatch, name: str, state: str
) -> None:
    """The client is one of the default profile; only the row carries ``second``."""
    use_profiles(monkeypatch, SECOND)
    values = await walk.rows(walk.default, "second")
    use_profiles(monkeypatch, *STATES[state])
    before = await walk.stored()

    unknown = await walk.send(name, Presented(walk.default, UNKNOWN_VALUES))
    answer = await walk.send(name, Presented(walk.default, values))

    assert answer == unknown
    literal = PRESENTATIONS[name].unknown_row
    if literal is not None:
        assert answer == expected(state, literal)
    assert await walk.stored() == before


@pytest.mark.parametrize("state", STATES)
@pytest.mark.parametrize("row_profile", ["second", None], ids=["its-rows", "rows-of-default"])
@pytest.mark.parametrize("name", PRESENTS_A_CLIENT)
async def test_a_client_of_another_profile_is_an_unknown_one(
    walk: Walk, monkeypatch, name: str, row_profile: str | None, state: str
) -> None:
    """Whatever its codes and tokens carry."""
    use_profiles(monkeypatch, SECOND)
    values = await walk.rows(walk.second, row_profile)
    use_profiles(monkeypatch, *STATES[state])
    before = await walk.stored()

    unknown = await walk.send(name, Presented(dict.fromkeys(ROLES, UNKNOWN_CLIENT), values))
    answer = await walk.send(name, Presented(walk.second, values))

    assert answer == unknown
    literal = PRESENTATIONS[name].unknown_client
    if name.startswith("client_"):
        assert answer == expected_of_a_client_route(state, str(literal))
    elif literal is not None:
        assert answer == expected(state, literal)
    assert await walk.stored() == before


@pytest.mark.parametrize("state", STATES)
@pytest.mark.parametrize("name", sorted(PRESENTATIONS))
async def test_the_same_rows_are_found_once_they_are_of_the_default_profile(
    walk: Walk, monkeypatch, name: str, state: str
) -> None:
    """The contrast: the profile is the one reason the rows above are not found."""
    use_profiles(monkeypatch, *STATES[state])
    values = await walk.rows(walk.second, None)
    await walk.become(None)
    unknown = await walk.send(
        name, Presented(dict.fromkeys(ROLES, UNKNOWN_CLIENT), dict(UNKNOWN_VALUES))
    )
    answer = await walk.send(name, Presented(walk.second, values))
    assert answer.status < 500
    assert (answer.status, answer.body) != (unknown.status, unknown.body)


# --- on the host of the additional profile -----------------------------------------------------


@pytest.mark.parametrize(("method", "path"), sorted(CLOSED))
async def test_a_closed_route_of_the_application_reads_nothing(
    world: World, monkeypatch, method: str, path: str
) -> None:
    use_profiles(monkeypatch, SECOND)
    kwargs: dict[str, Any] = {"headers": {**world.cookie, "host": SECOND_HOST}}
    if method != "GET":
        kwargs["json"] = {}

    unknown = await world.record(method, _unknown(path), **kwargs)
    answer = await world.record(method, _filled(path), **kwargs)

    assert answer == unknown
    assert answer.status == 404
    assert (answer.statements, answer.store, answer.redis) == ([], [], [])


@pytest.mark.parametrize("name", sorted(PRESENTATIONS))
async def test_the_rows_of_a_profile_at_its_own_host(walk: Walk, monkeypatch, name: str) -> None:
    """The OAuth routes are closed there, and no route accepts a token of the profile."""
    use_profiles(monkeypatch, SECOND)
    values = await walk.rows(walk.second, "second")
    before = await walk.stored()

    answer = await walk.send(name, Presented(walk.second, values), SECOND_HOST)

    if PRESENTATIONS[name].endpoint:
        assert (answer.status, answer.body) == (
            404,
            {"error": "HTTP-404", "message": "Not Found", "details": {}},
        )
        assert (answer.statements, answer.store, answer.redis) == ([], [], [])
    else:
        assert answer.status == 401
    assert await walk.stored() == before


# --- one approval on the default profile ----------------------------------------------------------


@pytest.mark.parametrize("state", STATES)
async def test_one_approval_from_the_consent_to_the_credential(
    walk: Walk, monkeypatch, state: str
) -> None:
    """The grant id written at the consent is the one the MCP credential carries."""
    use_profiles(monkeypatch, *STATES[state])
    world = walk.world
    code = await world.code()
    async with world.maker() as session:
        approved = (
            await session.execute(
                select(OAuth2AuthorizationCode).where(OAuth2AuthorizationCode.code == code)
            )
        ).scalar_one()
    assert approved.host_profile is None
    assert isinstance(approved.grant_id, UUID)

    form = {"grant_type": "authorization_code", "code": code, **_EXCHANGE}
    for _ in range(3):
        issued = await world.request(
            "POST", "/api/v1/oauth/token", data={**form, "client_id": world.web}
        )
        assert issued.status_code == 200, issued.text
        tokens = issued.json()
        grant = await mcp_auth._verify_oauth2_token(tokens["access_token"], host_profile="default")
        assert grant is not None
        assert (grant.host_profile, grant.grant_id) == ("default", approved.grant_id)
        bearer = {"authorization": f"Bearer {tokens['access_token']}"}
        assert (await world.request("GET", REST_PATH, headers=bearer)).status_code == 400
        served = await world.request("POST", "/mcp", json=era("session")[0], headers=bearer)
        assert served.status_code == 200
        form = {"grant_type": "refresh_token", "refresh_token": tokens["refresh_token"]}


async def test_a_deployment_defined_client_moved_to_a_listed_profile_and_back(
    clients: Any,
    monkeypatch,  # noqa: F811 - a fixture
) -> None:
    """Its refresh tokens are refused while the entry names the profile, and not revoked;
    a live access token without a memory scope is given none meanwhile."""
    use_profiles(monkeypatch, LISTED)
    world: World = clients.world
    _, refresh = await world.token(clients.deployment)
    narrow, _ = await world.token(clients.deployment, OTHER_SCOPE)
    form = {
        "grant_type": "refresh_token",
        "client_id": clients.deployment,
        "client_secret": clients.deployment_secret,
        "refresh_token": refresh,
    }

    async def scopes() -> frozenset[str]:
        grant = await mcp_auth._verify_oauth2_token(narrow, host_profile="default")
        assert grant is not None
        granted = mcp_auth.granted_scopes(
            grant.scope, grant.client_scope, client_scope_unavailable=grant.client_scope_unavailable
        )
        return frozenset(scope for scope in granted if scope.startswith("memory:"))

    assert await scopes() == {"memory:read", "memory:write"}
    entry = deployment_entry(clients.deployment, clients.deployment_secret)

    configure(monkeypatch, {**entry, "host_profile": "listed"})
    await start(world, monkeypatch)
    refused = await world.request("POST", "/api/v1/oauth/token", data=form)
    assert refused.json()["error"] == "invalid_client"
    assert await scopes() == frozenset()

    configure(monkeypatch, entry)
    await start(world, monkeypatch)
    assert await scopes() == {"memory:read", "memory:write"}
    assert (await world.request("POST", "/api/v1/oauth/token", data=form)).status_code == 200
