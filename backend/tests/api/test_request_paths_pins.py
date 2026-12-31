"""What a request with a session cookie does while no host profile is listed (#3390).

Written before the host profile access decision reached the per-request paths,
and not edited since: the answers, the request state, the Redis commands, the
database reads and the log lines of the REST session middleware and of the MCP
endpoint's cookie path. Every expected value is a literal.

The cases are a request without a cookie, one with a session (sign-in policy
off), and one with a session the sign-in policy holds, for each of its three
reasons.
"""

from __future__ import annotations

import logging
from collections.abc import Callable, Iterable
from typing import Any
from unittest.mock import AsyncMock, MagicMock

import pytest
import structlog
from fastapi import FastAPI, Request
from fastapi.testclient import TestClient

import mcp_server.transport as transport
from api.middleware.session import SessionMiddleware
from api.routes import oauth as oauth_routes
from auth import sign_in_policy
from auth.session import SESSION_COOKIE_NAME, SessionManager
from mcp_server.auth import _verify_session_cookie
from services import request_limits
from tests.api.test_session_mfa_gate import (
    AGED_TTL,
    GATED,
    QUERIES,
    RENEWAL_TTL,
    RecordingRedis,
    _age,
    _full_verdict,
    _verdict,
    manager,  # noqa: F401
    stack,  # noqa: F401
)
from tests.auth._host_profiles import no_access_read, recording_store, use_access
from tests.auth._mfa_policy import no_policy_db, patch_state, set_policy, state

CASES = ("anonymous", "signed_in", "enrol", "reauth", "unavailable")
HELD = ("enrol", "reauth", "unavailable")

ACCEPT = "POST /api/v1/invitations/accept"
CONSENT = "GET /api/v1/oauth/authorize?" + QUERIES[("GET", "/api/v1/oauth/authorize")]
REQUESTS: dict[str, dict[str, Any]] = {
    "GET /api/v1/auth/me": {},
    "GET /api/v1/auth/accounts": {},
    "POST /api/v1/auth/accounts/switch": {"json": {"user_id": "u-gated"}},
    "GET /api/v1/agents": {},
    ACCEPT: {"json": {"token": "t" * 24}},
    "GET /api/v1/admin/users": {},
    CONSENT: {},
    "POST /api/v1/auth/logout": {},
    "GET /api/v1/system/info": {},
}

# request -> (status, error code, whether a cookie is set, Location)
Answer = tuple[int, str | None, bool, str | None]
_LOGIN = (
    "https://app.example.org/login?return_to=http%3A%2F%2Ftestserver%2Fapi%2Fv1%2Foauth%2Fauthorize"
    "%3Fclient_id%3Dc-1%26redirect_uri%3Dhttps%253A%252F%252Fclient.example%252Fcb"
    "%26response_type%3Dcode"
)
REST_ANSWERS: dict[str, dict[str, Answer]] = {
    "anonymous": {
        "GET /api/v1/auth/me": (401, "HTTP-401", False, None),
        "GET /api/v1/auth/accounts": (401, "HTTP-401", False, None),
        "POST /api/v1/auth/accounts/switch": (401, "HTTP-401", False, None),
        "GET /api/v1/agents": (401, "HTTP-401", False, None),
        ACCEPT: (401, "HTTP-401", False, None),
        "GET /api/v1/admin/users": (401, "HTTP-401", False, None),
        CONSENT: (307, None, False, _LOGIN),
        "POST /api/v1/auth/logout": (200, None, False, None),
        "GET /api/v1/system/info": (200, None, False, None),
    },
    "signed_in": {
        "GET /api/v1/auth/me": (200, None, False, None),
        "GET /api/v1/auth/accounts": (200, None, False, None),
        "POST /api/v1/auth/accounts/switch": (200, None, False, None),
        # No workspace is selected.
        "GET /api/v1/agents": (400, "HTTP-400", False, None),
        # No such invitation.
        ACCEPT: (404, "HTTP-404", False, None),
        "GET /api/v1/admin/users": (403, "HTTP-403", False, None),
        # No such OAuth client.
        CONSENT: (404, "HTTP-404", False, None),
        "POST /api/v1/auth/logout": (200, None, True, None),
        "GET /api/v1/system/info": (200, None, False, None),
    },
    "enrol": {
        "GET /api/v1/auth/me": (200, None, False, None),
        "GET /api/v1/auth/accounts": (200, None, False, None),
        "POST /api/v1/auth/accounts/switch": (200, None, False, None),
        "GET /api/v1/agents": (403, "AUTH-311", False, None),
        ACCEPT: (403, "AUTH-311", False, None),
        "GET /api/v1/admin/users": (403, "AUTH-311", False, None),
        CONSENT: (307, None, False, _LOGIN),
        "POST /api/v1/auth/logout": (200, None, True, None),
        "GET /api/v1/system/info": (200, None, False, None),
    },
    "reauth": {
        "GET /api/v1/auth/me": (401, "AUTH-313", False, None),
        "GET /api/v1/auth/accounts": (401, "AUTH-313", False, None),
        "POST /api/v1/auth/accounts/switch": (401, "AUTH-313", False, None),
        "GET /api/v1/agents": (401, "AUTH-313", False, None),
        ACCEPT: (401, "AUTH-313", False, None),
        "GET /api/v1/admin/users": (401, "AUTH-313", False, None),
        CONSENT: (307, None, False, _LOGIN),
        "POST /api/v1/auth/logout": (200, None, True, None),
        "GET /api/v1/system/info": (200, None, False, None),
    },
    "unavailable": {
        "GET /api/v1/auth/me": (503, "AUTH-304", False, None),
        "GET /api/v1/auth/accounts": (503, "AUTH-304", False, None),
        "POST /api/v1/auth/accounts/switch": (503, "AUTH-304", False, None),
        "GET /api/v1/agents": (503, "AUTH-304", False, None),
        ACCEPT: (503, "AUTH-304", False, None),
        "GET /api/v1/admin/users": (503, "AUTH-304", False, None),
        CONSENT: (307, None, False, _LOGIN),
        "POST /api/v1/auth/logout": (200, None, True, None),
        "GET /api/v1/system/info": (200, None, False, None),
    },
}

