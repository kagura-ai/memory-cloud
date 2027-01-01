"""The reads of an OAuth client by id and the client sync, on PostgreSQL (#3406).

Recorded here: the five client routes for an unknown id, another account's
client, a deployment-defined client and the caller's own client; creation and
registration of a client; the protocol paths of a deployment-defined client;
what revocation and introspection answer to a wrong secret and to an unknown
token; the page of a loopback client; and the start-up sync of the
deployment-defined clients.

Each path runs in the two states a deployment can be in (``STATES``:
``HOST_PROFILES`` empty, and one entry that is not enabled), always on the
default host. A path without a web session has one literal for both states. A
path that carries a web session has a second one in ``LISTED_STATE``. The
literals are never edited to follow a change.

Run on a private database only (``REQUIRE_TEST_DATABASE=1 TEST_DATABASE_URL=...``).
"""

from __future__ import annotations

import hashlib
import json
import re
import secrets
from collections.abc import AsyncIterator, Awaitable, Callable
from dataclasses import dataclass, replace
from types import SimpleNamespace
from typing import Any
from uuid import uuid4

import pytest
import pytest_asyncio
from sqlalchemy import delete, inspect, select

import services.oauth_deployment_clients as client_sync
import utils.encryption
from config.settings import get_settings
from models.auth import OAuth2AuthorizationCode, OAuth2Client, User
from tests.auth._host_profiles import use_profiles
from tests.integration._oauth_profile_pins import (
    CALLBACK,
    CLIENT_SECRET,
    KEPT_CALLBACK,
    MEMORY_SCOPE,
    RENEWING_READ,
    SESSION_READ,
    STATES,
    UNKNOWN_CLIENT,
    UNKNOWN_VALUE,
    VERIFIER,
    BothEngines,
    Recorded,
    World,
    oauth_world,
)
from tests.integration._sign_in_pins import shapes

pytestmark = [pytest.mark.asyncio(loop_scope="session"), pytest.mark.timeout(120)]

LOOPBACK_CALLBACK = "http://localhost:43110/callback"
DEPLOYMENT_NAME = "Example Connector"
#: Route -> its method, what follows the client id in its path, and its body.
CLIENT_ROUTES: dict[str, tuple[str, str, dict[str, Any]]] = {
    "get": ("GET", "", {}),
    "update": ("PUT", "", {"json": {"client_name": "Renamed client"}}),
    "hide": ("POST", "/hide", {}),
    "regenerate": ("POST", "/regenerate-secret", {}),
    "delete": ("DELETE", "", {}),
}
ENDPOINTS = ("revoke", "introspect")

_CODE = re.compile(r"\bcode=([\w-]+)")


def deployment_entry(client_id: str, secret: str, **values: Any) -> dict[str, Any]:
    """An ``OAUTH_DEPLOYMENT_CLIENTS`` entry of the pins."""
    return {
        "client_id": client_id,
        "client_name": DEPLOYMENT_NAME,
        "redirect_uris": [CALLBACK],
        "token_endpoint_auth_method": "client_secret_post",
        "client_secret_sha256": hashlib.sha256(secret.encode()).hexdigest(),
        "scope": MEMORY_SCOPE,
        **values,
    }


def configure(monkeypatch: pytest.MonkeyPatch, *entries: dict[str, Any]) -> None:
    monkeypatch.setattr(get_settings(), "oauth_deployment_clients", json.dumps(list(entries)))


async def client_row(world: World, client_id: str) -> dict[str, Any] | None:
    """The stored client, attribute by attribute."""
    async with world.maker() as session:
        row = (
            await session.execute(select(OAuth2Client).where(OAuth2Client.client_id == client_id))
        ).scalar_one_or_none()
        if row is None:
            return None
        return {
            column.key: getattr(row, column.key) for column in inspect(OAuth2Client).column_attrs
        }


