"""#3091: the daily retention of stored turns, against a real database.

1. Age: rows older than the cutoff are tombstoned with the lane's
   ``deleted_by``, younger rows stay; ``updated_at`` unchanged; the context's
   own period, the default period.
2. Each protection alone keeps an old row; a hebbian edge and a semantic
   edge of another type do not.
3. Mark FALSE and NULL are removed; ``expired_unjudged`` counts the NULL ones.
4. Curated rows of the same context and age are never touched, a row of type
   ``conversation`` with the default ``source`` included.
5. A row locked by another session is skipped and survives; the outer
   predicate is evaluated again on the locked row.
6. Edges of two users at a removed row are gone; the queue row of its point
   is committed with the tombstone and the post-commit delete gets the same
   entries; a failing vector delete keeps the queue row and the run goes on.
7. One operation history event per committed chunk; a second run writes none.
8. Scope (#3098): every live context that holds live stored turns: a
   context turned off again is swept, and so is one whose setting history is
   lost (``store_turns_changed_at`` NULL); a soft-deleted context is not, nor
   a context without turn rows; the deployment switch does not matter.
9. Bounds: several chunks in one run; a deadline in the past stops after the
   first chunk with ``truncated``; a context that raises is rolled back and
   the next one runs.
10. A context restore does not bring a removed turn back.
12. ``changes_since(include_turns=true)`` lists the removal as ``forgotten``.
13. The hold (#3098): where the mark is in effect, a turn with no verdict is
    kept up to ``TURN_UNJUDGED_HOLD_DAYS`` past the period, then removed and
    counted ``expired_unjudged``; a FALSE turn goes at the period. No hold
    where the context's user_fact_mark or lane is off, where the plan lacks
    the mark (gated), where the mark is off, or with a hold of 0.
14. The chunk floor (#3098): kept older rows are not read again by the next
    chunk, and a context with several chunks behind them drains in one run.

Rows are committed through sessions of their own and deleted by id. The
vector store is not reached: the post-commit point delete is replaced, or its
store call is. Not executed in the local unit run — needs the DB container.
"""

from __future__ import annotations

import time
from collections.abc import Iterator
from datetime import UTC, timedelta
from unittest.mock import AsyncMock, patch
from uuid import UUID, uuid4

import pytest
import pytest_asyncio
from sqlalchemy import delete, select, text, update
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from config.plan_tiers import plans_with_feature
from models.auth import Context
from models.deferred_point_delete import DeferredPointDelete
from models.memory import (
    DELETED_BY_TURN_RETENTION,
    DELIVERY_MODE_ALWAYS,
    EDGE_ORIGIN_DECLARED,
    EDGE_ORIGIN_HEBBIAN,
    EDGE_ORIGIN_SEMANTIC,
    EDGE_TYPE_RELATED_TO,
    EDGE_TYPE_SUPERSEDES,
    Memory,
    NeuralMemoryEdge,
)
from models.operation_history import OperationHistory
from services import turn_retention
from services.memory_service import MemoryService
from services.turn_retention import run_turn_retention
from tests.integration._turn_world import TurnWorld
from utils.datetime import utcnow

pytestmark = pytest.mark.asyncio(loop_scope="session")

OLD = timedelta(days=45)  # past the default 30 days
YOUNG = timedelta(days=3)


@pytest_asyncio.fixture(loop_scope="session")
async def world(async_engine):
    w = TurnWorld(async_sessionmaker(async_engine, class_=AsyncSession, expire_on_commit=False))
    try:
        yield w
    finally:
        async with w.maker() as db:
            await db.execute(
                delete(DeferredPointDelete).where(
                    DeferredPointDelete.memory_id.in_(
                        select(Memory.id).where(Memory.workspace_id.in_(w.workspaces))
                    )
                )
            )
            await db.commit()
        await w.cleanup()


@pytest.fixture
def points() -> Iterator[AsyncMock]:
    """The post-commit point delete, replaced (the queue rows stay)."""
    with patch.object(MemoryService, "delete_forgotten_points", AsyncMock()) as mock:
        yield mock


def _plan() -> str:
    plans = plans_with_feature("operation_history")
    assert plans, "a tier with operation history is needed for the event rows"
    return plans[0]