# case -> (status, error, whether a challenge is sent)
MCP_ANSWERS: dict[str, tuple[int, str | None, bool]] = {
    "anonymous": (401, "invalid_request", True),
    "signed_in": (200, None, False),
    "enrol": (401, "invalid_request", True),
    "reauth": (401, "invalid_request", True),
    "unavailable": (401, "invalid_request", True),
}

REQUEST_STATE: dict[str, dict[str, Any]] = {
    "anonymous": {
        "user": "unset",
        "user_id": None,
        "mfa_gate": "unset",
        "mfa_check": False,
        "profile_gate": False,
    },
    "signed_in": {
        "user": "u-gated",
        "user_id": "u-gated",
        "mfa_gate": "unset",
        "mfa_check": False,
        "profile_gate": False,
    },
    "enrol": {
        "user": "unset",
        "user_id": "u-gated",
        "mfa_gate": "enrol",
        "mfa_check": True,
        "profile_gate": False,
    },
    "reauth": {
        "user": "unset",
        "user_id": "u-gated",
        "mfa_gate": "reauth",
        "mfa_check": True,
        "profile_gate": False,
    },
    "unavailable": {
        "user": "unset",
        "user_id": "u-gated",
        "mfa_gate": "unavailable",
        "mfa_check": True,
        "profile_gate": False,
    },
}

# case -> the commands, with the session id written as SID.
_READ = [("get", "session:SID")]
_RENEWING_READ = [
    ("get", "session:SID"),
    ("expire", "session:SID"),
    ("sadd", "user_sessions:u-gated"),
    ("expire", "user_sessions:u-gated"),
]
COMMANDS: dict[str, list[tuple[str, str]]] = {
    "anonymous": [],
    "unknown": _READ,
    "signed_in": _RENEWING_READ,
    "admitted": [("get", "session:SID"), *_RENEWING_READ],
    "enrol": _READ,
    "reauth": _READ,
    "unavailable": _READ,
}
RENEWED = {"signed_in", "admitted"}


def _set_case(monkeypatch, case: str) -> None:
    if case in HELD:
        _verdict(monkeypatch, case)
    elif case == "admitted":
        _full_verdict(monkeypatch)
    else:
        set_policy(monkeypatch, "off")
        no_policy_db(monkeypatch)


# --- the answers -------------------------------------------------------------------


