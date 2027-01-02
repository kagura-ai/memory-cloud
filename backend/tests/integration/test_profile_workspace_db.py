"""One workspace per account and host profile, prepared once (#3384).

``services.profile_workspace.ensure_profile_workspace`` against real PostgreSQL
with independent sessions: advisory locks, the partial unique index, several
commits and the state left between them. The tests build the profiles and use
the shared replacement instead of enabling one through the settings. No
vector store runs here: the collection call is recorded.
"""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator, Iterator
from contextlib import contextmanager
from dataclasses import dataclass, replace
from datetime import timedelta
from typing import Any
from uuid import UUID, uuid4

import pytest
import pytest_asyncio
from sqlalchemy import delete, func, select, text, update
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from cli.transfer_context_creator import transfer_context_creator
from config.constants import EMBEDDING_MODEL_REGISTRY
from config.host_profiles import HostProfile, WorkspaceAllocation
from config.settings import get_settings
from db.qdrant import get_collection_name
from models.auth import Context, IdentityLink, User, Workspace, WorkspaceMember, WorkspaceRole
from models.config import ContextSearchConfig
from models.operation_history import OperationHistory
from models.referral import ReferralGrant
from services import content_chunk_policy, profile_workspace, workspace_slots
from services.context_restore import restore_deleted_context
from services.context_service import ContextService
from services.profile_workspace import (
    ProfileWorkspaceResult,
    ProfileWorkspaceStatus,
    ensure_profile_workspace,
)
from services.quota_service import QuotaService
from services.workspace_locks import lock_workspace_for_update
from services.workspace_service import WorkspaceService
from tests.auth._host_profiles import use_profiles
from tests.integration._slot_world import StatementRecorder, slot_mode
from utils.datetime import utcnow
from utils.exceptions import ConflictError, NotFoundException

from .test_ensure_personal_workspace_race_db import _until_both_wait
from .test_erasure_lock_order_db import _assert_global_order, _done_or_blocked, _LockTrace, _pid

pytestmark = pytest.mark.timeout(60)

READY = ProfileWorkspaceStatus.READY
BUSY = ProfileWorkspaceStatus.BUSY
INCOMPLETE = ProfileWorkspaceStatus.INCOMPLETE
ENDED = ProfileWorkspaceStatus.ENDED

CONTEXT = "notes"
SECOND = HostProfile(
    id="second",
    hosts=("second.example.org",),
    base_url="https://second.example.org",
    enabled=True,
    workspace=WorkspaceAllocation(plan="free", initial_context_name=CONTEXT),
)
LISTED = HostProfile(
    id="listed",
    hosts=("listed.example.org",),
    base_url="https://listed.example.org",
    enabled=False,
)

Maker = async_sessionmaker[AsyncSession]


# --- fixtures and helpers ---


@pytest_asyncio.fixture(loop_scope="session")
async def maker(async_engine) -> Maker:
    return async_sessionmaker(async_engine, class_=AsyncSession, expire_on_commit=False)


async def _add_account(maker: Maker) -> str:
    uid = f"u_{uuid4().hex[:8]}"
    async with maker() as db:
        db.add(
            User(
                email=f"{uid}@allocation.invalid",
                user_id=uid,
                name="Allocation",
                role="user",
                is_initial_admin=False,
                auth_method="oauth",
                auth_provider="google",
            )
        )
        await db.commit()
    return uid


async def _remove_account(maker: Maker, uid: str) -> None:
    async with maker() as db:
        await db.execute(
            delete(ReferralGrant).where(
                (ReferralGrant.referrer_user_id == uid) | (ReferralGrant.referred_user_id == uid)
            )
        )
        await db.execute(update(User).where(User.user_id == uid).values(current_workspace_id=None))
        owned = select(Workspace.id).where(Workspace.owner_user_id == uid)
        await db.execute(delete(OperationHistory).where(OperationHistory.workspace_id.in_(owned)))
        # Memberships, contexts and search settings rows go with the workspace.
        await db.execute(delete(Workspace).where(Workspace.owner_user_id == uid))
        await db.execute(delete(User).where(User.user_id == uid))
        await db.commit()


@pytest_asyncio.fixture(loop_scope="session")
async def user_id(maker) -> AsyncIterator[str]:
    """A committed account that never had a workspace."""
    uid = await _add_account(maker)
    yield uid
    await _remove_account(maker, uid)


@pytest.fixture(autouse=True)
def profiles(monkeypatch) -> None:
    use_profiles(monkeypatch, SECOND, LISTED)


@pytest.fixture(autouse=True)
def collections(monkeypatch) -> list[tuple[int, str]]:
    """The recorded calls that ensure the vector collection."""
    calls: list[tuple[int, str]] = []

    async def _record(embedding_dim: int, collection_name: str) -> None:
        calls.append((embedding_dim, collection_name))

    monkeypatch.setattr(profile_workspace, "ensure_kagura_memories_collection", _record)
    return calls


async def _ensure(maker: Maker, uid: str) -> ProfileWorkspaceResult:
    async with maker() as db:
        return await ensure_profile_workspace(db, uid, "second")


@dataclass(frozen=True)
class _Rows:
    """The ids of what the account has of the profile."""

    live: list[UUID]
    ended: list[UUID]
    members: list[tuple[str, str]]
    contexts: list[UUID]  # live, named CONTEXT, in (created_at, id) order
    configs: list[UUID]  # their contexts

    def counts(self) -> tuple[int, int, int, int, int]:
        return (
            len(self.live),
            len(self.ended),
            len(self.members),
            len(self.contexts),
            len(self.configs),
        )


