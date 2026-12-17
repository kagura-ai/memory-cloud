"""rollback_session and the plan's memory limit (#3223), against Postgres.

An un-forget puts a curated memory back on the plan's count, so the rollback
asks the gate ``restore_memory`` asks (``QuotaService.check_memory_quota``,
under the workspace row lock it holds from before the memory rows to the
commit). An un-forget that does not fit is ``blocked``: its events stay
unhandled, the rollback stays ``in_progress`` and the next call, once space
was freed, restores it. The session's own creations are forgotten first, so
the space they free counts in the same call; a failed forget earns nothing.

1. At the limit: every un-forget blocked, the rows stay deleted, nothing handled.
2. Freeing k slots restores k; freeing the rest completes the rollback.
3. The session's own creations make room in the same call.
4. A failed forget chunk makes no room.
5. Live rows come first in a capped batch, so older forgets free room for newer un-forgets.
6. The dry run forecasts the same items and takes no lock.
7. Values and an un-forget of one memory are blocked whole.
8. Stored turns ignore the memory cap.
9. A concurrent create for the last slot: exactly one wins, no deadlock.
10. The window mode blocks, then continues the same record.
11. A repeated blocked call changes no memory.
12. A workspace already over its limit.
13. An erased author's row keeps its embedding sentinel; others are ``pending``.
14. Work behind the event cap keeps the reply out of ``blocked`` until only
    blocked items remain.
15. A stored turn runs before a curated un-forget, so the time box never
    defers it behind a refusal.
16. A stored turn is kept ahead of curated un-forgets under the per-call
    un-forget cap, so refused ones never hold it back.
17. A stored turn's tombstone is read before curated ones under the event
    cap, so a full batch of blocked curated un-forgets never hides it.

The vector store and the permission check are stubbed. Every seeded row goes
with its workspace. Needs the DB container.
"""

from __future__ import annotations

import asyncio
import uuid
from collections.abc import AsyncIterator
from datetime import timedelta
from typing import Any
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
import pytest_asyncio
from sqlalchemy import delete, func, select, text, update
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession, async_sessionmaker

from auth.agent_scope import set_agent_scope
from config.constants import ERASED_AUTHOR_EMBEDDING_ERROR
from models.auth import Context, User, Workspace
from models.memory import TURN_SOURCE, Memory, MemoryRevision, MemorySessionRollback
from services import session_rollback as sr
from services.quota_service import QuotaService
from services.write_provenance import SessionPrincipal
from tests.integration.test_session_rollback_db import World
from utils.datetime import utcnow
from utils.exceptions import QuotaExceededError

pytestmark = pytest.mark.asyncio(loop_scope="session")

TIMEOUT = 10


def _maker(engine: AsyncEngine) -> async_sessionmaker[AsyncSession]:
    return async_sessionmaker(engine, class_=AsyncSession, expire_on_commit=False)


@pytest_asyncio.fixture(loop_scope="session")
async def world(async_engine: AsyncEngine) -> AsyncIterator[World]:
    tag = uuid.uuid4().hex[:8]
    owner, member = f"owner-{tag}", f"member-{tag}"
    ws_id, ctx_id = uuid.uuid4(), uuid.uuid4()
    async with _maker(async_engine)() as session:
        session.add(User(user_id=owner, email=f"{owner}@example.com"))
        await session.flush()
        session.add(Workspace(id=ws_id, name=f"ws-{tag}", owner_user_id=owner))
        await session.flush()
        # Private, so a stored turn may come back too.
        session.add(
            Context(id=ctx_id, workspace_id=ws_id, name="cap", created_by=owner, is_private=True)
        )
        await session.commit()
        try:
            yield World(
                workspace_id=ws_id,
                context_id=ctx_id,
                owner=owner,
                member=member,
                agent=uuid.uuid4(),
                session=session,
            )
        finally:
            set_agent_scope(None)
            await session.rollback()
            await session.execute(delete(Memory).where(Memory.workspace_id == ws_id))
            await session.execute(delete(Workspace).where(Workspace.id == ws_id))
            await session.execute(delete(User).where(User.user_id == owner))
            await session.commit()