@dataclass
class Clients:
    """The clients of the cases, beside those of ``world``."""

    world: World
    #: Client ids: the account's own client, another account's, one of the deployment
    #: settings, and one with a loopback redirect URI.
    own: str
    foreign: str
    deployment: str
    loopback: str
    deployment_secret: str
    created: list[str]

    async def record(self, method: str, url: str, **kwargs: Any) -> Recorded:
        """``World.record`` with what was issued for a client replaced as well."""
        recorded = await self.world.record(method, url, **kwargs)
        return replace(recorded, body=self._plain(recorded.body))

    def _plain(self, body: Any) -> Any:
        if isinstance(body, list):
            return [_CODE.sub(lambda code: f"code=<code:{len(code[1])}>", line) for line in body]
        if not isinstance(body, dict):
            return body
        plain = dict(body)
        for key in ("client_secret", "plaintext_secret"):
            if isinstance(plain.get(key), str):
                plain[key] = f"<secret:{len(plain[key])}>"
        for key in ("created_at", "visibility_expires_at"):
            if isinstance(plain.get(key), str):
                plain[key] = "<time>"
        client_id = plain.get("client_id")
        if isinstance(client_id, str) and client_id.startswith("oauth_"):
            self.created.append(client_id)
            plain["client_id"] = f"oauth_<{len(client_id) - len('oauth_')}>"
        return plain

    async def client_route(self, route: str, client_id: str) -> Recorded:
        method, path, kwargs = CLIENT_ROUTES[route]
        return await self.record(
            method,
            f"/api/v1/oauth/clients/{client_id}{path}",
            headers=self.world.cookie,
            **kwargs,
        )

    async def refused_route(self, route: str, client_id: str) -> Recorded:
        """A client route that leaves the stored client as it is."""
        before = await client_row(self.world, client_id)
        assert before is not None
        recorded = await self.client_route(route, client_id)
        assert await client_row(self.world, client_id) == before
        return recorded


@pytest_asyncio.fixture(loop_scope="session")
async def world(async_engine, monkeypatch) -> AsyncIterator[World]:
    async with oauth_world(async_engine, monkeypatch) as built:
        yield built


@pytest_asyncio.fixture(loop_scope="session")
async def clients(world: World, monkeypatch) -> AsyncIterator[Clients]:
    """The clients of the cases, stored; the deployment-defined one by the start-up sync."""
    tag = uuid4().hex[:12]
    other_user = f"oauth-pin-other-{tag}"
    ids = {role: f"{role}-{tag}" for role in ("own", "foreign", "deployment", "loopback")}
    monkeypatch.setattr(
        utils.encryption,
        "get_encryptor",
        lambda: SimpleNamespace(
            encrypt=lambda value: f"sealed:{value}",
            decrypt=lambda value: value.removeprefix("sealed:"),
        ),
    )

    def stored(role: str, **columns: Any) -> OAuth2Client:
        return OAuth2Client(
            **{
                "client_id": ids[role],
                "client_name": "OAuth client",
                "client_secret_hash": hashlib.sha256(CLIENT_SECRET.encode()).hexdigest(),
                "redirect_uris": [CALLBACK],
                "grant_types": ["authorization_code", "refresh_token"],
                "response_types": ["code"],
                "scope": MEMORY_SCOPE,
                "token_endpoint_auth_method": "client_secret_post",
                "provider": "custom",
                **columns,
            }
        )

    async with world.maker() as session:
        session.add(User(user_id=other_user, email=f"{other_user}@example.test", role="user"))
        await session.flush()
        session.add_all(
            [
                stored(
                    "own",
                    owner_id=world.user_id,
                    plaintext_secret_encrypted=f"sealed:{CLIENT_SECRET}",
                ),
                stored("foreign", owner_id=other_user),
                stored(
                    "loopback",
                    client_secret_hash="",
                    redirect_uris=[LOOPBACK_CALLBACK],
                    token_endpoint_auth_method="none",
                ),
            ]
        )
        await session.commit()
    secret = secrets.token_urlsafe(32)
    configure(monkeypatch, deployment_entry(ids["deployment"], secret))
    await client_sync.sync_deployment_clients_at_startup(world.maker)
    world.names.update({client_id: f"<{role}>" for role, client_id in ids.items()})

    built = Clients(world=world, deployment_secret=secret, created=[], **ids)
    try:
        yield built
    finally:
        added = [*ids.values(), *built.created]
        async with world.maker() as session:
            for statement in (
                delete(OAuth2AuthorizationCode).where(OAuth2AuthorizationCode.client_id.in_(added)),
                delete(OAuth2Client).where(OAuth2Client.client_id.in_(added)),
                delete(User).where(User.user_id == other_user),
            ):
                await session.execute(statement)
            await session.commit()


# --- the requests -------------------------------------------------------------------------

Case = Callable[[Clients], Awaitable[Recorded]]


def _for_each_route(name: str, case: Callable[[Clients, str], Awaitable[Recorded]]) -> None:
    for route in CLIENT_ROUTES:
        CASES[f"{name}[{route}]"] = lambda clients, route=route: case(clients, route)


def _for_each_endpoint(name: str, case: Callable[[Clients, str], Awaitable[Recorded]]) -> None:
    for path in ENDPOINTS:
        CASES[f"{name}[{path}]"] = lambda clients, path=path: case(clients, path)


