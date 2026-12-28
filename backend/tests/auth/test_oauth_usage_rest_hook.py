"""The REST hook of the OAuth usage counters (#3356).

``get_user_from_api_key_or_session`` counts a request once its OAuth Bearer
token is accepted and the user dictionary is built. These tests drive the
real dependency and the real ``verify_oauth_bearer_token`` over a session
spy, in three modes (observation off, on, and on with its internals raising),
and compare the whole outcome: status, body, challenge header, the history
principal the route sees and the statements the request issued.
"""

from __future__ import annotations

import sys
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock, patch
from uuid import UUID

import pytest
from fastapi import Depends, FastAPI
from fastapi.testclient import TestClient
from starlette.requests import Request

_BACKEND_SRC = Path(__file__).resolve().parents[2] / "src"
if str(_BACKEND_SRC) not in sys.path:
    sys.path.insert(0, str(_BACKEND_SRC))

from auth import oauth_usage_observation as obs  # noqa: E402
from auth.api_keys import APIKeyManager, VerifiedKey  # noqa: E402
from auth.dependencies import get_user_from_api_key_or_session  # noqa: E402
from auth.history_principal import get_history_principal  # noqa: E402
from auth.mcp_resource import SURFACE_RESOURCE_PATH  # noqa: E402
from auth.oauth_usage_observation import OAuthUsageObserver  # noqa: E402
from db.base import get_db  # noqa: E402

_WORKSPACE = UUID("0b7f2c1e-4d3a-4e5f-9a8b-1c2d3e4f5a6b")
_MCP = "https://memory.example.com/mcp"
_SURFACE = f"https://memory.example.com{SURFACE_RESOURCE_PATH}"
_BEARER = {"Authorization": "Bearer opaque-oauth-token"}
MODES = ["off", "on", "record_raises", "classifier_raises", "context_raises"]


@pytest.fixture(autouse=True)
def _published_resource(monkeypatch):
    monkeypatch.setenv("FRONTEND_URL", "https://memory.example.com")
    monkeypatch.delenv("MCP_BASE_PATH", raising=False)


def _token(
    *,
    scope: str | None = "memory:read memory:write",
    resource: str | None = None,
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
        is_revoked=lambda: revoked,
        is_expired=lambda: expired,
    )


class _Result:
    def __init__(self, value: Any) -> None:
        self._value = value

    def scalar_one_or_none(self) -> Any:
        return self._value


class _SpyDb:
    """A session double that answers the two lookups and records every statement."""

    def __init__(self, token: Any, *, workspace_error: Exception | None = None) -> None:
        self.token = token
        self.workspace_error = workspace_error
        self.statements: list[str] = []
        self.other_calls: list[str] = []

    async def execute(self, statement: Any, *args: Any, **kwargs: Any) -> _Result:
        sql = " ".join(str(statement).split())
        self.statements.append(sql)
        if "FROM oauth_tokens" in sql:
            return _Result(self.token)
        if "FROM users" in sql:
            if self.workspace_error is not None:
                raise self.workspace_error
            return _Result(_WORKSPACE)
        raise AssertionError(f"unexpected statement: {sql}")

    async def commit(self) -> None:
        self.other_calls.append("commit")

    async def rollback(self) -> None:
        self.other_calls.append("rollback")


class _RaisingVar:
    """Stands in for the request-scoped variable: every use fails."""

    def get(self, *args: Any) -> Any:
        raise RuntimeError("context variable unavailable")

    def set(self, *args: Any) -> Any:
        raise RuntimeError("context variable unavailable")


def _app(db: _SpyDb, *, session_user: dict | None = None) -> FastAPI:
    app = FastAPI()

    async def _db():
        yield db

    app.dependency_overrides[get_db] = _db

    if session_user is not None:

        @app.middleware("http")
        async def _session(request: Request, call_next):
            request.state.user = dict(session_user)
            return await call_next(request)

    def _answer(user: dict) -> dict:
        principal = get_history_principal()
        return {
            "user": {key: str(value) for key, value in sorted(user.items())},
            "principal": [principal.kind, principal.client_id, principal.credential_id],
        }

    async def _sub(user: dict = Depends(get_user_from_api_key_or_session)) -> dict:
        return user

    @app.get("/_t/read")
    async def read_route(user: dict = Depends(get_user_from_api_key_or_session)):
        return _answer(user)

    @app.post("/_t/write")
    async def write_route(user: dict = Depends(get_user_from_api_key_or_session)):
        return _answer(user)

    @app.get("/_t/twice")
    async def twice_route(
        user: dict = Depends(get_user_from_api_key_or_session),
        again: dict = Depends(_sub),
    ):
        assert again is user
        return _answer(user)

    return app


