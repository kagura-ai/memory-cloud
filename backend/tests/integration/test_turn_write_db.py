"""#3091: the write path of a ``conversation`` memory, against a real database.

29. On (``turn``): ``source`` stamped, the tombstone set, the turn gates and
    not the memory gates, no duplicate check with ``dedupe="check"``, no lint.
30. Off (#3104): refused with ``store_turns_off``, no row, neither day
    counter moved; a shared context alike; in a batch the item fails the
    batch with its index before either counter is reserved. The type
    ``Conversation`` in an on and an off context is an ordinary unknown type
    (``user_fact_type`` fires).
30b. Edits (#3104): ``update_memory`` / PATCH giving an ordinary memory the
    type ``conversation`` is refused (``store_turns_off`` while off, a
    validation error while on); a stored turn stays a turn whatever type an
    edit gives it; an ``external_id`` replacement of a turn by another type
    is refused.
31. Paused (deployment, plan): refused with ``store_turns_paused``, no row,
    neither day counter moved.
32. Another type in an on context: the state is never read.
35. A turn moves only the turn day counter.
36. ``remember_many``: a mixed batch reserves both counters; a paused item
    fails the batch with its index before the duplicate checks and before
    either counter is reserved.
37. ``update_memory(external_id=...)`` replacing a turn row with a turn row
    at a full turn pool succeeds and charges no day unit.
41. The second read: a turn-off that committed before the write's gate
    refuses the write (``store_turns_changed``), no row.
42. A guard waits for a turn write in flight and then counts its row.

The tests turn the deployment switch on by patching
``turn_store.deployment_enabled`` and the mark's switch. Rows are committed and deleted by id; the day counters live in the private Redis.
Not executed in the local unit run — needs the DB container and Redis.
"""

from __future__ import annotations

import asyncio
from unittest.mock import AsyncMock, patch
from uuid import UUID

import pytest
import pytest_asyncio
from sqlalchemy import select, update
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from models.auth import Context
from models.memory import TURN_SOURCE, Memory
from models.schemas import RememberRequest
from services import turn_store
from services.memory_service import BatchItemError, MemoryService
from services.quota_service import QuotaService
from tests.integration._turn_world import TurnWorld, backend_pid, wait_blocked
from utils.exceptions import ConflictError, FeatureNotAvailableError, QuotaExceededError

pytestmark = pytest.mark.asyncio(loop_scope="session")

_USER_FACT_SUMMARY = "The user has a peanut allergy and avoids every dish with nuts."


@pytest_asyncio.fixture(loop_scope="session")
async def world(async_engine):
    w = TurnWorld(async_sessionmaker(async_engine, class_=AsyncSession, expire_on_commit=False))
    try:
        yield w
    finally:
        await w.cleanup()


@pytest.fixture(autouse=True)
def _no_embedding():
    with patch("services.memory_service.process_pending_embedding", new=AsyncMock()):
        yield


@pytest.fixture
def available():
    with (
        patch.object(turn_store, "deployment_enabled", return_value=True),
        patch("services.user_fact_mark.mark_enabled", return_value=True),
    ):
        yield


async def _setup(world: TurnWorld, *, on: bool) -> tuple[str, UUID, UUID]:
    owner = await world.user()
    ws = await world.workspace(owner)
    ctx = await world.context(ws, owner)
    if on:
        await world.execute(update(Context).where(Context.id == ctx).values(store_turns=True))
    return owner, ws, ctx


def _turn(**over) -> RememberRequest:
    values = {
        "summary": "The user asked about the train to the coast.",
        "content": "turn",
        "type": "conversation",
    }
    values.update(over)
    return RememberRequest(**values)


async def _remember(world: TurnWorld, user: str, ctx: UUID, request, **kw):
    async with world.maker() as db:
        return await MemoryService(db).remember(request, user, current_context_id=ctx, **kw)


async def _row(world: TurnWorld, memory_id) -> Memory:
    async with world.maker() as db:
        row = await db.get(Memory, memory_id)
        assert row is not None
        return row