async def _unknown_id(clients: Clients, route: str) -> Recorded:
    return await clients.client_route(route, UNKNOWN_CLIENT)


async def _not_the_owner(clients: Clients, route: str) -> Recorded:
    return await clients.refused_route(route, clients.foreign)


async def _deployment_defined(clients: Clients, route: str) -> Recorded:
    return await clients.refused_route(route, clients.deployment)


async def _own(clients: Clients, route: str) -> Recorded:
    return await clients.client_route(route, clients.own)


async def _new_client(clients: Clients, path: str, **kwargs: Any) -> Recorded:
    recorded = await clients.record("POST", f"/api/v1/oauth/{path}", **kwargs)
    (client_id,) = clients.created
    row = await client_row(clients.world, client_id)
    assert row is not None
    assert row["host_profile"] is None
    return recorded


async def created(clients: Clients) -> Recorded:
    body = {"client_name": "Example client", "redirect_uris": [CALLBACK]}
    return await _new_client(clients, "clients", headers=clients.world.cookie, json=body)


async def registered(clients: Clients) -> Recorded:
    body = {"client_name": "Example client", "redirect_uris": [KEPT_CALLBACK]}
    return await _new_client(clients, "register", json=body)


async def deployment_page(clients: Clients) -> Recorded:
    world = clients.world
    return await clients.record(
        "GET", world.authorize_url(clients.deployment), headers=world.cookie
    )


async def _deployment_consent(clients: Clients) -> Recorded:
    world = clients.world
    return await clients.record(
        "POST", world.authorize_url(clients.deployment), **world.consent_form()
    )


async def deployment_consent(clients: Clients) -> Recorded:
    return await _deployment_consent(clients)


async def deployment_token(clients: Clients) -> Recorded:
    await _deployment_consent(clients)
    (code,) = [real for real, name in clients.world.names.items() if name.startswith("<code:")]
    form = {
        "grant_type": "authorization_code",
        "client_id": clients.deployment,
        "client_secret": clients.deployment_secret,
        "code": code,
        "redirect_uri": CALLBACK,
        "code_verifier": VERIFIER,
    }
    return await clients.record("POST", "/api/v1/oauth/token", data=form)


async def deployment_device(clients: Clients) -> Recorded:
    return await clients.record(
        "POST", "/api/v1/oauth/device/authorize", data={"client_id": clients.deployment}
    )


async def _endpoint(clients: Clients, path: str, client_id: str, secret: str) -> Recorded:
    form = {"client_id": client_id, "client_secret": secret, "token": UNKNOWN_VALUE}
    return await clients.record("POST", f"/api/v1/oauth/{path}", data=form)


async def _endpoint_wrong_secret(clients: Clients, path: str) -> Recorded:
    return await _endpoint(clients, path, clients.world.secret, "another-secret")


async def _endpoint_unknown_token(clients: Clients, path: str) -> Recorded:
    return await _endpoint(clients, path, clients.deployment, clients.deployment_secret)


async def loopback_page(clients: Clients) -> Recorded:
    world = clients.world
    url = world.authorize_url(clients.loopback, redirect_uri=LOOPBACK_CALLBACK)
    return await clients.record("POST", url, **world.consent_form())


#: Name of the literal -> the request it records.
CASES: dict[str, Case] = {
    "CREATED": created,
    "REGISTERED": registered,
    "DEPLOYMENT_PAGE": deployment_page,
    "DEPLOYMENT_EXCHANGE[consent]": deployment_consent,
    "DEPLOYMENT_EXCHANGE[token]": deployment_token,
    "DEPLOYMENT_DEVICE": deployment_device,
    "LOOPBACK_PAGE": loopback_page,
}
_for_each_route("UNKNOWN_ID", _unknown_id)
_for_each_route("NOT_THE_OWNER", _not_the_owner)
_for_each_route("DEPLOYMENT_DEFINED", _deployment_defined)
_for_each_route("OWN", _own)
_for_each_endpoint("ENDPOINT_WRONG_SECRET", _endpoint_wrong_secret)
_for_each_endpoint("ENDPOINT_UNKNOWN_TOKEN", _endpoint_unknown_token)

# --- what they did --------------------------------------------------------------------------

