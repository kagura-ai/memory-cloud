"""OAuth access tokens on ``/mcp``: audience, challenges, scope and sessions (#1686).

* Audience (RFC 8707): a token bound to a resource must be bound to this
  server's MCP resource — every form ``auth.mcp_resource.is_same_mcp_resource``
  accepts (``/mcp``, ``/mcp/``, ``/mcp/w/<id>``, default port, host case, any
  query). A token without one is accepted.
* 401 challenges (RFC 6750 §3.1): ``error="invalid_token"`` for an invalid,
  expired, revoked or other-audience token; no error code without credentials;
  ``resource_metadata`` on every one.
* ``tools/call`` scope (``mcp_server.tools._scopes``) on both eras: HTTP 403
  with an ``insufficient_scope`` challenge and a JSON-RPC error in the
  tool-error vocabulary. OAuth tokens only; ``initialize`` / ``tools/list`` /
  ``ping`` / ``server/discover`` are not gated. A token whose stored scope
  names no ``memory:*`` scope gets its client's registered ``memory:*``
  scopes, else the DCR default.
* Sessions on ``/mcp`` and ``/mcp/``: an unknown ``Mcp-Session-Id`` in the
  server-minted format is re-adopted for the caller (#1740: any other is 404,
  see ``test_transport_spec_alignment``), another user's or workspace's
  session is 404,
  ``DELETE`` ends the caller's own session (204). ``GET`` is 405
  (``Allow: POST, DELETE``, #2057): no server-initiated stream. Other methods
  and paths never open a session.

``mcp_asgi_app`` runs with the real ``authenticate_mcp_request``; only the
token lookups, the workspace lookup, the session store and the tool dispatch
are stubbed.
"""

from __future__ import annotations

import json
import logging
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest

import mcp_server.auth as mcp_auth
import mcp_server.tools as tools_mod
import mcp_server.transport as transport
from auth.mcp_resource import (
    SURFACE_RESOURCE_PATH,
    mcp_resource_identifier,
    surface_resource_identifier,
)
from auth.mcp_scopes import DCR_DEFAULT_SCOPE
from mcp_server.auth import (
    MissingCredentialsError,
    OAuthGrant,
    authenticate_mcp_request,
    get_mcp_oauth_scopes,
)
from mcp_server.transport import mcp_asgi_app
from utils.exceptions import AuthenticationError, InvalidTokenError

ORIGIN = "https://memory.example.com"
# The audience that names the REST API and the MCP endpoint together.
SURFACE = f"{ORIGIN}{SURFACE_RESOURCE_PATH}"
MODERN = "2026-07-28"
PV_KEY = "io.modelcontextprotocol/protocolVersion"
# An id in the server-minted format: only those are re-adopted (#1740).
MINTED = "mcp-0123456789abcdef"
MINTED_B = MINTED.encode()


@pytest.fixture(autouse=True)
def _origin(monkeypatch):
    monkeypatch.setenv("FRONTEND_URL", ORIGIN)
    monkeypatch.delenv("MCP_BASE_PATH", raising=False)


def _parse_challenge(value: bytes | None) -> dict[str, str]:
    """``Bearer a="x", b="y"`` → ``{"scheme": "Bearer", "a": "x", "b": "y"}``."""
    assert value is not None, "no WWW-Authenticate header"
    scheme, _, rest = value.decode().partition(" ")
    out = {"scheme": scheme}
    for part in rest.split('", '):
        name, _, raw = part.partition("=")
        out[name.strip()] = raw.strip().strip('"')
    return out


class _Recorder:
    def __init__(self) -> None:
        self.messages: list[dict] = []

    async def __call__(self, message: dict) -> None:
        self.messages.append(message)

    @property
    def status(self) -> int:
        return self.messages[0]["status"]

    @property
    def headers(self) -> dict[bytes, bytes]:
        return dict(self.messages[0].get("headers", []))

    @property
    def body(self) -> dict:
        raw = b"".join(m.get("body", b"") for m in self.messages[1:])
        return json.loads(raw)

    @property
    def challenge(self) -> dict[str, str]:
        return _parse_challenge(self.headers.get(b"www-authenticate"))


class _Sessions:
    """Session store double: records calls, holds sessions by id."""

    def __init__(self) -> None:
        self.calls: list[tuple] = []
        self._sessions: dict[str, SimpleNamespace] = {}

    def add(self, session_id: str, user_id: str = "user-1", workspace_id=None) -> None:
        self._sessions[session_id] = SimpleNamespace(
            session_id=session_id, user_id=user_id, workspace_id=workspace_id
        )

    async def get_or_create_session(self, user_id, workspace_id=None, session_id=None, **_kwargs):
        self.calls.append(("get_or_create_session", session_id))
        session_id = session_id or "mcp-server-minted"
        self.add(session_id, user_id, workspace_id)
        return self._sessions[session_id]

    async def get_owned_session(self, session_id, user_id, workspace_id, **_kwargs):
        self.calls.append(("get_owned_session", session_id))
        session = self._sessions.get(session_id)
        if session is None:
            return "missing", None
        if (session.user_id, session.workspace_id) != (user_id, workspace_id):
            return "foreign", None
        return "owned", session

    async def remove_session(self, session_id):
        self.calls.append(("remove_session", session_id))
        self._sessions.pop(session_id, None)

    async def terminate_session(self, session_id):
        self.calls.append(("terminate_session", session_id))
        self._sessions.pop(session_id, None)


# ``app.call``'s default token: one of the shape of the credential the state
# names (#1994: each shape is looked up in its own store).
_STATE_TOKEN = object()