async def _rows(world: TurnWorld, ctx: UUID) -> list[Memory]:
    async with world.maker() as db:
        return list((await db.execute(select(Memory).where(Memory.context_id == ctx))).scalars())


async def _counters(world: TurnWorld, ws: UUID) -> tuple[int, int]:
    async with world.maker() as db:
        quota = QuotaService(db)
        return (
            await quota.count_memories_created_today(ws),
            await quota.count_turns_created_today(ws),
        )


# ---------------------------------------------------------------- 29


async def test_a_turn_is_stamped_and_takes_the_turn_gates(world: TurnWorld, available) -> None:
    owner, ws, ctx = await _setup(world, on=True)

    async def _dup(*_a, **_k):  # pragma: no cover - must not run
        raise AssertionError("no duplicate check for a stored turn")

    with (
        patch.object(QuotaService, "check_memory_quota", autospec=True) as memory_quota,
        patch.object(QuotaService, "check_memories_per_day", autospec=True) as memory_day,
        patch.object(MemoryService, "_refuse_duplicate", _dup),
    ):
        response = await _remember(world, owner, ctx, _turn(), dedupe="check")
    memory_quota.assert_not_called()
    memory_day.assert_not_called()
    row = await _row(world, response.memory_id)
    assert row.source == TURN_SOURCE
    assert row.supersede_candidate is not None
    assert response.lint == []
    assert await _counters(world, ws) == (0, 1)


# ---------------------------------------------------------------- 30


@pytest.mark.parametrize("shared", [False, True])
async def test_off_is_refused_and_stores_nothing(world: TurnWorld, available, shared) -> None:
    owner, ws, ctx = await _setup(world, on=False)
    if shared:
        await world.execute(update(Context).where(Context.id == ctx).values(is_private=False))
    with pytest.raises(ConflictError) as exc:
        await _remember(world, owner, ctx, _turn(summary=_USER_FACT_SUMMARY))
    assert exc.value.details["reason"] == "store_turns_off"
    assert "Nothing was stored" in exc.value.message
    assert await _rows(world, ctx) == []
    assert await _counters(world, ws) == (0, 0)


async def test_an_off_item_fails_the_batch_before_the_counters(world: TurnWorld, available) -> None:
    owner, ws, ctx = await _setup(world, on=False)
    with patch.object(QuotaService, "reserve_memories_per_day", new=AsyncMock()) as reserve:
        async with world.maker() as db:
            with pytest.raises(BatchItemError) as exc:
                await MemoryService(db).remember_many(
                    [_turn(type="note"), _turn()], user_id=owner, current_context_id=ctx
                )
    assert exc.value.index == 1
    assert isinstance(exc.value.cause, ConflictError)
    assert exc.value.cause.details["reason"] == "store_turns_off"
    reserve.assert_not_awaited()
    assert await _rows(world, ctx) == []
    assert await _counters(world, ws) == (0, 0)


@pytest.mark.parametrize("on", [True, False])
async def test_another_spelling_is_an_unknown_type(world: TurnWorld, available, on) -> None:
    owner, _ws, ctx = await _setup(world, on=on)
    response = await _remember(
        world, owner, ctx, _turn(type="Conversation", summary=_USER_FACT_SUMMARY)
    )
    row = await _row(world, response.memory_id)
    assert row.source != TURN_SOURCE
    codes = [h.code for h in response.lint]
    assert "store_turns_off" not in codes
    assert "user_fact_type" in codes


# ---------------------------------------------------------------- 30b


async def _update(world: TurnWorld, user: str, ctx: UUID, **fields):
    from models.schemas import UpdateMemoryRequest

    async with world.maker() as db:
        with patch.object(MemoryService, "_update_sync_qdrant_payload", new=AsyncMock()):
            return await MemoryService(db).update_memory(
                UpdateMemoryRequest(**fields), user, current_context_id=ctx
            )