def _install(monkeypatch, mode: str) -> OAuthUsageObserver | None:
    """Put the process in ``mode``; the observer (never started) when on."""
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
        monkeypatch.setattr(obs.mcp_resource, "is_same_mcp_resource", boom)
    elif mode == "context_raises":
        monkeypatch.setattr(obs, "_noted_rest_token", _RaisingVar())
    return observer


def _run(
    monkeypatch,
    mode: str,
    *,
    token: Any,
    method: str = "GET",
    path: str = "/_t/read",
    headers: dict[str, str] | None = None,
    workspace_error: Exception | None = None,
    session_user: dict | None = None,
) -> tuple[tuple[Any, ...], int]:
    """One request in ``mode``: its whole outcome and the requests counted."""
    with monkeypatch.context() as patched:
        observer = _install(patched, mode)
        db = _SpyDb(token, workspace_error=workspace_error)
        client = TestClient(_app(db, session_user=session_user), raise_server_exceptions=False)
        response = client.request(method, path, headers=_BEARER if headers is None else headers)
        outcome = (
            response.status_code,
            response.text,
            response.headers.get("www-authenticate"),
            tuple(db.statements),
            tuple(db.other_calls),
        )
        return outcome, (observer.pending() if observer is not None else 0)


# One row per request shape: (id, request arguments, status, counted when on).
_CASES: list[tuple[str, dict[str, Any], int, int]] = [
    ("valid_no_audience", {"token": _token()}, 200, 1),
    ("valid_mcp_audience", {"token": _token(resource=_MCP)}, 200, 1),
    ("valid_mcp_variant", {"token": _token(resource=f"{_MCP}/w/3f1c?profile=core")}, 200, 1),
    ("valid_other_audience", {"token": _token(resource="https://other.example/api")}, 200, 1),
    ("valid_surface_audience", {"token": _token(resource=_SURFACE)}, 200, 1),
    ("valid_surface_variant", {"token": _token(resource=f"{_SURFACE}/")}, 200, 1),
    ("valid_write", {"token": _token(), "method": "POST", "path": "/_t/write"}, 200, 1),
    ("valid_declared_twice", {"token": _token(), "path": "/_t/twice"}, 200, 1),
    ("unknown_token", {"token": None}, 401, 0),
    ("revoked_token", {"token": _token(revoked=True)}, 401, 0),
    ("expired_token", {"token": _token(expired=True)}, 401, 0),
    (
        "read_scope_on_post",
        {"token": _token(scope="memory:read"), "method": "POST", "path": "/_t/write"},
        403,
        0,
    ),
    ("no_scope", {"token": _token(scope=None)}, 403, 0),
    ("no_memory_scope", {"token": _token(scope="openid offline_access")}, 403, 0),
    (
        "identity_token_shape",
        {"token": None, "headers": {"Authorization": "Bearer kmc_oidc_at_" + "A" * 43}},
        401,
        0,
    ),
    (
        "workspace_lookup_fails",
        {"token": _token(), "workspace_error": RuntimeError("down")},
        500,
        0,
    ),
    ("no_credentials", {"token": None, "headers": {}}, 401, 0),
    (
        "web_session",
        {
            "token": None,
            "headers": {},
            "session_user": {"user_id": "user-9", "email": "u9@example.com", "role": "user"},
        },
        200,
        0,
    ),
]


@pytest.mark.parametrize(
    ("case", "kwargs", "status", "counted"), _CASES, ids=[c[0] for c in _CASES]
)
def test_outcome_is_the_same_in_every_mode(monkeypatch, case, kwargs, status, counted):
    baseline, baseline_count = _run(monkeypatch, "off", **kwargs)
    assert baseline[0] == status
    assert baseline_count == 0

    for mode in MODES[1:]:
        outcome, count = _run(monkeypatch, mode, **kwargs)
        assert outcome == baseline, mode
        # Exactly one per accepted request when the observation works; a
        # failing observation loses the count and nothing else.
        assert count == (counted if mode == "on" else 0), mode


def test_accepted_request_issues_the_two_existing_statements_only(monkeypatch):
    """The token lookup and the workspace lookup: the hook adds no statement."""
    for mode in MODES:
        outcome, _ = _run(monkeypatch, mode, token=_token(resource=_MCP))
        statements = outcome[3]
        assert len(statements) == 2, mode
        assert "FROM oauth_tokens" in statements[0]
        assert "FROM users" in statements[1]
        assert outcome[4] == ()


def test_accepted_request_keeps_its_user_and_principal(monkeypatch):
    outcome, count = _run(monkeypatch, "on", token=_token(client_id="client-7"))
    assert count == 1
    assert outcome[0] == 200
    assert '"principal":["oauth","client-7",null]' in outcome[1]
    assert '"user_id":"user-1"' in outcome[1]
    assert '"oauth_scope":"memory:read memory:write"' in outcome[1]
    assert f'"current_workspace_id":"{_WORKSPACE}"' in outcome[1]