@pytest.fixture
def app(monkeypatch):
    """``mcp_asgi_app`` whose Bearer token resolves to ``app.grant`` (an OAuth
    grant) or, when ``app.api_key`` is set, to an API key — a ``kagura_`` token
    then, since each token shape is looked up in its own store (#1994)."""
    state = SimpleNamespace(
        grant=OAuthGrant("user-1", "memory:read memory:write", f"{ORIGIN}/mcp"),
        api_key=False,
        sessions=_Sessions(),
        executed=[],
        workspace=None,
    )

    async def verify_api_key(_token):
        return ("user-1", None, None) if state.api_key else None

    async def verify_oauth2_token(_token, *, host_profile: str):
        return state.grant

    async def no_workspace(_user_id):
        return state.workspace

    async def execute_tool_call(**kwargs):
        state.executed.append(kwargs["tool_name"])
        return [SimpleNamespace(type="text", text='{"status":"success"}')]

    monkeypatch.setattr(mcp_auth, "_verify_api_key", verify_api_key)
    monkeypatch.setattr(mcp_auth, "_verify_oauth2_token", verify_oauth2_token)
    monkeypatch.setattr(transport, "_get_user_workspace_id", no_workspace)
    monkeypatch.setattr(transport, "get_session_manager", lambda: state.sessions)
    monkeypatch.setattr(tools_mod, "execute_tool_call", execute_tool_call)

    async def call(
        body: dict | None,
        *,
        headers: dict[bytes, bytes] | None = None,
        path: str = "/mcp/",
        method: str = "POST",
        token: str | None | object = _STATE_TOKEN,
        scope_extra: dict | None = None,
    ) -> _Recorder:
        if token is _STATE_TOKEN:
            token = "kagura_test-api-key" if state.api_key else "opaque-oauth-token"
        request_headers = dict(headers or {})
        if token is not None:
            request_headers[b"authorization"] = f"Bearer {token}".encode()
        raw = json.dumps(body).encode() if body is not None else b""

        async def receive():
            return {"type": "http.request", "body": raw, "more_body": False}

        send = _Recorder()
        scope = {
            "type": "http",
            "method": method,
            "path": path,
            "query_string": b"",
            "headers": list(request_headers.items()),
            **(scope_extra or {}),
        }
        await mcp_asgi_app(scope, receive, send)
        return send

    state.call = call
    return state


def _rpc(method: str, request_id: int = 1, **params) -> dict:
    body: dict = {"jsonrpc": "2.0", "id": request_id, "method": method}
    if params:
        body["params"] = params
    return body


def _modern(method: str, request_id: int = 1, **params) -> tuple[dict, dict[bytes, bytes]]:
    params["_meta"] = {PV_KEY: MODERN, "io.modelcontextprotocol/clientCapabilities": {}}
    body = {"jsonrpc": "2.0", "id": request_id, "method": method, "params": params}
    headers = {b"mcp-protocol-version": MODERN.encode(), b"mcp-method": method.encode()}
    if "name" in params:
        headers[b"mcp-name"] = params["name"].encode()
    return body, headers


# ------------------------------------------------------------------- audience


@pytest.mark.asyncio
async def test_the_mcp_resource_is_what_the_well_known_document_publishes():
    from api.routes.well_known import oauth_protected_resource

    published = (await oauth_protected_resource(MagicMock()))["resource"]
    assert mcp_resource_identifier() == published == f"{ORIGIN}/mcp"


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "resource",
    [
        None,
        "",
        f"{ORIGIN}/mcp",
        f"{ORIGIN}/mcp/",
        f"{ORIGIN}/mcp/w/0b7f2c1e-4d3a-4e5f-9a8b-1c2d3e4f5a6b",
        f"{ORIGIN}/mcp?profile=core",
        "https://memory.example.com:443/mcp",
        "https://Memory.Example.COM/mcp",
        SURFACE,
        f"https://memory.example.com:443{SURFACE_RESOURCE_PATH}",
        f"https://Memory.Example.COM{SURFACE_RESOURCE_PATH}",
    ],
)
async def test_a_token_for_this_resource_or_without_one_is_accepted(monkeypatch, resource):
    grant = OAuthGrant("user-1", "memory:read", resource)
    monkeypatch.setattr(mcp_auth, "_verify_api_key", _unreachable)
    monkeypatch.setattr(mcp_auth, "_verify_oauth2_token", _returning(grant))

    assert await authenticate_mcp_request("Bearer tok") == ("user-1", None, None)
    assert get_mcp_oauth_scopes() == {"memory:read"}


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "resource",
    [
        "https://other.example.com/mcp",
        f"{ORIGIN}/api/v1",
        f"{ORIGIN}/mcpx",
        f"{ORIGIN}/mcp/../api",
        "http://memory.example.com/mcp",
        "https://memory.example.com:8443/mcp",
        "https://user@memory.example.com/mcp",
        # Variants of the surface value: only the exact value is accepted.
        f"{SURFACE}?profile=core",
        f"{SURFACE}#fragment",
        f"{SURFACE}/",
        f"{SURFACE}/w/0b7f2c1e-4d3a-4e5f-9a8b-1c2d3e4f5a6b",
        f"{SURFACE}x",
        f"{ORIGIN}/resource",
        f"https://other.example.com{SURFACE_RESOURCE_PATH}",
        f"http://memory.example.com{SURFACE_RESOURCE_PATH}",
        f"https://memory.example.com:8443{SURFACE_RESOURCE_PATH}",
        f"https://user@memory.example.com{SURFACE_RESOURCE_PATH}",
        f" {SURFACE}",
    ],
)
async def test_a_token_for_another_resource_is_an_invalid_token(monkeypatch, resource):
    grant = OAuthGrant("user-1", "memory:read memory:write", resource)
    monkeypatch.setattr(mcp_auth, "_verify_api_key", _unreachable)
    monkeypatch.setattr(mcp_auth, "_verify_oauth2_token", _returning(grant))

    with pytest.raises(InvalidTokenError, match="different resource"):
        await authenticate_mcp_request("Bearer tok")
    assert get_mcp_oauth_scopes() is None


def test_the_surface_value_is_the_one_the_helper_builds():
    assert surface_resource_identifier() == SURFACE


@pytest.mark.asyncio
async def test_the_surface_value_names_the_mcp_resource_when_the_endpoint_is_at_the_root(
    monkeypatch,
):
    """``MCP_BASE_PATH=/``: no surface class; the value is accepted as before, as MCP."""
    monkeypatch.setenv("MCP_BASE_PATH", "/")
    grant = OAuthGrant("user-1", "memory:read", SURFACE)
    monkeypatch.setattr(mcp_auth, "_verify_api_key", _unreachable)
    monkeypatch.setattr(mcp_auth, "_verify_oauth2_token", _returning(grant))

    assert surface_resource_identifier() is None
    assert await authenticate_mcp_request("Bearer tok") == ("user-1", None, None)


