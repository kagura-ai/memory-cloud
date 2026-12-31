"""What the two Bearer checks do per stored audience, recorded as literals (#3408).

Each row runs with ``HOST_PROFILES`` empty and with one entry that is not
enabled. The real ``authenticate_mcp_request`` and the real REST dependency run
over the session spies of the usage counters' tests. Statements are held by
shape (verb and table), not by text. A debug line is not seen here: the test
configuration drops it before it is captured.

The REST answer to an audience that names a host of a listed entry is in
``tests/integration/test_listed_host_audience_db.py``.
"""

from __future__ import annotations

import logging
from typing import Any

import pytest
from fastapi.testclient import TestClient
from structlog.testing import capture_logs

import mcp_server.auth as mcp_auth
from auth.mcp_resource import SURFACE_RESOURCE_PATH, audience_class
from mcp_server.auth import authenticate_mcp_request
from tests.auth import test_oauth_usage_rest_hook as rest_hook
from tests.auth._host_profiles import LISTED, use_profiles
from tests.integration._sign_in_pins import shapes
from tests.mcp_server import test_oauth_usage_mcp_hook as mcp_hook
from utils.exceptions import InvalidTokenError

ORIGIN = "https://memory.example.com"
MCP = f"{ORIGIN}/mcp"
SURFACE = f"{ORIGIN}{SURFACE_RESOURCE_PATH}"
OTHER = "https://other.example/api"
ON_LISTED_HOST = "https://listed.example.org/aud"
UNDER_LISTED_HOST = "https://x.listed.example.org/"

STATES = pytest.mark.parametrize(
    "profiles", [pytest.param((), id="empty"), pytest.param((LISTED,), id="listed")]
)