async def _setup(world: TurnWorld, **fields) -> tuple[str, UUID, UUID]:
    owner = await world.user()
    ws = await world.workspace(owner, plan=_plan())
    values = {"store_turns": True, "store_turns_changed_at": utcnow(), **fields}
    ctx = await world.context(ws, owner, **values)
    return owner, ws, ctx


async def _turn(world: TurnWorld, ctx: UUID, age: timedelta = OLD, **fields) -> UUID:
    created = utcnow() - age
    return await world.memory(ctx, turn=True, created_at=created, updated_at=created, **fields)


async def _run(world: TurnWorld, **kw) -> turn_retention.TurnRetentionResult:
    async with world.maker() as db:
        return await run_turn_retention(db, now=utcnow(), **kw)


async def _row(world: TurnWorld, mid: UUID) -> Memory:
    async with world.maker() as db:
        row = await db.get(Memory, mid)
        assert row is not None
        return row


async def _removed(world: TurnWorld, ids: list[UUID]) -> set[UUID]:
    async with world.maker() as db:
        rows = await db.execute(
            select(Memory.id).where(
                Memory.id.in_(ids), Memory.deleted_by == DELETED_BY_TURN_RETENTION
            )
        )
        return set(rows.scalars())


async def _live(world: TurnWorld, ids: list[UUID]) -> set[UUID]:
    async with world.maker() as db:
        rows = await db.execute(
            select(Memory.id).where(Memory.id.in_(ids), Memory.deleted_at.is_(None))
        )
        return set(rows.scalars())


async def _edge(
    world: TurnWorld, ws: UUID, ctx: UUID, src: UUID, dst: UUID, *, user: str, origin, edge_type
) -> None:
    async with world.maker() as db:
        db.add(
            NeuralMemoryEdge(
                user_id=user,
                src_id=src,
                dst_id=dst,
                workspace_id=ws,
                context_id=ctx,
                origin=origin,
                edge_type=edge_type,
                weight=0.5,
            )
        )
        await db.commit()


async def _events(world: TurnWorld, ctx: UUID) -> list[OperationHistory]:
    async with world.maker() as db:
        rows = await db.execute(
            select(OperationHistory)
            .where(
                OperationHistory.context_id == ctx,
                OperationHistory.operation == "memory.deleted",
            )
            .order_by(OperationHistory.occurred_at)
        )
        return list(rows.scalars())


# ---------------------------------------------------------------- 1


async def test_old_turns_go_and_young_ones_stay(world: TurnWorld, points) -> None:
    _owner, _ws, ctx = await _setup(world)
    old = await _turn(world, ctx)
    young = await _turn(world, ctx, YOUNG)
    before = (await _row(world, old)).updated_at

    await _run(world)

    row = await _row(world, old)
    assert row.deleted_at is not None
    assert row.deleted_by == DELETED_BY_TURN_RETENTION
    assert row.updated_at == before
    assert await _live(world, [young]) == {young}


async def test_each_chunk_is_stamped_when_it_runs_not_at_the_run_start(
    world: TurnWorld, points
) -> None:
    """A chunk committed late in a run must not carry a deleted_at older than
    an ``until`` a client already got from ``changes_since``."""
    _owner, _ws, ctx = await _setup(world)
    turns = [await _turn(world, ctx, OLD + timedelta(minutes=i)) for i in range(3)]
    run_start = utcnow() - timedelta(minutes=10)
    before = utcnow()
    with patch.object(turn_retention, "CHUNK", 2):
        async with world.maker() as db:
            await run_turn_retention(db, now=run_start)
    assert await _removed(world, turns) == set(turns)
    for mid in turns:
        assert (await _row(world, mid)).deleted_at >= before
    events = await _events(world, ctx)
    assert events and all(e.occurred_at >= before.replace(tzinfo=UTC) for e in events)


async def test_the_context_period_and_the_default(world: TurnWorld, points) -> None:
    _owner, _ws, short = await _setup(world, turn_retention_days=2)
    _owner2, _ws2, default = await _setup(world)
    short_old = await _turn(world, short, timedelta(days=3))
    short_young = await _turn(world, short, timedelta(days=1))
    default_mid = await _turn(world, default, timedelta(days=20))
    default_old = await _turn(world, default, timedelta(days=31))

    await _run(world)

    assert await _removed(world, [short_old, short_young, default_mid, default_old]) == {
        short_old,
        default_old,
    }


# ---------------------------------------------------------------- 2, 3


