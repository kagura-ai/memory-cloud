"""The current workspace of a session of a host profile, on real rows (#3400).

The workspace is made by the real allocation; the cases without an answer
change its rows afterwards. No vector store runs: the fixtures are those of
``test_profile_workspace_db.py``, the recorded collection call included.
"""
# ruff: noqa: F811 - the fixtures are imported

from __future__ import annotations

from typing import Any
from uuid import UUID

import pytest
from sqlalchemy import delete, func, update

from auth.dependencies import get_user_from_api_key_or_session, require_session_auth
from models.auth import Workspace, WorkspaceMember, WorkspaceRole
from services.profile_workspace import owned_profile_workspace_id
from services.request_limits import session_allowance
from tests.api._profile_requests import DEFAULT_HOST, SECOND_HOST, profile_request
from tests.integration._slot_world import StatementRecorder

from .test_profile_workspace_db import (
    READY,
    Maker,
    _add_account,
    _build,
    _current,
    _ensure,
    _remove_account,
    collections,  # noqa: F401 - autouse
    maker,  # noqa: F401
    profiles,  # noqa: F401 - autouse
    user_id,  # noqa: F401
)
from .test_session_workspace_pins_db import SESSION_WORKSPACE_STATEMENTS

pytestmark = [pytest.mark.asyncio(loop_scope="session"), pytest.mark.timeout(60)]

DEPENDENCIES = [require_session_auth, get_user_from_api_key_or_session]
READER_STATEMENTS = [
    "SELECT workspaces.id FROM workspaces"
    " JOIN workspace_members ON workspace_members.workspace_id = workspaces.id"
    " WHERE workspaces.owner_user_id = $1::VARCHAR"
    " AND workspaces.host_profile_id = $2::VARCHAR"
    " AND workspaces.deleted_at IS NULL"
    " AND workspace_members.user_id = $3::VARCHAR"
    " AND workspace_members.role = $4"
]


async def _prepared(maker: Maker, uid: str) -> UUID:
    result = await _ensure(maker, uid)
    assert result.status is READY
    assert result.workspace_id is not None
    return result.workspace_id


async def _read(maker: Maker, uid: str, host_profile: str = "second") -> UUID | None:
    async with maker() as db:
        return await owned_profile_workspace_id(db, uid, host_profile=host_profile)


async def _run(maker: Maker, statement: Any) -> None:
    async with maker() as db:
        await db.execute(statement)
        await db.commit()


async def _soft_delete(maker: Maker, workspace_id: UUID) -> None:
    await _run(
        maker, update(Workspace).where(Workspace.id == workspace_id).values(deleted_at=func.now())
    )


async def _ask(dependency: Any, maker: Maker, uid: str, host: bytes) -> dict[str, Any]:
    """The dependency's answer for a session of the account on ``host``."""
    request = profile_request(host, method="GET")
    request.state.user = {"sub": uid, "user_id": uid, "email": f"{uid}@example.org", "role": "user"}
    async with maker() as db:
        return await dependency(request, api_key=None, db=db)


# --- the reader ---


async def test_the_reader_answers_the_owned_live_workspace(maker, user_id) -> None:
    workspace_id = await _prepared(maker, user_id)
    assert await _read(maker, user_id) == workspace_id


async def test_the_reader_answers_none_before_the_workspace_exists(maker, user_id) -> None:
    assert await _read(maker, user_id) is None


async def test_the_reader_answers_none_for_a_deleted_workspace(maker, user_id) -> None:
    await _soft_delete(maker, await _prepared(maker, user_id))
    assert await _read(maker, user_id) is None


async def test_the_reader_answers_none_without_the_owner_membership(maker, user_id) -> None:
    member = WorkspaceMember.workspace_id == await _prepared(maker, user_id)
    await _run(maker, update(WorkspaceMember).where(member).values(role=WorkspaceRole.ADMIN))
    assert await _read(maker, user_id) is None
    await _run(maker, delete(WorkspaceMember).where(member))
    assert await _read(maker, user_id) is None


