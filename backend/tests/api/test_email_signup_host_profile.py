"""The e-mail sign-up routes on an additional host profile (#3391).

No profile can be enabled by a deployment of this release: the profiles are
injected (``tests/auth/_host_profiles.py``). The statements and the rows are
in ``tests/integration/test_email_signup_host_profile_db.py``.
"""

from __future__ import annotations

from dataclasses import replace
from typing import Any
from unittest.mock import AsyncMock

import pytest
from fastapi import BackgroundTasks, Request

from api.routes import email_signup as routes
from config.settings import get_settings
from services.email_service import redact_recipient
from services.email_signup_service import process_signup_request
from tests.auth._host_profiles import LISTED, SECOND, http_scope, use_access, use_profiles
from utils.exceptions import HostProfileAccessRefusedError

OFFERS_SIGN_UP = replace(SECOND, self_signup=True)
DEFAULT_HOST = b"app.example.org"
SECOND_HOST = b"second.example.org"
ACCEPTED = {
    "status": "accepted",
    "message": "If this address can be used to sign up, we sent a link to it.",
}
FOUR_KEYWORDS = {
    "email": "a@example.test",
    "beta_invite_token_hash": None,
    "locale": "ja",
    "timezone": "Asia/Tokyo",
}


def _request(host: bytes) -> Request:
    scope = http_scope(host)
    scope["client"] = ("192.0.2.10", 5000)
    scope["method"] = "POST"
    return Request(scope)


@pytest.fixture(autouse=True)
def turnstile(monkeypatch) -> AsyncMock:
    monkeypatch.setattr(get_settings(), "enable_email_signup", True)
    fake = AsyncMock()
    monkeypatch.setattr(routes, "require_turnstile", fake)
    return fake


@pytest.fixture
def log(monkeypatch) -> list[tuple[Any, ...]]:
    """The counters, in order; ``use_access`` appends its decisions to it."""
    entries: list[tuple[Any, ...]] = []

    async def _incr(key: str, ttl: int | None = None) -> int:
        entries.append(("count", key))
        return 1

    monkeypatch.setattr(routes, "increment_counter", _incr)
    return entries


def _counters(email: str = "a@example.test") -> list[tuple[str, str]]:
    return [
        ("count", "email_signup_ip:192.0.2.10"),
        ("count", f"email_signup_email:{redact_recipient(email)}"),
    ]


async def _ask(host: bytes, tasks: BackgroundTasks, email: str = "a@example.test") -> Any:
    return await routes.request_email_signup(
        routes.EmailSignupRequestBody(email=email, locale="ja", timezone="Asia/Tokyo"),
        _request(host),
        tasks,
    )


def _scheduled(tasks: BackgroundTasks) -> list[tuple[Any, dict[str, Any]]]:
    return [(task.func, dict(task.kwargs)) for task in tasks.tasks]


# --- the request -------------------------------------------------------------------


@pytest.mark.asyncio
async def test_a_profile_that_offers_sign_up_schedules_the_task_with_it(monkeypatch, log) -> None:
    use_profiles(monkeypatch, OFFERS_SIGN_UP)
    tasks = BackgroundTasks()
    answer = await _ask(SECOND_HOST, tasks)
    assert answer.model_dump() == ACCEPTED
    assert log == _counters()
    assert _scheduled(tasks) == [
        (process_signup_request, {**FOUR_KEYWORDS, "host_profile": "second"})
    ]


@pytest.mark.asyncio
@pytest.mark.parametrize("email", ["a@example.test", "known@example.test"])
async def test_a_profile_without_sign_up_is_refused_before_anything_is_counted(
    monkeypatch, log, turnstile, sign_in_sink, email
) -> None:
    """The same for every address: no lookup, no counter, no mail."""
    use_profiles(monkeypatch, SECOND)
    service = AsyncMock()
    monkeypatch.setattr(routes, "EmailSignupService", service)
    tasks = BackgroundTasks()
    with pytest.raises(HostProfileAccessRefusedError) as info:
        await _ask(SECOND_HOST, tasks, email)
    assert (info.value.status_code, info.value.error_code, info.value.message) == (
        403,
        "AUTH-315",
        "This sign-in is not available here.",
    )
    assert log == []
    turnstile.assert_not_awaited()
    assert _scheduled(tasks) == []
    assert service.mock_calls == []
    assert sign_in_sink.rows == []


@pytest.mark.asyncio
async def test_a_listed_profile_is_refused_the_same_way(
    monkeypatch, log, turnstile, sign_in_sink
) -> None:
    """A request resolves to an enabled profile only, so the id is handed in."""
    use_profiles(monkeypatch, replace(LISTED, self_signup=True))
    monkeypatch.setattr(routes, "request_profile_id", lambda _request: "listed")
    tasks = BackgroundTasks()
    with pytest.raises(HostProfileAccessRefusedError):
        await _ask(b"listed.example.org", tasks)
    assert log == []
    turnstile.assert_not_awaited()
    assert _scheduled(tasks) == []
    assert sign_in_sink.rows == []


@pytest.mark.asyncio
@pytest.mark.parametrize("profiles", [(OFFERS_SIGN_UP,), (SECOND,), (LISTED,)])
async def test_the_default_profile_keeps_its_task_while_a_profile_is_configured(
    monkeypatch, log, profiles
) -> None:
    use_profiles(monkeypatch, *profiles)
    tasks = BackgroundTasks()
    answer = await _ask(DEFAULT_HOST, tasks)
    assert answer.model_dump() == ACCEPTED
    assert log == _counters()
    assert _scheduled(tasks) == [(process_signup_request, FOUR_KEYWORDS)]


@pytest.mark.asyncio
async def test_the_decision_is_asked_once_for_a_new_account(monkeypatch, log) -> None:
    use_profiles(monkeypatch, OFFERS_SIGN_UP)
    recorder = use_access(monkeypatch, {(None, "second"): "allow"}, log=log)
    await _ask(SECOND_HOST, BackgroundTasks())
    assert recorder.calls == [(None, "second")]
    assert log == [("access", None, "second"), *_counters()]