ONE_OF_EACH = (1, 0, 1, 1, 1)
NOTHING = (0, 0, 0, 0, 0)


async def _rows(maker: Maker, uid: str) -> _Rows:
    async with maker() as db:
        workspaces = (
            await db.execute(
                select(Workspace.id, Workspace.deleted_at).where(
                    Workspace.owner_user_id == uid, Workspace.host_profile_id == "second"
                )
            )
        ).all()
        ids = [row.id for row in workspaces]
        members = (
            await db.execute(
                select(WorkspaceMember.user_id, WorkspaceMember.role).where(
                    WorkspaceMember.workspace_id.in_(ids)
                )
            )
        ).all()
        contexts = list(
            await db.scalars(
                select(Context.id)
                .where(
                    Context.workspace_id.in_(ids),
                    Context.name == CONTEXT,
                    Context.deleted_at.is_(None),
                )
                .order_by(Context.created_at, Context.id)
            )
        )
        configs = list(
            await db.scalars(
                select(ContextSearchConfig.context_id).where(
                    ContextSearchConfig.context_id.in_(contexts)
                )
            )
        )
    return _Rows(
        live=[row.id for row in workspaces if row.deleted_at is None],
        ended=[row.id for row in workspaces if row.deleted_at is not None],
        members=[(m.user_id, m.role) for m in members],
        contexts=contexts,
        configs=configs,
    )


async def _assert_ready_on(
    maker: Maker, uid: str, result: ProfileWorkspaceResult
) -> tuple[UUID, UUID]:
    """``ready`` on the account's only workspace and context of the profile."""
    rows = await _rows(maker, uid)
    assert rows.counts() == ONE_OF_EACH
    assert result == ProfileWorkspaceResult(READY, rows.live[0], rows.contexts[0])
    return rows.live[0], rows.contexts[0]


async def _build(
    maker: Maker,
    uid: str,
    *,
    host_profile_id: str | None = "second",
    context: bool = False,
    config: bool = False,
    ended: bool = False,
    current: bool = False,
) -> tuple[UUID, UUID | None]:
    """A workspace of ``uid`` inserted directly, with the parts asked for."""
    workspace_id, context_id = uuid4(), uuid4() if context else None
    async with maker() as db:
        db.add(
            Workspace(
                id=workspace_id,
                name="built",
                owner_user_id=uid,
                plan_name="free",
                host_profile_id=host_profile_id,
                deleted_at=func.now() if ended else None,
            )
        )
        await db.flush()
        db.add(WorkspaceMember(workspace_id=workspace_id, user_id=uid, role=WorkspaceRole.OWNER))
        if context_id is not None:
            db.add(Context(id=context_id, workspace_id=workspace_id, name=CONTEXT, created_by=uid))
            await db.flush()
            if config:
                db.add(ContextSearchConfig(context_id=context_id))
        if current:
            await db.execute(
                update(User).where(User.user_id == uid).values(current_workspace_id=workspace_id)
            )
        await db.commit()
    return workspace_id, context_id


async def _create_context(maker: Maker, uid: str, workspace_id: UUID, name: str) -> UUID:
    """The owner creates a context through the normal route: the count check first."""
    async with maker() as db:
        assert await QuotaService(db).check_context_creation_allowed(workspace_id) == (True, None)
        context = await ContextService(db).create_context(
            workspace_id=workspace_id, name=name, created_by=uid, create_collection=False
        )
        return context.id


async def _live_names(maker: Maker, workspace_id: UUID) -> list[str]:
    async with maker() as db:
        return list(
            await db.scalars(
                select(Context.name)
                .where(Context.workspace_id == workspace_id, Context.deleted_at.is_(None))
                .order_by(Context.name)
            )
        )


async def _context_rows(maker: Maker, workspace_id: UUID) -> int:
    """How many contexts the workspace ever held."""
    async with maker() as db:
        return (
            await db.execute(select(func.count()).where(Context.workspace_id == workspace_id))
        ).scalar_one()


async def _current(maker: Maker, uid: str) -> UUID | None:
    async with maker() as db:
        return await db.scalar(select(User.current_workspace_id).where(User.user_id == uid))


async def _still_works(db: AsyncSession) -> None:
    assert (await db.execute(text("SELECT 1"))).scalar_one() == 1


@contextmanager
def _setting_values(**values: Any) -> Iterator[None]:
    """Run with ``values`` on the cached settings object."""
    settings = get_settings()
    saved = {name: getattr(settings, name) for name in values}
    for name, value in values.items():
        object.__setattr__(settings, name, value)
    try:
        yield
    finally:
        for name, value in saved.items():
            object.__setattr__(settings, name, value)


# --- the rows ---