def _rest_answers(
    monkeypatch,
    client: TestClient,
    sessions: SessionManager,
    case: str,
    requests: Iterable[str] = tuple(REQUESTS),
) -> dict[str, Answer]:
    _set_case(monkeypatch, case)
    monkeypatch.setenv("FRONTEND_URL", "https://app.example.org")
    # The consent page reads the client through a session of its own: no client.
    no_client = MagicMock()
    no_client.query.return_value.filter_by.return_value.first.return_value = None
    monkeypatch.setattr(oauth_routes, "get_sync_session", lambda: no_client)
    answers: dict[str, Answer] = {}
    for name in requests:
        client.cookies.clear()
        if case != "anonymous":
            client.cookies.set(SESSION_COOKIE_NAME, sessions.create_session(GATED, amr="pwd"))
        method, url = name.split(" ", 1)
        response = client.request(method, url, follow_redirects=False, **REQUESTS[name])
        try:
            content = response.json()
        except ValueError:
            content = None
        answers[name] = (
            response.status_code,
            content.get("error") if isinstance(content, dict) else None,
            "set-cookie" in response.headers,
            response.headers.get("location"),
        )
    return answers


@pytest.mark.parametrize("case", CASES)
def test_the_rest_answers_are_todays(monkeypatch, stack, case):  # noqa: F811
    assert _rest_answers(monkeypatch, *stack, case) == REST_ANSWERS[case]


def _mcp_answer(
    monkeypatch, client: TestClient, sessions: SessionManager, case: str
) -> tuple[int, str | None, bool]:
    _set_case(monkeypatch, case)

    async def _after_the_sign_in(_scope, _receive, send, session, _headers) -> None:
        # The endpoint admitted the caller; what it then says is not the subject.
        assert session.user_id == "u-gated"
        await send({"type": "http.response.start", "status": 200, "headers": []})
        await send({"type": "http.response.body", "body": b"{}"})

    monkeypatch.setattr(transport, "_get_user_workspace_id", AsyncMock(return_value=None))
    monkeypatch.setattr(transport, "handle_streamable_http_post", _after_the_sign_in)
    client.cookies.clear()
    if case != "anonymous":
        client.cookies.set(SESSION_COOKIE_NAME, sessions.create_session(GATED, amr="pwd"))
    response = client.post(
        "/mcp",
        json={
            "jsonrpc": "2.0",
            "id": 1,
            "method": "initialize",
            "params": {
                "protocolVersion": "2025-03-26",
                "capabilities": {},
                "clientInfo": {"name": "probe", "version": "1"},
            },
        },
    )
    return (
        response.status_code,
        response.json().get("error"),
        "www-authenticate" in response.headers,
    )


@pytest.mark.parametrize("case", CASES)
def test_the_mcp_endpoint_answers_are_todays(monkeypatch, stack, case):  # noqa: F811
    assert _mcp_answer(monkeypatch, *stack, case) == MCP_ANSWERS[case]


# --- the request state ----------------------------------------------------------------


def _probe_app(sessions: SessionManager) -> tuple[FastAPI, list[dict[str, Any]]]:
    seen: list[dict[str, Any]] = []
    probe = FastAPI()

    @probe.get("/probe")
    async def _probe(request: Request) -> dict[str, Any]:
        user = getattr(request.state, "user", "unset")
        seen.append(
            {
                "user": user["user_id"] if isinstance(user, dict) else user,
                "user_id": getattr(request.state, "user_id", None),
                "mfa_gate": getattr(request.state, "mfa_gate", "unset"),
                "mfa_check": hasattr(request.state, "mfa_check"),
                "profile_gate": hasattr(request.state, "profile_gate"),
            }
        )
        return {}

    probe.add_middleware(SessionMiddleware, session_manager=sessions)
    return probe, seen


@pytest.mark.parametrize("case", CASES)
def test_the_request_state_is_todays(monkeypatch, stack, case):  # noqa: F811
    _client, sessions = stack
    _set_case(monkeypatch, case)
    probe, seen = _probe_app(sessions)
    client = TestClient(probe)
    if case != "anonymous":
        client.cookies.set(SESSION_COOKIE_NAME, sessions.create_session(GATED, amr="pwd"))
    assert client.get("/probe").status_code == 200
    assert seen == [REQUEST_STATE[case]]


# --- the Redis commands ------------------------------------------------------------------


def _session_for(case: str, store: tuple[SessionManager, RecordingRedis]) -> str | None:
    """The cookie value of the case; the store's command list is empty afterwards."""
    sessions, redis = store
    if case == "anonymous":
        return None
    if case == "unknown":
        redis.commands.clear()
        return "no-such-session"
    sid = sessions.create_session(GATED, amr="pwd")
    _age(redis, sid)
    return sid