async def test_each_protection_keeps_an_old_turn(world: TurnWorld, points) -> None:
    owner, ws, ctx = await _setup(world)
    other = await world.user()
    marked = await _turn(world, ctx, user_fact=True)
    pinned = await _turn(world, ctx, delivery_mode=DELIVERY_MODE_ALWAYS)
    guardrail = await _turn(world, ctx, details={"tool_trigger": {"tool": "Bash"}})
    timed = await _turn(
        world,
        ctx,
        type="time",
        details={"trigger": {"from": "2026-01-01T00:00:00", "until": "2026-01-02T00:00:00"}},
    )
    anchor = await world.memory(ctx)  # a curated row the edges point at or from
    declared_src = await _turn(world, ctx)
    declared_dst = await _turn(world, ctx)
    supersedes_src = await _turn(world, ctx)
    supersedes_dst = await _turn(world, ctx)
    hebbian = await _turn(world, ctx)
    semantic = await _turn(world, ctx)
    unmarked = await _turn(world, ctx, user_fact=False)
    unjudged = await _turn(world, ctx, user_fact=None)
    await _edge(
        world, ws, ctx, declared_src, anchor, user=owner,
        origin=EDGE_ORIGIN_DECLARED, edge_type=EDGE_TYPE_RELATED_TO,
    )  # fmt: skip
    await _edge(
        world, ws, ctx, anchor, declared_dst, user=other,
        origin=EDGE_ORIGIN_DECLARED, edge_type=EDGE_TYPE_RELATED_TO,
    )  # fmt: skip
    await _edge(
        world, ws, ctx, supersedes_src, anchor, user=owner,
        origin=EDGE_ORIGIN_SEMANTIC, edge_type=EDGE_TYPE_SUPERSEDES,
    )  # fmt: skip
    await _edge(
        world, ws, ctx, anchor, supersedes_dst, user=owner,
        origin=EDGE_ORIGIN_SEMANTIC, edge_type=EDGE_TYPE_SUPERSEDES,
    )  # fmt: skip
    await _edge(
        world, ws, ctx, hebbian, anchor, user=owner,
        origin=EDGE_ORIGIN_HEBBIAN, edge_type=EDGE_TYPE_RELATED_TO,
    )  # fmt: skip
    await _edge(
        world, ws, ctx, anchor, semantic, user=owner,
        origin=EDGE_ORIGIN_SEMANTIC, edge_type=EDGE_TYPE_RELATED_TO,
    )  # fmt: skip

    result = await _run(world)

    kept = [marked, pinned, guardrail, timed, declared_src, declared_dst]
    kept += [supersedes_src, supersedes_dst, anchor]
    removed = [hebbian, semantic, unmarked, unjudged]
    assert await _live(world, kept) == set(kept)
    assert await _removed(world, kept + removed) == set(removed)
    assert result.expired >= 4
    # Rows of other contexts may be swept by the same run; ours: 3 of 4 unjudged.
    async with world.maker() as db:
        nulls = await db.scalar(
            select(text("count(*)"))
            .select_from(Memory)
            .where(Memory.id.in_(removed), Memory.user_fact.is_(None))
        )
    assert nulls == 3
    assert result.expired_unjudged >= 3


# ---------------------------------------------------------------- 4


async def test_curated_rows_are_never_touched(world: TurnWorld, points) -> None:
    _owner, _ws, ctx = await _setup(world)
    created = utcnow() - OLD
    note = await world.memory(ctx, created_at=created)
    conversation = await world.memory(ctx, type="conversation", created_at=created)

    await _run(world)

    assert await _live(world, [note, conversation]) == {note, conversation}


# ---------------------------------------------------------------- 5


async def test_a_locked_row_is_skipped(world: TurnWorld, points) -> None:
    _owner, _ws, ctx = await _setup(world)
    locked = await _turn(world, ctx)
    free = await _turn(world, ctx)
    async with world.maker() as holder:
        # FOR NO KEY UPDATE, as the mark's verdict write takes it.
        await holder.execute(
            text("SELECT id FROM memories WHERE id = :id FOR NO KEY UPDATE"), {"id": locked}
        )
        await _run(world)
        await holder.rollback()

    assert await _live(world, [locked]) == {locked}
    assert await _removed(world, [free]) == {free}
    await _run(world)
    assert await _removed(world, [locked]) == {locked}