@pytest.mark.asyncio(loop_scope="session")
async def test_a_first_call_prepares_everything_once(maker, user_id, collections) -> None:
    result = await _ensure(maker, user_id)
    workspace_id, context_id = await _assert_ready_on(maker, user_id, result)
    assert (await _rows(maker, user_id)).members == [(user_id, WorkspaceRole.OWNER)]

    async with maker() as db:
        workspace = await db.get_one(Workspace, workspace_id)
        context = await db.get_one(Context, context_id)
        config = (
            await db.scalars(
                select(ContextSearchConfig).where(ContextSearchConfig.context_id == context_id)
            )
        ).one()
    assert (workspace.name, workspace.plan_name) == ("Workspace", "free")
    assert (workspace.host_profile_id, workspace.kind) == ("second", "profile")
    assert (context.is_private, context.created_by) == (True, user_id)
    assert config.embedding_model == get_settings().embedding_model
    assert collections == [
        (
            config.embedding_dimensions,
            get_collection_name(config.embedding_model, config.embedding_dimensions),
        )
    ]


@pytest.mark.asyncio(loop_scope="session")
async def test_a_second_call_is_ready_without_a_lock_or_a_write(
    async_engine, maker, user_id, collections
) -> None:
    first = await _ensure(maker, user_id)
    with StatementRecorder(async_engine) as recorded:
        second = await _ensure(maker, user_id)
    assert second == first
    await _assert_ready_on(maker, user_id, second)
    assert recorded.statements
    for unwanted in ("advisory_xact_lock", " FOR ", "SAVEPOINT", "INSERT", "UPDATE", "DELETE"):
        assert not [s for s in recorded.statements if unwanted in s], unwanted
    assert len(collections) == 2 and collections[0] == collections[1]


@pytest.mark.asyncio(loop_scope="session")
@pytest.mark.parametrize("plan", ["free", "pro"])
async def test_the_plan_is_the_one_of_the_profile_entry(maker, user_id, monkeypatch, plan) -> None:
    use_profiles(
        monkeypatch, replace(SECOND, workspace=replace(SECOND.workspace, plan=plan)), LISTED
    )
    result = await _ensure(maker, user_id)
    assert result.status is READY
    async with maker() as db:
        control = Workspace(name="control", owner_user_id=user_id)
        db.add(control)
        await db.commit()
        control_id = control.id
    async with maker() as db:
        created = await db.get_one(Workspace, result.workspace_id)
        control = await db.get_one(Workspace, control_id)
        assert created.plan_name == plan
        for column in ("entitlement_source", "daily_api_limit", "weekly_api_limit"):
            assert getattr(created, column) == getattr(control, column), column


@pytest.mark.asyncio(loop_scope="session")
async def test_a_changed_plan_in_the_entry_leaves_the_workspace_alone(
    maker, user_id, monkeypatch
) -> None:
    first = await _ensure(maker, user_id)
    use_profiles(monkeypatch, replace(SECOND, workspace=replace(SECOND.workspace, plan="pro")))
    second = await _ensure(maker, user_id)
    assert second == first
    workspace_id, _ = await _assert_ready_on(maker, user_id, second)
    async with maker() as db:
        plan = await db.scalar(select(Workspace.plan_name).where(Workspace.id == workspace_id))
    assert plan == "free"


# --- the rest of the account ---


@pytest.mark.asyncio(loop_scope="session")
@pytest.mark.parametrize("has_current", [False, True])
async def test_the_current_workspace_is_not_touched(maker, user_id, has_current) -> None:
    before = None
    if has_current:
        before, _ = await _build(maker, user_id, host_profile_id=None, current=True)
    assert await _current(maker, user_id) == before
    await _assert_ready_on(maker, user_id, await _ensure(maker, user_id))
    assert await _current(maker, user_id) == before


@pytest.mark.asyncio(loop_scope="session")
@pytest.mark.parametrize("mode", ["off", "shadow", "enforce"])
async def test_an_owner_at_the_owned_workspace_cap_is_served(maker, user_id, mode) -> None:
    await _build(maker, user_id, host_profile_id=None, current=True)
    with slot_mode(mode):
        await _assert_ready_on(maker, user_id, await _ensure(maker, user_id))


@pytest.mark.asyncio(loop_scope="session")
async def test_a_pending_referral_grant_stays_pending(maker, user_id) -> None:
    referrer = await _add_account(maker)
    try:
        async with maker() as db:
            grant = ReferralGrant(
                referrer_user_id=referrer,
                referred_user_id=user_id,
                referrer_bonus_memories=100,
                referred_bonus_memories=100,
            )
            db.add(grant)
            await db.commit()
            grant_id = grant.id
        result = await _ensure(maker, user_id)
        await _assert_ready_on(maker, user_id, result)
        async with maker() as db:
            stored = await db.get_one(ReferralGrant, grant_id)
            assert (stored.referred_workspace_id, stored.referrer_workspace_id) == (None, None)
            workspace = await db.get_one(Workspace, result.workspace_id)
            assert workspace.referral_memory_bonus == 0
    finally:
        await _remove_account(maker, referrer)


# --- concurrency ---


@pytest.mark.asyncio(loop_scope="session")
async def test_parallel_first_calls_prepare_one_of_each(maker, user_id) -> None:
    results = await asyncio.gather(*(_ensure(maker, user_id) for _ in range(5)))
    rows = await _rows(maker, user_id)
    assert rows.counts() == ONE_OF_EACH
    assert await _context_rows(maker, rows.live[0]) == 1
    assert {r.workspace_id for r in results if r.workspace_id is not None} == {rows.live[0]}
    assert ENDED not in {r.status for r in results}
    await _assert_ready_on(maker, user_id, await _ensure(maker, user_id))