async def _patch(world: TurnWorld, user: str, memory_id: UUID, **fields):
    from models.schemas import PatchMemoryRequest

    async with world.maker() as db:
        with patch.object(MemoryService, "_patch_sync_qdrant_payload", new=AsyncMock()):
            return await MemoryService(db).patch_memory(
                memory_id, PatchMemoryRequest(**fields), user
            )


@pytest.mark.parametrize("via", ["update", "patch"])
async def test_an_edit_to_conversation_while_off(world: TurnWorld, available, via) -> None:
    owner, _ws, ctx = await _setup(world, on=False)
    memory_id = await world.memory(ctx)
    with pytest.raises(ConflictError) as exc:
        if via == "update":
            await _update(world, owner, ctx, memory_id=memory_id, type="conversation")
        else:
            await _patch(world, owner, memory_id, type="conversation")
    assert exc.value.details["reason"] == "store_turns_off"
    assert (await _row(world, memory_id)).type == "note"


@pytest.mark.parametrize("via", ["update", "patch"])
async def test_an_edit_to_conversation_while_on(world: TurnWorld, available, via) -> None:
    owner, _ws, ctx = await _setup(world, on=True)
    memory_id = await world.memory(ctx)
    with pytest.raises(ValueError, match="only when it is written"):
        if via == "update":
            await _update(world, owner, ctx, memory_id=memory_id, type="conversation")
        else:
            await _patch(world, owner, memory_id, type="conversation")
    row = await _row(world, memory_id)
    assert row.type == "note" and row.source != TURN_SOURCE


async def test_a_turn_stays_a_turn_whatever_its_type(world: TurnWorld, available) -> None:
    owner, _ws, ctx = await _setup(world, on=True)
    turn = await _remember(world, owner, ctx, _turn())
    await _update(world, owner, ctx, memory_id=turn.memory_id, type="fact")
    row = await _row(world, turn.memory_id)
    assert (row.type, row.source) == ("fact", TURN_SOURCE)
    # Back to conversation, also after the setting was turned off.
    await world.execute(update(Context).where(Context.id == ctx).values(store_turns=False))
    await _patch(world, owner, turn.memory_id, type="conversation")
    row = await _row(world, turn.memory_id)
    assert (row.type, row.source) == ("conversation", TURN_SOURCE)


async def test_a_turn_is_not_replaced_by_another_type(world: TurnWorld, available) -> None:
    owner, _ws, ctx = await _setup(world, on=True)
    turn = await _remember(world, owner, ctx, _turn(details={"resource_id": "s1:3"}))
    with pytest.raises(ValueError, match="replacement is a turn too"):
        await _update(
            world,
            owner,
            ctx,
            external_id="s1:3",
            summary="The user asked.",
            content="x",
            type="note",
        )
    rows = await _rows(world, ctx)
    assert [(r.id, r.source, r.deleted_at) for r in rows] == [(turn.memory_id, TURN_SOURCE, None)]


async def test_an_off_context_refuses_the_retry_of_a_turn(world: TurnWorld, available) -> None:
    """A client that retries a turn by external_id after the setting was
    turned off gets ``store_turns_off``; the stored turn is left as it is."""
    owner, ws, ctx = await _setup(world, on=True)
    turn = await _remember(world, owner, ctx, _turn(details={"resource_id": "s1:4"}))
    await world.execute(update(Context).where(Context.id == ctx).values(store_turns=False))
    with pytest.raises(ConflictError) as exc:
        await _update(
            world,
            owner,
            ctx,
            external_id="s1:4",
            summary="The user asked.",
            content="x",
            type="conversation",
        )
    assert exc.value.details["reason"] == "store_turns_off"
    rows = await _rows(world, ctx)
    assert [(r.id, r.deleted_at) for r in rows] == [(turn.memory_id, None)]
    assert await _counters(world, ws) == (0, 1)


# ---------------------------------------------------------------- 31


async def test_paused_by_the_deployment(world: TurnWorld) -> None:
    owner, ws, ctx = await _setup(world, on=True)
    with pytest.raises(FeatureNotAvailableError) as exc:
        await _remember(world, owner, ctx, _turn())
    assert exc.value.details["store_turns_paused"] == "deployment"
    assert exc.value.details["gate"] == "deployment"
    assert await _rows(world, ctx) == []
    assert await _counters(world, ws) == (0, 0)