@pytest.mark.asyncio
async def test_surface_audience_is_served_on_the_wire_with_the_tokens_scope(app):
    """A surface-bound token is scoped like any other OAuth token."""
    app.grant = OAuthGrant("user-1", "memory:read", SURFACE)

    assert (await app.call(_rpc("initialize"))).status == 200
    refused = await app.call(_rpc("tools/call", name="remember", arguments={}))
    assert refused.status == 403
    assert refused.challenge["error"] == "insufficient_scope"


@pytest.mark.asyncio
async def test_a_variant_of_the_surface_audience_is_a_401_on_the_wire(app):
    app.grant = OAuthGrant("user-1", "memory:read memory:write", f"{SURFACE}/")
    send = await app.call(_rpc("initialize"))

    assert send.status == 401
    assert send.challenge["error"] == "invalid_token"
    assert app.sessions.calls == []


@pytest.mark.asyncio
async def test_other_audience_is_a_401_invalid_token_on_the_wire(app):
    app.grant = OAuthGrant("user-1", "memory:read memory:write", "https://other.example.com/mcp")
    send = await app.call(_rpc("initialize"))

    assert send.status == 401
    assert send.challenge["error"] == "invalid_token"
    assert send.challenge["resource_metadata"].endswith("/.well-known/oauth-protected-resource")
    assert app.sessions.calls == []


# --------------------------------------------------------------- 401 challenges


@pytest.mark.asyncio
async def test_no_credentials_get_a_challenge_without_an_error_code(app):
    send = await app.call(_rpc("initialize"), token=None)

    assert send.status == 401
    challenge = send.challenge
    assert challenge["scheme"] == "Bearer"
    assert "error" not in challenge
    assert "error_description" not in challenge
    assert challenge["resource_metadata"].endswith("/.well-known/oauth-protected-resource")


@pytest.mark.asyncio
async def test_an_unknown_expired_or_revoked_token_is_invalid_token(app):
    """The lookup answers ``None`` for all three (``find_active_oauth_token``)."""
    app.grant = None
    send = await app.call(_rpc("initialize"))

    assert send.status == 401
    assert send.challenge["error"] == "invalid_token"
    assert send.challenge["resource_metadata"]
    assert send.body["error"] == "invalid_token"


@pytest.mark.asyncio
async def test_a_miss_in_either_credential_store_is_the_same_401_on_the_wire(app, monkeypatch):
    """#1994: an unknown ``kagura_`` key and an unknown OAuth token are each
    looked up in their own store only, and answer byte-identically."""
    looked_up: list[tuple[str, str]] = []

    async def no_api_key(token):
        looked_up.append(("api_key", token))
        return None

    async def no_grant(token, *, host_profile: str):
        looked_up.append(("oauth", token))
        return None

    monkeypatch.setattr(mcp_auth, "_verify_api_key", no_api_key)
    monkeypatch.setattr(mcp_auth, "_verify_oauth2_token", no_grant)
    key_miss = await app.call(_rpc("initialize"), token="kagura_unknown-api-key")
    oauth_miss = await app.call(_rpc("initialize"), token="unknown-oauth-token")

    assert looked_up == [("api_key", "kagura_unknown-api-key"), ("oauth", "unknown-oauth-token")]

    assert key_miss.status == oauth_miss.status == 401
    assert key_miss.headers == oauth_miss.headers
    assert key_miss.body == oauth_miss.body
    assert key_miss.challenge["error"] == "invalid_token"
    assert key_miss.body["error_description"] == "Invalid or expired Bearer token"


@pytest.mark.asyncio
async def test_each_token_shape_is_looked_up_in_one_store_on_the_wire(app, monkeypatch):
    """#1994: an OAuth request never touches the API-key store and vice versa."""
    looked_up: list[tuple[str, str]] = []

    async def verify_api_key(token):
        looked_up.append(("api_key", token))
        return ("user-1", None, None)

    async def verify_oauth2_token(token, *, host_profile: str):
        looked_up.append(("oauth", token))
        return app.grant

    monkeypatch.setattr(mcp_auth, "_verify_api_key", verify_api_key)
    monkeypatch.setattr(mcp_auth, "_verify_oauth2_token", verify_oauth2_token)

    assert (await app.call(_rpc("initialize"), token="opaque-oauth-token")).status == 200
    assert (await app.call(_rpc("initialize"), token="kagura_api-key")).status == 200
    assert looked_up == [("oauth", "opaque-oauth-token"), ("api_key", "kagura_api-key")]


@pytest.mark.asyncio
async def test_a_malformed_authorization_header_stays_invalid_request(app):
    send = await app.call(_rpc("initialize"), headers={b"authorization": b"Basic abc"}, token=None)

    assert send.status == 401
    assert send.challenge["error"] == "invalid_request"
    assert send.challenge["resource_metadata"]


@pytest.mark.asyncio
async def test_missing_and_invalid_credentials_raise_distinct_errors(monkeypatch):
    monkeypatch.setattr(mcp_auth, "_verify_api_key", _none)
    monkeypatch.setattr(mcp_auth, "_verify_oauth2_token", _none)
    monkeypatch.setattr(mcp_auth, "_verify_session_cookie", _none)

    with pytest.raises(MissingCredentialsError):
        await authenticate_mcp_request(None)
    with pytest.raises(MissingCredentialsError):
        await authenticate_mcp_request(None, cookie_header=b"kagura_session=stale")
    with pytest.raises(InvalidTokenError):
        await authenticate_mcp_request("Bearer not-a-token")


# ------------------------------------------------------- Authorization header


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "header",
    ["Bearer tok", "bearer tok", "BEARER tok", "  Bearer   tok  ", b"Bearer tok", "Bearer\ttok"],
)
async def test_the_bearer_scheme_is_case_insensitive_and_whitespace_is_trimmed(monkeypatch, header):
    seen: list[str] = []

    async def verify(token, *, host_profile: str):
        seen.append(token)
        return OAuthGrant("user-1", "memory:read", None)

    monkeypatch.setattr(mcp_auth, "_verify_api_key", _unreachable)
    monkeypatch.setattr(mcp_auth, "_verify_oauth2_token", verify)

    assert await authenticate_mcp_request(header) == ("user-1", None, None)
    assert seen == ["tok"]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("header", "reason"),
    [
        ("Bearer", "empty"),
        ("Bearer ", "empty"),
        ("Bearer    ", "empty"),
        ("bearer \t ", "empty"),
        ("Bearer to k", "whitespace"),
        ("Bearer tok extra", "whitespace"),
        ("Bearer kagura_key extra", "whitespace"),
    ],
)
async def test_an_empty_or_split_bearer_token_is_malformed(monkeypatch, header, reason):
    lookups: list[str] = []

    async def verify(token):  # pragma: no cover - the assertion
        lookups.append(token)
        return None

    monkeypatch.setattr(mcp_auth, "_verify_api_key", verify)
    monkeypatch.setattr(mcp_auth, "_verify_oauth2_token", verify)

    with pytest.raises(AuthenticationError, match=reason) as raised:
        await authenticate_mcp_request(header)
    assert not isinstance(raised.value, InvalidTokenError)
    assert lookups == []