@pytest.mark.asyncio(loop_scope="session")
async def test_two_calls_released_together_are_both_ready(maker, user_id) -> None:
    async with maker() as holder:
        # Both calls read "no workspace" and wait here together.
        assert await workspace_slots.owner_slot_lock(holder, user_id, wait=True)
        tasks = [asyncio.create_task(_ensure(maker, user_id)) for _ in range(2)]
        await _until_both_wait(maker, tasks)
        await holder.rollback()
        first, second = await asyncio.gather(*tasks)
    assert first == second
    await _assert_ready_on(maker, user_id, first)


@pytest.mark.asyncio(loop_scope="session")
async def test_without_the_lock_the_index_keeps_one_workspace(maker, user_id, monkeypatch) -> None:
    """Negative control: the first lock of both calls is a no-op."""
    real_lock, real_read = profile_workspace.owner_slot_lock, profile_workspace._profile_workspaces
    at_the_lock, after_the_read = asyncio.Barrier(2), asyncio.Barrier(2)
    locks: dict[int, int] = {}
    reads: dict[int, int] = {}

    async def _first_is_no_lock(db, owner_user_id, *, wait):
        locks[id(db)] = locks.get(id(db), 0) + 1
        if locks[id(db)] > 1:
            return await real_lock(db, owner_user_id, wait=wait)
        await at_the_lock.wait()
        return True

    async def _read_together(db, owner_user_id, profile_id):
        found = await real_read(db, owner_user_id, profile_id)
        reads[id(db)] = reads.get(id(db), 0) + 1
        if reads[id(db)] == 2:
            # The read "under the lock": neither call has inserted yet.
            assert found == (None, False)
            await after_the_read.wait()
        return found

    monkeypatch.setattr(profile_workspace, "owner_slot_lock", _first_is_no_lock)
    monkeypatch.setattr(profile_workspace, "_profile_workspaces", _read_together)
    async with maker() as one, maker() as two:
        async with asyncio.timeout(20):
            first, second = await asyncio.gather(
                ensure_profile_workspace(one, user_id, "second"),
                ensure_profile_workspace(two, user_id, "second"),
            )
    # One of the two read a third time: after the refusal of the unique index.
    assert sorted(reads.values()) == [2, 3]
    rows = await _rows(maker, user_id)
    assert rows.counts() == ONE_OF_EACH
    assert {first.workspace_id, second.workspace_id} == {rows.live[0]}


@pytest.mark.asyncio(loop_scope="session")
async def test_without_the_lock_two_initial_contexts_are_created(
    maker, user_id, monkeypatch
) -> None:
    """Negative control: context names have no unique index, so only the lock
    keeps the initial context single."""
    workspace_id, _ = await _build(maker, user_id)
    real_read = ContextService.get_context_by_name_for_workspace
    before_insert = asyncio.Barrier(2)

    async def _no_lock(_db, _owner, *, wait):
        return True

    async def _read_together(self, *args, **kwargs):
        found = await real_read(self, *args, **kwargs)
        await before_insert.wait()
        return found

    with monkeypatch.context() as patched:
        patched.setattr(profile_workspace, "owner_slot_lock", _no_lock)
        patched.setattr(ContextService, "get_context_by_name_for_workspace", _read_together)
        async with asyncio.timeout(20):
            await asyncio.gather(_ensure(maker, user_id), _ensure(maker, user_id))

    rows = await _rows(maker, user_id)
    assert (rows.live, len(rows.contexts)) == ([workspace_id], 2)
    # With the lock back, the pick among them is deterministic.
    assert await _ensure(maker, user_id) == ProfileWorkspaceResult(
        READY, workspace_id, rows.contexts[0]
    )


# --- a busy lock ---


@pytest.mark.asyncio(loop_scope="session")
async def test_a_busy_owner_lock_answers_busy_and_creates_nothing(
    maker, user_id, monkeypatch
) -> None:
    monkeypatch.setattr(workspace_slots, "_WAIT_LOCK_TIMEOUT", "200ms")
    async with maker() as holder, maker() as db:
        assert await workspace_slots.owner_slot_lock(holder, user_id, wait=True)
        result = await ensure_profile_workspace(db, user_id, "second")
        assert result == ProfileWorkspaceResult(BUSY)
        await _still_works(db)
        assert (await _rows(maker, user_id)).counts() == NOTHING
        await holder.rollback()
        await _assert_ready_on(
            maker, user_id, await ensure_profile_workspace(db, user_id, "second")
        )


@pytest.mark.asyncio(loop_scope="session")
async def test_a_busy_owner_lock_after_the_workspace_answers_incomplete(
    maker, user_id, monkeypatch
) -> None:
    monkeypatch.setattr(workspace_slots, "_WAIT_LOCK_TIMEOUT", "200ms")
    workspace_id, _ = await _build(maker, user_id)
    async with maker() as holder, maker() as db:
        assert await workspace_slots.owner_slot_lock(holder, user_id, wait=True)
        result = await ensure_profile_workspace(db, user_id, "second")
        assert result == ProfileWorkspaceResult(INCOMPLETE, workspace_id)
        await _still_works(db)
        assert (await _rows(maker, user_id)).counts() == (1, 0, 1, 0, 0)
        await holder.rollback()
        result = await ensure_profile_workspace(db, user_id, "second")
    assert await _assert_ready_on(maker, user_id, result) == (workspace_id, result.context_id)