def test_the_outer_where_repeats_the_predicate() -> None:
    from sqlalchemy.dialects import postgresql

    stmt = turn_retention.expire_chunk_stmt(
        workspace_id=uuid4(), context_id=uuid4(), cutoff=utcnow(), deleted_at=utcnow()
    )
    sql = str(stmt.compile(dialect=postgresql.dialect()))
    assert sql.count("memories.user_fact IS NOT true") == 2
    assert sql.count("NOT (EXISTS") == 4
    assert "FOR UPDATE SKIP LOCKED" in sql


# ---------------------------------------------------------------- 6


async def test_edges_of_every_user_go_and_the_point_is_queued(world: TurnWorld) -> None:
    owner, ws, ctx = await _setup(world)
    other = await world.user()
    turn = await _turn(world, ctx)
    anchor = await world.memory(ctx)
    await _edge(
        world, ws, ctx, turn, anchor, user=owner,
        origin=EDGE_ORIGIN_HEBBIAN, edge_type=EDGE_TYPE_RELATED_TO,
    )  # fmt: skip
    await _edge(
        world, ws, ctx, anchor, turn, user=other,
        origin=EDGE_ORIGIN_HEBBIAN, edge_type=EDGE_TYPE_RELATED_TO,
    )  # fmt: skip
    seen: list = []

    async def after_commit(self, entries):
        async with world.maker() as db:
            queued = set(
                (
                    await db.execute(
                        select(DeferredPointDelete.memory_id).where(
                            DeferredPointDelete.memory_id == turn
                        )
                    )
                ).scalars()
            )
            row = await db.get(Memory, turn)
        seen.append((list(entries), queued, row.deleted_at is not None))

    with patch.object(MemoryService, "delete_forgotten_points", after_commit):
        await _run(world)

    ours = [s for s in seen if any(e[0] == turn for e in s[0])]
    assert len(ours) == 1
    entries, queued, committed = ours[0]
    assert [(e[0], e[1]) for e in entries] == [(turn, turn)]
    assert queued == {turn} and committed
    async with world.maker() as db:
        edges = await db.scalar(
            select(text("count(*)"))
            .select_from(NeuralMemoryEdge)
            .where((NeuralMemoryEdge.src_id == turn) | (NeuralMemoryEdge.dst_id == turn))
        )
    assert edges == 0


async def test_a_failing_vector_delete_keeps_the_queue_row(world: TurnWorld) -> None:
    _owner, _ws, ctx = await _setup(world)
    turn = await _turn(world, ctx)
    with patch(
        "services.deferred_point_deletes.delete_points_by_collection",
        AsyncMock(side_effect=RuntimeError("vector store down")),
    ):
        result = await _run(world)
    assert result.expired >= 1
    assert await _removed(world, [turn]) == {turn}
    async with world.maker() as db:
        queued = await db.scalar(
            select(text("count(*)"))
            .select_from(DeferredPointDelete)
            .where(DeferredPointDelete.memory_id == turn)
        )
    assert queued == 1


# ---------------------------------------------------------------- 7, 9


async def test_one_event_per_chunk_and_several_chunks_in_a_run(world: TurnWorld, points) -> None:
    _owner, _ws, ctx = await _setup(world)
    turns = [await _turn(world, ctx, OLD + timedelta(minutes=i)) for i in range(5)]
    with patch.object(turn_retention, "CHUNK", 2):
        await _run(world)
        assert await _removed(world, turns) == set(turns)
        events = await _events(world, ctx)
        assert sorted(e.count for e in events) == [1, 2, 2]
        assert {e.surface for e in events} == {"system"}
        assert all(e.actor_user_id is None for e in events)
        await _run(world)
    assert len(await _events(world, ctx)) == 3


async def test_a_past_deadline_stops_after_the_first_chunk(world: TurnWorld, points) -> None:
    _owner, ws, ctx = await _setup(world)
    turns = [await _turn(world, ctx, OLD + timedelta(minutes=i)) for i in range(3)]
    result = turn_retention.TurnRetentionResult()
    with patch.object(turn_retention, "CHUNK", 2):
        async with world.maker() as db:
            more = await turn_retention._expire_context(
                db,
                context_id=ctx,
                workspace_id=ws,
                retention_days=30,
                now=utcnow(),
                deadline=time.monotonic() - 1,
                result=result,
            )
    assert more is True
    assert (result.expired, len(await _removed(world, turns))) == (2, 2)
    assert [e.count for e in await _events(world, ctx)] == [2]


