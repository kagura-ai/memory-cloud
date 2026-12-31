"""Pins of the MCP endpoint without a host profile and with a listed one (#3403).

Each test runs in three cases that give one answer: ``HOST_PROFILES`` empty,
one entry that is not enabled, and a request on the host of that entry (the
endpoint, called directly, resolves it to the default profile). The literals
are the answers, the warning lines and the credential lookups of the endpoint
as recorded before an MCP session was bound to a host profile.

``mcp_asgi_app`` is called directly with a real ``MCPSessionManager``. Where
credentials are the subject the real ``authenticate_mcp_request`` runs and only
its two token stores are replaced; elsewhere a stand-in admits one account.
"""

from __future__ import annotations

import json
import logging
from collections.abc import Iterable
from dataclasses import dataclass, field
from datetime import datetime
from typing import Any
from uuid import UUID

import pytest

import mcp_server.auth as mcp_auth
import mcp_server.transport as transport
from auth.session import SESSION_COOKIE_NAME
from config.settings import get_settings
from mcp_server.auth import OAuthGrant
from mcp_server.session import MCPSessionManager, is_server_minted_session_id
from tests.auth._host_profiles import LISTED, use_profiles

pytestmark = pytest.mark.asyncio

FRONTEND = "https://memory.example.com"
DEFAULT_HOST = b"memory.example.com"
DEFAULT_ORIGINS = (
    "https://memory.example.com",
    "http://localhost:3000",
    "http://localhost:8080",
    "https://tools.example.com",
)

ACCOUNT = "user-1"
KEY = "kagura_live-key"
TOKEN = "opaque-live-token"
COOKIE = f"{SESSION_COOKIE_NAME}=sid-1".encode()
MINTED = "mcp-0123456789abcdef"
LONG_AGO = datetime(2020, 1, 1)
WORKSPACE = UUID("0b7f2c1e-4d3a-4e5f-9a8b-1c2d3e4f5a6b")
OTHER_WORKSPACE = UUID("7a1d9e40-52c6-4f0b-8f3e-6b5a4c3d2e1f")

INITIALIZE: dict[str, Any] = {
    "jsonrpc": "2.0",
    "id": 1,
    "method": "initialize",
    "params": {"protocolVersion": "2025-03-26"},
}
STATELESS: dict[str, Any] = {
    "jsonrpc": "2.0",
    "id": 1,
    "method": "server/discover",
    "params": {
        "_meta": {
            "io.modelcontextprotocol/protocolVersion": "2026-07-28",
            "io.modelcontextprotocol/clientCapabilities": {},
        }
    },
}
STATELESS_HEADERS = {b"mcp-protocol-version": b"2026-07-28", b"mcp-method": b"server/discover"}

JSON_TYPE = [b"content-type", b"application/json"]
_METADATA = 'resource_metadata="https://memory.example.com/.well-known/oauth-protected-resource"'

ORIGIN_REFUSED = (
    b'{"jsonrpc": "2.0", "id": null, "error": {"code": -32600, "message": '
    b'"Forbidden: the request Origin is not allowed for this MCP server"}}'
)
NO_CREDENTIAL = (
    b'{"error": "invalid_request", "error_description": '
    b'"Authorization header or session cookie required"}'
)
NO_CREDENTIAL_CHALLENGE = f'Bearer realm="Kagura Memory Cloud", {_METADATA}'.encode()
UNKNOWN_BEARER = (
    b'{"error": "invalid_token", "error_description": "Invalid or expired Bearer token"}'
)
UNKNOWN_BEARER_CHALLENGE = (
    'Bearer realm="Kagura Memory Cloud", error="invalid_token", '
    f'error_description="Invalid or expired Bearer token", {_METADATA}'
).encode()
#: What the module of the authentication and the transport warn about, in order.
UNKNOWN_KEY_WARNINGS = [
    "MCP auth failed: token=kagura_l...",
    "MCP auth failed: Invalid or expired Bearer token",
]
UNKNOWN_TOKEN_WARNINGS = [
    "MCP auth failed: method=oauth2, reason=invalid_or_expired_token",
    "MCP auth failed: Invalid or expired Bearer token",
]
NO_SESSION_ID = (
    b'{"error": "Missing session_id", "message": '
    b'"DELETE requires the Mcp-Session-Id header of the session to end."}'
)


def session_not_found(session_id: str) -> bytes:
    return (
        '{"jsonrpc": "2.0", "error": {"code": -32603, "message": '
        '"This session id cannot be used by this connection. '
        'Send a new initialize request without Mcp-Session-Id.", '
        f'"data": {{"session_id": "{session_id}", "action": '
        "\"Send a new 'initialize' request without the Mcp-Session-Id header\"}}, "
        '"id": null}'
    ).encode()