@pytest.mark.asyncio
async def test_a_header_that_is_not_utf8_is_malformed(monkeypatch):
    lookups: list[str] = []

    async def verify(token):  # pragma: no cover - the assertion
        lookups.append(token)
        return None

    monkeypatch.setattr(mcp_auth, "_verify_api_key", verify)
    monkeypatch.setattr(mcp_auth, "_verify_oauth2_token", verify)

    with pytest.raises(AuthenticationError, match="not valid UTF-8") as raised:
        await authenticate_mcp_request(b"Bearer \xff\xfe")
    assert not isinstance(raised.value, InvalidTokenError)
    assert lookups == []


@pytest.mark.asyncio
@pytest.mark.parametrize("header", [b"Bearer ", b"Bearer    ", b"Bearer to k", b"Bearer \xff\xfe"])
async def test_a_malformed_bearer_header_is_invalid_request_on_the_wire(app, header):
    send = await app.call(_rpc("initialize"), headers={b"authorization": header}, token=None)

    assert send.status == 401
    assert send.challenge["error"] == "invalid_request"
    assert send.challenge["resource_metadata"]


# ------------------------------------------------------------ granted scopes


@pytest.mark.parametrize(
    ("stored", "client", "expected"),
    [
        ("memory:read", "memory:read memory:write", {"memory:read"}),
        ("memory:read offline_access", None, {"memory:read", "offline_access"}),
        ("memory:read,memory:write", None, {"memory:read", "memory:write"}),
        # No memory:* scope on the token: the client's registered memory:* scopes.
        (
            "claudeai",
            "openid memory:read memory:write",
            {"claudeai", "memory:read", "memory:write"},
        ),
        ("openid offline_access", "memory:read", {"openid", "offline_access", "memory:read"}),
        (None, "memory:read,memory:write", {"memory:read", "memory:write"}),
        ("", "memory:write", {"memory:write"}),
    ],
)
def test_effective_scopes(stored, client, expected):
    assert mcp_auth.granted_scopes(stored, client) == expected


@pytest.mark.parametrize("stored", [None, "", "   ", "claudeai", "openid offline_access"])
@pytest.mark.parametrize("client", [None, "", "openid offline_access"])
def test_without_memory_scopes_anywhere_the_dcr_default_applies(caplog, stored, client):
    with caplog.at_level(logging.DEBUG, logger="mcp_server.auth"):
        granted = mcp_auth.granted_scopes(stored, client)

    dcr_memory = {s for s in DCR_DEFAULT_SCOPE.split() if s.startswith("memory:")}
    assert {s for s in granted if s.startswith("memory:")} == dcr_memory
    fallbacks = [r for r in caplog.records if "names no memory scope" in r.getMessage()]
    assert len(fallbacks) == 1
    assert fallbacks[0].levelno == logging.DEBUG
    assert "DCR default" in fallbacks[0].getMessage()


class _ScalarResult:
    def __init__(self, value):
        self._value = value

    def scalar_one_or_none(self):
        return self._value


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("stored", "looked_up"),
    [("memory:read", False), ("claudeai", True), ("", True), (None, True)],
)
async def test_the_client_scope_is_read_only_when_the_token_names_no_memory_scope(
    monkeypatch, stored, looked_up
):
    import auth.oauth2_bearer as bearer
    import db.base

    row = SimpleNamespace(
        user_id="u-1", scope=stored, resource=None, client_id="client-1", grant_id=None
    )
    queries: list = []

    class _Db:
        async def execute(self, stmt):
            queries.append(stmt)
            if "FROM oauth_clients" not in str(stmt):
                return _ScalarResult(None)
            return _ScalarResult(
                SimpleNamespace(
                    client_id="client-1",
                    provider="custom",
                    owner_id=None,
                    workspace_id=None,
                    host_profile=None,
                    scope="memory:read",
                )
            )

    async def get_db():
        yield _Db()

    async def find(_token, _db, **_kwargs):
        return row

    monkeypatch.setattr(db.base, "get_db", get_db)
    monkeypatch.setattr(bearer, "find_active_oauth_token", find)

    grant = await mcp_auth._verify_oauth2_token("tok", host_profile="default")

    assert grant.user_id == "u-1"
    # #2129: the grant's default-context lookup runs on every token; only the
    # client-scope read depends on the stored scope.
    client_queries = [q for q in queries if "oauth_clients" in str(q)]
    assert bool(client_queries) is looked_up
    assert grant.client_scope == ("memory:read" if looked_up else None)


@pytest.mark.asyncio
@pytest.mark.parametrize("case", ["grant", "no_token", "client_lookup_raises"])
async def test_the_db_session_is_closed_when_the_lookup_returns(monkeypatch, case):
    """``_verify_oauth2_token`` closes the ``get_db`` generator (and its session)
    before it returns, whatever the outcome — not at garbage collection."""
    from sqlalchemy.exc import OperationalError

    import auth.oauth2_bearer as bearer
    import db.base

    state = {"closed": False}
    scope = "memory:read" if case == "grant" else "claudeai"
    row = SimpleNamespace(
        user_id="u-1", scope=scope, resource=None, client_id="client-1", grant_id=None
    )

    class _Db:
        async def execute(self, _stmt):
            raise OperationalError("SELECT", {}, Exception("connection lost"))

    async def get_db():
        try:
            yield _Db()
        finally:
            state["closed"] = True

    async def find(_token, _db, **_kwargs):
        return None if case == "no_token" else row

    monkeypatch.setattr(db.base, "get_db", get_db)
    monkeypatch.setattr(bearer, "find_active_oauth_token", find)

    grant = await mcp_auth._verify_oauth2_token("tok", host_profile="default")

    assert state["closed"] is True
    if case == "no_token":
        assert grant is None
    else:
        assert grant.client_scope_unavailable is (case == "client_lookup_raises")