async def test_a_past_deadline_truncates_the_run(world: TurnWorld, points) -> None:
    for _ in range(2):  # two contexts in scope at least (they hold turns)
        _o, _w, ctx = await _setup(world)
        await _turn(world, ctx, YOUNG)
    result = await _run(world, deadline=time.monotonic() - 1)
    assert result.truncated == 1
    assert result.contexts == 1


async def test_a_failing_context_is_rolled_back_and_the_next_runs(world: TurnWorld, points) -> None:
    _o1, _w1, bad = await _setup(world)
    _o2, _w2, good = await _setup(world)
    bad_turn = await _turn(world, bad)
    good_turn = await _turn(world, good)
    from repositories.neural_edge import NeuralEdgeRepository

    real = NeuralEdgeRepository.delete_nodes_edges_any_user

    async def fail_for_bad(self, *, node_ids, workspace_id, context_id):
        if context_id == str(bad):
            raise RuntimeError("edge delete failed")
        return await real(self, node_ids=node_ids, workspace_id=workspace_id, context_id=context_id)

    with patch.object(NeuralEdgeRepository, "delete_nodes_edges_any_user", fail_for_bad):
        await _run(world)
    assert await _live(world, [bad_turn]) == {bad_turn}
    assert await _removed(world, [good_turn]) == {good_turn}
    assert await _events(world, bad) == []


# ---------------------------------------------------------------- 8


async def test_the_scope(world: TurnWorld, points) -> None:
    _o1, _w1, turned_off = await _setup(world, store_turns=False)
    _o2, _w2, deleted = await _setup(world)
    _o3, _w3, never = await _setup(world, store_turns=False, store_turns_changed_at=None)
    off_turn = await _turn(world, turned_off)
    deleted_turn = await _turn(world, deleted)
    never_turn = await _turn(world, never)
    _o4, _w4, empty = await _setup(world)  # the setting changed, no turn rows
    await world.execute(update(Context).where(Context.id == deleted).values(deleted_at=utcnow()))

    from config.settings import get_settings

    assert get_settings().store_turns_enabled is False  # the switch does not gate the run
    async with world.maker() as db:
        scope = {row.id for row in (await db.execute(turn_retention.turn_contexts_stmt())).all()}
    assert {turned_off, never} <= scope
    assert not {deleted, empty} & scope
    await _run(world)

    # #3098: turns whose setting history was lost are swept too.
    assert await _removed(world, [off_turn, never_turn]) == {off_turn, never_turn}
    assert await _live(world, [deleted_turn]) == {deleted_turn}


# ---------------------------------------------------------------- 10


async def test_a_context_restore_does_not_bring_a_removed_turn_back(
    world: TurnWorld, points
) -> None:
    from services.context_restore import restore_deleted_context

    owner, _ws, ctx = await _setup(world)
    turn = await _turn(world, ctx)
    note = await world.memory(ctx)
    await _run(world)
    at = utcnow()
    await world.execute(
        update(Context).where(Context.id == ctx).values(deleted_at=at, deleted_by=owner)
    )
    await world.execute(
        update(Memory).where(Memory.id == note).values(deleted_at=at, deleted_by=owner)
    )
    async with world.maker() as db:
        await restore_deleted_context(db, ctx, dry_run=False, actor_id="t")
    assert await _live(world, [note]) == {note}
    assert await _removed(world, [turn]) == {turn}


# ---------------------------------------------------------------- 12


async def test_changes_since_lists_the_removal_only_with_turns(world: TurnWorld, points) -> None:
    from services.memory_listing import changes_since

    owner, _ws, ctx = await _setup(world)
    turn = await _turn(world, ctx)
    since = utcnow() - timedelta(minutes=1)
    await _run(world)
    async with world.maker() as db:
        default = await changes_since(
            db, context_id=ctx, owner_user_id=owner, since=since, until=None
        )
        everything = await changes_since(
            db, context_id=ctx, owner_user_id=owner, since=since, until=None, include_turns=True
        )
    assert [c.memory_id for c in default.changes] == []
    removal = [c for c in everything.changes if c.memory_id == turn]
    assert len(removal) == 1
    assert removal[0].kind == "forgotten"
    assert removal[0].summary is None


# ---------------------------------------------------------------- 13 (#3098)