@pytest.mark.asyncio(loop_scope="session")
async def test_a_context_added_while_waiting_is_taken_and_completed_without_the_lock(
    maker, user_id, monkeypatch
) -> None:
    """The read under the lock finds it. The lock is released before the search
    settings are written: that step may take another advisory lock."""
    workspace_id, _ = await _build(maker, user_id)
    context_id = uuid4()
    real_lock = profile_workspace.owner_slot_lock
    real_chunks = profile_workspace.new_context_content_chunks
    lock_was_free: list[bool] = []

    async def _lock_after_another_call(db, owner_user_id, *, wait):
        async with maker() as other:
            other.add(
                Context(id=context_id, workspace_id=workspace_id, name=CONTEXT, created_by=user_id)
            )
            await other.commit()
        return await real_lock(db, owner_user_id, wait=wait)

    async def _probe_the_lock(*args, **kwargs):
        async with maker() as other:
            lock_was_free.append(
                await workspace_slots.owner_slot_lock(other, user_id, wait=False, tries=1)
            )
        return await real_chunks(*args, **kwargs)

    async def _not_called(*_args, **_kwargs):
        pytest.fail("the context exists")

    monkeypatch.setattr(profile_workspace, "owner_slot_lock", _lock_after_another_call)
    monkeypatch.setattr(profile_workspace, "new_context_content_chunks", _probe_the_lock)
    monkeypatch.setattr(ContextService, "create_context", _not_called)
    found = await _assert_ready_on(maker, user_id, await _ensure(maker, user_id))
    assert found == (workspace_id, context_id)
    assert lock_was_free == [True]


# --- partial states and failures ---


@pytest.mark.asyncio(loop_scope="session")
@pytest.mark.parametrize(
    ("context", "config"),
    [(False, False), (True, False), (True, True)],
    ids=["workspace", "context", "search-settings"],
)
async def test_each_partial_state_is_completed_on_the_same_rows(
    maker, user_id, collections, context, config
) -> None:
    workspace_id, context_id = await _build(maker, user_id, context=context, config=config)
    found = await _assert_ready_on(maker, user_id, await _ensure(maker, user_id))
    assert found == (workspace_id, context_id or found[1])
    assert len(collections) == 1


@pytest.mark.asyncio(loop_scope="session")
async def test_a_failure_after_the_context_row_answers_incomplete_then_ready(
    maker, user_id, monkeypatch
) -> None:
    async def _fails(*_args, **_kwargs):
        raise RuntimeError("not available")

    async with maker() as db:
        with monkeypatch.context() as patched:
            # The one ``create_context`` calls, and the one of the repair.
            patched.setattr(content_chunk_policy, "new_context_content_chunks", _fails)
            patched.setattr(profile_workspace, "new_context_content_chunks", _fails)
            failed = await ensure_profile_workspace(db, user_id, "second")
        rows = await _rows(maker, user_id)
        assert rows.counts() == (1, 0, 1, 1, 0)
        assert failed == ProfileWorkspaceResult(INCOMPLETE, rows.live[0])
        await _still_works(db)
        result = await ensure_profile_workspace(db, user_id, "second")
    assert await _assert_ready_on(maker, user_id, result) == (rows.live[0], rows.contexts[0])


@pytest.mark.asyncio(loop_scope="session")
async def test_a_failure_of_the_context_creation_alone_is_completed_in_the_same_call(
    maker, user_id, monkeypatch
) -> None:
    """The context row is committed, ``create_context`` then fails: the call
    goes on with that row."""

    async def _fails(*_args, **_kwargs):
        raise RuntimeError("not available")

    monkeypatch.setattr(content_chunk_policy, "new_context_content_chunks", _fails)
    await _assert_ready_on(maker, user_id, await _ensure(maker, user_id))


@pytest.mark.asyncio(loop_scope="session")
async def test_a_failure_before_the_context_row_answers_incomplete_then_ready(
    maker, user_id, monkeypatch
) -> None:
    async def _fails(*_args, **_kwargs):
        raise RuntimeError("not available")

    with monkeypatch.context() as patched:
        patched.setattr(ContextService, "create_context", _fails)
        failed = await _ensure(maker, user_id)
    rows = await _rows(maker, user_id)
    assert rows.counts() == (1, 0, 1, 0, 0)
    assert failed == ProfileWorkspaceResult(INCOMPLETE, rows.live[0])
    found = await _assert_ready_on(maker, user_id, await _ensure(maker, user_id))
    assert found[0] == rows.live[0]


@pytest.mark.asyncio(loop_scope="session")
async def test_a_failed_collection_answers_incomplete_then_ready(
    maker, user_id, monkeypatch
) -> None:
    async def _fails(*_args, **_kwargs):
        raise RuntimeError("not available")

    async with maker() as db:
        with monkeypatch.context() as patched:
            patched.setattr(profile_workspace, "ensure_kagura_memories_collection", _fails)
            failed = await ensure_profile_workspace(db, user_id, "second")
        rows = await _rows(maker, user_id)
        assert rows.counts() == ONE_OF_EACH
        assert failed == ProfileWorkspaceResult(INCOMPLETE, rows.live[0])
        await _still_works(db)
        result = await ensure_profile_workspace(db, user_id, "second")
    assert await _assert_ready_on(maker, user_id, result) == (rows.live[0], rows.contexts[0])