@pytest.fixture(autouse=True)
def _stubs() -> Any:
    with (
        patch(
            "services.permission_service.PermissionService.can_access_memory",
            AsyncMock(return_value=True),
        ),
        patch("db.qdrant.delete_points_from_qdrant", AsyncMock()),
        patch("services.embedding_service.EmbeddingService", MagicMock()),
        patch("db.qdrant.update_memory_payload_in_qdrant", AsyncMock()),
    ):
        yield


def _limit(memory_limit: int) -> Any:
    from services.effective_quota_service import EffectiveQuotaService

    original = EffectiveQuotaService.get_effective_quotas

    async def quotas(self: Any, workspace_id: uuid.UUID) -> dict[str, Any]:
        return {**await original(self, workspace_id), "memory_limit": memory_limit}

    return patch.object(EffectiveQuotaService, "get_effective_quotas", quotas)


async def _rollback(
    world: World,
    *,
    dry_run: bool = False,
    session: AsyncSession | None = None,
    scope: sr.SessionScope | None = None,
) -> sr.RollbackResult:
    return await sr.rollback_session(
        session or world.session,
        scope=scope or sr.SessionScope(world.context_id, "S1", SessionPrincipal(world.owner, None)),
        workspace_id=world.workspace_id,
        requested_by=world.owner,
        dry_run=dry_run,
        classify=lambda exc: "internal_error",
        new_correlation_id=lambda: "corr-test",
    )


async def _live(world: World) -> int:
    return int(
        await world.session.scalar(
            select(func.count()).where(
                Memory.workspace_id == world.workspace_id,
                Memory.deleted_at.is_(None),
                Memory.source.is_distinct_from(TURN_SOURCE),
            )
        )
        or 0
    )


async def _forgotten_by_s1(world: World, n: int) -> list[uuid.UUID]:
    """``n`` memories written earlier, forgotten by S1."""
    ids = [await world.create(world.member, None) for _ in range(n)]
    for memory_id in ids:
        await world.forget(memory_id, world.owner, "S1")
    await world.session.commit()
    return ids


async def _fill(world: World, n: int) -> list[uuid.UUID]:
    """``n`` live memories another member wrote since."""
    ids = [await world.create(world.member, None) for _ in range(n)]
    await world.session.commit()
    return ids


async def _free(world: World, ids: list[uuid.UUID]) -> None:
    for memory_id in ids:
        await world.forget(memory_id, world.member, None)
    await world.session.commit()


async def _unhandled(world: World, ids: list[uuid.UUID]) -> int:
    return int(
        await world.session.scalar(
            select(func.count()).where(
                MemoryRevision.memory_id.in_(ids),
                MemoryRevision.session_id == "S1",
                MemoryRevision.undone_by.is_(None),
            )
        )
        or 0
    )


def _blocked_ids(result: sr.RollbackResult) -> set[str]:
    return {item["memory_id"] for item in result.summary["blocked_items"]}


async def test_at_the_limit_every_unforget_is_blocked_and_left_unhandled(world: World) -> None:
    forgotten = await _forgotten_by_s1(world, 3)
    await _fill(world, 3)

    with _limit(3):
        result = await _rollback(world)
    await world.session.commit()

    assert result.errors == []
    assert result.status == "in_progress"
    assert result.summary["restored"] == 0
    assert result.summary["blocked"] == 3
    assert _blocked_ids(result) == {str(m) for m in forgotten}
    assert all(i["cause"] == "memory_limit" for i in result.summary["blocked_items"])
    assert (result.events, result.remaining) == (0, 3)
    assert result.items == []
    assert result.memory_cap is not None
    assert (result.memory_cap["current"], result.memory_cap["limit"]) == (3, 3)
    assert result.memory_cap["remedies"][0] == "cleanup"
    for memory_id in forgotten:
        assert (await world.row(memory_id))["deleted_at"] is not None
    assert await _unhandled(world, forgotten) == 3
    record = await world.session.get(MemorySessionRollback, result.rollback_id)
    assert record is not None and record.status == "in_progress"
    assert "blocked" not in (record.summary or {})  # retries do not inflate totals


