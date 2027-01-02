"""Rows of another host profile at every OAuth route, on PostgreSQL (#3405, #3411).

``PRESENTATIONS`` holds one request per way a client, a code, a device code or
a token reaches the application: every OAuth route that reads one, the REST
Bearer check and the MCP endpoint. Each request is sent with a row that carries
the host profile ``second``.

- On the default profile, with no entry and with a listed one, the request is
  answered as the same request with a value that no row carries, it runs the
  same statements and Redis commands, and no stored row changes.
- On the issuer host of ``second`` the token, the revocation and the
  introspection endpoint find the rows (``SERVED_THERE``). The authorize page
  answers a request without a session of the profile. Every other OAuth route is
  closed there, and these three on another host of the profile: they
  answer as a path that does not exist and read nothing.

Nothing of the application is replaced but what ``oauth_world`` replaces.

Run on a private database only (``REQUIRE_TEST_DATABASE=1 TEST_DATABASE_URL=...``).
"""

from __future__ import annotations

import base64
import hashlib
import secrets
from collections.abc import AsyncIterator, Callable
from contextlib import asynccontextmanager
from dataclasses import dataclass, replace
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
from auth import host_profile_access
from auth.mcp_resource import profile_mcp_resource_identifier
from auth.oauth_token_storage import hash_oauth_token
from models.account_host_profile import AccountHostProfile
from models.auth import (
    OAuth2AuthorizationCode,
    OAuth2Client,
    OAuth2DeviceCode,
    OAuth2Token,
)
from tests.api._route_inventory import _iter_routes
from tests.api.test_profile_oauth_surface import CLOSED, _filled, _unknown
from tests.auth._host_profiles import LISTED, SECOND, THIRD, use_profiles
from tests.auth.test_oauth_surface_table import SPLIT
from tests.integration._oauth_profile_pins import (
    CALLBACK,
    CLIENT_SECRET,
    DEVICE_GRANT,
    EXPECTED,
    KEPT_CALLBACK,
    MEMORY_SCOPE,
    ORIGIN,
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
WWW_HOST = "www.second.example.org"
THIRD_HOST = "third.example.net"
SECOND_RESOURCE = "https://second.example.org/mcp"
TOKEN_URL = "/api/v1/oauth/token"
NOT_FOUND = {"error": "HTTP-404", "message": "Not Found", "details": {}}
INVALID_TOKEN = {
    "error": "HTTP-401",
    "message": "Invalid or expired Bearer token",
    "details": {},
}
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

    async def send(
        self, name: str, shown: Presented, host: str | None = None, *, signed_in: bool = False
    ) -> Recorded:
        """The presentation ``name``, recorded; its counters start at zero."""
        await self.world.redis.fake.flushall()
        method, url, kwargs = PRESENTATIONS[name].build(self.world, shown)
        if host is not None:
            kwargs["headers"] = {**kwargs.get("headers", {}), "host": host}
        if signed_in:
            kwargs["headers"] = {**kwargs.get("headers", {}), **self.world.cookie}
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


#: The endpoints an additional profile serves on its issuer host.
SERVED_ENDPOINTS = frozenset({"oauth_token", "oauth_revoke", "introspect_token"})


#: The presentations of an access token to the MCP endpoint.
MCP_PRESENTATIONS = ("mcp", "mcp_no_memory_scope")
NO_ACCESS = {
    "error": "access_denied",
    "error_description": "This account cannot use this service.",
}

#: The presentations of the authorize page, sent with a session of the default profile:
#: the status, and the start of the address the browser is sent to.
SIGNED_OUT_THERE = {
    "authorize_page": (307, f"https://{SECOND_HOST}/login?return_to="),
    "consent": (401, ""),
}


@pytest.mark.parametrize(
    "name", sorted(n for n, p in PRESENTATIONS.items() if p.endpoint not in SERVED_ENDPOINTS)
)
async def test_the_rows_of_a_profile_at_its_own_host(walk: Walk, monkeypatch, name: str) -> None:
    """The other OAuth routes are closed there (#3425). The MCP endpoint accepts a token
    of the profile, whose account may not use it here (#3420). A REST read takes a
    session only: the token is refused like an unknown one."""
    use_profiles(monkeypatch, SECOND)
    values = await walk.rows(walk.second, "second")
    before = await walk.stored()

    answer = await walk.send(name, Presented(walk.second, values), SECOND_HOST)

    if name in SIGNED_OUT_THERE:
        status, address = SIGNED_OUT_THERE[name]
        assert answer.status == status
        assert answer.headers.get("location", "").startswith(address)
        assert ("location" in answer.headers) == bool(address)
        assert (answer.statements, answer.redis) == ([], [])
        assert answer.store == [("get", "session:<sid>")]
    elif name in MCP_PRESENTATIONS:
        assert (answer.status, answer.body) == (403, NO_ACCESS)
    elif name.startswith("rest"):
        assert (answer.status, answer.body) == (401, INVALID_TOKEN)
        # The lookup of the token, and nothing after it.
        assert answer.statements == ["SELECT oauth_tokens"]
        assert (answer.store, answer.redis) == ([], [])
    else:
        assert (answer.status, answer.body) == (404, NOT_FOUND)
        assert (answer.statements, answer.store, answer.redis) == ([], [], [])
    assert await walk.stored() == before


#: The question whether the account may use the profile.
_ACCESS = ["SAVEPOINT", "SELECT account_host_profiles", "RELEASE SAVEPOINT"]


#: The statement the question follows at a refresh and at the exchange of a code.
_TOKEN_READ = "SELECT oauth_tokens FOR UPDATE"
_CODE_READ = "SELECT oauth_authorization_codes FOR UPDATE"


def _asked(case: str, follows: str = _TOKEN_READ) -> list[str]:
    """The statements of ``case`` on the default profile, up to and with the question."""
    ran = EXPECTED[case].statements
    return [*ran[: ran.index(follows) + 1], *_ACCESS]


def _with_access(case: str, follows: str = _TOKEN_READ) -> list[str]:
    ran = EXPECTED[case].statements
    return [*_asked(case, follows), *ran[ran.index(follows) + 1 :]]


_REVOKED = {"status": "ok"}
_NOT_OFFERED = {"error": "unsupported_grant_type"}
#: Presentation -> status, body and statements on the issuer host, for an account that
#: may use the profile.
SERVED_THERE: dict[str, tuple[int, Any, list[str]]] = {
    "code": (200, EXPECTED["code_exchange"].body, _with_access("code_exchange", _CODE_READ)),
    **{
        name: (200, EXPECTED["refresh_rotating"].body, _with_access("refresh_rotating"))
        for name in ("refresh", "refresh_of_the_device_flow", "refresh_with_basic_credentials")
    },
    "refresh_kept": (200, EXPECTED["refresh_kept"].body, _with_access("refresh_kept")),
    "device_poll_pending": (400, _NOT_OFFERED, []),
    "device_poll_approved": (400, _NOT_OFFERED, []),
    "revoke_access": (200, _REVOKED, EXPECTED["revoke_access"].statements),
    "revoke_refresh": (
        200,
        _REVOKED,
        [
            "SELECT oauth_clients",
            "SELECT oauth_tokens",
            "SET",
            "SELECT users FOR UPDATE",
            "DELETE oauth_authorization_codes",
            "UPDATE oauth_tokens",
        ],
    ),
    "introspect": (
        200,
        {
            **EXPECTED["introspect_active"].body,
            "client_id": UNKNOWN_CLIENT,
            "aud": SECOND_RESOURCE,
        },
        EXPECTED["introspect_active"].statements,
    ),
}
REFRESHES = sorted(name for name in SERVED_THERE if name.startswith("refresh"))
#: Presentation -> the value of ``Walk.rows`` its row is found by.
_VALUE_OF = {
    "code": "code",
    "refresh": "refresh",
    "refresh_kept": "kept_refresh",
    "refresh_of_the_device_flow": "device_refresh",
    "refresh_with_basic_credentials": "basic_refresh",
    "revoke_access": "access",
    "revoke_refresh": "refresh",
}


@asynccontextmanager
async def _access_to_second(world: World) -> AsyncIterator[None]:
    """The account may use the profile ``second``."""
    async with world.maker() as session:
        session.add(
            AccountHostProfile(
                user_id=world.user_id, host_profile="second", state="active", started_via="operator"
            )
        )
        await session.commit()
    yield
    async with world.maker() as session:
        await session.execute(
            delete(AccountHostProfile).where(AccountHostProfile.user_id == world.user_id)
        )
        await session.commit()


@pytest_asyncio.fixture(loop_scope="session")
async def access(world: World) -> AsyncIterator[None]:
    async with _access_to_second(world):
        yield


Stored = dict[str, list[dict[str, Any]]]


def _row(stored: Stored, table: str, column: str, value: str) -> dict[str, Any]:
    (row,) = [row for row in stored[table] if row[column] == value]
    return row


def _changes(before: Stored, after: Stored) -> dict[str, dict[str, set[Any]]]:
    """Table -> what was added, what is gone (rows by id) and which columns changed."""
    found: dict[str, dict[str, set[Any]]] = {}
    for table in TABLES:
        old = {row["id"]: row for row in before[table]}
        new = {row["id"]: row for row in after[table]}
        change = {
            "added": set(new) - set(old),
            "gone": set(old) - set(new),
            "changed": {
                (key, column)
                for key in set(old) & set(new)
                for column in old[key]
                if old[key][column] != new[key][column]
            },
        }
        if any(change.values()):
            found[table] = change
    return found


async def test_every_presentation_of_a_served_endpoint_has_an_expectation() -> None:
    assert set(SERVED_THERE) == {
        name for name, shown in PRESENTATIONS.items() if shown.endpoint in SERVED_ENDPOINTS
    }


@pytest.mark.usefixtures("access")
@pytest.mark.parametrize("signed_in", [False, True], ids=["no-cookie", "cookie"])
@pytest.mark.parametrize("name", sorted(SERVED_THERE))
async def test_the_rows_of_a_profile_at_its_issuer_host(
    walk: Walk, monkeypatch, name: str, signed_in: bool
) -> None:
    use_profiles(monkeypatch, SECOND)
    values = await walk.rows(walk.second, "second")
    before = await walk.stored()

    answer = await walk.send(name, Presented(walk.second, values), SECOND_HOST, signed_in=signed_in)

    assert (answer.status, answer.body, answer.statements) == SERVED_THERE[name]
    assert (answer.store, answer.redis) == ([], [])

    after = await walk.stored()
    changes = _changes(before, after)
    if name == "code":
        used = _row(before, "oauth_authorization_codes", "code", values["code"])
        assert changes.pop("oauth_authorization_codes") == {
            "added": set(),
            "gone": {used["id"]},
            "changed": set(),
        }
        source = used
    elif name in _VALUE_OF:
        column = "access_token" if name == "revoke_access" else "refresh_token"
        source = _row(before, "oauth_tokens", column, hash_oauth_token(values[_VALUE_OF[name]]))
    else:
        assert changes == {}
        return

    tokens = changes.pop("oauth_tokens")
    assert changes == {}
    assert tokens["gone"] == set()
    touched = {column for key, column in tokens["changed"] if key == source["id"]}
    assert {key for key, _ in tokens["changed"]} <= {source["id"]}
    if name in ("code", "refresh", "refresh_of_the_device_flow", "refresh_with_basic_credentials"):
        (added,) = [row for row in after["oauth_tokens"] if row["id"] in tokens["added"]]
        assert added["host_profile_id"] == "second"
        assert added["grant_id"] == source["grant_id"]
        assert added["resource"] == SECOND_RESOURCE
        assert touched == (
            set() if name == "code" else {"access_token_revoked_at", "refresh_token_revoked_at"}
        )
        return
    assert tokens["added"] == set()
    if name == "revoke_access":
        assert touched == {"access_token_revoked_at"}
    elif name == "revoke_refresh":
        assert touched == {"revoked", "access_token_revoked_at", "refresh_token_revoked_at"}
    else:
        assert {"refresh_token", "grant_id", "host_profile_id", "resource"}.isdisjoint(touched)
        assert "access_token" in touched


@pytest.mark.parametrize("name", REFRESHES)
async def test_a_refresh_without_access_to_the_profile(walk: Walk, monkeypatch, name: str) -> None:
    use_profiles(monkeypatch, SECOND)
    values = await walk.rows(walk.second, "second")
    before = await walk.stored()

    answer = await walk.send(name, Presented(walk.second, values), SECOND_HOST)

    assert (answer.status, answer.body) == (400, {"error": "invalid_grant"})
    assert answer.statements == _asked("refresh_rotating")
    assert (answer.store, answer.redis) == ([], [])
    assert await walk.stored() == before


async def test_an_exchange_without_access_to_the_profile(walk: Walk, monkeypatch) -> None:
    """The code is kept: it is exchanged once the account's rows allow it."""
    use_profiles(monkeypatch, SECOND)
    shown = Presented(walk.second, await walk.rows(walk.second, "second"))
    before = await walk.stored()

    answer = await walk.send("code", shown, SECOND_HOST)

    assert (answer.status, answer.body) == (400, {"error": "invalid_grant"})
    assert answer.statements == _asked("code_exchange", _CODE_READ)
    assert (answer.store, answer.redis) == ([], [])
    assert await walk.stored() == before

    async with _access_to_second(walk.world):
        with monkeypatch.context() as patched:
            patched.setattr(
                host_profile_access,
                "_rows_statement",
                lambda _user_id: text("SELECT 1 FROM no_such_table"),
            )
            answer = await walk.send("code", shown, SECOND_HOST)
        assert (answer.status, answer.body) == (400, {"error": "temporarily_unavailable"})
        assert await walk.stored() == before

        assert (await walk.send("code", shown, SECOND_HOST)).status == 200


@pytest.mark.usefixtures("access")
async def test_a_rotated_refresh_token_presented_again(walk: Walk, monkeypatch) -> None:
    use_profiles(monkeypatch, SECOND)
    values = await walk.rows(walk.second, "second")

    async def refresh(token: str) -> tuple[int, Any]:
        answer = await walk.world.request(
            "POST",
            TOKEN_URL,
            headers={"host": SECOND_HOST},
            data={
                "grant_type": "refresh_token",
                "client_id": walk.second["web"],
                "refresh_token": token,
            },
        )
        return answer.status_code, answer.json()

    status, issued = await refresh(values["refresh"])
    assert status == 200
    refused = (400, {"error": "invalid_grant"})
    assert await refresh(values["refresh"]) == refused
    assert await refresh(issued["refresh_token"]) == refused


@pytest.mark.usefixtures("access")
@pytest.mark.parametrize("name", sorted(SERVED_THERE))
async def test_the_served_endpoints_with_an_issuer_host_of_its_own(
    walk: Walk, monkeypatch, name: str
) -> None:
    use_profiles(monkeypatch, SPLIT)
    values = await walk.rows(walk.second, "second")
    shown = Presented(walk.second, values)
    before = await walk.stored()

    elsewhere = await walk.send(name, shown, SECOND_HOST)
    assert (elsewhere.status, elsewhere.body) == (404, NOT_FOUND)
    assert (elsewhere.statements, elsewhere.store, elsewhere.redis) == ([], [], [])
    assert await walk.stored() == before

    answer = await walk.send(name, shown, WWW_HOST)
    status, body, statements = SERVED_THERE[name]
    if name == "introspect":
        body = {**body, "aud": "https://www.second.example.org/mcp"}
    assert (answer.status, answer.body, answer.statements) == (status, body, statements)


async def test_introspection_on_another_additional_profile(walk: Walk, monkeypatch) -> None:
    """A client of ``third`` learns nothing about a token of ``second``."""
    use_profiles(monkeypatch, SECOND, THIRD)
    world = walk.world
    values = await walk.rows(walk.second, "second")
    of_third = _client("secret", f"secret-third-{uuid4().hex[:12]}", world.user_id)
    of_third.host_profile = "third"
    third_id = of_third.client_id
    async with world.maker() as session:
        session.add(of_third)
        await session.commit()
    try:
        answer = await walk.send(
            "introspect", Presented({**walk.second, "secret": third_id}, values), THIRD_HOST
        )
        assert (answer.status, answer.body) == (200, {"active": False})
        foreign = await walk.send("introspect", Presented(walk.second, values), THIRD_HOST)
        unknown = EXPECTED["introspect_unknown_client"]
        # #3427: the challenge names the profile the request came in on.
        realm = {"www-authenticate": 'Basic realm="third.example.net"'}
        assert foreign == replace(unknown, headers={**unknown.headers, **realm})
    finally:
        async with world.maker() as session:
            await session.execute(delete(OAuth2Client).where(OAuth2Client.client_id == third_id))
            await session.commit()


@pytest.mark.usefixtures("access")
@pytest.mark.parametrize("name", ["code", "refresh"])
async def test_the_resource_of_the_default_profile_is_refused(
    walk: Walk, monkeypatch, name: str
) -> None:
    use_profiles(monkeypatch, SECOND)
    values = await walk.rows(walk.second, "second")
    before = await walk.stored()
    method, url, kwargs = PRESENTATIONS[name].build(walk.world, Presented(walk.second, values))
    kwargs["data"]["resource"] = f"{ORIGIN}/mcp"

    answer = await walk.world.request(method, url, headers={"host": SECOND_HOST}, **kwargs)

    assert (answer.status_code, answer.json()["error"]) == (400, "invalid_target")
    assert await walk.stored() == before


@pytest.mark.usefixtures("access")
async def test_a_deployment_defined_client_of_the_profile(
    clients: Any,  # noqa: F811 - a fixture
    monkeypatch,
) -> None:
    use_profiles(monkeypatch, SECOND)
    world: World = clients.world
    entry = deployment_entry(clients.deployment, clients.deployment_secret)
    configure(monkeypatch, {**entry, "host_profile": "second"})
    await start(world, monkeypatch)
    _, refresh = await world.token(clients.deployment)
    async with world.maker() as session:
        await session.execute(
            update(OAuth2Token)
            .where(OAuth2Token.client_id == clients.deployment)
            .values(host_profile="second", grant_id=uuid4(), resource=SECOND_RESOURCE)
        )
        await session.commit()

    async def ask(host: str | None, secret: str) -> Any:
        return await world.request(
            "POST",
            TOKEN_URL,
            headers={} if host is None else {"host": host},
            data={
                "grant_type": "refresh_token",
                "client_id": clients.deployment,
                "client_secret": secret,
                "refresh_token": refresh,
            },
        )

    for refused in (
        await ask(SECOND_HOST, "another-secret"),
        await ask(None, clients.deployment_secret),
    ):
        assert refused.json()["error"] == "invalid_client"
    assert (await ask(SECOND_HOST, clients.deployment_secret)).status_code == 200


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