@pytest.mark.asyncio(loop_scope="session")
@pytest.mark.parametrize("other_model", [False, True], ids=["defaults", "other-model-chunks-on"])
async def test_the_repaired_search_settings_row_equals_a_created_one(
    maker, user_id, other_model
) -> None:
    settings = get_settings()
    values: dict[str, Any] = {}
    if other_model:
        model = next(m for m in EMBEDDING_MODEL_REGISTRY if m != settings.embedding_model)
        values = {"embedding_model": model, "default_content_chunks_enabled": True}
    workspace_id, context_id = await _build(maker, user_id, context=True)
    with _setting_values(**values):
        async with maker() as db:
            control = await ContextService(db).create_context(
                workspace_id=workspace_id,
                name="control",
                created_by=user_id,
                create_collection=False,
            )
            control_id = control.id
        result = await _ensure(maker, user_id)
        expected_model = settings.embedding_model
    assert result == ProfileWorkspaceResult(READY, workspace_id, context_id)

    table = ContextSearchConfig.__table__
    async with maker() as db:
        rows = {
            row["context_id"]: dict(row)
            for row in (
                await db.execute(
                    select(table).where(table.c.context_id.in_([control_id, context_id]))
                )
            ).mappings()
        }
    created, repaired = rows[control_id], rows[context_id]
    assert created["embedding_model"] == expected_model
    enabled_at = "content_chunks_enabled_at"
    assert (created[enabled_at] is None) == (repaired[enabled_at] is None) == (not other_model)
    for own in ("id", "context_id", "created_at", "updated_at", enabled_at):
        created.pop(own)
        repaired.pop(own)
    assert repaired == created


# --- a workspace that already held a context ---


@pytest.fixture
def deletable(monkeypatch) -> None:
    """No vector store runs here: a context deletion removes no points."""

    async def _nothing(*_args, **_kwargs) -> None:
        return None

    monkeypatch.setattr(ContextService, "_remove_context_points", _nothing)


async def _delete_context(maker: Maker, uid: str, context_id: UUID) -> None:
    async with maker() as db:
        await ContextService(db).delete_context(uid, context_id)


@pytest.mark.asyncio(loop_scope="session")
async def test_the_owners_own_context_is_taken_and_none_is_added(maker, user_id) -> None:
    """The state an ``incomplete`` call leaves, then the owner uses the one
    context the plan allows."""
    workspace_id, _ = await _build(maker, user_id)
    own = await _create_context(maker, user_id, workspace_id, "work")
    for _ in range(2):
        assert await _ensure(maker, user_id) == ProfileWorkspaceResult(READY, workspace_id, own)
    assert await _live_names(maker, workspace_id) == ["work"]


@pytest.mark.asyncio(loop_scope="session")
async def test_a_context_of_the_owner_added_while_waiting_is_taken(
    maker, user_id, monkeypatch
) -> None:
    """The decision is taken under the lock, not on the read before it."""
    workspace_id, _ = await _build(maker, user_id)
    real_lock = profile_workspace.owner_slot_lock
    own: list[UUID] = []

    async def _lock_after_the_owner(db, owner_user_id, *, wait):
        own.append(await _create_context(maker, user_id, workspace_id, "work"))
        return await real_lock(db, owner_user_id, wait=wait)

    monkeypatch.setattr(profile_workspace, "owner_slot_lock", _lock_after_the_owner)
    result = await _ensure(maker, user_id)
    assert result == ProfileWorkspaceResult(READY, workspace_id, own[0])
    assert await _live_names(maker, workspace_id) == ["work"]


async def _settings_rows(maker: Maker, context_id: UUID) -> int:
    async with maker() as db:
        found = await db.scalar(
            select(func.count())
            .select_from(ContextSearchConfig)
            .where(ContextSearchConfig.context_id == context_id)
        )
    return found or 0


@pytest.mark.asyncio(loop_scope="session")
@pytest.mark.parametrize("same_time", [False, True], ids=["older", "same-time"])
async def test_the_first_context_is_taken_and_completed_whatever_its_name(
    maker, user_id, collections, same_time: bool
) -> None:
    """One of the configured name that came later is not; equal times go by the id."""
    workspace_id, _ = await _build(maker, user_id)
    base = utcnow()
    first, later = sorted([uuid4(), uuid4()])
    async with maker() as db:
        for context_id, name, age in ((later, CONTEXT, 1), (first, "work", 2)):
            db.add(
                Context(
                    id=context_id,
                    workspace_id=workspace_id,
                    name=name,
                    created_by=user_id,
                    created_at=base - timedelta(days=0 if same_time else age),
                )
            )
        await db.commit()
    for _ in range(2):
        assert await _ensure(maker, user_id) == ProfileWorkspaceResult(READY, workspace_id, first)
    assert await _live_names(maker, workspace_id) == sorted([CONTEXT, "work"])
    # What a half-prepared context lacks is added to the target and to no other one.
    assert [await _settings_rows(maker, c) for c in (first, later)] == [1, 0]
    assert len(collections) == 2