def test_counted_under_the_tokens_client_audience_and_scope(monkeypatch):
    observer = _install(monkeypatch, "on")
    assert observer is not None
    for token in (
        _token(client_id="client-a"),
        _token(client_id="client-a"),
        _token(client_id="client-b", resource=_MCP, scope="memory:read"),
        _token(client_id="client-c", resource="https://other.example/api"),
        _token(client_id="client-d", resource=_SURFACE),
        _token(client_id="client-d", resource=f"{_SURFACE}/"),
    ):
        client = TestClient(_app(_SpyDb(token)))
        assert client.get("/_t/read", headers=_BEARER).status_code == 200

    assert observer._counts == {
        ("rest", "client-a", "none", "memory"): 2,
        ("rest", "client-b", "mcp", "memory"): 1,
        ("rest", "client-c", "other", "memory"): 1,
        ("rest", "client-d", "surface", "memory"): 1,
        ("rest", "client-d", "other", "memory"): 1,
    }


@pytest.mark.parametrize("mode", MODES)
def test_api_key_request_is_not_counted(monkeypatch, mode):
    verified = VerifiedKey(
        id=1,
        user_id="owner-1",
        workspace_id=_WORKSPACE,
        bound_context_id=None,
        key_prefix="kagura_mine",
        public_id="akey_" + "a" * 22,
    )
    outcomes = []
    for current in ("off", mode):
        with patch.object(APIKeyManager, "verify_key", new=AsyncMock(return_value=verified)):
            outcome, count = _run(
                monkeypatch,
                current,
                token=_token(),
                headers={"Authorization": "Bearer kagura_test"},
            )
        assert outcome[0] == 200
        assert count == 0
        outcomes.append(outcome)
    assert outcomes[0] == outcomes[1]
    # The OAuth token store was never read.
    assert not any("oauth_tokens" in sql for sql in outcomes[1][3])


def test_rejected_api_key_is_not_counted(monkeypatch):
    with patch.object(APIKeyManager, "verify_key", new=AsyncMock(return_value=None)):
        outcome, count = _run(
            monkeypatch, "on", token=_token(), headers={"Authorization": "Bearer kagura_nope"}
        )
    assert outcome[0] == 401
    assert count == 0


def test_a_token_noted_by_a_refused_request_is_not_counted_later(monkeypatch):
    """A scope refusal leaves nothing behind for the next request to count."""
    observer = _install(monkeypatch, "on")
    assert observer is not None
    client = TestClient(_app(_SpyDb(_token(scope="memory:read"))))
    assert client.post("/_t/write", headers=_BEARER).status_code == 403
    assert client.post("/_t/write", headers=_BEARER).status_code == 403
    assert client.get("/_t/read", headers=_BEARER).status_code == 200
    assert observer.pending() == 1


async def test_stale_note_is_cleared_before_verification(monkeypatch):
    """In one context: a noted token never counts for a request verified without one."""
    from auth import dependencies

    observer = _install(monkeypatch, "on")
    assert observer is not None
    obs.note_accepted_oauth_token("stale-client", _MCP)
    request = Request({"type": "http", "method": "GET", "path": "/api/v1/probe", "headers": []})
    with (
        patch(
            "auth.dependencies.verify_oauth_bearer_token",
            new=AsyncMock(return_value=("user-1", "memory:read")),
        ),
        patch("auth.dependencies._get_user_workspace_id", new=AsyncMock(return_value=None)),
    ):
        user = await dependencies.get_user_from_api_key_or_session(
            request, api_key="opaque", db=AsyncMock()
        )
    assert user["user_id"] == "user-1"
    assert observer.pending() == 0


async def test_identity_token_principal_is_not_counted(monkeypatch):
    """The OpenID provider's identity tokens have their own verifier and no hook."""
    from auth.oidc_bearer import OIDCPrincipal, identity_principal

    observer = _install(monkeypatch, "on")
    assert observer is not None
    scope = "openid workspaces:read"
    result = SimpleNamespace(first=lambda: ("user-1", scope, scope, scope))
    db = AsyncMock()
    db.execute = AsyncMock(return_value=result)

    principal = await identity_principal("kmc_oidc_at_" + "A" * 43, db)

    assert principal == OIDCPrincipal(user_id="user-1")
    assert observer.pending() == 0
    assert "oauth_usage_observation" not in (_BACKEND_SRC / "auth" / "oidc_bearer.py").read_text()


async def test_verifier_still_returns_user_and_scope(monkeypatch):
    """``verify_oauth_bearer_token`` keeps its ``(user_id, scope)`` value in every mode."""
    from auth.oauth2_bearer import verify_oauth_bearer_token

    for mode in MODES:
        with monkeypatch.context() as patched:
            _install(patched, mode)
            db = _SpyDb(_token(resource=_MCP))
            assert await verify_oauth_bearer_token("opaque", db) == (
                "user-1",
                "memory:read memory:write",
            ), mode
            assert len(db.statements) == 1