async def test_freeing_space_restores_as_many_and_then_completes(world: World) -> None:
    forgotten = await _forgotten_by_s1(world, 3)
    filled = await _fill(world, 3)

    with _limit(3):
        await _rollback(world)
        await world.session.commit()
        await _free(world, filled[:1])
        second = await _rollback(world)
        await world.session.commit()
        assert (second.summary["restored"], second.summary["blocked"]) == (1, 2)
        assert second.status == "in_progress" and second.remaining == 2

        await _free(world, filled[1:])
        third = await _rollback(world)
        await world.session.commit()

    assert (third.summary["restored"], third.summary["blocked"]) == (2, 0)
    assert third.status == "completed" and third.remaining == 0
    assert third.memory_cap is None
    assert third.totals["restored"] == 3
    for memory_id in forgotten:
        assert (await world.row(memory_id))["deleted_at"] is None


async def test_the_sessions_own_creations_make_room_in_the_same_call(world: World) -> None:
    forgotten = await _forgotten_by_s1(world, 2)
    created = [await world.create(world.owner, "S1") for _ in range(2)]
    await _fill(world, 1)
    await world.session.commit()

    with _limit(await _live(world)):
        result = await _rollback(world)
    await world.session.commit()

    assert result.errors == []
    assert result.summary["forgotten"] == 2 and result.summary["restored"] == 2
    assert result.summary["blocked"] == 0 and result.status == "completed"
    for memory_id in forgotten:
        assert (await world.row(memory_id))["deleted_at"] is None
    for memory_id in created:
        assert (await world.row(memory_id))["deleted_at"] is not None


async def test_a_failed_forget_chunk_makes_no_room(world: World) -> None:
    from services.memory_service import MemoryService

    forgotten = await _forgotten_by_s1(world, 2)
    created = [await world.create(world.owner, "S1") for _ in range(2)]
    await world.session.commit()

    with (
        _limit(await _live(world)),
        patch.object(
            MemoryService, "_soft_delete_chunk", AsyncMock(side_effect=ConnectionError("down"))
        ),
    ):
        result = await _rollback(world)
    await world.session.commit()

    assert result.summary["failed"] == 2 and result.summary["blocked"] == 2
    assert result.status == "partial"
    for memory_id in forgotten:
        assert (await world.row(memory_id))["deleted_at"] is not None
    for memory_id in created:
        assert (await world.row(memory_id))["deleted_at"] is None


async def test_live_rows_come_before_tombstones_in_a_capped_batch(world: World) -> None:
    """The session created m1 before it forgot p1 and p2. Newest-first alone
    would take the two tombstones (both blocked) and leave m1 behind."""
    p1, p2 = await _fill(world, 2)
    m1 = await world.create(world.owner, "S1")
    await world.forget(p1, world.owner, "S1")
    await world.forget(p2, world.owner, "S1")
    await world.session.commit()
    await _fill(world, 1)

    with _limit(await _live(world)), patch.object(sr, "MAX_ROLLBACK_EVENTS_PER_CALL", 2):
        first = await _rollback(world)
        await world.session.commit()
        assert first.summary["forgotten"] == 1 and first.summary["restored"] == 1
        assert (await world.row(m1))["deleted_at"] is not None
        assert (await world.row(p2))["deleted_at"] is None  # the newest tombstone
        second = await _rollback(world)
        await world.session.commit()

    assert _blocked_ids(second) == {str(p1)}
    assert second.status == "in_progress"


async def test_the_dry_run_forecasts_the_blocked_items_without_a_lock(world: World) -> None:
    forgotten = await _forgotten_by_s1(world, 3)
    await _fill(world, 2)

    with _limit(3):
        plan = await _rollback(world, dry_run=True)
        locked = await world.session.scalar(
            text(
                "SELECT count(*) FROM pg_locks l JOIN pg_class c ON c.oid = l.relation "
                "WHERE l.pid = pg_backend_pid() AND c.relname = 'workspaces' "
                "AND l.mode = 'RowShareLock'"
            )
        )
        await world.session.rollback()
        result = await _rollback(world)
    await world.session.commit()

    assert locked == 0
    assert sr.plan_counts(plan.items) == {
        "forget": 0,
        "restore": 0,
        "unforget": 1,
        "skip": 0,
        "blocked": 2,
    }
    planned_blocked = {str(i.memory_id) for i in plan.items if i.action == "blocked"}
    assert all(i.cause == "memory_limit" for i in plan.items if i.action == "blocked")
    assert (plan.events, plan.remaining) == (1, 2)
    assert plan.memory_cap is not None
    assert (plan.memory_cap["current"], plan.memory_cap["limit"]) == (2, 3)
    assert plan.memory_cap["remedies"][0] == "cleanup"
    assert _blocked_ids(result) == planned_blocked
    assert result.summary["restored"] == 1
    assert {str(m) for m in forgotten} - planned_blocked == {str(i.memory_id) for i in result.items}


