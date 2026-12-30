"""What a web session's workspace and the terms check read, as literals (#3400).

Written before the current workspace of a session depended on its host profile.
A request of the default profile must keep these answers, these statements and
this list of Redis commands, both with no host profile configured and with one
listed that is not enabled. Every expected value is a literal; nothing here is
computed from the code under test.
"""

from __future__ import annotations

from collections.abc import AsyncIterator
from typing import Any
from uuid import UUID, uuid4

import pytest
import pytest_asyncio
from sqlalchemy import delete, select, update
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from auth.dependencies import get_user_from_api_key_or_session, require_session_auth
from config.host_profiles import HostProfile
from config.settings import get_settings
from models.auth import AuditLog, User, Workspace, WorkspaceMember, WorkspaceRole
from services.terms_service import TermsService
from tests.api._profile_requests import DEFAULT_HOST, profile_request
from tests.auth._host_profiles import LISTED, recording_store, use_profiles
from tests.integration._sign_in_pins import bind_async_redis
from tests.integration._slot_world import StatementRecorder

pytestmark = [pytest.mark.asyncio(loop_scope="session"), pytest.mark.timeout(60)]

Maker = async_sessionmaker[AsyncSession]

STATES: dict[str, tuple[HostProfile, ...]] = {"empty": (), "listed": (LISTED,)}
DEPENDENCIES = [require_session_auth, get_user_from_api_key_or_session]
VERSION = "2026-09"

SESSION_WORKSPACE_STATEMENTS = [
    "SELECT users.current_workspace_id FROM users WHERE users.user_id = $1::VARCHAR"
]
SESSION_WORKSPACE_COMMANDS: list[tuple[str, str]] = []
ACCEPTANCE_STATEMENTS = [
    "SELECT terms_acceptances.version FROM terms_acceptances"
    " WHERE terms_acceptances.user_id = $1::VARCHAR"
    " AND terms_acceptances.host_profile IS NOT DISTINCT FROM NULL"
    " ORDER BY terms_acceptances.accepted_at DESC, terms_acceptances.id DESC"
    " LIMIT $2::INTEGER"
]


@pytest.fixture(autouse=True, params=list(STATES))
def state(request, monkeypatch) -> str:
    use_profiles(monkeypatch, *STATES[request.param])
    return request.param


@pytest.fixture
def maker(async_engine) -> Maker:
    return async_sessionmaker(async_engine, class_=AsyncSession, expire_on_commit=False)


@pytest_asyncio.fixture(loop_scope="session")
async def account(maker: Maker) -> AsyncIterator[str]:
    """A committed account without a workspace."""
    user_id = f"u_{uuid4().hex[:10]}"
    async with maker() as db:
        db.add(User(user_id=user_id, email=f"{user_id}@example.org", role="user"))
        await db.commit()
    yield user_id
    async with maker() as db:
        await db.execute(
            update(User).where(User.user_id == user_id).values(current_workspace_id=None)
        )
        await db.execute(delete(Workspace).where(Workspace.owner_user_id == user_id))
        await db.execute(delete(AuditLog).where(AuditLog.user_id == user_id))
        await db.execute(delete(User).where(User.user_id == user_id))
        await db.commit()


async def _own_current_workspace(maker: Maker, user_id: str) -> UUID:
    """A workspace the account owns, set as its current one."""
    workspace_id = uuid4()
    async with maker() as db:
        db.add(Workspace(id=workspace_id, name="own", owner_user_id=user_id, plan_name="free"))
        await db.flush()
        db.add(
            WorkspaceMember(workspace_id=workspace_id, user_id=user_id, role=WorkspaceRole.OWNER)
        )
        await db.execute(
            update(User).where(User.user_id == user_id).values(current_workspace_id=workspace_id)
        )
        await db.commit()
    return workspace_id


async def _ask(dependency: Any, maker: Maker, user_id: str) -> dict[str, Any]:
    """The dependency's answer for a session of the account on the default host."""
    request = profile_request(DEFAULT_HOST, method="GET")
    request.state.user = {
        "sub": user_id,
        "user_id": user_id,
        "email": f"{user_id}@example.org",
        "name": "A",
        "role": "user",
    }
    async with maker() as db:
        return await dependency(request, api_key=None, db=db)


@pytest.mark.parametrize("dependency", DEPENDENCIES)
async def test_the_session_dependencies_read_this(
    monkeypatch, async_engine, maker, account, dependency
) -> None:
    workspace_id = await _own_current_workspace(maker, account)
    _manager, store = recording_store(monkeypatch, 3600)
    fake = bind_async_redis(monkeypatch)
    issued: list[Any] = []

    async def _issued(*args: Any, **_kwargs: Any) -> Any:
        issued.append(args)
        raise AssertionError("no Redis command expected")

    monkeypatch.setattr(fake, "execute_command", _issued)

    with StatementRecorder(async_engine) as recorded:
        user = await _ask(dependency, maker, account)

    assert recorded.statements == SESSION_WORKSPACE_STATEMENTS
    assert user["current_workspace_id"] == workspace_id
    assert store.commands == SESSION_WORKSPACE_COMMANDS
    assert issued == []


@pytest.mark.parametrize("dependency", DEPENDENCIES)
async def test_an_account_without_a_current_workspace_answers_none(
    async_engine, maker, account, dependency
) -> None:
    with StatementRecorder(async_engine) as recorded:
        user = await _ask(dependency, maker, account)
    assert recorded.statements == SESSION_WORKSPACE_STATEMENTS
    assert user["current_workspace_id"] is None


async def test_the_terms_check_reads_this(monkeypatch, async_engine, maker, account) -> None:
    async def _required() -> tuple[bool, list[str]]:
        async with maker() as db:
            with StatementRecorder(async_engine) as recorded:
                answer = await TermsService(db).acceptance_required(account)
        return answer, recorded.statements

    monkeypatch.setattr(get_settings(), "terms_version", "")
    assert await _required() == (False, [])

    monkeypatch.setattr(get_settings(), "terms_version", VERSION)
    assert await _required() == (True, ACCEPTANCE_STATEMENTS)

    async with maker() as db:
        email = await db.scalar(select(User.email).where(User.user_id == account))
        await TermsService(db).record(
            user_id=account, user_email=email or "", version=VERSION, source="login"
        )
    assert await _required() == (False, ACCEPTANCE_STATEMENTS)