def _snapshot(redis: RecordingRedis, sid: str | None) -> tuple[Any, bool, bool]:
    """(record, its lifetime was renewed, the index's lifetime was renewed)."""
    return (
        redis.fake.get(f"session:{sid}"),
        redis.fake.ttl(f"session:{sid}") > AGED_TTL,
        redis.fake.ttl("user_sessions:u-gated") > AGED_TTL,
    )


def _check_commands(redis: RecordingRedis, sid: str | None, case: str, before: Any) -> None:
    expected = [(name, key.replace("SID", str(sid))) for name, key in COMMANDS[case]]
    assert redis.commands == expected, case
    renewed = case in RENEWED
    record, record_renewed, index_renewed = _snapshot(redis, sid)
    assert (record_renewed, index_renewed) == (renewed, renewed), case
    if not renewed:
        assert record == before, case


def _rest_commands(monkeypatch, case: str) -> None:
    _set_case(monkeypatch, case)
    store = recording_store(monkeypatch, RENEWAL_TTL)
    sid = _session_for(case, store)
    before = _snapshot(store[1], sid)[0]
    probe, _seen = _probe_app(store[0])
    client = TestClient(probe)
    if sid is not None:
        client.cookies.set(SESSION_COOKIE_NAME, sid)
    assert client.get("/probe").status_code == 200
    _check_commands(store[1], sid, case, before)


async def _mcp_commands(monkeypatch, case: str) -> None:
    _set_case(monkeypatch, case)
    store = recording_store(monkeypatch, RENEWAL_TTL)
    sid = _session_for(case, store)
    before = _snapshot(store[1], sid)[0]
    cookie = b"other=1" if sid is None else f"{SESSION_COOKIE_NAME}={sid}".encode()
    answer = await _verify_session_cookie(cookie)
    assert answer == ("u-gated" if case in RENEWED else None), case
    _check_commands(store[1], sid, case, before)


@pytest.mark.parametrize("case", list(COMMANDS))
def test_the_redis_commands_of_a_rest_request_are_todays(monkeypatch, case):
    _rest_commands(monkeypatch, case)


@pytest.mark.asyncio
@pytest.mark.parametrize("case", list(COMMANDS))
async def test_the_redis_commands_of_an_mcp_request_are_todays(monkeypatch, case):
    await _mcp_commands(monkeypatch, case)


# --- the database reads -------------------------------------------------------------------


async def _rest_request(store: tuple[SessionManager, RecordingRedis], sid: str) -> None:
    client = TestClient(_probe_app(store[0])[0])
    client.cookies.set(SESSION_COOKIE_NAME, sid)
    assert client.get("/probe").status_code == 200


async def _mcp_request(_store: tuple[SessionManager, RecordingRedis], sid: str) -> None:
    assert await _verify_session_cookie(f"{SESSION_COOKIE_NAME}={sid}".encode()) == "u-gated"


@pytest.mark.asyncio
@pytest.mark.parametrize("send", [_rest_request, _mcp_request])
async def test_the_database_reads_of_a_request_are_todays(
    monkeypatch, send: Callable[..., Any]
) -> None:
    store = recording_store(monkeypatch, RENEWAL_TTL)
    sid = store[0].create_session(GATED, amr="pwd")

    # Policy off: nothing is opened and nothing is read.
    set_policy(monkeypatch, "off")
    off_db = patch_state(monkeypatch, state(has_password=False))
    await send(store, sid)
    assert (off_db.opened, off_db.closed) == (0, 0)
    assert sign_in_policy.load_account_state.await_count == 0  # type: ignore[attr-defined]

    # Policy on: one session, one read, closed again.
    set_policy(monkeypatch, "all")
    on_db = patch_state(monkeypatch, state(has_password=False))
    await send(store, sid)
    assert (on_db.opened, on_db.closed) == (1, 1)
    assert sign_in_policy.load_account_state.await_count == 1  # type: ignore[attr-defined]


# --- the log lines ---------------------------------------------------------------------------