async def test_values_and_an_unforget_are_blocked_whole(world: World) -> None:
    (memory_id,) = await _fill(world, 1)
    await world.update(memory_id, world.owner, "S1", summary="edited by S1")
    await world.forget(memory_id, world.owner, "S1")
    await world.session.commit()
    await _fill(world, 1)

    with _limit(await _live(world)):
        result = await _rollback(world)
    await world.session.commit()

    assert _blocked_ids(result) == {str(memory_id)}
    assert result.summary["updated_restored"] == 0
    row = await world.row(memory_id)
    assert row["deleted_at"] is not None and row["summary"] == "edited by S1"
    assert await _unhandled(world, [memory_id]) == 2


async def test_a_stored_turn_ignores_the_memory_cap(world: World) -> None:
    turn = await world.create(world.owner, None, type="conversation", source=TURN_SOURCE)
    note = await world.create(world.owner, None)
    await world.forget(turn, world.owner, "S1")
    await world.forget(note, world.owner, "S1")
    await world.session.commit()

    with _limit(await _live(world)):
        plan = await _rollback(world, dry_run=True)
        await world.session.rollback()
        result = await _rollback(world)
    await world.session.commit()

    assert {(i.memory_id, i.action) for i in plan.items} == {
        (turn, sr.ACTION_UNFORGET),
        (note, sr.ACTION_BLOCKED),
    }
    assert result.summary["restored"] == 1 and _blocked_ids(result) == {str(note)}
    assert (await world.row(turn))["deleted_at"] is None
    assert (await world.row(note))["deleted_at"] is not None


async def _create_in_last_slot(maker: async_sessionmaker[AsyncSession], world: World) -> None:
    """remember's critical section: the gate, then the insert, one commit."""
    async with maker() as s:
        await QuotaService(s).check_memory_quota(world.workspace_id, raise_on_exceeded=True)
        s.add(
            Memory(
                id=uuid.uuid4(),
                user_id=world.member,
                workspace_id=world.workspace_id,
                context_id=world.context_id,
                client="test",
                summary="a new memory",
                content="body",
                type="note",
                importance=0.5,
                tags=[],
                embedding_status="pending",
            )
        )
        await s.commit()


async def test_a_concurrent_create_and_the_rollback_share_the_last_slot(
    world: World, async_engine: AsyncEngine
) -> None:
    maker = _maker(async_engine)
    (first,) = await _forgotten_by_s1(world, 1)

    # The rollback holds the workspace lock: the create waits and is refused.
    with _limit(await _live(world) + 1):
        result = await _rollback(world)
        create = asyncio.create_task(_create_in_last_slot(maker, world))
        await asyncio.sleep(0.5)
        assert not create.done()
        await world.session.commit()
        with pytest.raises(QuotaExceededError):
            await asyncio.wait_for(create, TIMEOUT)
    assert result.summary["restored"] == 1
    assert (await world.row(first))["deleted_at"] is None

    # The create holds it: the rollback waits and blocks its item.
    (second,) = await _forgotten_by_s1(world, 1)
    with _limit(await _live(world) + 1):
        async with maker() as holder:
            await QuotaService(holder).check_memory_quota(
                world.workspace_id, raise_on_exceeded=True
            )
            rollback = asyncio.create_task(_rollback(world))
            await asyncio.sleep(0.5)
            assert not rollback.done()
            holder.add(
                Memory(
                    id=uuid.uuid4(),
                    user_id=world.member,
                    workspace_id=world.workspace_id,
                    context_id=world.context_id,
                    client="test",
                    summary="the last slot",
                    content="body",
                    type="note",
                    importance=0.5,
                    tags=[],
                    embedding_status="pending",
                )
            )
            await holder.commit()
        blocked = await asyncio.wait_for(rollback, TIMEOUT)
        await world.session.commit()
    assert _blocked_ids(blocked) == {str(second)}
    assert (await world.row(second))["deleted_at"] is not None


