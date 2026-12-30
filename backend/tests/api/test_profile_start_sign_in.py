"""A password sign-in that may start the host profile (#3401).

Where the session would be opened the two routes answer a start ticket: no
session, no sweep, no sign-in record. What proves the identity (the attempt,
the code, the pending step) is used as in any sign-in. The harness is the one of
``test_profile_password_sign_in.py``.
"""

from __future__ import annotations

import ast
import json
from dataclasses import replace
from pathlib import Path
from typing import Any
from unittest.mock import AsyncMock, MagicMock

import fakeredis.aioredis
import pytest
from structlog.testing import capture_logs

from api.main import app, memory_cloud_exception_handler
from api.routes import auth as auth_routes
from auth.session import SESSION_COOKIE_NAME
from auth.sign_in_policy import SignInPlan
from services import profile_start
from services.security_notification_service import SecurityEvent
from tests.api._profile_requests import SECOND_HOST, profile_request
from tests.api.test_profile_password_sign_in import (  # noqa: F401
    BUDGET,
    RECOVERY_CODE,
    REFUSED,
    TOTP_CODE,
    VERSION,
    World,
    _code,
    _step_state,
    second_step,
    world,
)
from tests.auth._host_profiles import SECOND, THIRD, use_access, use_profiles
from utils.exceptions import (
    AuthenticationError,
    HostProfileAccessRefusedError,
    HostProfileAccessUnavailableError,
    InvalidCredentialsError,
    SignupSessionUnavailableError,
)
from utils.hashing import sha256_hex

STEP = b'{"success":true,"mfa_required":false,"profile_start_required":true}'
TICKET_COOKIE = "kagura_profile_start"
ACCOUNT_ROW = 1  # users.id of the account of the harness
UNAVAILABLE_TEXT = "Sign-in is temporarily unavailable. Please try again."
CODES = pytest.mark.parametrize(
    ("code", "method"),
    [(TOTP_CODE, "password_totp"), (RECOVERY_CODE, "password_recovery_code")],
)


@pytest.fixture
def tickets(monkeypatch, world) -> Any:  # noqa: F811
    """The asyncio client the tickets are kept in; the profile may be started."""
    use_profiles(monkeypatch, replace(SECOND, self_start=True), THIRD)
    world.user.provider_auto_link_blocked_at = None
    redis = fakeredis.aioredis.FakeRedis(decode_responses=True)
    monkeypatch.setattr(profile_start, "get_redis_client", lambda: redis)
    return redis


def _cookies(response: Any) -> dict[str, str]:
    """Name -> the rest of the header, per cookie the answer sets."""
    return dict(header.split("=", 1) for header in response.headers.getlist("set-cookie"))


async def _assert_a_ticket(response: Any, tickets: Any, *, amr: str, method: str) -> None:
    """The step answer, its cookie, and the one record behind it."""
    assert response.status_code == 200
    assert response.body == STEP
    assert response.headers["content-type"] == "application/json"
    cookies = _cookies(response)
    assert set(cookies) == {TICKET_COOKIE}
    value, *attributes = cookies[TICKET_COOKIE].split("; ")
    assert sorted(attributes) == [
        "HttpOnly",
        "Max-Age=600",
        "Path=/api/v1/auth/profile-start",
        "SameSite=lax",
    ]
    key = f"profile_start:{sha256_hex(value)}"
    assert await tickets.keys("*") == [key]
    record = json.loads(await tickets.get(key))
    assert (record["user_id"], record["amr"], record["method"], record["host_profile"]) == (
        "u-1",
        amr,
        method,
        "second",
    )


def _start_lines(lines: list[Any]) -> list[Any]:
    """The lines of the start path, whole: they name the account by its row id only."""
    return [line for line in lines if line["event"].startswith("profile_start_")]


def _line(event: str, level: str, **more: Any) -> dict[str, Any]:
    return {"event": event, "log_level": level, "account_id": ACCOUNT_ROW, **more}


def _assert_no_sign_in(world: World) -> None:  # noqa: F811
    assert world.sessions() == set()
    assert not list(world.redis.scan_iter("user_sessions:*"))
    assert world.records() == []
    world.sweep.assert_not_called()
    assert world.user.last_login_at is None
    world.workspace.assert_not_awaited()
    auth_routes.note_browser_sign_in.assert_not_awaited()  # type: ignore[attr-defined]