def warnings(caplog: pytest.LogCaptureFixture) -> list[str]:
    """The endpoint's own lines at warning level or above, in order."""
    return [
        record.getMessage()
        for record in caplog.records
        if record.name.startswith("mcp_server") and record.levelno >= logging.WARNING
    ]


@dataclass
class Answer:
    status: int
    headers: list[list[bytes]]
    body: bytes

    def header(self, name: bytes) -> bytes | None:
        return dict(self.headers).get(name)


@dataclass
class Endpoint:
    """``mcp_asgi_app`` on one host, and what its replaced parts recorded."""

    host: bytes
    manager: Any = field(default_factory=MCPSessionManager)
    #: ``(store, credential)`` of every lookup, in order.
    lookups: list[tuple[str, str]] = field(default_factory=list)
    key_known: bool = True
    token_known: bool = True
    account: str = ACCOUNT
    workspace: UUID | None = None
    #: How often the authentication stand-in ran.
    authenticated: int = 0

    async def call(
        self,
        body: dict[str, Any] | None,
        headers: dict[bytes, bytes] | None = None,
        *,
        method: str = "POST",
        host: bytes | None = None,
    ) -> Answer:
        raw = json.dumps(body).encode() if body is not None else b""
        messages: list[dict[str, Any]] = []

        async def receive() -> dict[str, Any]:
            return {"type": "http.request", "body": raw, "more_body": False}

        async def send(message: Any) -> None:
            messages.append(message)

        scope = {
            "type": "http",
            "method": method,
            "path": "/mcp/",
            "query_string": b"",
            "headers": [(b"host", host or self.host), *(headers or {}).items()],
        }
        await transport.mcp_asgi_app(scope, receive, send)
        return Answer(
            messages[0]["status"],
            [list(header) for header in messages[0]["headers"]],
            b"".join(message.get("body", b"") for message in messages[1:]),
        )

    async def open(self, host: bytes | None = None) -> str:
        """Open a session with ``initialize``; its id."""
        answer = await self.call(INITIALIZE, host=host)
        assert answer.status == 200
        session_id = answer.header(b"mcp-session-id")
        assert session_id is not None
        return session_id.decode()

    async def named(
        self, session_id: str, method: str = "POST", *, host: bytes | None = None
    ) -> Answer:
        """One request that names ``session_id``."""
        body = {"jsonrpc": "2.0", "id": 2, "method": "ping"} if method == "POST" else None
        return await self.call(
            body, {b"mcp-session-id": session_id.encode()}, method=method, host=host
        )


def make_endpoint(monkeypatch: pytest.MonkeyPatch, host: bytes) -> Endpoint:
    """An endpoint with the settings of the default profile and a session manager of its own."""
    settings = get_settings()
    monkeypatch.setattr(settings, "frontend_url", FRONTEND)
    monkeypatch.setattr(settings, "cors_origins", "http://localhost:3000,http://localhost:8080")
    monkeypatch.setattr(settings, "mcp_allowed_origins", "https://tools.example.com")
    endpoint = Endpoint(host)

    async def workspace(_user_id: str) -> UUID | None:
        return endpoint.workspace

    monkeypatch.setattr(transport, "_get_user_workspace_id", workspace)
    monkeypatch.setattr(transport, "get_session_manager", lambda: endpoint.manager)
    return endpoint


def replace_stores(monkeypatch: pytest.MonkeyPatch, endpoint: Endpoint) -> None:
    """Record every lookup of the two token stores; the authentication stays the real one."""

    async def verify_api_key(token: str) -> tuple[str, None, None] | None:
        endpoint.lookups.append(("api_key", token))
        return (ACCOUNT, None, None) if endpoint.key_known else None

    async def verify_oauth2_token(token: str, *, host_profile: str) -> OAuthGrant | None:
        endpoint.lookups.append(("oauth", token))
        return OAuthGrant(ACCOUNT, "memory:read", None) if endpoint.token_known else None

    monkeypatch.setattr(mcp_auth, "_verify_api_key", verify_api_key)
    monkeypatch.setattr(mcp_auth, "_verify_oauth2_token", verify_oauth2_token)


def admit(monkeypatch: pytest.MonkeyPatch, endpoint: Endpoint) -> None:
    """Admit ``endpoint.account`` whatever the request carries."""

    async def authenticate(**_kwargs: Any) -> tuple[str, None, None]:
        endpoint.authenticated += 1
        return endpoint.account, None, None

    monkeypatch.setattr(transport, "authenticate_mcp_request", authenticate)