async def test_paused_by_the_plan(world: TurnWorld, available) -> None:
    owner, ws, ctx = await _setup(world, on=True)
    with (
        patch("services.user_fact_mark_policy.mark_gated", return_value=True),
        patch("services.user_fact_mark_policy.plan_allows_mark", return_value=False),
        pytest.raises(FeatureNotAvailableError) as exc,
    ):
        await _remember(world, owner, ctx, _turn())
    assert exc.value.details["store_turns_paused"] == "plan"
    assert exc.value.details["feature"] == "user_fact_mark"
    assert await _rows(world, ctx) == []
    assert await _counters(world, ws) == (0, 0)


# ---------------------------------------------------------------- 32


async def test_other_types_never_read_the_state(world: TurnWorld, available) -> None:
    owner, _ws, ctx = await _setup(world, on=True)
    with patch.object(turn_store, "context_turn_state", AsyncMock()) as state:
        response = await _remember(world, owner, ctx, _turn(type="note"))
    state.assert_not_awaited()
    assert (await _row(world, response.memory_id)).source != TURN_SOURCE


# ---------------------------------------------------------------- turn write refusals


async def test_a_pinned_turn_is_refused(world: TurnWorld, available) -> None:
    owner, _ws, ctx = await _setup(world, on=True)
    with pytest.raises(ValueError, match="stored conversation turn cannot"):
        await _remember(world, owner, ctx, _turn(delivery_mode="always"))
    assert await _rows(world, ctx) == []


# ---------------------------------------------------------------- 36


async def test_a_mixed_batch_reserves_both_counters(world: TurnWorld, available) -> None:
    owner, ws, ctx = await _setup(world, on=True)
    async with world.maker() as db:
        responses = await MemoryService(db).remember_many(
            [_turn(), _turn(type="note"), _turn()], user_id=owner, current_context_id=ctx
        )
    assert len(responses) == 3
    sources = sorted(r.source for r in await _rows(world, ctx))
    assert sources.count(TURN_SOURCE) == 2
    assert await _counters(world, ws) == (1, 2)


async def test_a_paused_item_fails_the_batch_and_releases_both(world: TurnWorld) -> None:
    owner, ws, ctx = await _setup(world, on=True)
    async with world.maker() as db:
        with pytest.raises(BatchItemError) as exc:
            await MemoryService(db).remember_many(
                [_turn(type="note"), _turn()], user_id=owner, current_context_id=ctx
            )
    assert exc.value.index == 1
    assert isinstance(exc.value.cause, FeatureNotAvailableError)
    assert await _rows(world, ctx) == []
    assert await _counters(world, ws) == (0, 0)


async def test_a_paused_item_is_refused_before_the_checks_and_the_counters(
    world: TurnWorld,
) -> None:
    """A full memory day counter does not answer for a paused batch: the
    paused refusal comes before the duplicate checks and both reservations."""
    owner, _ws, ctx = await _setup(world, on=True)
    full = QuotaExceededError("Daily quota exceeded", "memories_per_day")
    with (
        patch.object(
            QuotaService, "reserve_memories_per_day", new=AsyncMock(side_effect=full)
        ) as reserve,
        patch.object(MemoryService, "_refuse_duplicate", new=AsyncMock()) as duplicate,
    ):
        async with world.maker() as db:
            with pytest.raises(BatchItemError) as exc:
                await MemoryService(db).remember_many(
                    [_turn(type="note"), _turn()],
                    user_id=owner,
                    current_context_id=ctx,
                    dedupe="check",
                )
    assert exc.value.index == 1
    assert isinstance(exc.value.cause, FeatureNotAvailableError)
    assert exc.value.cause.details["store_turns_paused"] == "deployment"
    reserve.assert_not_awaited()
    duplicate.assert_not_awaited()
    assert await _rows(world, ctx) == []