# --- the password step ----------------------------------------------------------------------


@pytest.mark.asyncio
async def test_start_at_the_password_step_answers_a_ticket(monkeypatch, world, tickets) -> None:  # noqa: F811
    world.redis.setex(BUDGET, 900, 3)
    access = use_access(monkeypatch, default="start")

    with capture_logs() as lines:
        response = await world.login()

    await _assert_a_ticket(response, tickets, amr="pwd", method="password")
    assert _start_lines(lines) == [_line("profile_start_ticket_issued", "info")]
    _assert_no_sign_in(world)
    # The budget is cleared and nothing else is stored; no grant was asked for.
    assert world.keys() == set()
    assert access.calls == [("u-1", "second")]
    assert world.verify_password.call_count == 1


@pytest.mark.asyncio
async def test_a_passkey_only_plan_is_refused_for_start_too(monkeypatch, world, tickets) -> None:  # noqa: F811
    use_access(monkeypatch, default="start")
    world.plan = SignInPlan(["passkey"])

    with pytest.raises(HostProfileAccessRefusedError) as refused:
        await world.login()

    assert _code(refused.value) == REFUSED
    assert world.records() == [("sign_in_failed", "password", "profile_not_allowed", True)]
    assert world.keys() == set()
    assert await tickets.keys("*") == []


# --- the second step ------------------------------------------------------------------------


@pytest.mark.asyncio
@CODES
async def test_start_with_a_second_step(monkeypatch, second_step, tickets, code, method) -> None:  # noqa: F811
    world = second_step  # noqa: F811
    use_access(monkeypatch, default="allow")
    allowed = await world.login(accepted_terms=VERSION)
    named = allowed.mfa_session_token
    as_allowed = {key.replace(named, "<token>") for key in world.keys()}
    world.redis.flushall()
    access = use_access(monkeypatch, default="start")
    world.redis.setex(BUDGET, 900, 2)

    step = await world.login(accepted_terms=VERSION)

    token = step.mfa_session_token
    assert step.model_dump(exclude={"mfa_session_token"}) == allowed.model_dump(
        exclude={"mfa_session_token"}
    )
    assert {key.replace(token, "<token>") for key in world.keys()} == as_allowed | {BUDGET}
    assert await tickets.keys("*") == []

    with capture_logs() as lines:
        response = await world.verify(token, code=code)

    await _assert_a_ticket(response, tickets, amr="pwd+mfa", method=method)
    assert _start_lines(lines) == [_line("profile_start_ticket_issued", "info")]
    _assert_no_sign_in(world)
    notice = auth_routes.spawn_security_notification
    # The step is spent, as in a sign-in: only its profile is left to expire.
    left = world.keys() - {f"mfa_pending_profile:{token}"}
    if code == TOTP_CODE:
        (replay,) = left
        assert replay.startswith("mfa_totp_used:u-1:")
        world.settle.assert_not_awaited()
        notice.assert_not_called()  # type: ignore[attr-defined]
    else:
        assert left == set()
        world.settle.assert_awaited_once()
        audit = world.settle.await_args.kwargs["audit"]
        assert audit.action == SecurityEvent.RECOVERY_CODE_USED.value
        notice.assert_called_once()  # type: ignore[attr-defined]
    assert access.calls == [("u-1", "second")] * 2


@pytest.mark.asyncio
async def test_start_with_a_recovery_code_that_cannot_be_settled(
    monkeypatch,
    second_step,  # noqa: F811
    tickets,
) -> None:
    world = second_step  # noqa: F811
    use_access(monkeypatch, default="start")
    world.settle.side_effect = [False, True]
    token = (await world.login()).mfa_session_token

    with pytest.raises(AuthenticationError) as failed:
        await world.verify(token, code=RECOVERY_CODE)

    assert failed.value.message == "Recovery code expired or replaced. Please sign in again."
    assert world.settle.await_count == 2
    assert world.settle.await_args.kwargs == {"audit": None}
    _assert_no_sign_in(world)
    # The record exists until it expires, under a value no answer carried.
    assert len(await tickets.keys("profile_start:*")) == 1