@pytest.mark.asyncio
async def test_a_failed_client_lookup_grants_no_memory_scope(monkeypatch):
    """Fail closed: no DCR-default fallback when the registration cannot be read."""
    from sqlalchemy.exc import OperationalError

    import auth.oauth2_bearer as bearer
    import db.base

    row = SimpleNamespace(
        user_id="u-1", scope="claudeai", resource=None, client_id="client-1", grant_id=None
    )

    class _Db:
        async def execute(self, _stmt):
            raise OperationalError("SELECT", {}, Exception("connection lost"))

    async def get_db():
        yield _Db()

    async def find(_token, _db, **_kwargs):
        return row

    monkeypatch.setattr(db.base, "get_db", get_db)
    monkeypatch.setattr(bearer, "find_active_oauth_token", find)

    grant = await mcp_auth._verify_oauth2_token("tok", host_profile="default")

    assert grant.client_scope_unavailable is True
    assert grant.client_scope is None
    granted = mcp_auth.granted_scopes(
        grant.scope, grant.client_scope, client_scope_unavailable=True
    )
    assert granted == {"claudeai"}


@pytest.mark.asyncio
async def test_a_failed_client_lookup_refuses_every_tool_call(app):
    app.grant = OAuthGrant("user-1", "claudeai", None, None, True)
    await _open_session(app)
    headers = {b"mcp-session-id": b"mcp-open"}

    read = await app.call(_rpc("tools/call", 3, name="list_contexts"), headers=headers)
    assert read.status == 403
    assert read.body["error"]["data"]["error"] == "insufficient_scope"
    assert app.executed == []


@pytest.mark.asyncio
async def test_api_keys_carry_no_oauth_scope(monkeypatch):
    """A previous OAuth request's scopes never leak into an API-key request."""
    monkeypatch.setattr(
        mcp_auth, "_verify_oauth2_token", _returning(OAuthGrant("u", "memory:read", None))
    )
    monkeypatch.setattr(mcp_auth, "_verify_api_key", _unreachable)
    await authenticate_mcp_request("Bearer oauth")
    assert get_mcp_oauth_scopes() == {"memory:read"}

    monkeypatch.setattr(mcp_auth, "_verify_api_key", _returning(("u", None, None)))
    await authenticate_mcp_request("Bearer kagura_key")
    assert get_mcp_oauth_scopes() is None


# ------------------------------------------------------ tools/call scope, legacy


async def _open_session(app) -> None:
    app.sessions.add("mcp-open")


async def _initialize(app) -> dict[bytes, bytes]:
    """A real ``initialize``: the session the rest of the calls ride on."""
    opened = await app.call(_rpc("initialize", protocolVersion="2025-03-26"))
    assert opened.status == 200
    return {b"mcp-session-id": opened.headers[b"mcp-session-id"]}


@pytest.mark.asyncio
async def test_legacy_write_call_without_write_scope_is_403_insufficient_scope(app):
    app.grant = OAuthGrant("user-1", "memory:read offline_access", None)
    await _open_session(app)
    send = await app.call(
        _rpc("tools/call", 9, name="remember", arguments={"context_id": "c", "summary": "s"}),
        headers={b"mcp-session-id": b"mcp-open"},
    )

    assert send.status == 403
    challenge = send.challenge
    assert challenge["error"] == "insufficient_scope"
    # What is granted stays in the challenge (a client re-authorizes with it).
    assert challenge["scope"] == "memory:read memory:write offline_access"
    assert challenge["resource_metadata"].endswith("/.well-known/oauth-protected-resource")

    body = send.body
    assert body["id"] == 9
    assert body["error"]["code"] == -32002
    data = body["error"]["data"]
    assert data["error"] == "insufficient_scope"
    assert data["required_scope"] == "memory:write"
    assert "memory:write" in data["help"] and "Reconnect" in data["help"]
    assert "remember" in body["error"]["message"]
    assert app.executed == []


@pytest.mark.asyncio
@pytest.mark.parametrize("tool", ["list_contexts", "recall", "get_agent_bootstrap"])
async def test_legacy_read_calls_run_with_a_read_only_token(app, tool):
    app.grant = OAuthGrant("user-1", "memory:read", None)
    await _open_session(app)
    send = await app.call(
        _rpc("tools/call", 3, name=tool, arguments={}), headers={b"mcp-session-id": b"mcp-open"}
    )

    assert send.status == 200
    assert "result" in send.body
    assert app.executed == [tool]


@pytest.mark.asyncio
async def test_a_write_only_token_cannot_read(app):
    app.grant = OAuthGrant("user-1", "memory:write", None)
    await _open_session(app)
    send = await app.call(
        _rpc("tools/call", 3, name="list_contexts"), headers={b"mcp-session-id": b"mcp-open"}
    )

    assert send.status == 403
    assert send.body["error"]["data"]["required_scope"] == "memory:read"
    assert send.challenge["scope"] == "memory:read memory:write"


@pytest.mark.asyncio
async def test_handshake_listing_ping_and_discover_are_not_scope_gated(app):
    """A token without ``memory:read`` still connects, lists and pings."""
    app.grant = OAuthGrant("user-1", "memory:write", None)
    session = await _initialize(app)

    assert (await app.call(_rpc("tools/list", 2), headers=session)).status == 200
    assert (await app.call(_rpc("ping", 3), headers=session)).status == 200
    assert (await app.call(_rpc("server/discover", 4))).status == 200
    call = await app.call(_rpc("tools/call", 5, name="list_contexts"), headers=session)
    assert call.status == 403
    assert call.body["error"]["data"]["required_scope"] == "memory:read"
    assert app.executed == []


@pytest.mark.asyncio
async def test_the_scope_comes_from_the_request_token_not_the_session(app):
    """A session opened with a read-write token does not lend its scope."""
    app.grant = OAuthGrant("user-1", "memory:read memory:write", None)
    session = await _initialize(app)

    app.grant = OAuthGrant("user-1", "memory:read", None)
    send = await app.call(
        _rpc("tools/call", 3, name="forget", arguments={"context_id": "c", "memory_id": "m"}),
        headers=session,
    )
    assert send.status == 403
    assert app.executed == []


