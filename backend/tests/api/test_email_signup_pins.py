"""Today's answers of the e-mail sign-up routes with no host profile (#3391).

Literals captured before sign-up followed the host profile of its request: the
request route's counters and task, the answers, cookies, sign-in rows, logs and
Redis commands of a completion, the preview, and that the access rows of
``account_host_profiles`` are never read. The statements are pinned in
``tests/integration/test_email_signup_statement_pins_db.py``.
"""

from __future__ import annotations

import json
from datetime import UTC, datetime
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock, MagicMock

import pytest
from fastapi import BackgroundTasks

from api.routes import email_signup as routes
from auth.roles import Role
from auth.session import SESSION_COOKIE_NAME
from config.settings import get_settings
from services import sign_in_records
from services.email_service import redact_recipient
from services.email_signup_service import CreatedEmailAccount, process_signup_request
from tests.auth._host_profiles import no_access_read, recording_store
from tests.auth._mfa_policy import set_policy
from utils.exceptions import (
    MemoryCloudException,
    PasswordLinkInvalidError,
    SignupAccountExistsError,
    SignupNotAllowedError,
    ValidationError,
)

NOW = datetime(2026, 1, 1, 12, 5, tzinfo=UTC).timestamp()

ACCOUNT = CreatedEmailAccount(
    user_id="email:abc",
    email="a@example.test",
    name="A",
    role=Role.USER,
    admission="open_registration",
)


class Log:
    """Stands in for a module's logger: ``(level, event, fields)`` per call."""

    def __init__(self) -> None:
        self.calls: list[tuple[str, str, dict[str, Any]]] = []

    def __getattr__(self, level: str) -> Any:
        def _call(event: str, **fields: Any) -> None:
            self.calls.append((level, event, fields))

        return _call


def _request() -> Any:
    return SimpleNamespace(
        client=SimpleNamespace(host="192.0.2.10"), headers={"user-agent": "pytest"}
    )


@pytest.fixture(autouse=True)
def frontend(monkeypatch) -> None:
    settings = get_settings()
    monkeypatch.setattr(settings, "enable_email_signup", True)
    monkeypatch.setattr(settings, "frontend_url", "https://app.example.org")
    monkeypatch.setenv("FRONTEND_URL", "https://app.example.org")
    monkeypatch.setattr(sign_in_records, "_now", lambda: NOW)
    set_policy(monkeypatch, "off")


@pytest.fixture
def counted(monkeypatch) -> list[tuple[str, int | None]]:
    calls: list[tuple[str, int | None]] = []

    async def _incr(key: str, ttl: int | None = None) -> int:
        calls.append((key, ttl))
        return 1

    monkeypatch.setattr(routes, "increment_counter", _incr)
    return calls


@pytest.fixture
def log(monkeypatch) -> Log:
    recorder = Log()
    monkeypatch.setattr(routes, "logger", recorder)
    return recorder


@pytest.fixture
def signup(monkeypatch, counted) -> SimpleNamespace:
    """The service, the workspace step and the first-browser note, mocked."""
    service = MagicMock()
    service.complete = AsyncMock(return_value=ACCOUNT)
    service.preview = AsyncMock(return_value=("a@example.test", datetime(2026, 1, 1)))
    monkeypatch.setattr(routes, "EmailSignupService", MagicMock(return_value=service))
    workspace = AsyncMock()
    monkeypatch.setattr(routes, "ensure_first_workspace", workspace)
    monkeypatch.setattr(routes, "note_browser_sign_in", AsyncMock())
    return SimpleNamespace(service=service, workspace=workspace)


async def _ask() -> tuple[Any, list[tuple[Any, dict[str, Any]]]]:
    tasks = BackgroundTasks()
    answer = await routes.request_email_signup(
        routes.EmailSignupRequestBody(email="A@Example.test", locale="ja", timezone="Asia/Tokyo"),
        _request(),
        tasks,
    )
    return answer, [(task.func, dict(task.kwargs)) for task in tasks.tasks]


async def _complete() -> Any:
    return await routes.complete_email_signup(
        routes.EmailSignupCompleteBody(token="t", new_password="pw"), _request(), db=MagicMock()
    )


async def _preview() -> Any:
    return await routes.preview_email_signup(
        routes.EmailSignupTokenBody(token="t"), _request(), db=MagicMock()
    )


def _install_store(monkeypatch) -> Any:
    manager, recorder = recording_store(monkeypatch, 3600)
    monkeypatch.setattr(routes.auth_module, "_session_manager", manager)
    return recorder


def _session_id(response: Any) -> str:
    cookie = response.headers["set-cookie"]
    name, value = cookie.split(";", 1)[0].split("=", 1)
    assert name == SESSION_COOKIE_NAME
    return value


