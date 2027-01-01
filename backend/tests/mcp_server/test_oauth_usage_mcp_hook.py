"""The MCP hook of the OAuth usage counters (#3356).

``authenticate_mcp_request`` counts a request once its OAuth access token is
accepted (after the resource check). These tests run the real function, and
the real token shim over a session spy, in three modes (observation off, on,
and on with its internals raising), and compare the whole outcome: the
returned identity or the error, the per-request state the transport reads and
the statements issued. The last tests count on the wire: one per HTTP request.
"""

from __future__ import annotations

import json
from types import SimpleNamespace
from typing import Any
from uuid import UUID

import pytest

import mcp_server.auth as mcp_auth
import mcp_server.tools as tools_mod
import mcp_server.transport as transport
from auth import oauth_usage_observation as obs
from auth.history_principal import get_history_principal
from auth.mcp_resource import SURFACE_RESOURCE_PATH
from auth.oauth_usage_observation import OAuthUsageObserver
from mcp_server.auth import (
    OAuthGrant,
    authenticate_mcp_request,
    get_mcp_notice_eligible,
    get_mcp_oauth_scopes,
)
from mcp_server.tools._helpers import get_mcp_credential_default_context
from mcp_server.transport import mcp_asgi_app

ORIGIN = "https://memory.example.com"
_MCP = f"{ORIGIN}/mcp"
_SURFACE = f"{ORIGIN}{SURFACE_RESOURCE_PATH}"
_DEFAULT_CONTEXT = UUID("0b7f2c1e-4d3a-4e5f-9a8b-1c2d3e4f5a6b")
_SESSION_COOKIE = ("kagura" + "_session" + "=sid000").encode()
MODES = ["off", "on", "record_raises", "classifier_raises"]


@pytest.fixture(autouse=True)
def _origin(monkeypatch):
    monkeypatch.setenv("FRONTEND_URL", ORIGIN)
    monkeypatch.delenv("MCP_BASE_PATH", raising=False)


@pytest.fixture(autouse=True)
def _observation_off(monkeypatch):
    monkeypatch.setattr(obs, "_observer", None)


def _token(
    *,
    scope: str | None = "memory:read memory:write",
    resource: str | None = _MCP,
    client_id: str = "client-1",
    revoked: bool = False,
    expired: bool = False,
) -> SimpleNamespace:
    return SimpleNamespace(
        id=7,
        user_id="user-1",
        scope=scope,
        resource=resource,
        client_id=client_id,
        grant_id=None,
        is_revoked=lambda: revoked,
        is_expired=lambda: expired,
    )


class _Result:
    def __init__(self, value: Any) -> None:
        self._value = value

    def scalar_one_or_none(self) -> Any:
        return self._value


class _SpyDb:
    """Answers the shim's lookups and records every statement."""

    def __init__(self, token: Any, *, error: Exception | None = None) -> None:
        self.token = token
        self.error = error
        self.statements: list[str] = []

    async def execute(self, statement: Any, *args: Any, **kwargs: Any) -> _Result:
        sql = " ".join(str(statement).split())
        self.statements.append(sql)
        if self.error is not None:
            raise self.error
        if "FROM oauth_tokens" in sql:
            return _Result(self.token)
        if "FROM oauth_clients" in sql:
            return _Result(
                SimpleNamespace(
                    client_id="client-1",
                    provider="custom",
                    owner_id=None,
                    workspace_id=None,
                    host_profile=None,
                    scope="memory:read",
                )
            )
        if "FROM oauth_grant_settings" in sql:
            return _Result(_DEFAULT_CONTEXT)
        raise AssertionError(f"unexpected statement: {sql}")


def _install(monkeypatch, mode: str) -> OAuthUsageObserver | None:
    if mode == "off":
        monkeypatch.setattr(obs, "_observer", None)
        return None
    observer = OAuthUsageObserver(session_factory=lambda: None)
    monkeypatch.setattr(obs, "_observer", observer)

    def boom(*args: Any, **kwargs: Any) -> Any:
        raise RuntimeError("observation failed")

    if mode == "record_raises":
        monkeypatch.setattr(OAuthUsageObserver, "record", boom)
    elif mode == "classifier_raises":
        monkeypatch.setattr(obs, "classify_audience", boom)
        monkeypatch.setattr(obs, "classify_scope", boom)
    return observer