@pytest.mark.asyncio
async def test_a_session_opened_read_only_serves_a_read_write_token(app):
    """…and a session opened with a read-only token does not withhold it."""
    app.grant = OAuthGrant("user-1", "memory:read", None)
    session = await _initialize(app)

    app.grant = OAuthGrant("user-1", "memory:read memory:write", None)
    send = await app.call(_rpc("tools/call", 3, name="remember", arguments={}), headers=session)
    assert send.status == 200
    assert app.executed == ["remember"]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "credential", ["api_key", "unscoped_oauth", "client_specific_scope", "comma_separated"]
)
async def test_api_keys_and_tokens_without_memory_scopes_can_write(app, credential):
    if credential == "api_key":
        app.api_key = True
    elif credential == "unscoped_oauth":
        app.grant = OAuthGrant("user-1", None, None)  # the DCR default applies
    elif credential == "client_specific_scope":
        app.grant = OAuthGrant("user-1", "claudeai", None, "memory:read memory:write")
    else:
        app.grant = OAuthGrant("user-1", "memory:read,memory:write", None)
    await _open_session(app)
    send = await app.call(
        _rpc("tools/call", 3, name="remember", arguments={}),
        headers={b"mcp-session-id": b"mcp-open"},
    )

    assert send.status == 200
    assert app.executed == ["remember"]


@pytest.mark.asyncio
async def test_a_client_registered_read_only_limits_a_token_without_memory_scopes(app):
    app.grant = OAuthGrant("user-1", "openid offline_access", None, "openid memory:read")
    await _open_session(app)
    headers = {b"mcp-session-id": b"mcp-open"}

    assert (
        await app.call(_rpc("tools/call", 3, name="list_contexts"), headers=headers)
    ).status == 200
    denied = await app.call(_rpc("tools/call", 4, name="remember", arguments={}), headers=headers)
    assert denied.status == 403
    assert denied.challenge["scope"] == "openid memory:read memory:write offline_access"


@pytest.mark.asyncio
@pytest.mark.parametrize("params", [None, [1], {}, {"name": ""}, {"name": 7}])
async def test_legacy_tools_call_without_a_name_is_invalid_params_not_a_scope_refusal(app, params):
    app.grant = OAuthGrant("user-1", "memory:read", None)
    await _open_session(app)
    body = {"jsonrpc": "2.0", "id": 4, "method": "tools/call"}
    if params is not None:
        body["params"] = params
    send = await app.call(body, headers={b"mcp-session-id": b"mcp-open"})

    assert send.status == 200
    assert send.body["error"]["code"] == -32602
    assert b"www-authenticate" not in send.headers
    assert app.executed == []


# ---------------------------------------------------- tools/call scope, stateless


@pytest.mark.asyncio
@pytest.mark.parametrize("name", [None, "", 7])
async def test_stateless_tools_call_without_a_name_is_invalid_params_not_a_scope_refusal(app, name):
    app.grant = OAuthGrant("user-1", "memory:read", None)
    body, headers = _modern("tools/call", 4)
    if name is not None:
        body["params"]["name"] = name
    send = await app.call(body, headers=headers)

    assert send.status == 400
    assert send.body["error"]["code"] == -32602
    assert b"www-authenticate" not in send.headers
    assert app.executed == []


@pytest.mark.asyncio
async def test_stateless_write_call_without_write_scope_is_403_insufficient_scope(app):
    app.grant = OAuthGrant("user-1", "memory:read", None)
    body, headers = _modern("tools/call", 5, name="remember", arguments={})
    send = await app.call(body, headers=headers)

    assert send.status == 403
    assert send.challenge["error"] == "insufficient_scope"
    assert send.challenge["scope"] == "memory:read memory:write"
    assert send.body["error"]["code"] == -32603
    assert send.body["error"]["data"]["error"] == "insufficient_scope"
    assert b"mcp-session-id" not in send.headers
    assert app.executed == []
    assert app.sessions.calls == []


@pytest.mark.asyncio
async def test_stateless_read_only_token_lists_discovers_and_reads(app):
    app.grant = OAuthGrant("user-1", "memory:read", None)

    for method in ("tools/list", "server/discover"):
        body, headers = _modern(method, 6)
        send = await app.call(body, headers=headers)
        assert send.status == 200, method
        assert "result" in send.body, method

    body, headers = _modern("tools/call", 5, name="recall", arguments={"query": "q"})
    send = await app.call(body, headers=headers)
    assert send.status == 200
    assert app.executed == ["recall"]


# ------------------------------------------------------------------ sessions


@pytest.mark.asyncio
@pytest.mark.parametrize("path", ["/mcp/", "/mcp"])
async def test_an_unknown_session_id_is_re_adopted_for_the_caller(app, path):
    """A client that cannot re-initialize after a 404 keeps working across a
    restart, a deploy or the idle timeout."""
    send = await app.call(_rpc("ping", 7), headers={b"mcp-session-id": MINTED_B}, path=path)

    assert send.status == 200
    assert send.headers[b"mcp-session-id"] == MINTED_B
    assert ("get_or_create_session", MINTED) in app.sessions.calls
    adopted = app.sessions._sessions[MINTED]
    assert (adopted.user_id, adopted.workspace_id) == ("user-1", None)


@pytest.mark.asyncio
async def test_re_adoption_keeps_the_callers_workspace(app):
    from uuid import uuid4

    app.workspace = uuid4()
    first = await app.call(_rpc("ping", 7), headers={b"mcp-session-id": MINTED_B})
    assert first.status == 200
    assert app.sessions._sessions[MINTED].workspace_id == app.workspace

    again = await app.call(_rpc("ping", 8), headers={b"mcp-session-id": MINTED_B})
    assert again.status == 200
    assert again.headers[b"mcp-session-id"] == MINTED_B
    assert app.sessions.calls.count(("get_or_create_session", MINTED)) == 1


@pytest.mark.asyncio
async def test_a_session_adopted_by_someone_else_meanwhile_is_404(app):
    """Race: missing at lookup, then taken before the caller adopts it."""

    async def taken(**_kwargs):
        raise PermissionError("Session belongs to a different user")

    app.sessions.get_or_create_session = taken
    send = await app.call(
        _rpc("tools/call", 7, name="list_contexts"), headers={b"mcp-session-id": MINTED_B}
    )

    assert send.status == 404
    assert app.executed == []