# ---------------------------------------------------------------- 37


async def test_replacing_a_turn_at_a_full_pool(world: TurnWorld, available) -> None:
    owner, ws, ctx = await _setup(world, on=True)
    first = await _remember(world, owner, ctx, _turn(details={"resource_id": "turn-1"}))
    effective = AsyncMock(return_value={"memory_limit": 100, "turn_memory_limit": 1})
    with patch(
        "services.effective_quota_service.EffectiveQuotaService.get_effective_quotas", effective
    ):
        async with world.maker() as db:
            replaced = await MemoryService(db).remember(
                _turn(details={"resource_id": "turn-1"}, summary="The user asked again."),
                owner,
                current_context_id=ctx,
                _skip_daily_quota=True,
                _replacing=[first.memory_id],
            )
    assert (await _row(world, replaced.memory_id)).source == TURN_SOURCE
    assert await _counters(world, ws) == (0, 1)


async def test_the_plugin_send_creates_then_replaces_one_turn(world: TurnWorld, available) -> None:
    """#3124: the plugin hook sends every turn as ``update_memory(external_id=...)``.
    The first call (no row yet) creates a stored turn; the same call again - a
    retry whose answer was lost, or the turn grown - replaces it: one live turn."""
    owner, ws, ctx = await _setup(world, on=True)
    fields = {
        "external_id": "5f0c2d1e:3",
        "summary": "Conversation turn 3: What does the new helper return?",
        "type": "conversation",
    }
    first = await _update(world, owner, ctx, content="User:\nq\n\nAssistant:\na", **fields)
    assert first.operation == "created"
    second = await _update(world, owner, ctx, content="User:\nq\n\nAssistant:\na b", **fields)
    assert second.operation == "replaced"
    live = [r for r in await _rows(world, ctx) if r.deleted_at is None]
    assert [(r.id, r.source, r.content) for r in live] == [
        (second.memory_id, TURN_SOURCE, "User:\nq\n\nAssistant:\na b")
    ]
    assert await _counters(world, ws) == (0, 1)


# ---------------------------------------------------------------- 41


async def test_a_turn_off_before_the_gate_refuses_the_write(world: TurnWorld, available) -> None:
    owner, ws, ctx = await _setup(world, on=True)
    # The write chose its path from a state read before a turn-off committed.
    await world.execute(update(Context).where(Context.id == ctx).values(store_turns=False))
    with (
        patch.object(
            turn_store,
            "context_turn_state",
            AsyncMock(return_value=turn_store.ContextTurnState("on")),
        ),
        pytest.raises(ConflictError) as exc,
    ):
        await _remember(world, owner, ctx, _turn())
    assert exc.value.details["reason"] == "store_turns_changed"
    assert await _rows(world, ctx) == []
    assert await _counters(world, ws) == (0, 0)


# ---------------------------------------------------------------- 42


async def test_a_guard_waits_for_a_turn_write_in_flight(world: TurnWorld, available) -> None:
    owner, ws, ctx = await _setup(world, on=True)
    await world.execute(update(Context).where(Context.id == ctx).values(store_turns=False))
    async with world.maker() as writer, world.maker() as guard:
        await QuotaService(writer).check_turn_quota(ws, raise_on_exceeded=True)
        writer.add(
            Memory(
                user_id=owner,
                workspace_id=ws,
                context_id=ctx,
                summary="a turn",
                content="c",
                type="conversation",
                client="pytest",
                source=TURN_SOURCE,
            )
        )
        await writer.flush()
        pid = await backend_pid(guard)
        waiting = asyncio.ensure_future(turn_store.refuse_if_turns(guard, ctx))
        await wait_blocked(world.maker, pid)
        await writer.commit()
        with pytest.raises(ConflictError) as exc:
            await waiting
        assert exc.value.details["reason"] == "stored_turns_remain"
        await guard.rollback()


# ---------------------------------------------------------------- 38


def test_a_client_cannot_set_the_source() -> None:
    assert "source" not in RememberRequest.model_fields
