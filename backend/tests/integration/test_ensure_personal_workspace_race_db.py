"""Concurrent first sign-ins create one personal workspace (#3354).

``WorkspaceService.ensure_personal_workspace`` serializes the membership check
and the creation with the per-owner advisory lock that manual workspace
creation takes, and reads the rows again under it. Real PostgreSQL and
independent sessions: a mock cannot show a lock wait or a stale read.
"""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator
from uuid import UUID, uuid4

import pytest
import pytest_asyncio
from sqlalchemy import delete, func, select, text, update
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from models.auth import User, Workspace, WorkspaceMember, WorkspaceRole
from services import workspace_slots
from services.workspace_service import WorkspaceService
from tests.integration._slot_world import StatementRecorder

pytestmark = pytest.mark.timeout(60)

_WAITING_ON_AN_ADVISORY_LOCK = text(
    "SELECT count(*) FROM pg_locks l JOIN pg_database d ON d.oid = l.database "
    "WHERE d.datname = current_database() AND l.locktype = 'advisory' AND NOT l.granted"
)


@pytest_asyncio.fixture(loop_scope="session")
async def maker(async_engine) -> async_sessionmaker[AsyncSession]:
    return async_sessionmaker(async_engine, class_=AsyncSession, expire_on_commit=False)


@pytest_asyncio.fixture(loop_scope="session")
async def user_id(maker) -> AsyncIterator[str]:
    """A committed account that never had a workspace."""
    uid = f"u_{uuid4().hex[:8]}"
    async with maker() as db:
        db.add(_user(uid))
        await db.commit()
    yield uid
    async with maker() as db:
        await db.execute(update(User).where(User.user_id == uid).values(current_workspace_id=None))
        owned = select(Workspace.id).where(Workspace.owner_user_id == uid)
        await db.execute(delete(WorkspaceMember).where(WorkspaceMember.workspace_id.in_(owned)))
        await db.execute(delete(Workspace).where(Workspace.owner_user_id == uid))
        await db.execute(delete(User).where(User.user_id == uid))
        await db.commit()


def _user(uid: str) -> User:
    return User(
        email=f"{uid}@race.invalid",
        user_id=uid,
        name="First Sign-in",
        role="user",
        is_initial_admin=False,
        auth_method="oauth",
        auth_provider="google",
    )


async def _ensure(maker, uid: str) -> UUID | None:
    async with maker() as db:
        workspace = await WorkspaceService(db).ensure_personal_workspace(
            user_id=uid, email=f"{uid}@race.invalid"
        )
        return workspace.id if workspace else None


async def _live_workspaces(maker, uid: str) -> set[UUID]:
    async with maker() as db:
        rows = await db.execute(
            select(Workspace.id).where(
                Workspace.owner_user_id == uid, Workspace.deleted_at.is_(None)
            )
        )
        return set(rows.scalars())


async def _current(maker, uid: str) -> UUID | None:
    async with maker() as db:
        return await db.scalar(select(User.current_workspace_id).where(User.user_id == uid))


async def _until_both_wait(maker, tasks: list[asyncio.Task]) -> None:
    """Return when both calls wait on an advisory lock, or are done without one."""
    async with maker() as db:
        while not all(task.done() for task in tasks):
            if (await db.execute(_WAITING_ON_AN_ADVISORY_LOCK)).scalar_one() >= 2:
                return
            await db.rollback()
            await asyncio.sleep(0.02)


def _index(statements: list[str], *needles: str) -> int:
    """The position of the first statement that holds every needle."""
    return next(i for i, s in enumerate(statements) if all(n in s for n in needles))


@pytest.mark.asyncio(loop_scope="session")
async def test_two_concurrent_first_calls_create_one_workspace(maker, user_id) -> None:
    async with maker() as holder:
        # Both calls read "no workspace" and wait here together.
        assert await workspace_slots.owner_slot_lock(holder, user_id, wait=True)
        tasks = [asyncio.create_task(_ensure(maker, user_id)) for _ in range(2)]
        await _until_both_wait(maker, tasks)
        await holder.rollback()
        first, second = await asyncio.gather(*tasks)

    assert first is not None and first == second
    assert await _live_workspaces(maker, user_id) == {first}
    assert await _current(maker, user_id) == first
    async with maker() as db:
        members = await db.scalar(
            select(func.count())
            .select_from(WorkspaceMember)
            .where(WorkspaceMember.user_id == user_id)
        )
    assert members == 1