@pytest.mark.asyncio
@CODES
@pytest.mark.parametrize("outcome", ["refuse", "unavailable"])
async def test_a_refusal_at_the_second_step_of_a_start_consumes_nothing(
    monkeypatch,
    second_step,  # noqa: F811
    tickets,
    code,
    method,
    outcome,
) -> None:
    world = second_step  # noqa: F811
    world.redis.setex(BUDGET, 900, 2)
    access = use_access(monkeypatch, {("u-1", "second"): ["start", outcome]})
    token = (await world.login(accepted_terms=VERSION)).mfa_session_token
    before = _step_state(world, token)
    assert None not in before.values()
    world.log.clear()

    with pytest.raises((HostProfileAccessRefusedError, HostProfileAccessUnavailableError)):
        await world.verify(token, code=code)

    assert world.records() == (
        [("sign_in_failed", method, "profile_not_allowed", True)] if outcome == "refuse" else []
    )
    assert access.count("u-1", "second") == 2
    assert _step_state(world, token) == before
    assert not list(world.redis.scan_iter("mfa_totp_used:*"))
    world.verify_totp.assert_not_called()
    world.claim.assert_not_awaited()
    assert "database" not in world.log  # the account was not read
    assert world.sessions() == set()
    assert await tickets.keys("*") == []

    # The same token and code go on once the account may start the profile.
    use_access(monkeypatch, default="start")
    response = await world.verify(token, code=code)

    await _assert_a_ticket(response, tickets, amr="pwd+mfa", method=method)


@pytest.mark.asyncio
async def test_the_outcome_of_the_second_step_decides(monkeypatch, second_step, tickets) -> None:  # noqa: F811
    world = second_step  # noqa: F811
    use_access(monkeypatch, {("u-1", "second"): ["allow", "start"]})
    response = await world.verify((await world.login()).mfa_session_token)
    await _assert_a_ticket(response, tickets, amr="pwd+mfa", method="password_totp")
    _assert_no_sign_in(world)
    await tickets.flushall()
    world.redis.flushall()

    monkeypatch.setattr(auth_routes, "_prepare_profile_workspace", AsyncMock())
    use_access(monkeypatch, {("u-1", "second"): ["start", "allow", "allow"]})
    response = await world.verify((await world.login()).mfa_session_token)

    assert set(_cookies(response)) == {SESSION_COOKIE_NAME}
    assert json.loads(response.body)["redirect_url"] == "https://second.example.org/"
    assert len(world.sessions()) == 1
    assert world.records() == [("sign_in_succeeded", "password_totp", None, True)]
    assert await tickets.keys("*") == []


# --- both steps -----------------------------------------------------------------------------


async def _reach(world: World, step: str) -> Any:  # noqa: F811
    """The request that would answer the ticket, not awaited."""
    if step == "password":
        return world.login()
    return world.verify((await world.login()).mfa_session_token, code=RECOVERY_CODE)


STEPS = pytest.mark.parametrize(
    ("step", "method"), [("password", "password"), ("code", "password_recovery_code")]
)


@pytest.fixture
def at_step(request, world) -> Any:  # noqa: F811
    """The world with a second step for the step ``code``, without one otherwise."""

    def _at(step: str) -> World:
        return request.getfixturevalue("second_step") if step == "code" else world

    return _at


@pytest.mark.asyncio
@STEPS
async def test_start_after_the_password_changed(monkeypatch, at_step, tickets, step, method):
    world = at_step(step)  # noqa: F811
    use_access(monkeypatch, default="start")
    request = await _reach(world, step)
    monkeypatch.setattr(auth_routes, "password_unchanged", AsyncMock(return_value=False))

    with capture_logs() as lines, pytest.raises(InvalidCredentialsError) as refused:
        await request

    assert _start_lines(lines) == [_line("profile_start_superseded", "warning")]

    assert _code(refused.value) == ("AUTH-002", 401)
    assert world.records() == [("sign_in_failed", method, "password_changed", True)]
    assert world.sessions() == set()
    assert await tickets.keys("*") == []
    if step == "code":
        world.settle.assert_awaited_once()
        assert world.settle.await_args.kwargs == {"audit": None}