async def _mark_config(world: TurnWorld, ctx: UUID, *, lane: bool = True, mark: str = "auto"):
    from config.settings import get_settings
    from models.config import ContextSearchConfig
    from repositories.config_repository import search_config_defaults

    async with world.maker() as db:
        db.add(
            ContextSearchConfig(
                context_id=ctx,
                **search_config_defaults(get_settings()),
                user_facts_lane=lane,
                user_fact_mark=mark,
            )
        )
        await db.commit()


def _mark_on(*, gated: bool = False):
    from contextlib import ExitStack

    from services import user_fact_mark

    stack = ExitStack()
    stack.enter_context(patch.object(user_fact_mark, "mark_enabled", return_value=True))
    stack.enter_context(patch("services.user_fact_mark_policy.mark_gated", return_value=gated))
    return stack


PERIOD = 10  # days, the context's own period in these tests


async def test_the_hold_keeps_an_unjudged_turn_up_to_its_bound(world: TurnWorld, points) -> None:
    from config.settings import get_settings

    assert get_settings().turn_unjudged_hold_days == 7
    _owner, _ws, ctx = await _setup(world, turn_retention_days=PERIOD)
    await _mark_config(world, ctx)
    held = await _turn(
        world, ctx, timedelta(days=PERIOD + 3), user_fact=None, embedding_status="success"
    )
    past = await _turn(
        world, ctx, timedelta(days=PERIOD + 8), user_fact=None, embedding_status="success"
    )
    unmarked = await _turn(world, ctx, timedelta(days=PERIOD + 1), user_fact=False)

    with _mark_on(), patch.object(turn_retention, "logger") as log:
        result = await _run(world)

    assert await _live(world, [held]) == {held}
    assert await _removed(world, [past, unmarked]) == {past, unmarked}
    assert result.expired_unjudged >= 1
    done = [
        c
        for c in log.info.call_args_list
        if c.args == ("turn_retention_context_done",) and c.kwargs["context_id"] == str(ctx)
    ]
    assert len(done) == 1
    assert done[0].kwargs["expired_unjudged"] == 1
    assert done[0].kwargs["unjudged_hold_days"] == 7


@pytest.mark.parametrize(
    ("config", "gated", "mark_on"),
    [
        ({"mark": "off"}, False, True),
        ({"lane": False}, False, True),
        ({}, True, True),
        ({}, False, False),
    ],
    ids=["context-off", "lane-off", "plan", "mark-off"],
)
async def test_no_hold_where_the_mark_is_not_in_effect(
    world: TurnWorld, points, config, gated, mark_on
) -> None:
    from config.plan_tiers import has_feature

    owner = await world.user()
    plan = "free" if gated else _plan()
    if gated:
        assert not has_feature(plan, "user_fact_mark")
    ws = await world.workspace(owner, plan=plan)
    ctx = await world.context(
        ws, owner, store_turns=True, store_turns_changed_at=utcnow(), turn_retention_days=PERIOD
    )
    await _mark_config(world, ctx, **config)
    unjudged = await _turn(
        world, ctx, timedelta(days=PERIOD + 1), user_fact=None, embedding_status="success"
    )

    if mark_on:
        with _mark_on(gated=gated):
            await _run(world)
    else:
        await _run(world)

    assert await _removed(world, [unjudged]) == {unjudged}


async def test_a_hold_of_zero_is_the_previous_behaviour(world: TurnWorld, points) -> None:
    from config.settings import get_settings

    _owner, _ws, ctx = await _setup(world, turn_retention_days=PERIOD)
    await _mark_config(world, ctx)
    unjudged = await _turn(
        world, ctx, timedelta(days=PERIOD + 3), user_fact=None, embedding_status="success"
    )

    with _mark_on(), patch.object(get_settings(), "turn_unjudged_hold_days", 0):
        await _run(world)

    assert await _removed(world, [unjudged]) == {unjudged}


async def test_a_failed_mark_read_removes_nothing_in_that_context(world: TurnWorld, points) -> None:
    from services import user_fact_mark

    _owner, _ws, ctx = await _setup(world, turn_retention_days=PERIOD)
    unjudged = await _turn(world, ctx, timedelta(days=PERIOD + 20), user_fact=None)
    with patch.object(
        user_fact_mark, "mark_blocker_for_context", AsyncMock(side_effect=RuntimeError("down"))
    ):
        await _run(world)
    assert await _live(world, [unjudged]) == {unjudged}