@pytest.mark.asyncio
@pytest.mark.parametrize("method", ["POST", "DELETE"])
async def test_a_rejected_session_is_not_kept_alive_and_is_adopted_after_cleanup(
    monkeypatch, app, method
):
    """Ownership before activity: a 404 never refreshes another caller's
    session, so it idles out and its id can then be opened by the caller."""
    from datetime import timedelta

    from mcp_server.session import MCPSessionManager
    from utils.datetime import utcnow

    manager = MCPSessionManager()
    monkeypatch.setattr(transport, "get_session_manager", lambda: manager)
    theirs = await manager.get_or_create_session(user_id="user-2", session_id=MINTED)
    idle_since = utcnow() - timedelta(hours=2)
    theirs.last_active_at = idle_since

    body = _rpc("ping", 7) if method == "POST" else None
    rejected = await app.call(body, headers={b"mcp-session-id": MINTED_B}, method=method)
    assert rejected.status == 404
    assert theirs.last_active_at == idle_since

    await manager.cleanup_inactive_sessions(timeout_seconds=3600)
    adopted = await app.call(_rpc("ping", 8), headers={b"mcp-session-id": MINTED_B})
    assert adopted.status == 200
    assert adopted.headers[b"mcp-session-id"] == MINTED_B
    assert manager._sessions[MINTED].user_id == "user-1"


@pytest.mark.asyncio
@pytest.mark.parametrize("method", ["POST", "GET", "DELETE"])
@pytest.mark.parametrize("owner", [("user-2", None), ("user-1", "ws-other")])
async def test_another_users_or_workspaces_session_is_404(app, owner, method):
    app.sessions.add("mcp-theirs", *owner)
    body = _rpc("ping", 7) if method == "POST" else None
    send = await app.call(body, headers={b"mcp-session-id": b"mcp-theirs"}, method=method)

    assert send.status == 404
    error = send.body["error"]
    assert error["message"] == (
        "This session id cannot be used by this connection. "
        "Send a new initialize request without Mcp-Session-Id."
    )
    assert set(error["data"]) == {"session_id", "action"}  # no expiry or restart claim
    assert "mcp-theirs" in app.sessions._sessions  # untouched
    assert not any(call[0] == "get_or_create_session" for call in app.sessions.calls)


@pytest.mark.asyncio
@pytest.mark.parametrize("path", ["/mcp/", "/mcp"])
async def test_delete_ends_the_callers_own_session(app, path):
    await _open_session(app)
    send = await app.call(
        None, headers={b"mcp-session-id": b"mcp-open"}, path=path, method="DELETE"
    )

    assert send.status == 204
    assert "mcp-open" not in app.sessions._sessions


@pytest.mark.asyncio
async def test_delete_of_an_unknown_session_is_404_and_creates_nothing(app):
    send = await app.call(None, headers={b"mcp-session-id": b"mcp-gone"}, method="DELETE")

    assert send.status == 404
    assert "mcp-gone" not in app.sessions._sessions


@pytest.mark.asyncio
async def test_delete_without_a_session_id_is_400(app):
    send = await app.call(None, method="DELETE")
    assert send.status == 400
    assert app.sessions.calls == []


@pytest.mark.asyncio
async def test_a_known_session_is_used(app):
    await _open_session(app)
    send = await app.call(_rpc("ping", 7), headers={b"mcp-session-id": b"mcp-open"})

    assert send.status == 200
    assert send.headers[b"mcp-session-id"] == b"mcp-open"


@pytest.mark.asyncio
async def test_initialize_without_a_session_id_gets_a_server_minted_one(app):
    send = await app.call(_rpc("initialize", protocolVersion="2025-03-26"))

    assert send.status == 200
    assert send.headers[b"mcp-session-id"] == b"mcp-server-minted"
    assert app.sessions.calls == [("get_or_create_session", None)]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("method", "path", "status"),
    [
        ("POST", "/mcp/elsewhere", 404),
        ("GET", "/mcp/elsewhere", 404),
        ("PUT", "/mcp/", 405),
        ("PATCH", "/mcp", 405),
        ("GET", "/mcp/sse", 410),
        ("POST", "/mcp/messages/mcp-chosen/", 410),
    ],
)
async def test_other_methods_and_paths_open_no_session(app, method, path, status):
    send = await app.call(
        _rpc("ping", 7), headers={b"mcp-session-id": b"mcp-chosen"}, path=path, method=method
    )

    assert send.status == status
    if status == 405:
        assert send.headers[b"allow"] == b"POST, DELETE"
    assert app.sessions.calls == []


# ------------------------------------------------------------------ GET /mcp


@pytest.mark.asyncio
@pytest.mark.parametrize("path", ["/mcp/", "/mcp"])
async def test_get_on_the_callers_session_is_405_not_a_stream_that_ends(app, path):
    """#2057: the server sends no server-initiated messages, so GET is the
    spec's 405 — never a 200 event stream that closes at once and makes the
    client reconnect in a loop."""
    await _open_session(app)
    send = await app.call(None, headers={b"mcp-session-id": b"mcp-open"}, path=path, method="GET")

    assert send.status == 405
    assert send.headers[b"allow"] == b"POST, DELETE"
    assert send.headers.get(b"content-type", b"") != b"text/event-stream"
    assert "mcp-open" in app.sessions._sessions  # still held: POST keeps using it


@pytest.mark.asyncio
async def test_get_without_a_session_id_is_405_and_opens_no_session(app):
    send = await app.call(None, method="GET")

    assert send.status == 405
    assert send.headers[b"allow"] == b"POST, DELETE"
    assert app.sessions.calls == []
    assert app.sessions._sessions == {}


@pytest.mark.asyncio
async def test_get_on_a_minted_id_not_held_here_is_405_and_not_re_adopted(app):
    """A lost session (restart, idle timeout) is re-adopted by the next POST;
    GET has nothing to serve on it, so it neither adopts it nor says 404."""
    send = await app.call(None, headers={b"mcp-session-id": MINTED_B}, method="GET")

    assert send.status == 405
    assert send.headers[b"allow"] == b"POST, DELETE"
    assert not any(call[0] == "get_or_create_session" for call in app.sessions.calls)
    assert MINTED not in app.sessions._sessions