async def test_the_window_mode_blocks_then_continues(world: World) -> None:
    forgotten = await _forgotten_by_s1(world, 2)
    filled = await _fill(world, 2)
    scope = sr.SessionScope(
        world.context_id,
        None,
        SessionPrincipal(world.owner, None),
        since=world.clock[0] - timedelta(seconds=1),
        until=utcnow() + timedelta(seconds=1),
    )

    with _limit(2):
        first = await _rollback(world, scope=scope)
        await world.session.commit()
        assert first.summary["blocked"] == 2 and first.status == "in_progress"
        await _free(world, filled)
        second = await _rollback(world, scope=scope)
        await world.session.commit()

    assert second.rollback_id == first.rollback_id
    assert second.summary["restored"] == 2 and second.status == "completed"
    for memory_id in forgotten:
        assert (await world.row(memory_id))["deleted_at"] is None


async def test_a_repeated_blocked_call_changes_no_memory(world: World) -> None:
    forgotten = await _forgotten_by_s1(world, 2)
    await _fill(world, 1)

    async def snapshot() -> tuple[Any, ...]:
        rows = [await world.row(m) for m in forgotten]
        revisions = await world.session.scalar(
            select(func.count()).where(MemoryRevision.context_id == world.context_id)
        )
        return (rows, revisions)

    with _limit(await _live(world)):
        await _rollback(world)
        await world.session.commit()
        before = await snapshot()
        again = await _rollback(world)
        await world.session.commit()

    assert again.summary["blocked"] == 2 and again.summary["restored"] == 0
    assert await snapshot() == before


async def test_a_workspace_over_its_limit_blocks_every_unforget(world: World) -> None:
    await _forgotten_by_s1(world, 2)
    filled = await _fill(world, 4)

    with _limit(2):
        plan = await _rollback(world, dry_run=True)
        await world.session.rollback()
        await _free(world, filled[:1])  # 3 live, still over
        result = await _rollback(world)
    await world.session.commit()

    assert sr.plan_counts(plan.items)["blocked"] == 2
    assert plan.memory_cap is not None and plan.memory_cap["current"] == 4
    assert result.summary["blocked"] == 2
    assert result.memory_cap is not None
    assert (result.memory_cap["current"], result.memory_cap["limit"]) == (3, 2)


async def test_an_erased_authors_row_keeps_its_embedding_sentinel(world: World) -> None:
    erased, plain = await _forgotten_by_s1(world, 2)
    await world.session.execute(
        update(Memory)
        .where(Memory.id == erased)
        .values(
            embedding_status="failed",
            embedding_error=ERASED_AUTHOR_EMBEDDING_ERROR,
            embedding_retry_count=99,
        )
    )
    await world.session.commit()

    result = await _rollback(world)
    await world.session.commit()

    assert result.summary["restored"] == 2
    erased_row = (
        await world.session.execute(
            select(Memory.embedding_status, Memory.embedding_error, Memory.deleted_at).where(
                Memory.id == erased
            )
        )
    ).one()
    assert erased_row.deleted_at is None
    assert (erased_row.embedding_status, erased_row.embedding_error) == (
        "failed",
        ERASED_AUTHOR_EMBEDDING_ERROR,
    )
    assert (await world.row(plain))["embedding_status"] == "pending"
    assert result.reembed_ids == [plain]