@pytest.mark.asyncio
async def test_the_request_counts_then_schedules(counted, log, sign_in_sink) -> None:
    answer, tasks = await _ask()
    assert answer.model_dump() == {
        "status": "accepted",
        "message": "If this address can be used to sign up, we sent a link to it.",
    }
    assert counted == [
        ("email_signup_ip:192.0.2.10", 900),
        (f"email_signup_email:{redact_recipient('a@example.test')}", 900),
    ]
    assert tasks == [
        (
            process_signup_request,
            {
                "email": "a@example.test",
                "beta_invite_token_hash": None,
                "locale": "ja",
                "timezone": "Asia/Tokyo",
            },
        )
    ]
    assert log.calls == []
    assert sign_in_sink.rows == []


@pytest.mark.asyncio
async def test_the_preview_answer(signup, log) -> None:
    answer = await _preview()
    assert answer.model_dump(mode="json") == {
        "email": "a@example.test",
        "expires_at": "2026-01-01T00:00:00Z",
    }
    signup.service.preview = AsyncMock(side_effect=PasswordLinkInvalidError())
    with pytest.raises(PasswordLinkInvalidError) as info:
        await _preview()
    assert (info.value.status_code, info.value.error_code, info.value.message) == (
        400,
        "AUTH-301",
        "This link is invalid or has expired",
    )
    assert log.calls == []


CREATED = {"redirect_url": "https://app.example.org/workspace/dashboard"}
SUCCEEDED = [("sign_in_succeeded", "email:abc", {"method": "email_signup"})]
SESSION_FAILED = [
    (
        "error",
        "email_signup_session_failed",
        {"user_id": "email:abc", "error_type": "RuntimeError"},
    )
]


def _failed(reason: str) -> list[tuple[str, str, dict[str, Any]]]:
    metadata = {
        "method": "email_signup",
        "reason": reason,
        "count": 1,
        "window_start": "2026-01-01T12:00:00Z",
        "last_at": "2026-01-01T12:05:00Z",
    }
    return [("sign_in_failed", "anonymous", metadata)]


COMPLETION_ANSWERS = [
    pytest.param(None, None, (200, None, CREATED), SUCCEEDED, 1, [], id="created"),
    pytest.param(
        PasswordLinkInvalidError(),
        None,
        (400, "AUTH-301", "This link is invalid or has expired"),
        _failed("invalid_link"),
        0,
        [],
        id="invalid-link",
    ),
    pytest.param(
        SignupNotAllowedError(),
        None,
        (
            403,
            "AUTH-308",
            "Sign-up is not available for this address any more; ask for a new invitation",
        ),
        _failed("signup_refused"),
        0,
        [],
        id="signup-refused",
    ),
    pytest.param(
        SignupAccountExistsError(),
        None,
        (
            409,
            "AUTH-309",
            "An account with this email address already exists; sign in instead",
        ),
        _failed("email_in_use"),
        0,
        [],
        id="email-in-use",
    ),
    pytest.param(
        ValidationError("Too short", field="new_password"),
        None,
        (422, "VAL-001", "Too short"),
        _failed("invalid_request"),
        0,
        [],
        id="invalid-request",
    ),
    pytest.param(
        None,
        RuntimeError("store down"),
        (
            503,
            "HTTP-503",
            "Your account was created. Sign in with your email address and password.",
        ),
        [],
        1,
        SESSION_FAILED,
        id="no-session",
    ),
]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("service_error", "session_error", "answer", "rows", "workspaces", "logs"), COMPLETION_ANSWERS
)
async def test_the_completion_answers(
    signup,
    log,
    sign_in_sink,
    monkeypatch,
    service_error,
    session_error,
    answer,
    rows,
    workspaces,
    logs,
) -> None:
    _install_store(monkeypatch)
    if service_error is not None:
        signup.service.complete = AsyncMock(side_effect=service_error)
    session = AsyncMock(return_value="sess-1", side_effect=session_error)
    monkeypatch.setattr(routes.auth_module, "_create_password_session", session)
    try:
        response = await _complete()
    except MemoryCloudException as exc:
        got = (exc.status_code, exc.error_code, exc.message)
    else:
        got = (response.status_code, None, json.loads(response.body))
        assert _session_id(response) == "sess-1"
    assert got == answer
    assert [(r.action, r.user_id, r.user_metadata) for r in sign_in_sink.rows] == rows
    assert signup.workspace.await_count == workspaces
    assert log.calls == logs


COMPLETION_COMMANDS = [
    ("setex", "session:<sid>"),
    ("sadd", "user_sessions:email:abc"),
    ("expire", "user_sessions:email:abc"),
]


@pytest.mark.asyncio
async def test_the_completion_writes_these_redis_commands(signup, monkeypatch) -> None:
    recorder = _install_store(monkeypatch)
    response = await _complete()
    sid = _session_id(response)
    commands = [(name, key.replace(sid, "<sid>")) for name, key in recorder.commands]
    assert commands == COMPLETION_COMMANDS, commands


@pytest.mark.asyncio
async def test_the_access_read_is_never_entered(signup, monkeypatch) -> None:
    _install_store(monkeypatch)
    entered = no_access_read(monkeypatch)
    answer, tasks = await _ask()
    assert (answer.status, len(tasks)) == ("accepted", 1)
    assert (await _preview()).email == "a@example.test"
    assert (await _complete()).status_code == 200
    assert entered == []