@pytest.mark.asyncio
async def test_post_and_delete_still_serve_the_session_a_get_was_refused_on(app):
    await _open_session(app)
    session = {b"mcp-session-id": b"mcp-open"}
    assert (await app.call(None, headers=session, method="GET")).status == 405

    assert (await app.call(_rpc("ping", 7), headers=session)).status == 200
    assert (await app.call(None, headers=session, method="DELETE")).status == 204


# ------------------------------------------------------------------ logging


def _info_lines(caplog) -> list[str]:
    """INFO-and-above lines the MCP server modules wrote."""
    return [
        f"{r.levelname} {r.name}: {r.getMessage()}"
        for r in caplog.records
        if r.name.startswith("mcp_server") and r.levelno >= logging.INFO
    ]


@pytest.mark.asyncio
async def test_successful_legacy_requests_write_no_info_lines(app, caplog):
    """#2032: a client polling an open session must not fill the INFO log —
    the per-request transport lines are DEBUG (the access log keeps one line
    per request)."""
    session = await _initialize(app)
    notification = {"jsonrpc": "2.0", "method": "notifications/initialized"}
    batch = [_rpc("ping", 7), _rpc("tools/list", 8)]
    caplog.clear()  # opening the session is logged at INFO, and stays so

    with caplog.at_level(logging.DEBUG):
        assert (await app.call(_rpc("tools/list", 2), headers=session)).status == 200
        assert (await app.call(_rpc("ping", 3), headers=session)).status == 200
        call = await app.call(_rpc("tools/call", 4, name="list_contexts"), headers=session)
        assert call.status == 200
        assert (await app.call(notification, headers=session)).status == 202
        assert (await app.call(batch, headers=session)).status == 200

    assert app.executed == ["list_contexts"]
    assert _info_lines(caplog) == []
    logged = "\n".join(r.getMessage() for r in caplog.records)
    assert "MCP handling" in logged  # still there at DEBUG


@pytest.mark.asyncio
async def test_successful_workspace_url_requests_write_no_info_lines(app, monkeypatch, caplog):
    """``/mcp/w/{id}``: the membership check that lets an OAuth caller into
    the workspace runs on every request, so it logs at DEBUG too."""
    from uuid import uuid4

    class _MemberDb:
        async def execute(self, _stmt):
            return SimpleNamespace(scalar_one_or_none=lambda: object())

    async def get_db():
        yield _MemberDb()

    monkeypatch.setattr("db.base.get_db", get_db)
    workspace = {"workspace_id_from_url": str(uuid4())}
    opened = await app.call(_rpc("initialize", protocolVersion="2025-03-26"), scope_extra=workspace)
    assert opened.status == 200
    session = {b"mcp-session-id": opened.headers[b"mcp-session-id"]}
    caplog.clear()

    with caplog.at_level(logging.DEBUG):
        listed = await app.call(_rpc("tools/list", 2), headers=session, scope_extra=workspace)
        assert listed.status == 200
        call = await app.call(
            _rpc("tools/call", 3, name="list_contexts"), headers=session, scope_extra=workspace
        )
        assert call.status == 200

    assert app.executed == ["list_contexts"]
    assert _info_lines(caplog) == []
    assert "workspace switch" in "\n".join(r.getMessage() for r in caplog.records)


@pytest.mark.asyncio
async def test_successful_stateless_requests_write_no_info_lines(app, caplog):
    with caplog.at_level(logging.DEBUG):
        for request_id, (method, params) in enumerate(
            [("tools/list", {}), ("ping", {}), ("tools/call", {"name": "list_contexts"})], 1
        ):
            body, headers = _modern(method, request_id, **params)
            assert (await app.call(body, headers=headers)).status == 200

    assert app.executed == ["list_contexts"]
    assert _info_lines(caplog) == []


@pytest.mark.asyncio
async def test_session_lifecycle_and_auth_failures_stay_at_info_or_above(app, caplog):
    with caplog.at_level(logging.INFO):
        session = await _initialize(app)
        assert (await app.call(None, method="DELETE", headers=session)).status == 204
        app.grant = None
        assert (await app.call(_rpc("tools/list", 2))).status == 401

    lines = "\n".join(_info_lines(caplog))
    assert "created new session" in lines
    assert "ended by user" in lines
    assert "WARNING mcp_server.transport: MCP auth failed" in lines


@pytest.mark.asyncio
async def test_debug_logging_never_records_credential_values(app, caplog):
    cookie = b"kagura_session=cookie-value-sentinel"
    with caplog.at_level(logging.DEBUG):
        await app.call(
            _rpc("initialize", protocolVersion="2025-03-26"),
            headers={b"cookie": cookie},
            token="bearer-value-sentinel",
        )

    logged = "\n".join(r.getMessage() for r in caplog.records)
    assert "MCP headers" in logged  # the debug lines did run
    assert "bearer-value-sentinel" not in logged
    assert "cookie-value-sentinel" not in logged


# -------------------------------------------------------------------- helpers


async def _none(*_args, **_kwargs):
    return None


async def _unreachable(*_args, **_kwargs):
    """A credential store the token's shape does not name (#1994)."""
    raise AssertionError("looked up in the store its shape does not name")


def _returning(value):
    async def _fn(*_args, **_kwargs):
        return value

    return _fn


# ----------------------------------------------------- a strict URL (#3363)


@pytest.mark.asyncio
@pytest.mark.parametrize("era", ["session", "stateless"])
@pytest.mark.parametrize(
    ("query", "challenged"),
    [
        (b"tools=recall", True),
        (b"tools=remember&strict=1", True),
        (b"tools=recall&strict=1", False),
        (b"strict=bogus", False),
    ],
)
async def test_a_call_a_strict_url_refuses_gets_no_scope_challenge(app, era, query, challenged):
    """The dispatcher (stubbed here) refuses it as a tool result; that it does
    is in ``test_strict_tool_view``."""
    app.grant = OAuthGrant("user-1", "memory:read", None)
    if era == "session":
        await _open_session(app)
        body = _rpc("tools/call", 9, name="remember", arguments={})
        headers = {b"mcp-session-id": b"mcp-open"}
    else:
        body, headers = _modern("tools/call", 9, name="remember", arguments={})
    send = await app.call(body, headers=headers, scope_extra={"query_string": query})

    if challenged:
        assert send.status == 403
        assert send.challenge["error"] == "insufficient_scope"
        assert app.executed == []
    else:
        assert send.status == 200
        assert b"www-authenticate" not in send.headers
        assert app.executed == ["remember"]