#: Client route -> its answer to an id no row has.
UNKNOWN_ID: dict[str, Recorded] = dict.fromkeys(
    CLIENT_ROUTES,
    Recorded(
        status=404,
        body={
            "error": "HTTP-404",
            "message": "OAuth2 client not found: client-without-a-row",
            "details": {},
        },
        headers={},
        statements=["SELECT users", "SELECT oauth_clients"],
        store=RENEWING_READ,
        redis=[],
    ),
)
#: Client route -> its answer to a client of another account.
NOT_THE_OWNER: dict[str, Recorded] = {
    route: Recorded(
        status=403,
        body={"error": "AUTH-101", "message": message, "details": {}},
        headers={},
        statements=["SELECT users", "SELECT oauth_clients"],
        store=RENEWING_READ,
        redis=[],
    )
    for route, message in {
        "get": "You are not allowed to access this client",
        "update": "You are not allowed to modify this client",
        "hide": "Only owner can hide OAuth2 client secret",
        "regenerate": "You are not allowed to regenerate this client's secret",
        "delete": "You are not allowed to delete this client",
    }.items()
}
#: Client route -> its answer to a deployment-defined client: the same, it has no owner.
DEPLOYMENT_DEFINED: dict[str, Recorded] = dict(NOT_THE_OWNER)
#: Client route -> its answer to the caller's own client.
OWN: dict[str, Recorded] = {
    "get": Recorded(
        status=200,
        body={
            "client_id": "<own>",
            "client_name": "OAuth client",
            "redirect_uris": ["https://client.example.test/callback"],
            "grant_types": ["authorization_code", "refresh_token"],
            "response_types": ["code"],
            "scope": "memory:read memory:write",
            "token_endpoint_auth_method": "client_secret_post",
            "owner_id": "<user>",
            "provider": "custom",
            "created_at": "<time>",
            "plaintext_secret": "<secret:27>",
            "is_visible": True,
            "visibility_expires_at": None,
        },
        headers={},
        statements=["SELECT users", "SELECT oauth_clients"],
        store=RENEWING_READ,
        redis=[],
    ),
    "update": Recorded(
        status=200,
        body={
            "client_id": "<own>",
            "client_name": "Renamed client",
            "redirect_uris": ["https://client.example.test/callback"],
            "grant_types": ["authorization_code", "refresh_token"],
            "response_types": ["code"],
            "scope": "memory:read memory:write",
            "token_endpoint_auth_method": "client_secret_post",
            "owner_id": "<user>",
            "provider": "custom",
            "created_at": "<time>",
            "plaintext_secret": None,
            "is_visible": True,
            "visibility_expires_at": None,
        },
        headers={},
        statements=[
            "SELECT users",
            "SELECT oauth_clients",
            "UPDATE oauth_clients",
            "SELECT oauth_clients",
        ],
        store=RENEWING_READ,
        redis=[],
    ),
    "hide": Recorded(
        status=200,
        body={"status": "hidden", "client_id": "<own>"},
        headers={},
        statements=["SELECT users", "SELECT oauth_clients", "UPDATE oauth_clients"],
        store=RENEWING_READ,
        redis=[],
    ),
    "regenerate": Recorded(
        status=200,
        body={
            "client_id": "<own>",
            "client_name": "OAuth client",
            "redirect_uris": ["https://client.example.test/callback"],
            "grant_types": ["authorization_code", "refresh_token"],
            "response_types": ["code"],
            "scope": "memory:read memory:write",
            "token_endpoint_auth_method": "client_secret_post",
            "owner_id": "<user>",
            "provider": "custom",
            "created_at": "<time>",
            "plaintext_secret": "<secret:43>",
            "is_visible": True,
            "visibility_expires_at": "<time>",
            "client_secret": "<secret:43>",
        },
        headers={},
        statements=[
            "SELECT users",
            "SELECT oauth_clients",
            "UPDATE oauth_clients",
            "SELECT oauth_clients",
        ],
        store=RENEWING_READ,
        redis=[],
    ),
    "delete": Recorded(
        status=204,
        body="",
        headers={},
        statements=[
            "SELECT users",
            "SELECT oauth_clients",
            "SELECT oauth_tokens",
            "DELETE oauth_clients",
        ],
        store=RENEWING_READ,
        redis=[],
    ),
}
#: ``POST /clients``.
CREATED = Recorded(
    status=201,
    body={
        "client_id": "oauth_<22>",
        "client_name": "Example client",
        "redirect_uris": ["https://client.example.test/callback"],
        "grant_types": ["authorization_code", "refresh_token"],
        "response_types": ["code"],
        "scope": "openid memory:read memory:write memory:delete offline_access",
        "token_endpoint_auth_method": "client_secret_post",
        "owner_id": "<user>",
        "provider": "custom",
        "created_at": "<time>",
        "plaintext_secret": "<secret:43>",
        "is_visible": True,
        "visibility_expires_at": "<time>",
        "client_secret": "<secret:43>",
    },
    headers={},
    statements=["SELECT users", "INSERT oauth_clients", "SELECT oauth_clients"],
    store=RENEWING_READ,
    redis=[],
)
#: ``POST /register``.
REGISTERED = Recorded(
    status=201,
    body={
        "client_id": "oauth_<22>",
        "client_name": "Example client",
        "redirect_uris": ["https://oauth-redirect.googleusercontent.com/r/example-connected-app"],
        "grant_types": ["authorization_code", "refresh_token"],
        "response_types": ["code"],
        "scope": "openid memory:read memory:write memory:delete offline_access",
        "token_endpoint_auth_method": "none",
        "owner_id": None,
        "provider": "google_connected_apps",
        "created_at": "<time>",
        "is_visible": False,
        "visibility_expires_at": None,
    },
    headers={},
    statements=["INSERT oauth_clients", "SELECT oauth_clients"],
    store=[],
    redis=[
        ("incr", "dcr_rate_limit:<ip>"),
        ("ttl", "dcr_rate_limit:<ip>"),
        ("expire", "dcr_rate_limit:<ip>"),
    ],
)
#: The authorization page of a deployment-defined client.
DEPLOYMENT_PAGE = Recorded(
    status=200,
    body=[
        "Kagura Memory Cloud - Authorization",
        "Secure Authorization",
        "Authorization Request",
        "Allow this app to access your Kagura Memory Cloud",
        "Example Connector",
        "Read your memories",
        "Write new memories",
        "After you approve, you will be sent to",
        "client.example.test",
        "Signing in as",
        "<user>@example.test",
        "<form method=POST action=/api/v1/oauth/authorize?client_id=<deployment>&redirect_uri=https%3A%2F%2Fclient.example.test%2Fcallback&response_type=code&scope=memory%3Aread+memory%3Awrite&state=client-state&code_challenge=93LltLTApSQW4QkXWxfgakFBjwDLlkDjPm3wyRda9aM&code_challenge_method=S256>",
        "<input type=hidden name=confirm value=no>",
        "<input type=hidden name=csrf_token value=<csrf>>",
        "Cancel",
        "<form method=POST action=/api/v1/oauth/authorize?client_id=<deployment>&redirect_uri=https%3A%2F%2Fclient.example.test%2Fcallback&response_type=code&scope=memory%3Aread+memory%3Awrite&state=client-state&code_challenge=93LltLTApSQW4QkXWxfgakFBjwDLlkDjPm3wyRda9aM&code_challenge_method=S256>",
        "<input type=hidden name=confirm value=yes>",
        "<input type=hidden name=csrf_token value=<csrf>>",
        "Authorize",
    ],
    headers={"cache-control": "no-store"},
    statements=[
        "SELECT oauth_clients",
        "SELECT users",
        "SELECT workspaces",
        "SELECT oauth_grant_settings",
    ],
    store=RENEWING_READ,
    redis=[],
)
#: The consent for a deployment-defined client, and the exchange of its code.
DEPLOYMENT_EXCHANGE: dict[str, Recorded] = {
    "consent": Recorded(
        status=303,
        body="",
        headers={
            "location": "https://client.example.test/callback?code=<code:48>&state=client-state"
        },
        statements=[
            "SELECT oauth_clients",
            "SELECT oauth_tokens",
            "SELECT oauth_authorization_codes",
            "SELECT oauth_device_codes",
            "SELECT oauth_clients",
            "SET",
            "SELECT users FOR KEY SHARE",
            "SET",
            "INSERT oauth_authorization_codes",
        ],
        store=[*RENEWING_READ, SESSION_READ],
        redis=[],
    ),
    "token": Recorded(
        status=200,
        body={
            "token_type": "Bearer",
            "access_token": "<access:43>",
            "expires_in": 3600,
            "scope": "memory:read memory:write",
            "refresh_token": "<refresh:43>",
        },
        headers={"cache-control": "no-store"},
        statements=[
            "SELECT oauth_clients",
            "SELECT oauth_authorization_codes FOR UPDATE",
            "DELETE oauth_authorization_codes",
            "LOCK",
            "SELECT oauth_token_storage",
            "INSERT oauth_tokens",
            "SAVEPOINT",
            "INSERT audit_logs",
            "RELEASE SAVEPOINT",
        ],
        store=[],
        redis=[],
    ),
}
#: Device authorization of a deployment-defined client.
DEPLOYMENT_DEVICE = Recorded(
    status=400,
    body={
        "error": "unauthorized_client",
        "error_description": "This client may not use the device authorization grant.",
    },
    headers={"cache-control": "no-store"},
    statements=["SELECT oauth_clients"],
    store=[],
    redis=[
        ("incr", "device_authorize:<ip>"),
        ("ttl", "device_authorize:<ip>"),
        ("expire", "device_authorize:<ip>"),
    ],
)
#: Endpoint -> its answer to a known client with a wrong secret.
ENDPOINT_WRONG_SECRET: dict[str, Recorded] = {
    "revoke": Recorded(
        status=401,
        body={"error": "invalid_client", "error_description": "Client authentication failed."},
        headers={
            "cache-control": "no-store",
            "www-authenticate": 'Basic realm="Kagura Memory Cloud OAuth"',
        },
        statements=["SELECT oauth_clients"],
        store=[],
        redis=[],
    ),
    "introspect": Recorded(
        status=401,
        body={"error": "invalid_client", "error_description": "Client authentication failed."},
        headers={
            "cache-control": "no-store",
            "www-authenticate": 'Basic realm="Kagura Memory Cloud OAuth"',
        },
        statements=["SELECT oauth_clients"],
        store=[],
        redis=[],
    ),
}
#: Endpoint -> its answer to a deployment-defined client and a token no row has.
ENDPOINT_UNKNOWN_TOKEN: dict[str, Recorded] = {
    "revoke": Recorded(
        status=200,
        body={"status": "ok"},
        headers={},
        statements=["SELECT oauth_clients", "SELECT oauth_tokens"],
        store=[],
        redis=[],
    ),
    "introspect": Recorded(
        status=200,
        body={"active": False},
        headers={},
        statements=["SELECT oauth_clients", "SELECT oauth_tokens"],
        store=[],
        redis=[],
    ),
}
#: The consent for a client with a loopback redirect URI.
LOOPBACK_PAGE = Recorded(
    status=200,
    body=[
        "Kagura Memory Cloud - Return to the app",
        "Return to OAuth client",
        "OAuth client is waiting for this sign-in. If the button does not open it, paste the URL below into OAuth client, on the computer where it runs.",
        "Continue to OAuth client",
        "Callback URL",
        "http://localhost:43110/callback?code=<code:48>&state=client-state",
        "If the button ends on a connection error (common with WSL2, SSH or a remote machine), copy the whole URL above, or the address of the error page, and paste it where OAuth client asks for it. In Claude Code, the /mcp sign-in screen asks for it. The URL works once and only for a few minutes; do not share it.",
    ],
    headers={"cache-control": "no-store"},
    statements=[
        "SELECT oauth_clients",
        "SELECT oauth_tokens",
        "SELECT oauth_authorization_codes",
        "SELECT oauth_device_codes",
        "SELECT oauth_clients",
        "SET",
        "SELECT users FOR KEY SHARE",
        "SET",
        "INSERT oauth_authorization_codes",
        "SELECT oauth_clients",
        "SELECT users",
    ],
    store=[*RENEWING_READ, SESSION_READ],
    redis=[],
)