@pytest.mark.asyncio(loop_scope="session")
async def test_without_the_lock_two_workspaces_are_created(maker, user_id, monkeypatch) -> None:
    """Negative control: the same two calls race when the lock is a no-op."""
    real_lock = workspace_slots.owner_slot_lock
    real_create = WorkspaceService.create_workspace
    at_the_lock, before_create = asyncio.Barrier(2), asyncio.Barrier(2)

    async def _no_lock(db, owner_user_id, *, wait, **kwargs):
        if not wait:
            return await real_lock(db, owner_user_id, wait=wait, **kwargs)
        await at_the_lock.wait()
        return True

    async def _create_together(self, *args, **kwargs):
        # Both calls have read zero memberships by now.
        await before_create.wait()
        return await real_create(self, *args, **kwargs)

    monkeypatch.setattr(workspace_slots, "owner_slot_lock", _no_lock)
    monkeypatch.setattr(WorkspaceService, "create_workspace", _create_together)
    try:
        async with asyncio.timeout(20):
            first, second = await asyncio.gather(_ensure(maker, user_id), _ensure(maker, user_id))
    finally:
        await at_the_lock.abort()
        await before_create.abort()

    assert None not in (first, second) and first != second
    assert await _live_workspaces(maker, user_id) == {first, second}


@pytest.mark.asyncio(loop_scope="session")
async def test_an_account_with_a_live_current_workspace_takes_no_lock(
    async_engine, maker, user_id
) -> None:
    created = await _ensure(maker, user_id)
    with StatementRecorder(async_engine) as recorded:
        assert await _ensure(maker, user_id) is None
    # The read of the account with its current workspace, and nothing else: no
    # membership probe for a standard current workspace.
    assert len(recorded.statements) == 1, recorded.statements
    assert "FROM users" in recorded.statements[0]
    for unwanted in ("advisory_xact_lock", "FOR UPDATE", "SAVEPOINT", "INSERT", "UPDATE users"):
        assert not [s for s in recorded.statements if unwanted in s], unwanted
    assert await _live_workspaces(maker, user_id) == {created}


@pytest.mark.asyncio(loop_scope="session")
async def test_a_current_workspace_set_while_waiting_is_returned_and_kept(
    maker, user_id, monkeypatch
) -> None:
    """Not replaced by the pick among the memberships (which prefers owned ones)."""
    owned, joined = uuid4(), uuid4()

    async def _lock_after_another_call(_db, _owner, *, wait, **_kwargs):
        async with maker() as other:
            for workspace_id, role in (
                (owned, WorkspaceRole.OWNER),
                (joined, WorkspaceRole.MEMBER),
            ):
                other.add(
                    Workspace(
                        id=workspace_id,
                        name=f"race-{workspace_id.hex[:8]}",
                        plan_name="free",
                        owner_user_id=user_id,
                    )
                )
                await other.flush()
                other.add(
                    WorkspaceMember(
                        workspace_id=workspace_id,
                        user_id=user_id,
                        role=role,
                        joined_at=func.now(),
                    )
                )
            await other.flush()
            await other.execute(
                update(User).where(User.user_id == user_id).values(current_workspace_id=joined)
            )
            await other.commit()
        return True

    monkeypatch.setattr(workspace_slots, "owner_slot_lock", _lock_after_another_call)
    assert await _ensure(maker, user_id) == joined
    assert await _current(maker, user_id) == joined
    assert await _live_workspaces(maker, user_id) == {owned, joined}


@pytest.mark.asyncio(loop_scope="session")
async def test_an_account_deleted_while_waiting_gets_nothing(maker, user_id, monkeypatch) -> None:
    async def _lock_after_an_erasure(_db, _owner, *, wait, **_kwargs):
        async with maker() as other:
            await other.execute(delete(User).where(User.user_id == user_id))
            await other.commit()
        return True

    monkeypatch.setattr(workspace_slots, "owner_slot_lock", _lock_after_an_erasure)
    assert await _ensure(maker, user_id) is None
    assert await _live_workspaces(maker, user_id) == set()


@pytest.mark.asyncio(loop_scope="session")
async def test_a_busy_owner_lock_creates_nothing(maker, user_id, monkeypatch) -> None:
    monkeypatch.setattr(workspace_slots, "_WAIT_LOCK_TIMEOUT", "200ms")
    async with maker() as holder, maker() as db:
        assert await workspace_slots.owner_slot_lock(holder, user_id, wait=True)
        assert (
            await WorkspaceService(db).ensure_personal_workspace(
                user_id=user_id, email=f"{user_id}@race.invalid"
            )
            is None
        )
        # The caller goes on with the same session.
        assert (await db.execute(text("SELECT 1"))).scalar_one() == 1
        await holder.rollback()
    assert await _live_workspaces(maker, user_id) == set()
    # The next sign-in creates it.
    assert await _ensure(maker, user_id) is not None


@pytest.mark.asyncio(loop_scope="session")
async def test_the_owner_lock_is_the_first_lock_of_a_first_sign_in(
    async_engine, maker, user_id
) -> None:
    """The order of ``POST /workspaces``: the owner lock, then the ``users`` row."""
    # A current workspace that is gone must not be cleared before the lock:
    # the write would take the ``users`` row first.
    gone = uuid4()
    async with maker() as db:
        db.add(
            Workspace(
                id=gone,
                name="gone",
                plan_name="free",
                owner_user_id=user_id,
                deleted_at=func.now(),
            )
        )
        await db.flush()
        await db.execute(
            update(User).where(User.user_id == user_id).values(current_workspace_id=gone)
        )
        await db.commit()

    with StatementRecorder(async_engine) as recorded:
        created = await _ensure(maker, user_id)
    assert await _live_workspaces(maker, user_id) == {created}

    statements = recorded.statements
    owner_lock = _index(statements, "pg_advisory_xact_lock")
    assert owner_lock < _index(statements, "FROM users", "FOR UPDATE")
    before = statements[:owner_lock]
    assert not [
        s for s in before if s.startswith(("INSERT", "UPDATE", "DELETE")) or " FOR " in s
    ], before