@pytest.fixture(autouse=True)
def _origin(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("FRONTEND_URL", ORIGIN)
    monkeypatch.delenv("MCP_BASE_PATH", raising=False)


# ------------------------------------------------------------------ the class

CLASS_OF: list[tuple[object, str]] = [
    (None, "none"),
    ("", "none"),
    (0, "none"),
    (MCP, "mcp"),
    (f"{MCP}/", "mcp"),
    (f"{MCP}/w/3f2b8c1e", "mcp"),
    (f"{MCP}?profile=core", "mcp"),
    (f"{MCP}#fragment", "mcp"),
    ("https://memory.example.com:443/mcp", "mcp"),
    ("HTTPS://Memory.Example.Com/mcp", "mcp"),
    ("https://memory.example.com./mcp", "mcp"),
    (SURFACE, "surface"),
    (f"https://MEMORY.example.com:443{SURFACE_RESOURCE_PATH}", "surface"),
    (f"{SURFACE}/", "other"),
    (f"{SURFACE}?profile=core", "other"),
    (f"{SURFACE}#fragment", "other"),
    (f"{SURFACE}/w/3f2b8c1e", "other"),
    (f"https://other.example{SURFACE_RESOURCE_PATH}", "other"),
    (f"https://user@memory.example.com{SURFACE_RESOURCE_PATH}", "other"),
    ("https://other.example/mcp", "other"),
    ("https://user@memory.example.com/mcp", "other"),
    (f"{ORIGIN}/api/v1", "other"),
    (ORIGIN, "other"),
    ("not a url", "other"),
    (" ", "other"),
    (12345, "other"),
    (ON_LISTED_HOST, "other"),
    ("https://LISTED.example.org.:8443/x", "other"),
    (UNDER_LISTED_HOST, "other"),
]


@STATES
@pytest.mark.parametrize(("value", "expected"), CLASS_OF, ids=repr)
def test_the_class_of_each_stored_value(
    monkeypatch: pytest.MonkeyPatch, profiles: tuple, value: object, expected: str
) -> None:
    use_profiles(monkeypatch, *profiles)
    assert audience_class(value) == expected


# ------------------------------------------------------------ the MCP endpoint

_CONTEXT = mcp_hook._DEFAULT_CONTEXT
_READ_WRITE = ("memory:read", "memory:write")
_NO_CREDENTIAL = (None, ("unknown", None), False, None)

#: Result, scopes, principal, notice flag, default context, statement shapes.
MCP_ACCEPTED = (
    ("user-1", None, None),
    _READ_WRITE,
    ("oauth", "client-1"),
    True,
    _CONTEXT,
    ["SELECT oauth_tokens", "SELECT oauth_grant_settings"],
)
MCP_NO_MEMORY_SCOPE = (
    ("user-1", None, None),
    ("memory:read", "openid"),
    ("oauth", "client-1"),
    True,
    _CONTEXT,
    ["SELECT oauth_tokens", "SELECT oauth_clients", "SELECT oauth_grant_settings"],
)
MCP_OTHER_RESOURCE = (
    (
        "InvalidTokenError",
        "The access token was issued for a different resource. "
        "Re-authorize this server to get a token for it.",
    ),
    *_NO_CREDENTIAL,
    ["SELECT oauth_tokens", "SELECT oauth_grant_settings"],
)
MCP_UNKNOWN = (
    ("InvalidTokenError", "Invalid or expired Bearer token"),
    *_NO_CREDENTIAL,
    ["SELECT oauth_tokens"],
)
MCP_MISMATCH_LINE = "MCP auth failed: method=oauth2, reason=audience_mismatch"
MCP_UNKNOWN_LINE = "MCP auth failed: method=oauth2, reason=invalid_or_expired_token"

#: The token (``None``: unknown), the outcome, the warnings of ``mcp_server.auth``.
MCP_ROWS = [
    pytest.param({"resource": None}, MCP_ACCEPTED, [], id="no-audience"),
    pytest.param({"resource": MCP}, MCP_ACCEPTED, [], id="mcp"),
    pytest.param({"resource": SURFACE}, MCP_ACCEPTED, [], id="surface"),
    pytest.param({"resource": OTHER}, MCP_OTHER_RESOURCE, [MCP_MISMATCH_LINE], id="other"),
    pytest.param(
        {"resource": ON_LISTED_HOST},
        MCP_OTHER_RESOURCE,
        [MCP_MISMATCH_LINE],
        id="on-the-listed-host",
    ),
    pytest.param({"resource": None, "scope": "openid"}, MCP_NO_MEMORY_SCOPE, [], id="no-memory"),
    pytest.param(None, MCP_UNKNOWN, [MCP_UNKNOWN_LINE], id="unknown"),
]


@STATES
@pytest.mark.parametrize(("token", "expected", "lines"), MCP_ROWS)
async def test_the_mcp_check_per_stored_value(
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
    profiles: tuple,
    token: dict[str, Any] | None,
    expected: tuple,
    lines: list[str],
) -> None:
    use_profiles(monkeypatch, *profiles)
    row = None if token is None else mcp_hook._token(**token)
    outcome, _pending = await mcp_hook._run(monkeypatch, "off", token=row)
    assert (*outcome[:-1], shapes(outcome[-1])) == expected
    assert [
        record.getMessage()
        for record in caplog.records
        if record.name == mcp_auth.__name__ and record.levelno >= logging.WARNING
    ] == lines


# ---------------------------------------------------------------- the REST API

_USER = (
    '{"user":{"current_context_id":"None",'
    '"current_workspace_id":"0b7f2c1e-4d3a-4e5f-9a8b-1c2d3e4f5a6b","email":"user-1@oauth",'
    '"oauth_scope":"memory:read memory:write","role":"user","user_id":"user-1"},'
    '"principal":["oauth","client-1",null]}'
)

#: Status, body, challenge header, statement shapes, warning events.
REST_ACCEPTED = (200, _USER, None, ["SELECT oauth_tokens", "SELECT users"], [])
REST_NO_MEMORY_SCOPE = (
    403,
    '{"detail":"Insufficient scope: \'memory:read\' required"}',
    'Bearer error="insufficient_scope", scope="memory:read"',
    ["SELECT oauth_tokens"],
    ["oauth_bearer_insufficient_scope"],
)
REST_UNKNOWN = (
    401,
    '{"detail":"Invalid or expired Bearer token"}',
    None,
    ["SELECT oauth_tokens"],
    ["invalid_oauth_bearer_attempt"],
)

REST_ROWS = [
    pytest.param((), {"resource": None}, REST_ACCEPTED, id="empty-no-audience"),
    pytest.param((), {"resource": MCP}, REST_ACCEPTED, id="empty-mcp"),
    pytest.param((), {"resource": SURFACE}, REST_ACCEPTED, id="empty-surface"),
    pytest.param((), {"resource": OTHER}, REST_ACCEPTED, id="empty-other"),
    pytest.param((), {"resource": ON_LISTED_HOST}, REST_ACCEPTED, id="empty-on-the-listed-host"),
    pytest.param((), {"scope": "openid"}, REST_NO_MEMORY_SCOPE, id="empty-no-memory"),
    pytest.param((), None, REST_UNKNOWN, id="empty-unknown"),
    pytest.param((LISTED,), {"resource": None}, REST_ACCEPTED, id="listed-no-audience"),
    pytest.param((LISTED,), {"resource": MCP}, REST_ACCEPTED, id="listed-mcp"),
    pytest.param((LISTED,), {"resource": SURFACE}, REST_ACCEPTED, id="listed-surface"),
    pytest.param((LISTED,), {"resource": OTHER}, REST_ACCEPTED, id="listed-other"),
    pytest.param((LISTED,), {"scope": "openid"}, REST_NO_MEMORY_SCOPE, id="listed-no-memory"),
    pytest.param((LISTED,), None, REST_UNKNOWN, id="listed-unknown"),
]


@pytest.mark.parametrize(("profiles", "token", "expected"), REST_ROWS)
def test_the_rest_check_per_stored_value(
    monkeypatch: pytest.MonkeyPatch,
    profiles: tuple,
    token: dict[str, Any] | None,
    expected: tuple,
) -> None:
    use_profiles(monkeypatch, *profiles)
    db = rest_hook._SpyDb(None if token is None else rest_hook._token(**token))
    with capture_logs() as events:
        response = TestClient(rest_hook._app(db)).get("/_t/read", headers=rest_hook._BEARER)
    assert (
        response.status_code,
        response.text,
        response.headers.get("www-authenticate"),
        shapes(db.statements),
        [event["event"] for event in events if event["log_level"] in ("warning", "error")],
    ) == expected


# ---------------------------------------------------------------- the counters

COUNTED = {
    ("rest", "client-1", "none", "memory"): 1,
    ("rest", "client-1", "mcp", "memory"): 1,
    ("rest", "client-1", "surface", "memory"): 1,
    ("rest", "client-1", "other", "memory"): 1,
    ("mcp", "client-1", "none", "memory"): 1,
    ("mcp", "client-1", "mcp", "memory"): 1,
    ("mcp", "client-1", "surface", "memory"): 1,
    ("mcp", "client-1", "none", "no_memory"): 1,
}
REFUSED = {("mcp", "audience_mismatch", "client-1"): 2}


@STATES
async def test_what_the_counters_hold_after_these_requests(
    monkeypatch: pytest.MonkeyPatch, profiles: tuple
) -> None:
    use_profiles(monkeypatch, *profiles)
    observer = rest_hook._install(monkeypatch, "on")
    assert observer is not None

    for token in (
        {"resource": None},
        {"resource": MCP},
        {"resource": SURFACE},
        {"resource": OTHER},
    ):
        client = TestClient(rest_hook._app(rest_hook._SpyDb(rest_hook._token(**token))))
        assert client.get("/_t/read", headers=rest_hook._BEARER).status_code == 200
    for token in ({"scope": "openid"}, None):
        row = None if token is None else rest_hook._token(**token)
        client = TestClient(rest_hook._app(rest_hook._SpyDb(row)))
        assert client.get("/_t/read", headers=rest_hook._BEARER).status_code in (401, 403)

    for param in MCP_ROWS:
        token, outcome, _lines = param.values
        db = mcp_hook._SpyDb(None if token is None else mcp_hook._token(**token))

        async def sessions(db: Any = db) -> Any:
            yield db

        monkeypatch.setattr("db.base.get_db", sessions)
        if outcome[0][0] == "InvalidTokenError":
            with pytest.raises(InvalidTokenError):
                await authenticate_mcp_request("Bearer opaque-oauth-token")
        else:
            await authenticate_mcp_request("Bearer opaque-oauth-token")

    assert dict(observer._counts) == COUNTED
    assert dict(observer._refusals) == REFUSED