def _expected() -> dict[str, Recorded]:
    tables: dict[str, Recorded | dict[str, Recorded]] = {
        "UNKNOWN_ID": UNKNOWN_ID,
        "NOT_THE_OWNER": NOT_THE_OWNER,
        "DEPLOYMENT_DEFINED": DEPLOYMENT_DEFINED,
        "OWN": OWN,
        "CREATED": CREATED,
        "REGISTERED": REGISTERED,
        "DEPLOYMENT_PAGE": DEPLOYMENT_PAGE,
        "DEPLOYMENT_EXCHANGE": DEPLOYMENT_EXCHANGE,
        "DEPLOYMENT_DEVICE": DEPLOYMENT_DEVICE,
        "ENDPOINT_WRONG_SECRET": ENDPOINT_WRONG_SECRET,
        "ENDPOINT_UNKNOWN_TOKEN": ENDPOINT_UNKNOWN_TOKEN,
        "LOOPBACK_PAGE": LOOPBACK_PAGE,
    }
    flat: dict[str, Recorded] = {}
    for name, literal in tables.items():
        if isinstance(literal, dict):
            flat.update({f"{name}[{key}]": recorded for key, recorded in literal.items()})
        else:
            flat[name] = literal
    return flat


EXPECTED: dict[str, Recorded] = _expected()