def bearer(token: str) -> dict[bytes, bytes]:
    return {b"authorization": f"Bearer {token}".encode()}


def era(name: str) -> tuple[dict[str, Any], dict[bytes, bytes]]:
    """A request that opens a session, or a stateless one: body and headers."""
    return (STATELESS, dict(STATELESS_HEADERS)) if name == "stateless" else (INITIALIZE, {})


ERAS = pytest.mark.parametrize("era_name", ["session", "stateless"])


@pytest.fixture(
    params=[
        pytest.param(((), DEFAULT_HOST), id="empty"),
        pytest.param(((LISTED,), DEFAULT_HOST), id="listed"),
        pytest.param(((LISTED,), b"listed.example.org"), id="listed-host"),
    ]
)
def endpoint(request: pytest.FixtureRequest, monkeypatch: pytest.MonkeyPatch) -> Endpoint:
    profiles, host = request.param
    use_profiles(monkeypatch, *profiles)
    return make_endpoint(monkeypatch, host)


@pytest.fixture
def stores(endpoint: Endpoint, monkeypatch: pytest.MonkeyPatch) -> Endpoint:
    replace_stores(monkeypatch, endpoint)
    return endpoint


@pytest.fixture
def admitted(endpoint: Endpoint, monkeypatch: pytest.MonkeyPatch) -> Endpoint:
    admit(monkeypatch, endpoint)
    return endpoint


# --------------------------------------------------------------------- Origin


@pytest.mark.usefixtures("endpoint")
async def test_the_origins_that_are_served() -> None:
    assert transport._allowed_origins() == set(DEFAULT_ORIGINS)


@pytest.mark.parametrize("origin", [*DEFAULT_ORIGINS, None])
async def test_a_listed_origin_and_no_origin_are_served(
    admitted: Endpoint, origin: str | None
) -> None:
    headers = {} if origin is None else {b"origin": origin.encode()}
    assert (await admitted.call(INITIALIZE, headers)).status == 200
    assert admitted.authenticated == 1


@pytest.mark.parametrize("origin", ["https://other.example", "null", "https://listed.example.org"])
async def test_any_other_origin_is_refused(
    admitted: Endpoint, caplog: pytest.LogCaptureFixture, origin: str
) -> None:
    answer = await admitted.call(INITIALIZE, {b"origin": origin.encode()})
    assert answer == Answer(403, [JSON_TYPE], ORIGIN_REFUSED)
    assert admitted.authenticated == 0
    assert warnings(caplog) == [f"MCP request refused: Origin '{origin}' is not allowed"]


# ---------------------------------------------------------------- credentials


@ERAS
async def test_no_credential(
    stores: Endpoint, caplog: pytest.LogCaptureFixture, era_name: str
) -> None:
    answer = await stores.call(*era(era_name))
    assert answer == Answer(
        401, [JSON_TYPE, [b"www-authenticate", NO_CREDENTIAL_CHALLENGE]], NO_CREDENTIAL
    )
    assert stores.lookups == []
    assert warnings(caplog) == ["MCP auth failed: Authorization header or session cookie required"]


@ERAS
@pytest.mark.parametrize(("store", "credential"), [("api_key", KEY), ("oauth", TOKEN)])
async def test_a_known_key_or_token_is_admitted(
    stores: Endpoint, caplog: pytest.LogCaptureFixture, era_name: str, store: str, credential: str
) -> None:
    body, headers = era(era_name)
    answer = await stores.call(body, headers | bearer(credential))
    assert answer.status == 200
    assert stores.lookups == [(store, credential)]
    assert warnings(caplog) == []
    session_id = answer.header(b"mcp-session-id")
    if era_name == "session":
        assert session_id is not None and is_server_minted_session_id(session_id.decode())
        assert list(stores.manager._sessions) == [session_id.decode()]
    else:
        assert session_id is None
        assert stores.manager._sessions == {}


@ERAS
@pytest.mark.parametrize(
    ("store", "credential", "lines"),
    [("api_key", KEY, UNKNOWN_KEY_WARNINGS), ("oauth", TOKEN, UNKNOWN_TOKEN_WARNINGS)],
)
async def test_an_unknown_key_or_token_is_refused(
    stores: Endpoint,
    caplog: pytest.LogCaptureFixture,
    era_name: str,
    store: str,
    credential: str,
    lines: list[str],
) -> None:
    stores.key_known = stores.token_known = False
    body, headers = era(era_name)
    answer = await stores.call(body, headers | bearer(credential))
    assert answer == Answer(
        401, [JSON_TYPE, [b"www-authenticate", UNKNOWN_BEARER_CHALLENGE]], UNKNOWN_BEARER
    )
    assert stores.lookups == [(store, credential)]
    assert warnings(caplog) == lines