@pytest.mark.asyncio(loop_scope="session")
async def test_a_deleted_first_context_is_followed_by_no_other(maker, user_id, collections) -> None:
    workspace_id, _ = await _build(maker, user_id)
    base = utcnow()
    async with maker() as db:
        for name, age, deleted in ((CONTEXT, 1, False), ("older", 2, False), ("gone", 3, True)):
            db.add(
                Context(
                    workspace_id=workspace_id,
                    name=name,
                    created_by=user_id,
                    created_at=base - timedelta(days=age),
                    deleted_at=base if deleted else None,
                )
            )
        await db.commit()
    assert await _ensure(maker, user_id) == ProfileWorkspaceResult(READY, workspace_id, None)
    assert await _live_names(maker, workspace_id) == sorted([CONTEXT, "older"])
    assert collections == []


@pytest_asyncio.fixture(loop_scope="session")
async def creator(maker) -> AsyncIterator[str]:
    """Another account, which made the first context."""
    uid = await _add_account(maker)
    yield uid
    await _remove_account(maker, uid)


async def _first_context_of(maker: Maker, uid: str, creator: str) -> tuple[UUID, UUID]:
    """A workspace of ``uid`` whose first context is private to ``creator``."""
    workspace_id, context_id = await _build(maker, uid, context=True)
    assert context_id is not None
    async with maker() as db:
        await db.execute(
            update(Context)
            .where(Context.id == context_id)
            .values(created_by=creator, is_private=True)
        )
        await db.commit()
    return workspace_id, context_id


@pytest.mark.asyncio(loop_scope="session")
async def test_a_first_context_private_to_another_person_is_answered_as_none(
    maker, user_id, creator, collections
) -> None:
    """As the requests see it. A restore does not help, a change of its creator does."""
    workspace_id, context_id = await _first_context_of(maker, user_id, creator)
    nothing = ProfileWorkspaceResult(READY, workspace_id, None)
    assert await _ensure(maker, user_id) == nothing
    async with maker() as db:
        fixed = await profile_workspace.profile_fixed_context(
            db, user_id, workspace_id, host_profile="second"
        )
        assert fixed == (None, True)
        with pytest.raises(ConflictError, match="is not deleted"):
            await restore_deleted_context(db, context_id, dry_run=False, actor_id="t")
    assert await _settings_rows(maker, context_id) == 0
    assert (await _context_rows(maker, workspace_id), collections) == (1, [])

    async with maker() as db:
        await transfer_context_creator(
            db,
            from_user_id=creator,
            to_user_id=user_id,
            workspace_id=workspace_id,
            dry_run=False,
        )
        await db.commit()
    await _assert_ready_on(maker, user_id, await _ensure(maker, user_id))


@pytest.mark.asyncio(loop_scope="session")
async def test_a_first_context_of_a_linked_account_is_the_persons_own(
    maker, user_id, creator
) -> None:
    await _first_context_of(maker, user_id, creator)
    group = uuid4()
    async with maker() as db:
        db.add_all(IdentityLink(group_id=group, user_id=uid) for uid in (user_id, creator))
        await db.commit()
    await _assert_ready_on(maker, user_id, await _ensure(maker, user_id))


@pytest.mark.asyncio(loop_scope="session")
async def test_a_removed_initial_context_is_not_created_again(maker, user_id, deletable) -> None:
    first = await _ensure(maker, user_id)
    workspace_id, initial = await _assert_ready_on(maker, user_id, first)
    await _delete_context(maker, user_id, initial)

    for _ in range(2):
        assert await _ensure(maker, user_id) == ProfileWorkspaceResult(READY, workspace_id, None)
    assert await _live_names(maker, workspace_id) == []

    # Another context does not take its place.
    await _create_context(maker, user_id, workspace_id, "work")
    assert await _ensure(maker, user_id) == ProfileWorkspaceResult(READY, workspace_id, None)
    assert await _live_names(maker, workspace_id) == ["work"]

    # Restored, it is the target again.
    async with maker() as db:
        await restore_deleted_context(db, initial, dry_run=False, actor_id="t")
    assert await _ensure(maker, user_id) == first
    assert await _context_rows(maker, workspace_id) == 2


@pytest.mark.asyncio(loop_scope="session")
async def test_a_changed_initial_context_name_adds_nothing(maker, user_id, monkeypatch) -> None:
    first = await _ensure(maker, user_id)
    workspace_id, _ = await _assert_ready_on(maker, user_id, first)
    use_profiles(
        monkeypatch,
        replace(SECOND, workspace=replace(SECOND.workspace, initial_context_name="other")),
    )
    assert await _ensure(maker, user_id) == first
    assert await _live_names(maker, workspace_id) == [CONTEXT]


# --- ended, and an account that is gone ---


@pytest.mark.asyncio(loop_scope="session")
async def test_only_a_soft_deleted_workspace_answers_ended(maker, user_id) -> None:
    ended_id, _ = await _build(maker, user_id, ended=True)
    async with maker() as db, maker() as other:
        result = await ensure_profile_workspace(db, user_id, "second")
        assert result == ProfileWorkspaceResult(ENDED)
        assert await workspace_slots.owner_slot_lock(other, user_id, wait=False)
        await other.rollback()
    rows = await _rows(maker, user_id)
    assert (rows.live, rows.ended, rows.contexts) == ([], [ended_id], [])

    live_id, _ = await _build(maker, user_id)
    result = await _ensure(maker, user_id)
    rows = await _rows(maker, user_id)
    assert (rows.live, rows.ended, len(rows.contexts)) == ([live_id], [ended_id], 1)
    assert result == ProfileWorkspaceResult(READY, live_id, rows.contexts[0])