#: The paths of a web session with an entry listed. The access decision of the account is in
#: force then: the session is read once more, unrenewed, and its access rows are read, both
#: before anything else. The answer and every other statement and command are the same.
LISTED_STATE: dict[str, Recorded] = {
    # Added: ``SELECT account_host_profiles`` and the first ``get``.
    **{
        f"{table}[{route}]": replace(
            EXPECTED[f"{table}[{route}]"],
            statements=["SELECT account_host_profiles", "SELECT users", "SELECT oauth_clients"],
            store=[SESSION_READ, *RENEWING_READ],
        )
        for table in ("UNKNOWN_ID", "NOT_THE_OWNER", "DEPLOYMENT_DEFINED")
        for route in CLIENT_ROUTES
    },
    # Added: ``SELECT account_host_profiles`` and the first ``get``.
    "OWN[get]": replace(
        EXPECTED["OWN[get]"],
        statements=["SELECT account_host_profiles", "SELECT users", "SELECT oauth_clients"],
        store=[SESSION_READ, *RENEWING_READ],
    ),
    # Added: ``SELECT account_host_profiles`` and the first ``get``.
    "OWN[update]": replace(
        EXPECTED["OWN[update]"],
        statements=[
            "SELECT account_host_profiles",
            "SELECT users",
            "SELECT oauth_clients",
            "UPDATE oauth_clients",
            "SELECT oauth_clients",
        ],
        store=[SESSION_READ, *RENEWING_READ],
    ),
    # Added: ``SELECT account_host_profiles`` and the first ``get``.
    "OWN[hide]": replace(
        EXPECTED["OWN[hide]"],
        statements=[
            "SELECT account_host_profiles",
            "SELECT users",
            "SELECT oauth_clients",
            "UPDATE oauth_clients",
        ],
        store=[SESSION_READ, *RENEWING_READ],
    ),
    # Added: ``SELECT account_host_profiles`` and the first ``get``.
    "OWN[regenerate]": replace(
        EXPECTED["OWN[regenerate]"],
        statements=[
            "SELECT account_host_profiles",
            "SELECT users",
            "SELECT oauth_clients",
            "UPDATE oauth_clients",
            "SELECT oauth_clients",
        ],
        store=[SESSION_READ, *RENEWING_READ],
    ),
    # Added: ``SELECT account_host_profiles`` and the first ``get``.
    "OWN[delete]": replace(
        EXPECTED["OWN[delete]"],
        statements=[
            "SELECT account_host_profiles",
            "SELECT users",
            "SELECT oauth_clients",
            "SELECT oauth_tokens",
            "DELETE oauth_clients",
        ],
        store=[SESSION_READ, *RENEWING_READ],
    ),
    # Added: ``SELECT account_host_profiles`` and the first ``get``.
    "CREATED": replace(
        EXPECTED["CREATED"],
        statements=[
            "SELECT account_host_profiles",
            "SELECT users",
            "INSERT oauth_clients",
            "SELECT oauth_clients",
        ],
        store=[SESSION_READ, *RENEWING_READ],
    ),
    # Added: ``SELECT account_host_profiles`` and the first ``get``.
    "DEPLOYMENT_PAGE": replace(
        EXPECTED["DEPLOYMENT_PAGE"],
        statements=[
            "SELECT account_host_profiles",
            "SELECT oauth_clients",
            "SELECT users",
            "SELECT workspaces",
            "SELECT oauth_grant_settings",
        ],
        store=[SESSION_READ, *RENEWING_READ],
    ),
    # Added: ``SELECT account_host_profiles`` and the first ``get``.
    "DEPLOYMENT_EXCHANGE[consent]": replace(
        EXPECTED["DEPLOYMENT_EXCHANGE[consent]"],
        statements=[
            "SELECT account_host_profiles",
            "SELECT oauth_clients",
            "SELECT oauth_tokens",
            "SELECT oauth_authorization_codes",
            "SELECT oauth_device_codes",
            "SELECT oauth_clients",
            "SET",
            "SELECT users FOR KEY SHARE",
            "SET",
            "INSERT oauth_authorization_codes",
        ],
        store=[SESSION_READ, *RENEWING_READ, SESSION_READ],
    ),
    # Added: ``SELECT account_host_profiles`` and the first ``get``.
    "LOOPBACK_PAGE": replace(
        EXPECTED["LOOPBACK_PAGE"],
        statements=[
            "SELECT account_host_profiles",
            "SELECT oauth_clients",
            "SELECT oauth_tokens",
            "SELECT oauth_authorization_codes",
            "SELECT oauth_device_codes",
            "SELECT oauth_clients",
            "SET",
            "SELECT users FOR KEY SHARE",
            "SET",
            "INSERT oauth_authorization_codes",
            "SELECT oauth_clients",
            "SELECT users",
        ],
        store=[SESSION_READ, *RENEWING_READ, SESSION_READ],
    ),
}


