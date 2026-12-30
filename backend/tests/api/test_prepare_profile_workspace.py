"""The helper that prepares the workspace of a host profile (#3400). No database.

It runs after a session stands, so it never raises: a result other than
``ready`` and any failure are one log line that does not name the account.
"""

from __future__ import annotations

import asyncio
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock
from uuid import uuid4

import pytest
from structlog.testing import capture_logs

from api.routes import auth as auth_routes
from services import profile_workspace
from services.profile_workspace import (
    HostProfileNotEnabledError,
    ProfileWorkspaceResult,
    ProfileWorkspaceStatus,
)
from tests.auth._host_profiles import LISTED, SECOND, use_profiles
from utils.exceptions import NotFoundException

ACCOUNT = "provider-subject-123"
WORKSPACE_ID = uuid4()
READY = ProfileWorkspaceResult(ProfileWorkspaceStatus.READY, WORKSPACE_ID, uuid4())
UNFINISHED = [
    ProfileWorkspaceResult(ProfileWorkspaceStatus.BUSY),
    ProfileWorkspaceResult(ProfileWorkspaceStatus.INCOMPLETE, WORKSPACE_ID),
    ProfileWorkspaceResult(ProfileWorkspaceStatus.ENDED),
]
FAILURES = [
    RuntimeError(f"{ACCOUNT} broke"),
    HostProfileNotEnabledError("x"),
    NotFoundException("User", ACCOUNT),
    OSError("no route"),
]


@pytest.fixture
def world(monkeypatch) -> SimpleNamespace:
    """The allocation and the database session of the helper, replaced."""
    use_profiles(monkeypatch, SECOND)
    built = SimpleNamespace(
        session=object(), opened=0, closed=0, allocate=AsyncMock(return_value=READY)
    )

    async def get_db():
        built.opened += 1
        try:
            yield built.session
        finally:
            built.closed += 1

    monkeypatch.setattr(auth_routes, "get_db", get_db)
    monkeypatch.setattr(profile_workspace, "ensure_profile_workspace", built.allocate)
    return built


async def _prepare(host_profile: str = "second") -> list[Any]:
    """Call the helper; the lines it wrote."""
    with capture_logs() as lines:
        assert (
            await auth_routes._prepare_profile_workspace(ACCOUNT, host_profile=host_profile) is None
        )
    return lines


@pytest.mark.parametrize("profiles", [(), (LISTED,), (SECOND,)], ids=["empty", "listed", "enabled"])
async def test_nothing_on_the_default_profile(monkeypatch, world, profiles) -> None:
    use_profiles(monkeypatch, *profiles)
    assert await _prepare("default") == []
    assert world.opened == 0
    world.allocate.assert_not_awaited()


async def test_a_ready_workspace_is_logged_at_info(world) -> None:
    lines = await _prepare()
    world.allocate.assert_awaited_once_with(world.session, ACCOUNT, "second")
    assert lines == [
        {
            "event": "profile_workspace_prepared",
            "log_level": "info",
            "status": "ready",
            "workspace_id": str(WORKSPACE_ID),
        }
    ]


@pytest.mark.parametrize("result", UNFINISHED, ids=lambda result: result.status.value)
async def test_another_status_is_logged_at_warning(world, result) -> None:
    world.allocate.return_value = result
    assert await _prepare() == [
        {
            "event": "profile_workspace_prepared",
            "log_level": "warning",
            "status": result.status.value,
            "workspace_id": str(result.workspace_id) if result.workspace_id else None,
        }
    ]


@pytest.mark.parametrize("failure", FAILURES, ids=lambda failure: type(failure).__name__)
async def test_a_failure_is_logged_and_swallowed(world, failure) -> None:
    world.allocate.side_effect = failure
    assert await _prepare() == [
        {
            "event": "profile_workspace_prepare_failed",
            "log_level": "error",
            "error_class": type(failure).__name__,
        }
    ]


async def test_a_session_that_cannot_be_opened_is_a_failure(monkeypatch, world) -> None:
    async def get_db():
        raise OSError(f"no database for {ACCOUNT}")
        yield

    monkeypatch.setattr(auth_routes, "get_db", get_db)
    assert await _prepare() == [
        {
            "event": "profile_workspace_prepare_failed",
            "log_level": "error",
            "error_class": "OSError",
        }
    ]
    world.allocate.assert_not_awaited()


@pytest.mark.parametrize("outcome", [READY, *UNFINISHED, *FAILURES])
async def test_no_line_names_the_account(world, outcome) -> None:
    world.allocate.side_effect = [outcome]
    lines = await _prepare()
    assert len(lines) == 1
    assert ACCOUNT not in repr(lines)


@pytest.mark.parametrize("outcome", [READY, *UNFINISHED, *FAILURES])
async def test_the_session_is_its_own_and_closed(world, outcome) -> None:
    world.allocate.side_effect = [outcome]
    await _prepare()
    assert (world.opened, world.closed) == (1, 1)


async def test_a_cancelled_request_stays_cancelled(world) -> None:
    world.allocate.side_effect = asyncio.CancelledError()
    with capture_logs() as lines, pytest.raises(asyncio.CancelledError):
        await auth_routes._prepare_profile_workspace(ACCOUNT, host_profile="second")
    assert lines == []
    assert world.closed == 1