@pytest.mark.asyncio(loop_scope="session")
async def test_a_workspace_deleted_between_the_two_locks_answers_ended(
    maker, user_id, monkeypatch
) -> None:
    """The first read finds it live; the read under the second lock does not."""
    workspace_id, _ = await _build(maker, user_id)
    real_lock = profile_workspace.owner_slot_lock

    async def _lock_after_a_deletion(db, owner_user_id, *, wait):
        async with maker() as other:
            workspace = await lock_workspace_for_update(other, workspace_id)
            workspace.deleted_at = func.now()
            await other.commit()
        return await real_lock(db, owner_user_id, wait=wait)

    monkeypatch.setattr(profile_workspace, "owner_slot_lock", _lock_after_a_deletion)
    async with maker() as db, maker() as other:
        result = await ensure_profile_workspace(db, user_id, "second")
        assert result == ProfileWorkspaceResult(ENDED)
        # The owner lock is free again.
        assert await workspace_slots.owner_slot_lock(other, user_id, wait=False, tries=1)
        await other.rollback()
    assert await _context_rows(maker, workspace_id) == 0
    assert (await _rows(maker, user_id)).ended == [workspace_id]


@pytest.mark.asyncio(loop_scope="session")
async def test_a_deletion_in_progress_is_waited_for(async_engine, maker, user_id) -> None:
    """The deletion holds the workspace row and has not committed: the call
    waits on the row and creates nothing. It holds the owner lock then, which
    the deletion takes only after its commit."""
    workspace_id, _ = await _build(maker, user_id)
    with _LockTrace(async_engine) as trace:
        async with maker() as deletion, maker() as db:
            workspace = await lock_workspace_for_update(deletion, workspace_id)
            pid = await _pid(db)
            call = asyncio.create_task(ensure_profile_workspace(db, user_id, "second"))
            await _done_or_blocked(maker, call, lambda: pid)
            waited = not call.done()
            workspace.deleted_at = func.now()
            await deletion.commit()
            result = await call
    assert waited
    assert result == ProfileWorkspaceResult(ENDED)
    assert await _context_rows(maker, workspace_id) == 0
    _assert_global_order(trace)


@pytest.mark.asyncio(loop_scope="session")
async def test_an_account_deleted_while_waiting_raises_and_writes_nothing(
    maker, user_id, monkeypatch
) -> None:
    async def _lock_after_an_erasure(_db, _owner, *, wait):
        async with maker() as other:
            await other.execute(delete(User).where(User.user_id == user_id))
            await other.commit()
        return True

    monkeypatch.setattr(profile_workspace, "owner_slot_lock", _lock_after_an_erasure)
    async with maker() as db:
        with pytest.raises(NotFoundException) as excinfo:
            await ensure_profile_workspace(db, user_id, "second")
        assert user_id not in str(excinfo.value)
        await _still_works(db)
    assert (await _rows(maker, user_id)).counts() == NOTHING


# --- beside the standard side ---


@pytest.mark.asyncio(loop_scope="session")
async def test_a_first_sign_in_and_an_allocation_together_end_with_one_of_each_kind(
    maker, user_id
) -> None:
    async def _sign_in() -> None:
        async with maker() as db:
            await WorkspaceService(db).ensure_personal_workspace(
                user_id=user_id, email=f"{user_id}@allocation.invalid"
            )

    async with maker() as holder:
        assert await workspace_slots.owner_slot_lock(holder, user_id, wait=True)
        tasks: list[asyncio.Task[Any]] = [
            asyncio.create_task(_sign_in()),
            asyncio.create_task(_ensure(maker, user_id)),
        ]
        await _until_both_wait(maker, tasks)
        await holder.rollback()
        await asyncio.gather(*tasks)

    async with maker() as db:
        standard = list(
            await db.scalars(
                select(Workspace.id).where(
                    Workspace.owner_user_id == user_id,
                    Workspace.host_profile_id.is_(None),
                    Workspace.deleted_at.is_(None),
                )
            )
        )
    assert standard == [await _current(maker, user_id)]
    await _assert_ready_on(maker, user_id, await _ensure(maker, user_id))


@pytest.mark.asyncio(loop_scope="session")
async def test_the_locks_are_taken_in_the_global_order(async_engine, maker, user_id) -> None:
    async def _manual_creation() -> None:
        """What ``POST /api/v1/workspaces`` does."""
        async with maker() as db:
            allowed, _ = await QuotaService(db).check_workspace_creation_allowed(user_id)
            if allowed:
                await WorkspaceService(db).create_workspace(name="Manual", owner_user_id=user_id)

    with _LockTrace(async_engine) as trace:
        async with asyncio.timeout(30):
            result, _ = await asyncio.gather(_ensure(maker, user_id), _manual_creation())
            assert result.status is READY
            async with maker() as db:
                # Back to a partial state: the workspace without its context.
                await db.execute(delete(Context).where(Context.id == result.context_id))
                await db.commit()
            again = await _ensure(maker, user_id)
    await _assert_ready_on(maker, user_id, again)
    assert again.workspace_id == result.workspace_id

    _assert_global_order(trace)
    waiting = [tx for tx in trace.kinds() if ("owner_slot", False) in tx]
    # The allocation twice, the creation gate, the partial state.
    assert len(waiting) == 4, trace.kinds()
    assert all(tx[0] == ("owner_slot", False) for tx in waiting), waiting