@pytest.mark.asyncio(loop_scope="session")
async def test_create_workspace_still_adds_a_second_one_and_takes_no_owner_lock(
    async_engine, maker, user_id
) -> None:
    personal = await _ensure(maker, user_id)
    async with maker() as db:
        with StatementRecorder(async_engine) as recorded:
            second = await WorkspaceService(db).create_workspace(
                name="Second", owner_user_id=user_id, create_default_context=False
            )
    assert await _live_workspaces(maker, user_id) == {personal, second.id}
    assert await _current(maker, user_id) == personal
    assert recorded.advisory_locks() == []


# --- Beside a workspace of a host profile (#3378) ---


async def _live_standard_workspaces(maker, uid: str) -> set[UUID]:
    async with maker() as db:
        rows = await db.execute(
            select(Workspace.id).where(
                Workspace.owner_user_id == uid,
                Workspace.deleted_at.is_(None),
                Workspace.host_profile_id.is_(None),
            )
        )
        return set(rows.scalars())


async def _profile_workspace(maker, uid: str, *, current: bool) -> UUID:
    """A committed workspace of a host profile that the account owns. No code
    path creates such a row; the test builds it."""
    workspace_id = uuid4()
    async with maker() as db:
        db.add(
            Workspace(
                id=workspace_id,
                name="P",
                owner_user_id=uid,
                plan_name="free",
                host_profile_id="second",
            )
        )
        await db.flush()
        db.add(WorkspaceMember(workspace_id=workspace_id, user_id=uid, role=WorkspaceRole.OWNER))
        if current:
            await db.execute(
                update(User).where(User.user_id == uid).values(current_workspace_id=workspace_id)
            )
        await db.commit()
    return workspace_id


@pytest.mark.asyncio(loop_scope="session")
@pytest.mark.parametrize("current", [False, True])
async def test_two_concurrent_first_calls_beside_a_profile_workspace_create_one_standard_workspace(
    maker, user_id, current
) -> None:
    profile_id = await _profile_workspace(maker, user_id, current=current)
    async with maker() as holder:
        assert await workspace_slots.owner_slot_lock(holder, user_id, wait=True)
        tasks = [asyncio.create_task(_ensure(maker, user_id)) for _ in range(2)]
        await _until_both_wait(maker, tasks)
        await holder.rollback()
        first, second = await asyncio.gather(*tasks)

    assert first is not None and first == second
    assert await _live_standard_workspaces(maker, user_id) == {first}
    assert await _current(maker, user_id) == first
    assert await _live_workspaces(maker, user_id) == {first, profile_id}


@pytest.mark.asyncio(loop_scope="session")
async def test_a_profile_current_workspace_with_standard_history_takes_no_lock(
    async_engine, maker, user_id
) -> None:
    personal = await _ensure(maker, user_id)
    profile_id = await _profile_workspace(maker, user_id, current=True)
    with StatementRecorder(async_engine) as recorded:
        assert await _ensure(maker, user_id) is None
    # Two statements: the read of the account with its current workspace, then
    # the probe for a standard membership.
    assert len(recorded.statements) == 2, recorded.statements
    account_read, probe = recorded.statements
    assert "FROM users" in account_read
    assert probe.startswith("SELECT EXISTS") and "FROM workspace_members" in probe
    assert "workspaces.host_profile_id IS NULL" in probe
    for unwanted in ("advisory_xact_lock", "FOR UPDATE", "SAVEPOINT", "INSERT", "UPDATE users"):
        assert not [s for s in recorded.statements if unwanted in s], unwanted
    assert await _current(maker, user_id) == profile_id
    assert await _live_standard_workspaces(maker, user_id) == {personal}


@pytest.mark.asyncio(loop_scope="session")
async def test_a_standard_membership_added_while_waiting_keeps_the_profile_current_workspace(
    maker, user_id, monkeypatch
) -> None:
    profile_id = await _profile_workspace(maker, user_id, current=True)
    joined = uuid4()
    waited = False

    async def _lock_after_another_call(_db, _owner, *, wait, **_kwargs):
        nonlocal waited
        async with maker() as other:
            other.add(Workspace(id=joined, name="joined", plan_name="free", owner_user_id=user_id))
            await other.flush()
            other.add(
                WorkspaceMember(workspace_id=joined, user_id=user_id, role=WorkspaceRole.MEMBER)
            )
            await other.commit()
        waited = True
        return True

    monkeypatch.setattr(workspace_slots, "owner_slot_lock", _lock_after_another_call)
    assert await _ensure(maker, user_id) is None
    assert waited
    assert await _current(maker, user_id) == profile_id
    assert await _live_standard_workspaces(maker, user_id) == {joined}