async def _run(
    monkeypatch,
    mode: str,
    *,
    token: Any = None,
    header: str | None = "Bearer opaque-oauth-token",
    cookie: bytes | None = None,
    error: Exception | None = None,
    api_key: tuple | None = None,
    session_user: str | None = None,
) -> tuple[tuple[Any, ...], int]:
    """One authentication in ``mode``: its whole outcome and the requests counted."""
    with monkeypatch.context() as patched:
        observer = _install(patched, mode)
        db = _SpyDb(token, error=error)

        async def spy_sessions():
            yield db

        async def verify_api_key(_token):
            return api_key

        async def verify_session_cookie(_cookie, **_kw):
            return session_user

        patched.setattr("db.base.get_db", spy_sessions)
        patched.setattr(mcp_auth, "_verify_api_key", verify_api_key)
        patched.setattr(mcp_auth, "_verify_session_cookie", verify_session_cookie)

        result: Any
        try:
            result = await authenticate_mcp_request(header, cookie_header=cookie)
        except Exception as exc:  # noqa: BLE001 - the error is part of the outcome
            result = (type(exc).__name__, str(exc))
        principal = get_history_principal()
        scopes = get_mcp_oauth_scopes()
        outcome = (
            result,
            None if scopes is None else tuple(sorted(scopes)),
            (principal.kind, principal.client_id),
            get_mcp_notice_eligible(),
            get_mcp_credential_default_context(),
            tuple(db.statements),
        )
        return outcome, (observer.pending() if observer is not None else 0)


_ACCEPTED = ("user-1", None, None)

# (id, arguments, the result or the error type, counted when on)
_CASES: list[tuple[str, dict[str, Any], Any, int]] = [
    ("mcp_audience", {"token": _token()}, _ACCEPTED, 1),
    ("no_audience", {"token": _token(resource=None)}, _ACCEPTED, 1),
    ("empty_audience", {"token": _token(resource="")}, _ACCEPTED, 1),
    ("mcp_variant", {"token": _token(resource=f"{_MCP}/w/3f1c?profile=core")}, _ACCEPTED, 1),
    ("surface_audience", {"token": _token(resource=_SURFACE)}, _ACCEPTED, 1),
    ("surface_variant", {"token": _token(resource=f"{_SURFACE}/")}, "InvalidTokenError", 0),
    ("no_memory_scope", {"token": _token(scope="openid offline_access")}, _ACCEPTED, 1),
    ("no_scope", {"token": _token(scope=None)}, _ACCEPTED, 1),
    (
        "other_audience",
        {"token": _token(resource="https://other.example/mcp")},
        "InvalidTokenError",
        0,
    ),
    ("unknown_token", {"token": None}, "InvalidTokenError", 0),
    ("revoked_token", {"token": _token(revoked=True)}, "InvalidTokenError", 0),
    ("expired_token", {"token": _token(expired=True)}, "InvalidTokenError", 0),
    ("lookup_fails", {"token": _token(), "error": RuntimeError("down")}, "RuntimeError", 0),
    (
        "api_key",
        {"header": "Bearer kagura_test-api-key", "api_key": ("user-1", None, None)},
        _ACCEPTED,
        0,
    ),
    ("rejected_api_key", {"header": "Bearer kagura_nope"}, "InvalidTokenError", 0),
    (
        "web_session",
        {"header": None, "cookie": _SESSION_COOKIE, "session_user": "user-1"},
        _ACCEPTED,
        0,
    ),
    ("no_credentials", {"header": None}, "MissingCredentialsError", 0),
    (
        "identity_token_shape",
        {"header": "Bearer kmc_oidc_at_" + "A" * 43},
        "InvalidTokenError",
        0,
    ),
]


@pytest.mark.parametrize(
    ("case", "kwargs", "expected", "counted"), _CASES, ids=[c[0] for c in _CASES]
)
async def test_outcome_is_the_same_in_every_mode(monkeypatch, case, kwargs, expected, counted):
    baseline, baseline_count = await _run(monkeypatch, "off", **kwargs)
    result = baseline[0]
    assert (result if expected is _ACCEPTED else result[0]) == expected
    assert baseline_count == 0

    for mode in MODES[1:]:
        outcome, count = await _run(monkeypatch, mode, **kwargs)
        assert outcome == baseline, mode
        assert count == (counted if mode == "on" else 0), mode


async def test_accepted_token_issues_the_existing_statements_only(monkeypatch):
    """The token lookup and the grant default: the hook adds no statement."""
    for mode in MODES:
        outcome, _ = await _run(monkeypatch, mode, token=_token())
        statements = outcome[5]
        assert len(statements) == 2, mode
        assert "FROM oauth_tokens" in statements[0]
        assert "FROM oauth_grant_settings" in statements[1]
        assert outcome[2] == ("oauth", "client-1")
        assert outcome[4] == _DEFAULT_CONTEXT


async def test_counted_under_the_tokens_client_audience_and_scope(monkeypatch):
    observer = _install(monkeypatch, "on")
    assert observer is not None
    grants = [
        OAuthGrant("user-1", "memory:read", _MCP, client_id="client-a"),
        OAuthGrant("user-2", "memory:read memory:write", f"{_MCP}/", client_id="client-a"),
        OAuthGrant("user-1", "openid", None, client_id="client-b"),
        OAuthGrant("user-1", "memory:read", None),
        OAuthGrant("user-3", "memory:read", _SURFACE, client_id="client-c"),
    ]
    for grant in grants:

        async def verify(_token, *, host_profile: str, grant=grant):
            return grant

        monkeypatch.setattr(mcp_auth, "_verify_oauth2_token", verify)
        assert await authenticate_mcp_request("Bearer opaque") == (grant.user_id, None, None)

    assert observer._counts == {
        ("mcp", "client-a", "mcp", "memory"): 2,
        ("mcp", "client-b", "none", "no_memory"): 1,
        ("mcp", None, "none", "memory"): 1,
        ("mcp", "client-c", "surface", "memory"): 1,
    }