def expected(state: str, case: str) -> Recorded:
    """The literal of ``case`` in ``state``."""
    if state == "listed" and case in LISTED_STATE:
        return LISTED_STATE[case]
    return EXPECTED[case]


@pytest.mark.parametrize("state", STATES)
@pytest.mark.parametrize("case", sorted(CASES))
async def test_the_path_is_as_recorded(
    clients: Clients, monkeypatch, state: str, case: str
) -> None:
    use_profiles(monkeypatch, *STATES[state])
    assert await CASES[case](clients) == expected(state, case)


async def test_every_case_has_a_literal() -> None:
    assert set(CASES) == set(EXPECTED)
    assert set(LISTED_STATE) <= set(EXPECTED)


# --- the start-up sync ------------------------------------------------------------------------

LOCK_AND_READ = ["SELECT pg_advisory_xact_lock", "SELECT oauth_clients"]
#: Statements of the sync: nothing configured, the first start with an entry, the same
#: entry again, and the entry with another name.
SYNC_NOTHING: list[str] = []
SYNC_FIRST = [*LOCK_AND_READ, "INSERT oauth_clients"]
SYNC_UNCHANGED = [*LOCK_AND_READ]
SYNC_CHANGED = [*LOCK_AND_READ, "UPDATE oauth_clients"]
#: The row of the first start, but for its number, its id and its time of creation.
SYNC_ROW: dict[str, Any] = {
    "client_secret_hash": "deployment-client:secret-not-stored",
    "client_name": DEPLOYMENT_NAME,
    "owner_id": None,
    "workspace_id": None,
    "redirect_uris": [CALLBACK],
    "grant_types": ["authorization_code", "refresh_token"],
    "response_types": ["code"],
    "scope": MEMORY_SCOPE,
    "token_endpoint_auth_method": "client_secret_post",
    "updated_at": None,
    "hidden_at": None,
    "visibility_expires_at": None,
    "plaintext_secret_encrypted": None,
    "provider": "deployment",
    "host_profile": None,
}