async def _assert_unavailable(error: Exception) -> None:
    assert isinstance(error, SignupSessionUnavailableError)
    assert (error.error_code, error.status_code) == ("HTTP-503", 503)
    answer = await memory_cloud_exception_handler(profile_request(SECOND_HOST), error)
    assert json.loads(answer.body) == {
        "error": "HTTP-503",
        "message": UNAVAILABLE_TEXT,
        "details": {},
    }


@pytest.mark.asyncio
@STEPS
async def test_start_when_the_password_cannot_be_re_read(
    monkeypatch, at_step, tickets, step, method
) -> None:
    world = at_step(step)  # noqa: F811
    use_access(monkeypatch, default="start")
    world.redis.setex(BUDGET, 900, 3)
    request = await _reach(world, step)
    monkeypatch.setattr(
        auth_routes, "password_unchanged", AsyncMock(side_effect=RuntimeError("database down"))
    )

    with capture_logs() as lines, pytest.raises(SignupSessionUnavailableError) as failed:
        await request

    await _assert_unavailable(failed.value)
    assert _start_lines(lines) == [
        _line("profile_start_recheck_failed", "error", error_type="RuntimeError")
    ]
    assert await tickets.keys("*") == []
    _assert_no_sign_in(world)
    # Not cleared; the second step reserved its attempt.
    assert world.redis.get(BUDGET) == ("3" if step == "password" else "4")


@pytest.mark.asyncio
@STEPS
async def test_start_when_the_ticket_cannot_be_stored(
    monkeypatch, at_step, tickets, step, method
) -> None:
    world = at_step(step)  # noqa: F811
    use_access(monkeypatch, default="start")
    world.redis.setex(BUDGET, 900, 3)
    request = await _reach(world, step)
    down = MagicMock(set=AsyncMock(side_effect=ConnectionError("down")))
    monkeypatch.setattr(profile_start, "get_redis_client", lambda: down)

    with capture_logs() as lines, pytest.raises(SignupSessionUnavailableError) as failed:
        await request

    await _assert_unavailable(failed.value)
    assert _start_lines(lines) == [
        _line("profile_start_ticket_failed", "error", error_type="ConnectionError")
    ]
    down.set.assert_awaited_once()
    _assert_no_sign_in(world)
    assert world.redis.get(BUDGET) == ("3" if step == "password" else "4")
    if step == "code":
        assert world.settle.await_args.kwargs == {"audit": None}


@pytest.mark.asyncio
@STEPS
async def test_allow_issues_no_ticket(monkeypatch, at_step, tickets, step, method) -> None:
    world = at_step(step)  # noqa: F811
    monkeypatch.setattr(auth_routes, "_prepare_profile_workspace", AsyncMock())
    use_access(monkeypatch, default="allow")

    response = await (await _reach(world, step))

    assert set(_cookies(response)) == {SESSION_COOKIE_NAME}
    assert await tickets.keys("*") == []


# --- the shape of the answer ----------------------------------------------------------------


def test_the_start_path_raises_no_raw_exception() -> None:
    tree = ast.parse(Path(auth_routes.__file__).read_text(encoding="utf-8"))
    (function,) = (
        node
        for node in ast.walk(tree)
        if isinstance(node, ast.AsyncFunctionDef) and node.name == "_answer_profile_start"
    )
    raised = [
        node.exc.func.id
        for node in ast.walk(function)
        if isinstance(node, ast.Raise)
        and isinstance(node.exc, ast.Call)
        and isinstance(node.exc.func, ast.Name)
    ]
    assert sorted(raised) == [
        "InvalidCredentialsError",
        "SignupSessionUnavailableError",
        "SignupSessionUnavailableError",
    ]


def test_the_step_answer_is_no_response_model() -> None:
    schemas = app.openapi()["components"]["schemas"]
    assert "profile_start_required" not in json.dumps(schemas)
    assert list(auth_routes.PasswordLoginResponse.model_fields) == [
        "success",
        "mfa_required",
        "mfa_session_token",
        "redirect_url",
    ]