async def test_the_reader_answers_none_for_another_profile_or_account(maker, user_id) -> None:
    await _prepared(maker, user_id)
    assert await _read(maker, user_id, "third") is None
    assert await _read(maker, f"{user_id}-other") is None


async def test_the_reader_answers_none_for_a_standard_workspace(maker, user_id) -> None:
    await _build(maker, user_id, host_profile_id=None, current=True)
    assert await _read(maker, user_id) is None


@pytest.mark.parametrize("role", [WorkspaceRole.MEMBER, WorkspaceRole.OWNER])
async def test_the_reader_answers_none_for_a_member_of_another_owners_workspace(
    maker, user_id, role
) -> None:
    owner = await _add_account(maker)
    try:
        workspace_id = await _prepared(maker, owner)
        async with maker() as db:
            db.add(WorkspaceMember(workspace_id=workspace_id, user_id=user_id, role=role))
            await db.commit()
        assert await _read(maker, user_id) is None
        assert await _read(maker, owner) == workspace_id
    finally:
        await _remove_account(maker, owner)


async def test_the_reader_runs_one_select_without_a_lock(maker, user_id, async_engine) -> None:
    await _prepared(maker, user_id)
    with StatementRecorder(async_engine) as recorded:
        await _read(maker, user_id)
    assert recorded.statements == READER_STATEMENTS
    (statement,) = READER_STATEMENTS
    assert statement.startswith("SELECT workspaces.id FROM workspaces JOIN workspace_members")
    assert " FOR " not in statement
    assert "current_workspace_id" not in statement


# --- the session dependencies ---


@pytest.mark.parametrize("dependency", DEPENDENCIES)
async def test_a_session_of_the_profile_gets_the_profile_workspace(
    maker, user_id, async_engine, dependency
) -> None:
    standard, _ = await _build(maker, user_id, host_profile_id=None, current=True)
    prepared = await _prepared(maker, user_id)
    with StatementRecorder(async_engine) as recorded:
        user = await _ask(dependency, maker, user_id, SECOND_HOST)
    assert user["current_workspace_id"] == prepared
    assert recorded.statements == READER_STATEMENTS
    assert await _current(maker, user_id) == standard


@pytest.mark.parametrize("deleted", [False, True])
@pytest.mark.parametrize("dependency", DEPENDENCIES)
async def test_a_session_of_the_profile_without_a_workspace_gets_none(
    maker, user_id, async_engine, dependency, deleted
) -> None:
    standard, _ = await _build(maker, user_id, host_profile_id=None, current=True)
    if deleted:
        await _soft_delete(maker, await _prepared(maker, user_id))
    with StatementRecorder(async_engine) as recorded:
        user = await _ask(dependency, maker, user_id, SECOND_HOST)
    assert user["current_workspace_id"] is None
    assert recorded.statements == READER_STATEMENTS
    assert await _current(maker, user_id) == standard


@pytest.mark.parametrize("dependency", DEPENDENCIES)
async def test_the_default_host_reads_the_account_while_a_profile_is_enabled(
    maker, user_id, async_engine, dependency
) -> None:
    standard, _ = await _build(maker, user_id, host_profile_id=None, current=True)
    await _prepared(maker, user_id)
    with StatementRecorder(async_engine) as recorded:
        user = await _ask(dependency, maker, user_id, DEFAULT_HOST)
    assert user["current_workspace_id"] == standard
    assert recorded.statements == SESSION_WORKSPACE_STATEMENTS


# --- the request limits ---


@pytest.mark.parametrize(("host_profile", "own"), [("second", True), ("default", False)])
async def test_the_request_limits_read_the_plan_of_the_same_workspace(
    maker, user_id, host_profile, own
) -> None:
    workspace_id = await _prepared(maker, user_id)
    await _run(maker, update(Workspace).where(Workspace.id == workspace_id).values(plan_name="pro"))
    async with maker() as db:
        allowance = await session_allowance(db, user_id, host_profile)
    assert (allowance.workspace_id == str(workspace_id)) is own
    assert (allowance.plan == "pro") is own