# case -> (level, message prefix) of the reader's own logger, at INFO and above.
MIDDLEWARE_LINES: dict[str, list[tuple[str, str]]] = {
    "anonymous": [],
    "unknown": [("WARNING", "Invalid session: no-such-")],
    "signed_in": [],
    "admitted": [],
    "enrol": [],
    "reauth": [],
    "unavailable": [],
}
MCP_LINES: dict[str, list[tuple[str, str]]] = {
    "anonymous": [],
    "unknown": [],
    "signed_in": [],
    "admitted": [],
    "enrol": [("INFO", "Session held by the sign-in policy (enrol)")],
    "reauth": [("INFO", "Session held by the sign-in policy (reauth)")],
    "unavailable": [("INFO", "Session held by the sign-in policy (unavailable)")],
}
# case -> (event, level) of ``GET /api/v1/agents``, which needs a user.
ROUTE_EVENTS: dict[str, list[tuple[str, str]]] = {
    "anonymous": [("unauthorized_access_attempt", "warning"), ("http_exception", "warning")],
    # 400: no workspace is selected.
    "signed_in": [("http_exception", "warning")],
    "enrol": [("mfa_gate_refused", "info")],
    "reauth": [("mfa_gate_refused", "info")],
    "unavailable": [("sign_in_policy_read_failed", "error"), ("exception_occurred", "error")],
}


def _lines(caplog, logger_name: str) -> list[tuple[str, str]]:
    return [
        (r.levelname, r.getMessage())
        for r in caplog.records
        if r.name == logger_name and r.levelno >= logging.INFO
    ]


def _matches(found: list[tuple[str, str]], expected: list[tuple[str, str]]) -> bool:
    return len(found) == len(expected) and all(
        level == want and message.startswith(prefix)
        for (level, message), (want, prefix) in zip(found, expected, strict=True)
    )


@pytest.mark.asyncio
@pytest.mark.parametrize("case", list(COMMANDS))
async def test_the_log_lines_of_a_request_are_todays(monkeypatch, caplog, case):
    caplog.set_level(logging.INFO, logger="api.middleware.session")
    caplog.set_level(logging.INFO, logger="mcp_server.auth")
    _rest_commands(monkeypatch, case)
    found = _lines(caplog, "api.middleware.session")
    assert _matches(found, MIDDLEWARE_LINES[case]), found
    caplog.clear()
    await _mcp_commands(monkeypatch, case)
    found = _lines(caplog, "mcp_server.auth")
    assert _matches(found, MCP_LINES[case]), found


@pytest.mark.parametrize("case", CASES)
def test_the_events_of_a_route_that_needs_a_user_are_todays(monkeypatch, stack, case):  # noqa: F811
    client, sessions = stack
    _set_case(monkeypatch, case)
    # The plan of the request limits is a database read; an admitted request
    # writes no line for them.
    monkeypatch.setattr(
        request_limits,
        "session_allowance",
        AsyncMock(return_value=request_limits.RequestAllowance()),
    )
    monkeypatch.setattr(request_limits, "increment_counter", AsyncMock(return_value=1))
    if case != "anonymous":
        client.cookies.set(SESSION_COOKIE_NAME, sessions.create_session(GATED, amr="pwd"))
    with structlog.testing.capture_logs() as logs:
        client.get("/api/v1/agents")
    assert [(e["event"], e["log_level"]) for e in logs] == ROUTE_EVENTS[case]


# --- the access decision is not reached ------------------------------------------------


@pytest.mark.asyncio
async def test_no_access_row_is_read(monkeypatch, stack):  # noqa: F811
    entered = no_access_read(monkeypatch)
    for case in CASES:
        assert _rest_answers(monkeypatch, *stack, case) == REST_ANSWERS[case]
        assert _mcp_answer(monkeypatch, *stack, case) == MCP_ANSWERS[case]
    for case in COMMANDS:
        _rest_commands(monkeypatch, case)
        await _mcp_commands(monkeypatch, case)
    assert entered == []


@pytest.mark.asyncio
async def test_a_session_request_does_not_ask_the_decision(monkeypatch, stack):  # noqa: F811
    """The settings admit every session: the decision itself is not asked.

    Every decision would be refused here. The accepted invitation is left out:
    it is a request of its own kind (the read it does not do is covered above).
    """
    recorder = use_access(monkeypatch)
    for case in CASES:
        requests = [name for name in REQUESTS if (case, name) != ("signed_in", ACCEPT)]
        answers = _rest_answers(monkeypatch, *stack, case, requests)
        assert answers == {name: REST_ANSWERS[case][name] for name in requests}
        assert _mcp_answer(monkeypatch, *stack, case) == MCP_ANSWERS[case]
    for case in COMMANDS:
        _rest_commands(monkeypatch, case)
        await _mcp_commands(monkeypatch, case)
    assert recorder.calls == []
