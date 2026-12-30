"""A completed e-mail sign-up on a host profile prepares its workspace (#3400).

The route and its replaced parts are those of
``test_email_signup_host_profile.py``. The rows are in
``tests/integration/test_profile_workspace_sign_in_db.py``.
"""
# ruff: noqa: F811 - the fixtures are imported

from __future__ import annotations

import json
from typing import Any
from unittest.mock import AsyncMock, MagicMock

import pytest

from api.routes import auth as auth_routes
from auth.session import SESSION_COOKIE_NAME
from services.profile_workspace import ProfileWorkspaceResult, ProfileWorkspaceStatus
from tests.api.test_email_signup_host_profile import (  # noqa: F401
    DEFAULT_HOST,
    OFFERS_SIGN_UP,
    SECOND_HOST,
    _complete,
    _request,
    log,
    signup,
    turnstile,
)
from tests.auth._host_profiles import use_profiles
from utils.exceptions import (
    HostProfileAccessRefusedError,
    HostProfileAccessUnavailableError,
    PasswordLinkInvalidError,
    SignupSessionUnavailableError,
)

REAL = auth_routes._prepare_profile_workspace


@pytest.fixture(autouse=True)
def offered(monkeypatch) -> None:
    use_profiles(monkeypatch, OFFERS_SIGN_UP)


@pytest.fixture
def allocate(monkeypatch, signup) -> AsyncMock:
    """The real helper over a replaced allocation and database session."""

    async def get_db():
        yield MagicMock()

    monkeypatch.setattr(auth_routes, "get_db", get_db)
    monkeypatch.setattr(auth_routes, "_prepare_profile_workspace", REAL)
    allocation = AsyncMock(return_value=ProfileWorkspaceResult(ProfileWorkspaceStatus.BUSY))
    monkeypatch.setattr("services.profile_workspace.ensure_profile_workspace", allocation)
    return allocation


@pytest.mark.asyncio
async def test_a_sign_up_on_a_profile_prepares_its_workspace(monkeypatch, signup) -> None:
    order: list[str] = []
    cookie = auth_routes._set_session_cookie

    async def _session(**_account: Any) -> str:
        order.append("session")
        return "sess-1"

    async def _workspace(*_args: Any, **_kwargs: Any) -> None:
        order.append("workspace")

    def _cookie(response: Any, session_id: str) -> None:
        order.append("answer")
        cookie(response, session_id)

    signup.session.side_effect = _session
    signup.prepare.side_effect = _workspace
    monkeypatch.setattr(auth_routes, "_set_session_cookie", _cookie)

    response = await _complete(_request(SECOND_HOST))

    assert response.status_code == 200
    signup.prepare.assert_awaited_once_with("email:abc", host_profile="second")
    signup.workspace.assert_not_awaited()
    assert order == ["session", "workspace", "answer"]


@pytest.mark.asyncio
async def test_the_default_profile_calls_the_helper_with_its_id(signup) -> None:
    response = await _complete(_request(DEFAULT_HOST))

    assert response.status_code == 200
    signup.workspace.assert_awaited_once()
    signup.prepare.assert_awaited_once_with("email:abc", host_profile="default")


@pytest.mark.asyncio
async def test_the_default_profile_prepares_no_profile_workspace(signup, allocate) -> None:
    response = await _complete(_request(DEFAULT_HOST))

    assert response.status_code == 200
    signup.workspace.assert_awaited_once()
    allocate.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "error",
    [HostProfileAccessRefusedError(), HostProfileAccessUnavailableError(), RuntimeError("down")],
    ids=lambda error: type(error).__name__,
)
async def test_no_preparation_without_a_session(signup, error) -> None:
    signup.session.side_effect = error

    with pytest.raises(SignupSessionUnavailableError):
        await _complete(_request(SECOND_HOST))

    signup.prepare.assert_not_awaited()


@pytest.mark.asyncio
async def test_no_preparation_for_a_refused_completion(signup) -> None:
    signup.service.complete.side_effect = PasswordLinkInvalidError()

    with pytest.raises(PasswordLinkInvalidError):
        await _complete(_request(SECOND_HOST))

    signup.session.assert_not_awaited()
    signup.prepare.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize("raises", [False, True], ids=["busy", "raises"])
async def test_a_preparation_that_does_not_finish_keeps_the_sign_up(
    signup, allocate, sign_in_sink, raises
) -> None:
    if raises:
        allocate.side_effect = RuntimeError("injected")

    response = await _complete(_request(SECOND_HOST))

    assert response.status_code == 200
    assert response.headers["set-cookie"].startswith(f"{SESSION_COOKIE_NAME}=sess-1;")
    assert json.loads(response.body) == {"redirect_url": "https://second.example.org/"}
    assert [row.action for row in sign_in_sink.rows] == ["sign_in_succeeded"]
    allocate.assert_awaited_once()
    assert allocate.await_args.args[1:] == ("email:abc", "second")