async def start(world: World, monkeypatch) -> tuple[list[str], list[Any]]:
    """One start-up sync: its statement shapes, and what each run of the sync returned."""
    results: list[Any] = []
    real = client_sync.sync_deployment_clients

    async def kept(db: Any, entries: Any) -> Any:
        results.append(await real(db, entries))
        return results[-1]

    world.store.commands.clear()
    world.redis.commands.clear()
    with monkeypatch.context() as patch, BothEngines(*world.engines) as recorder:
        patch.setattr(client_sync, "sync_deployment_clients", kept)
        await client_sync.sync_deployment_clients_at_startup(world.maker)
    assert (world.store.commands, world.redis.commands) == ([], [])
    return shapes(recorder.statements), results


@pytest_asyncio.fixture(loop_scope="session")
async def sync_id(world: World) -> AsyncIterator[str]:
    client_id = f"sync-{uuid4().hex[:12]}"
    yield client_id
    async with world.maker() as session:
        await session.execute(delete(OAuth2Client).where(OAuth2Client.client_id == client_id))
        await session.commit()


@pytest.mark.parametrize("state", STATES)
async def test_a_start_with_nothing_configured_does_nothing(
    world: World, monkeypatch, state: str
) -> None:
    use_profiles(monkeypatch, *STATES[state])
    configure(monkeypatch)
    assert await start(world, monkeypatch) == (SYNC_NOTHING, [])


@pytest.mark.parametrize("state", STATES)
async def test_the_starts_with_an_entry(
    world: World, sync_id: str, monkeypatch, state: str
) -> None:
    use_profiles(monkeypatch, *STATES[state])
    entry = deployment_entry(sync_id, secrets.token_urlsafe(32))

    configure(monkeypatch, entry)
    statements, (result,) = await start(world, monkeypatch)
    assert statements == SYNC_FIRST
    assert (result.created, result.updated) == ((sync_id,), {})
    first = await client_row(world, sync_id)
    assert first is not None
    assert first["created_at"] is not None
    assert first == {
        **SYNC_ROW,
        "id": first["id"],
        "client_id": sync_id,
        "created_at": first["created_at"],
    }

    statements, (result,) = await start(world, monkeypatch)
    assert statements == SYNC_UNCHANGED
    assert (result.created, result.updated) == ((), {})
    assert await client_row(world, sync_id) == first

    configure(monkeypatch, {**entry, "client_name": "Renamed Connector"})
    statements, (result,) = await start(world, monkeypatch)
    assert statements == SYNC_CHANGED
    assert (result.created, result.updated) == ((), {sync_id: ("client_name",)})
    changed = await client_row(world, sync_id)
    assert changed is not None
    assert changed["updated_at"] is not None
    assert changed == {
        **first,
        "client_name": "Renamed Connector",
        "updated_at": changed["updated_at"],
    }