@ERAS
async def test_a_session_cookie_is_read_for_the_default_profile(
    stores: Endpoint, monkeypatch: pytest.MonkeyPatch, era_name: str
) -> None:
    reads: list[tuple[bytes, str]] = []

    async def verify(cookie: bytes, *, host_profile: str, profile_access: Any) -> str:
        reads.append((cookie, host_profile))
        return ACCOUNT

    monkeypatch.setattr(mcp_auth, "_verify_session_cookie", verify)
    body, headers = era(era_name)
    assert (await stores.call(body, headers | {b"cookie": COOKIE})).status == 200
    assert reads == [(COOKIE, "default")]
    assert stores.lookups == []


# ------------------------------------------------------------------- sessions


def _age(endpoint: Endpoint, session_id: str) -> Any:
    session = endpoint.manager._sessions[session_id]
    session.last_active_at = LONG_AGO
    return session


@pytest.mark.parametrize("workspace", [None, WORKSPACE])
async def test_initialize_opens_a_session_of_the_caller(
    admitted: Endpoint, workspace: UUID | None
) -> None:
    admitted.workspace = workspace
    session_id = await admitted.open()
    assert list(admitted.manager._sessions) == [session_id]
    session = admitted.manager._sessions[session_id]
    assert (session.session_id, session.user_id, session.workspace_id) == (
        session_id,
        ACCOUNT,
        workspace,
    )


async def test_the_owner_uses_its_session_again(admitted: Endpoint) -> None:
    session_id = await admitted.open()
    session = _age(admitted, session_id)
    assert (await admitted.named(session_id)).status == 200
    assert session.last_active_at > LONG_AGO
    assert admitted.manager._sessions == {session_id: session}


@pytest.mark.parametrize("method", ["POST", "DELETE", "GET"])
@pytest.mark.parametrize(
    ("account", "workspace", "requester"),
    [
        (
            "user-2",
            WORKSPACE,
            f"requester=user-2, stored_workspace={WORKSPACE}, requested_workspace={WORKSPACE}",
        ),
        (
            ACCOUNT,
            OTHER_WORKSPACE,
            f"requester=user-1, stored_workspace={WORKSPACE}, "
            f"requested_workspace={OTHER_WORKSPACE}",
        ),
    ],
    ids=["account", "workspace"],
)
async def test_a_session_of_another_account_or_workspace_is_not_found(
    admitted: Endpoint,
    caplog: pytest.LogCaptureFixture,
    method: str,
    account: str,
    workspace: UUID,
    requester: str,
) -> None:
    admitted.workspace = WORKSPACE
    session_id = await admitted.open()
    session = _age(admitted, session_id)
    admitted.account, admitted.workspace = account, workspace

    answer = await admitted.named(session_id, method)
    assert answer == Answer(404, [JSON_TYPE], session_not_found(session_id))
    assert session.last_active_at == LONG_AGO
    assert warnings(caplog) == [
        f"MCP session owner mismatch: session={session_id}, owner=user-1, {requester}"
    ]
    # The session still answers its owner.
    admitted.account, admitted.workspace = ACCOUNT, WORKSPACE
    assert (await admitted.named(session_id)).status == 200


async def test_delete_ends_the_callers_session(admitted: Endpoint) -> None:
    session_id = await admitted.open()
    assert await admitted.named(session_id, "DELETE") == Answer(204, [], b"")
    assert admitted.manager._sessions == {}
    assert await admitted.named(session_id) == Answer(
        404, [JSON_TYPE], session_not_found(session_id)
    )


async def test_delete_without_a_session_id(admitted: Endpoint) -> None:
    assert await admitted.call(None, method="DELETE") == Answer(400, [JSON_TYPE], NO_SESSION_ID)


async def test_get_offers_no_stream(admitted: Endpoint) -> None:
    session_id = await admitted.open()
    refused = Answer(
        405,
        [
            [b"allow", b"POST, DELETE"],
            [b"content-type", b"text/plain; charset=utf-8"],
            [b"content-length", b"18"],
        ],
        b"Method Not Allowed",
    )
    assert await admitted.named(session_id, "GET") == refused
    assert await admitted.call(None, method="GET") == refused
    assert await admitted.named(MINTED, "GET") == refused
    assert list(admitted.manager._sessions) == [session_id]