async def test_work_behind_the_event_cap_is_not_reported_as_blocked(world: World) -> None:
    """At the limit, S1 forgot a stored turn, then created and forgot x (a
    skip), then forgot b, its newest event. A three-event batch takes the
    turn (stored turns first) and b; x lies behind the cap and still makes
    progress on the next call."""
    turn = await world.create(world.owner, None, type="conversation", source=TURN_SOURCE)
    (b,) = await _fill(world, 1)
    await world.forget(turn, world.owner, "S1")
    x = await world.create(world.owner, "S1")
    await world.forget(x, world.owner, "S1")
    await world.forget(b, world.owner, "S1")
    await world.session.commit()
    await _fill(world, 1)

    with _limit(await _live(world)), patch.object(sr, "MAX_ROLLBACK_EVENTS_PER_CALL", 3):
        first = await _rollback(world)
        await world.session.commit()
        assert first.summary["restored"] == 1 and _blocked_ids(first) == {str(b)}
        assert (first.events, first.remaining, first.blocked_events) == (1, 3, 1)
        assert not first.waits_for_room  # x is still ahead

        second = await _rollback(world)
        await world.session.commit()
        assert _blocked_ids(second) == {str(b)} and second.summary["skipped"] == 1
        assert (second.events, second.remaining) == (2, 1)
        assert second.waits_for_room  # only b is left

        third = await _rollback(world)
        await world.session.commit()

    assert (await world.row(turn))["deleted_at"] is None
    assert (await world.row(b))["deleted_at"] is not None
    assert (third.events, third.remaining) == (0, 1) and third.waits_for_room
    assert third.status == "in_progress"


async def test_a_stored_turn_runs_before_a_refused_unforget_under_the_time_box(
    world: World,
) -> None:
    """b was forgotten after the turn, so it comes first in plan order; the
    turn must not wait behind b's refusal and then run out of time."""
    turn = await world.create(world.owner, None, type="conversation", source=TURN_SOURCE)
    (b,) = await _fill(world, 1)
    await world.forget(turn, world.owner, "S1")
    await world.forget(b, world.owner, "S1")
    await world.session.commit()
    await _fill(world, 1)

    with (
        _limit(await _live(world)),
        patch.object(sr._Executor, "_out_of_time", lambda self: True),
    ):
        first = await _rollback(world)
        await world.session.commit()

    assert (await world.row(turn))["deleted_at"] is None
    assert first.summary["restored"] == 1 and first.events == 1
    assert not first.waits_for_room  # b was deferred by the time box, not refused


async def test_a_stored_turn_is_not_held_back_by_blocked_unforgets_under_the_cap(
    world: World,
) -> None:
    """At the limit, S1 forgot a stored turn, then b. b is newer, so it comes
    first in plan order; with one un-forget per call the turn must still be
    the one kept, since b can only be refused."""
    turn = await world.create(world.owner, None, type="conversation", source=TURN_SOURCE)
    (b,) = await _fill(world, 1)
    await world.forget(turn, world.owner, "S1")
    await world.forget(b, world.owner, "S1")
    await world.session.commit()
    await _fill(world, 1)

    with _limit(await _live(world)), patch.object(sr, "MAX_UNFORGETS_PER_CALL", 1):
        first = await _rollback(world)
        await world.session.commit()
        assert (await world.row(turn))["deleted_at"] is None
        assert first.summary["restored"] == 1 and (first.events, first.remaining) == (1, 1)
        assert not first.waits_for_room  # b is deferred by the cap, not yet refused

        second = await _rollback(world)
        await world.session.commit()

    assert _blocked_ids(second) == {str(b)}
    assert (second.events, second.remaining) == (0, 1) and second.waits_for_room
    assert (await world.row(b))["deleted_at"] is not None


async def test_a_stored_turn_is_read_before_blocked_curated_tombstones(world: World) -> None:
    """At the limit, S1 forgot a stored turn, then b1 and b2 (newer). With a
    two-event batch, newest first would read only b1 and b2, both blocked,
    on every call; the turn's tombstone is read first, so it comes back."""
    turn = await world.create(world.owner, None, type="conversation", source=TURN_SOURCE)
    b1, b2 = await _fill(world, 2)
    await world.forget(turn, world.owner, "S1")
    await world.forget(b1, world.owner, "S1")
    await world.forget(b2, world.owner, "S1")
    await world.session.commit()
    await _fill(world, 2)

    with _limit(await _live(world)), patch.object(sr, "MAX_ROLLBACK_EVENTS_PER_CALL", 2):
        first = await _rollback(world)
        await world.session.commit()

    assert (await world.row(turn))["deleted_at"] is None
    assert first.summary["restored"] == 1 and _blocked_ids(first) == {str(b2)}
    assert not first.waits_for_room  # b1 is still behind the cap
