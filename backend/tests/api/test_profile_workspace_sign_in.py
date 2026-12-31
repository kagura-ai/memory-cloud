"""A password sign-in on a host profile prepares the workspace of the profile (#3400).

The routes and the session store of ``test_profile_password_sign_in.py``. Most
tests ask only whether and when the helper is called (``world.prepare``); those
about its outcome put the real helper back and replace the allocation. The rows
are in ``tests/integration/test_profile_workspace_sign_in_db.py``.
"""
# ruff: noqa: F811 - the fixtures are imported

from __future__ import annotations

import json
from typing import Any
from unittest.mock import AsyncMock
from uuid import uuid4

import pytest
from fastapi import HTTPException

from api.routes import auth as auth_routes
from auth.session import SESSION_COOKIE_NAME
from services import sign_in_records
from services.profile_workspace import ProfileWorkspaceResult, ProfileWorkspaceStatus
from tests.api._profile_requests import DEFAULT_HOST
from tests.api.test_profile_password_sign_in import (  # noqa: F401
    RECOVERY_CODE,
    World,
    second_step,
    world,
)
from tests.auth._host_profiles import use_access
from utils.exceptions import (
    AuthenticationError,
    HostProfileAccessRefusedError,
    HostProfileAccessUnavailableError,
    InvalidCredentialsError,
)

REAL = auth_routes._prepare_profile_workspace
READY = ProfileWorkspaceResult(ProfileWorkspaceStatus.READY, uuid4(), uuid4())
BUSY = ProfileWorkspaceResult(ProfileWorkspaceStatus.BUSY)
SIGNED_IN = [("sign_in_succeeded", "password", None, True)]


@pytest.fixture
def allocate(monkeypatch, world) -> AsyncMock:
    """The real helper over a replaced allocation."""
    monkeypatch.setattr(auth_routes, "_prepare_profile_workspace", REAL)
    allocation = AsyncMock(return_value=READY)
    monkeypatch.setattr("services.profile_workspace.ensure_profile_workspace", allocation)
    return allocation


def _session_id(response: Any) -> str:
    name, value = response.headers["set-cookie"].split(";", 1)[0].split("=", 1)
    assert name == SESSION_COOKIE_NAME
    return value


@pytest.mark.asyncio
async def test_a_sign_in_on_a_profile_prepares_its_workspace(monkeypatch, world) -> None:
    use_access(monkeypatch, default="allow")

    response = await world.login()

    assert response.status_code == 200
    assert world.manager.get_session(_session_id(response), expected_profile="second")
    world.prepare.assert_awaited_once_with("u-1", host_profile="second")
    world.workspace.assert_not_awaited()


@pytest.mark.asyncio
async def test_the_second_step_prepares_it_too(monkeypatch, second_step) -> None:
    world = second_step
    use_access(monkeypatch, default="allow")

    token = (await world.login()).mfa_session_token
    world.prepare.assert_not_awaited()
    response = await world.verify(token)

    assert response.status_code == 200
    world.prepare.assert_awaited_once_with("u-1", host_profile="second")
    world.workspace.assert_not_awaited()


@pytest.mark.asyncio
async def test_a_recovery_code_that_cannot_be_settled_leaves_the_workspace(
    monkeypatch, second_step
) -> None:
    """The one sign-in refused after the preparation: the code is settled last."""
    world = second_step
    use_access(monkeypatch, default="allow")
    world.settle.side_effect = [False, True]
    token = (await world.login()).mfa_session_token

    with pytest.raises(AuthenticationError):
        await world.verify(token, code=RECOVERY_CODE)

    world.prepare.assert_awaited_once()
    assert world.sessions() == set()
    assert world.records() == []


@pytest.mark.asyncio
async def test_the_order(monkeypatch, world) -> None:
    """The session, the other sessions of the profile, the workspace, the record."""
    use_access(monkeypatch, default="allow")
    order: list[str] = []
    sweep, insert = world.manager.delete_user_sessions, sign_in_records._insert

    def _sweep(*args: Any, **kwargs: Any) -> int:
        order.append("sweep")
        return sweep(*args, **kwargs)

    async def _prepare(user_id: str, *, host_profile: str) -> None:
        (key,) = world.sessions()
        session_id = key.removeprefix("session:")
        assert world.manager.get_session(session_id, expected_profile=host_profile)
        assert world.user.last_login_at is not None
        order.append("workspace")

    async def _insert(row: Any) -> Any:
        order.append("record")
        return await insert(row)

    monkeypatch.setattr(world.manager, "delete_user_sessions", _sweep)
    monkeypatch.setattr(auth_routes, "_prepare_profile_workspace", _prepare)
    monkeypatch.setattr(sign_in_records, "_insert", _insert)

    await world.login()

    assert order == ["sweep", "workspace", "record"]
    assert world.records() == SIGNED_IN


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("case", "error"),
    [
        ("refused", HostProfileAccessRefusedError),
        ("unavailable", HostProfileAccessUnavailableError),
        ("wrong password", InvalidCredentialsError),
        ("refused at the session write", HostProfileAccessRefusedError),
        ("displaced", HTTPException),
        ("the sweep fails", HTTPException),
    ],
)
async def test_no_workspace_without_a_completed_sign_in(monkeypatch, world, case, error) -> None:
    decisions = {
        "refused": "refuse",
        "unavailable": "unavailable",
        "refused at the session write": ["allow", "refuse"],
    }
    use_access(monkeypatch, {("u-1", "second"): decisions.get(case, "allow")})
    if case == "displaced":
        monkeypatch.setattr(world.manager, "session_holds_user", lambda *_args: False)
    if case == "the sweep fails":
        world.sweep.side_effect = ConnectionError("down")
    password = {"password": "Wrong-Horse-1!"} if case == "wrong password" else {}

    with pytest.raises(error):
        await world.login(**password)

    world.prepare.assert_not_awaited()
    assert world.sessions() == set()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "outcome",
    [
        BUSY,
        ProfileWorkspaceResult(ProfileWorkspaceStatus.INCOMPLETE, uuid4()),
        ProfileWorkspaceResult(ProfileWorkspaceStatus.ENDED),
        RuntimeError("injected"),
    ],
    ids=["busy", "incomplete", "ended", "raises"],
)
async def test_a_preparation_that_does_not_finish_keeps_the_sign_in(
    monkeypatch, world, allocate, outcome
) -> None:
    use_access(monkeypatch, default="allow")
    allocate.side_effect = [outcome]

    response = await world.login()

    assert response.status_code == 200
    assert world.manager.get_session(_session_id(response), expected_profile="second")
    assert json.loads(response.body)["redirect_url"] == "https://second.example.org/"
    assert world.records() == SIGNED_IN
    allocate.assert_awaited_once()


@pytest.mark.asyncio
async def test_the_next_sign_in_tries_again(monkeypatch, world, allocate) -> None:
    use_access(monkeypatch, default="allow")
    allocate.side_effect = [BUSY, READY]

    answers = [(await world.login()).status_code, (await world.login()).status_code]

    assert answers == [200, 200]
    assert [call.args[1:] for call in allocate.await_args_list] == [("u-1", "second")] * 2


@pytest.mark.asyncio
async def test_the_default_host_prepares_no_profile_workspace(monkeypatch, world, allocate) -> None:
    use_access(monkeypatch, default="allow")

    response = await world.login(DEFAULT_HOST)

    assert response.status_code == 200
    allocate.assert_not_awaited()
    world.workspace.assert_awaited_once()