# ---------------------------------------------------------------------------
# On the wire: one per authenticated HTTP request
# ---------------------------------------------------------------------------


class _Recorder:
    def __init__(self) -> None:
        self.messages: list[dict] = []

    async def __call__(self, message: dict) -> None:
        self.messages.append(message)

    @property
    def status(self) -> int:
        return self.messages[0]["status"]


class _Sessions:
    def __init__(self) -> None:
        self._sessions: dict[str, SimpleNamespace] = {}

    async def get_or_create_session(self, user_id, workspace_id=None, session_id=None, **_kwargs):
        session_id = session_id or "mcp-0123456789abcdef"
        self._sessions[session_id] = SimpleNamespace(
            session_id=session_id, user_id=user_id, workspace_id=workspace_id
        )
        return self._sessions[session_id]

    async def get_owned_session(self, session_id, user_id, workspace_id, **_kwargs):
        session = self._sessions.get(session_id)
        return ("missing", None) if session is None else ("owned", session)

    async def remove_session(self, session_id):
        self._sessions.pop(session_id, None)

    async def terminate_session(self, session_id):
        self._sessions.pop(session_id, None)


@pytest.fixture
def wire(monkeypatch):
    """``mcp_asgi_app`` with the real authentication over a stubbed token lookup."""
    state = SimpleNamespace(grant=OAuthGrant("user-1", "memory:read memory:write", _MCP))

    async def verify_oauth2_token(_token, *, host_profile: str):
        return state.grant

    async def verify_api_key(_token):
        return ("user-1", None, None)

    async def no_workspace(_user_id):
        return None

    async def execute_tool_call(**kwargs):
        return [SimpleNamespace(type="text", text='{"status":"success"}')]

    sessions = _Sessions()
    monkeypatch.setattr(mcp_auth, "_verify_oauth2_token", verify_oauth2_token)
    monkeypatch.setattr(mcp_auth, "_verify_api_key", verify_api_key)
    monkeypatch.setattr(transport, "_get_user_workspace_id", no_workspace)
    monkeypatch.setattr(transport, "get_session_manager", lambda: sessions)
    monkeypatch.setattr(tools_mod, "execute_tool_call", execute_tool_call)

    async def call(
        body: Any,
        *,
        method: str = "POST",
        token: str | None = "opaque-oauth-token",
        headers: dict[bytes, bytes] | None = None,
    ) -> int:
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
            "path": "/mcp/",
            "query_string": b"",
            "headers": list(request_headers.items()),
        }
        await mcp_asgi_app(scope, receive, send)
        return send.status

    state.call = call
    return state


def _rpc(method: str, request_id: int = 1) -> dict:
    return {"jsonrpc": "2.0", "id": request_id, "method": method}


async def _statuses(wire) -> list[int]:
    session = {b"mcp-session-id": b"mcp-0123456789abcdef"}
    statuses = [
        await wire.call(_rpc("initialize")),
        # A second POST of the same session authenticates again.
        await wire.call(_rpc("tools/list", 2), headers=session),
        # A JSON-RPC batch is one HTTP request.
        await wire.call([_rpc("ping", 3), _rpc("ping", 4), _rpc("ping", 5)], headers=session),
        await wire.call(None, method="GET"),
        await wire.call(None, method="DELETE", headers=session),
    ]
    # Not counted: no credentials, an API key, a token for another resource.
    statuses.append(await wire.call(_rpc("initialize"), token=None))
    statuses.append(await wire.call(_rpc("initialize"), token="kagura_test-api-key"))
    wire.grant = OAuthGrant("user-1", "memory:read", "https://other.example/mcp")
    statuses.append(await wire.call(_rpc("initialize")))
    wire.grant = None
    statuses.append(await wire.call(_rpc("initialize")))
    return statuses


async def test_one_count_per_authenticated_http_request(monkeypatch, wire):
    baseline = await _statuses(wire)
    assert baseline[3] == 405  # GET passes authentication first, then is refused
    assert baseline[5:] == [401, 200, 401, 401]

    wire.grant = OAuthGrant("user-1", "memory:read memory:write", _MCP)
    observer = _install(monkeypatch, "on")
    assert observer is not None
    assert await _statuses(wire) == baseline
    # initialize, the session's second POST, the batch, GET and DELETE.
    assert observer.pending() == 5

    wire.grant = OAuthGrant("user-1", "memory:read memory:write", _MCP)
    failing = _install(monkeypatch, "record_raises")
    assert failing is not None
    assert await _statuses(wire) == baseline
    assert failing.pending() == 0