async def test_an_unknown_id_is_adopted_only_in_the_minted_shape(admitted: Endpoint) -> None:
    answer = await admitted.named(MINTED)
    assert answer.status == 200
    assert answer.header(b"mcp-session-id") == MINTED.encode()
    assert list(admitted.manager._sessions) == [MINTED]
    assert admitted.manager._sessions[MINTED].user_id == ACCOUNT

    assert await admitted.named("client-chosen") == Answer(
        404, [JSON_TYPE], session_not_found("client-chosen")
    )
    assert list(admitted.manager._sessions) == [MINTED]


# ---------------------------------------------------------- the manager alone


def _lines(caplog: pytest.LogCaptureFixture) -> Iterable[tuple[str, str]]:
    return [
        (record.levelname, record.getMessage())
        for record in caplog.records
        if record.name == "mcp_server.session" and record.levelno >= logging.INFO
    ]


async def test_naming_a_session_that_is_not_the_callers_raises(
    endpoint: Endpoint, caplog: pytest.LogCaptureFixture
) -> None:
    manager = endpoint.manager
    held = await manager.get_or_create_session(user_id=ACCOUNT, workspace_id=WORKSPACE)
    sid = held.session_id
    held.last_active_at = LONG_AGO
    caplog.clear()

    with pytest.raises(PermissionError) as refused:
        await manager.get_or_create_session(
            user_id="user-2", workspace_id=WORKSPACE, session_id=sid
        )
    assert str(refused.value) == "Session belongs to a different user"
    with pytest.raises(PermissionError) as refused:
        await manager.get_or_create_session(
            user_id=ACCOUNT, workspace_id=OTHER_WORKSPACE, session_id=sid
        )
    assert str(refused.value) == "Session workspace mismatch"
    assert held.last_active_at == LONG_AGO
    assert _lines(caplog) == [
        ("WARNING", f"Session hijack attempt: session={sid}, owner=user-1, requester=user-2"),
        (
            "WARNING",
            f"Session workspace mismatch: session={sid}, stored={WORKSPACE}, "
            f"requested={OTHER_WORKSPACE}",
        ),
    ]

    await manager.terminate_session(sid)
    with pytest.raises(PermissionError) as refused:
        await manager.get_or_create_session(user_id=ACCOUNT, workspace_id=WORKSPACE, session_id=sid)
    assert str(refused.value) == "Session was terminated"
    assert await manager.get_owned_session(sid, ACCOUNT, WORKSPACE) == ("terminated", None)


async def test_the_manager_called_without_a_profile(
    endpoint: Endpoint, caplog: pytest.LogCaptureFixture
) -> None:
    """The call forms of the public MCP endpoint."""
    caplog.set_level(logging.INFO, logger="mcp_server.session")
    manager = endpoint.manager
    opened = await manager.get_or_create_session(user_id=ACCOUNT, workspace_id=WORKSPACE)
    sid = opened.session_id
    assert is_server_minted_session_id(sid)

    opened.last_active_at = LONG_AGO
    assert await manager.get_owned_session(sid, ACCOUNT, WORKSPACE) == ("owned", opened)
    assert opened.last_active_at > LONG_AGO
    assert await manager.get_owned_session(sid, "user-2", WORKSPACE) == ("foreign", None)
    assert await manager.get_owned_session(MINTED, ACCOUNT, WORKSPACE) == ("missing", None)

    again = await manager.get_or_create_session(
        user_id=ACCOUNT, workspace_id=WORKSPACE, session_id=sid
    )
    assert again is opened
    adopted = await manager.get_or_create_session(
        user_id=ACCOUNT, workspace_id=WORKSPACE, session_id=MINTED
    )
    assert (adopted.session_id, adopted.user_id, adopted.workspace_id) == (
        MINTED,
        ACCOUNT,
        WORKSPACE,
    )
    caller = f"(user=user-1, workspace={WORKSPACE})"
    assert _lines(caplog) == [
        ("INFO", f"MCP session creating: {sid} {caller}"),
        ("INFO", f"MCP session created: {sid} (total=1)"),
        (
            "WARNING",
            f"MCP session owner mismatch: session={sid}, owner=user-1, requester=user-2, "
            f"stored_workspace={WORKSPACE}, requested_workspace={WORKSPACE}",
        ),
        ("INFO", f"MCP session reused: {sid} {caller}"),
        ("INFO", f"MCP session creating: {MINTED} {caller}"),
        ("INFO", f"MCP session created: {MINTED} (total=2)"),
    ]