async def test_a_deleted_workspace_is_swept_at_the_period_without_a_hold(
    world: TurnWorld, points
) -> None:
    """#3098: the retention of a soft-deleted workspace's turns works as in
    v0.193.0 (its contexts stay in scope); the mark never judges there, so no
    hold applies."""
    from models.auth import Workspace

    _owner, ws, ctx = await _setup(world, turn_retention_days=PERIOD)
    await _mark_config(world, ctx)
    unjudged = await _turn(
        world, ctx, timedelta(days=PERIOD + 1), user_fact=None, embedding_status="success"
    )
    young = await _turn(world, ctx, YOUNG, user_fact=None, embedding_status="success")
    await world.execute(update(Workspace).where(Workspace.id == ws).values(deleted_at=utcnow()))

    async with world.maker() as db:
        scope = {row.id for row in (await db.execute(turn_retention.turn_contexts_stmt())).all()}
    assert ctx in scope
    with _mark_on():
        await _run(world)

    assert await _removed(world, [unjudged]) == {unjudged}
    assert await _live(world, [young]) == {young}


@pytest.mark.parametrize(
    "fields",
    [
        {"embedding_status": "failed"},
        {"embedding_status": "pending"},
        {"embedding_status": "success", "embedding_suppressed_at": "now"},
    ],
    ids=["embed-failed", "embed-pending", "erased-author"],
)
async def test_no_hold_for_a_turn_the_catch_up_cannot_judge(
    world: TurnWorld, points, fields
) -> None:
    """#3098: the hold keeps only rows the catch-up could judge: embedded,
    not suppressed. The others go at the period, like an unmarked row."""
    _owner, _ws, ctx = await _setup(world, turn_retention_days=PERIOD)
    await _mark_config(world, ctx)
    values = dict(fields)
    if values.get("embedding_suppressed_at") == "now":
        values["embedding_suppressed_at"] = utcnow()
    cannot = await _turn(world, ctx, timedelta(days=PERIOD + 3), user_fact=None, **values)
    held = await _turn(
        world, ctx, timedelta(days=PERIOD + 3), user_fact=None, embedding_status="success"
    )

    with _mark_on():
        await _run(world)

    assert await _removed(world, [cannot]) == {cannot}
    assert await _live(world, [held]) == {held}


async def test_no_hold_while_the_catch_up_is_off(world: TurnWorld, points) -> None:
    """#3098: with TURN_MARK_CATCH_UP_ENABLED=false nothing would judge a held
    turn, so none is held."""
    from config.settings import get_settings

    _owner, _ws, ctx = await _setup(world, turn_retention_days=PERIOD)
    await _mark_config(world, ctx)
    unjudged = await _turn(
        world, ctx, timedelta(days=PERIOD + 3), user_fact=None, embedding_status="success"
    )

    with (
        _mark_on(),
        patch.object(get_settings(), "turn_mark_catch_up_enabled", False),
        patch.object(turn_retention, "logger") as log,
    ):
        await _run(world)

    assert await _removed(world, [unjudged]) == {unjudged}
    done = [
        c
        for c in log.info.call_args_list
        if c.args == ("turn_retention_context_done",) and c.kwargs["context_id"] == str(ctx)
    ]
    assert done[0].kwargs["unjudged_hold_days"] == 0


# ---------------------------------------------------------------- 14 (#3098)


async def test_the_next_chunk_starts_after_the_last_one(world: TurnWorld, points) -> None:
    _owner, _ws, ctx = await _setup(world)
    kept = [await _turn(world, ctx, OLD + timedelta(days=5, minutes=i), user_fact=True)
            for i in range(3)]  # fmt: skip
    removable = [await _turn(world, ctx, OLD + timedelta(minutes=i)) for i in range(5)]
    floors: list = []
    real = turn_retention.expire_chunk_stmt

    def spy(**kw):
        if kw["context_id"] == ctx:
            floors.append(kw.get("floor"))
        return real(**kw)

    with (
        patch.object(turn_retention, "CHUNK", 2),
        patch.object(turn_retention, "expire_chunk_stmt", spy),
    ):
        await _run(world)

    assert await _removed(world, removable) == set(removable)
    assert await _live(world, kept) == set(kept)
    assert floors[0] is None
    assert len(floors) == 3 and all(f is not None for f in floors[1:])
    assert floors[1] <= floors[2]
