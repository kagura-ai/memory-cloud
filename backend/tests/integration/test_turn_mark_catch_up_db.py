"""#3098: the scheduled catch-up of the user-fact mark for stored turns, on Postgres.

1. Order: oldest first inside a context; contexts by their oldest waiting
   turn, round-robin.
2. Which rows: live stored turns with no verdict, embedded, at least an hour
   old; curated rows, judged turns, pending embeds and fresh turns get no call.
3. The bulk key is the one spent; at the bulk cap the workspace's other
   context is skipped and another workspace is still judged.
4. Blocked contexts (lane off, user_fact_mark off, plan without the mark
   where gated): no call, counted.
5. A context whose store_turns was turned off, with rows left: judged; the
   deployment switch STORE_TURNS_ENABLED does not matter.
6. A deadline in the past: one step, truncated.
7. A second run calls only for rows still without a verdict; a row whose call
   failed is passed within the run and taken by the next one.
8. A context that raises is rolled back and the next one runs.

``mark_memory`` runs for real against the database (row reads, the plan and
switch reads, the row lock, the verdict write). Stubbed at the module
boundary only: the judge model, the vector payload write, the ledger write
and the daily counter's store (an in-memory stand-in for
``db.redis.incrby_counter``; the cap logic around it runs). Rows are committed
through sessions of their own and deleted by id. Not executed in the local
unit run — needs the DB container.
"""

from __future__ import annotations

import time
from contextlib import ExitStack
from datetime import timedelta
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock, patch
from uuid import UUID

import pytest
import pytest_asyncio
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from config.settings import get_settings
from models.config import ContextSearchConfig
from models.memory import Memory
from repositories.config_repository import search_config_defaults
from services.llm_service import LLMResponse, LLMService
from tasks import user_fact_backfill as backfill
from tasks.user_fact_backfill import TurnMarkCatchUp, run_turn_mark_catch_up
from tests.integration._turn_world import TurnWorld
from utils.datetime import utcnow

pytestmark = pytest.mark.asyncio(loop_scope="session")


@pytest_asyncio.fixture(loop_scope="session")
async def world(async_engine):
    w = TurnWorld(async_sessionmaker(async_engine, class_=AsyncSession, expire_on_commit=False))
    try:
        yield w
    finally:
        await w.cleanup()


class _Counter:
    """The daily counter's store: ``incrby_counter`` over a dict."""

    def __init__(self) -> None:
        self.values: dict[str, int] = {}

    async def __call__(self, key: str, amount: int, ttl: int | None = None) -> int:
        self.values[key] = self.values.get(key, 0) + amount
        return self.values[key]

    def lane(self, ws: UUID, lane: str) -> int:
        day = utcnow().strftime("%Y-%m-%d")
        key = f"user_fact_mark:{ws}:{day}" + ("" if lane == "live" else f":{lane}")
        return self.values.get(key, 0)


def _answer(about_user: bool) -> LLMResponse:
    return LLMResponse(
        parsed={"about_user": about_user},
        total_tokens=20,
        input_tokens=15,
        output_tokens=5,
        cached_input_tokens=0,
        provider="openai",
        model="judge-model",
    )


class _Judge:
    """The mark on, its outer edges stubbed; ``judged`` lists the summaries
    sent, in order. ``fail`` names summaries whose call fails (no answer, not
    retried)."""

    def __init__(self, world: TurnWorld, *, gated: bool = False, fail: set[str] | None = None):
        self.world = world
        self.gated = gated
        self.fail = set(fail or ())
        self.counter = _Counter()
        self.judged: list[str] = []

    def patches(self) -> ExitStack:
        from services import user_fact_mark

        async def complete_json(_llm: Any, **kwargs: Any) -> LLMResponse:
            prompt = kwargs["prompt"]
            summary = next(
                (s for s in sorted(self._known, key=len, reverse=True) if s in prompt), "?"
            )
            self.judged.append(summary)
            if summary in self.fail:
                raise PermissionError("refused")
            return _answer(summary.startswith("about"))

        config = SimpleNamespace(
            sleep_llm_provider="openai",
            sleep_llm_model="judge-model",
            sleep_llm_from_managed_lane=False,
        )
        stack = ExitStack()
        stack.enter_context(patch.object(user_fact_mark, "mark_enabled", return_value=True))
        stack.enter_context(
            patch("services.user_fact_mark_policy.mark_gated", return_value=self.gated)
        )
        stack.enter_context(patch("db.redis.incrby_counter", self.counter))
        stack.enter_context(
            patch("neural.config.NeuralMemoryConfig.from_db", AsyncMock(return_value=config))
        )
        stack.enter_context(patch.object(LLMService, "complete_json", complete_json))
        stack.enter_context(patch.object(LLMService, "resolve_paid_by", return_value="platform"))
        stack.enter_context(patch.object(user_fact_mark, "_record", AsyncMock()))
        stack.enter_context(
            patch.object(user_fact_mark, "_set_payload", AsyncMock(return_value=True))
        )
        stack.enter_context(patch.object(user_fact_mark, "_retry_wait", AsyncMock()))
        return stack

    async def run(self, **kw: Any) -> TurnMarkCatchUp:
        async with self.world.maker() as db:
            self._known = list(
                (await db.execute(select(Memory.summary).where(Memory.summary.is_not(None))))
                .scalars()
                .all()
            )
            await db.commit()

        def sessions():
            async def gen():
                async with self.world.maker() as session:
                    yield session

            return gen()

        with self.patches():
            async with self.world.maker() as db:
                return await run_turn_mark_catch_up(
                    db, now=utcnow(), session_factory=sessions, **kw
                )


async def _scope(world: TurnWorld, *, plan: str = "pro", lane: bool = True, mark: str = "auto",
                 **fields: Any) -> tuple[str, UUID, UUID]:  # fmt: skip
    owner = await world.user()
    ws = await world.workspace(owner, plan=plan)
    ctx = await _context(world, ws, owner, lane=lane, mark=mark, **fields)
    return owner, ws, ctx


async def _context(world: TurnWorld, ws: UUID, owner: str, *, lane: bool = True,
                   mark: str = "auto", **fields: Any) -> UUID:  # fmt: skip
    values = {"store_turns": True, "store_turns_changed_at": utcnow(), **fields}
    ctx = await world.context(ws, owner, **values)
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
    return ctx


async def _turn(world: TurnWorld, ctx: UUID, summary: str, *, hours: float = 5,
                status: str = "success", **fields: Any) -> UUID:  # fmt: skip
    created = utcnow() - timedelta(hours=hours)
    return await world.memory(
        ctx,
        turn=True,
        summary=summary,
        content=f"{summary} (body)",
        created_at=created,
        updated_at=created,
        embedding_status=status,
        **fields,
    )


async def _verdict(world: TurnWorld, mid: UUID) -> bool | None:
    async with world.maker() as db:
        return await db.scalar(select(Memory.user_fact).where(Memory.id == mid))


# ---------------------------------------------------------------- 1, 2


async def test_oldest_first_and_only_waiting_turns(world: TurnWorld) -> None:
    _owner, ws, ctx = await _scope(world)
    await _turn(world, ctx, "cu1 third", hours=3)
    await _turn(world, ctx, "cu1 first", hours=9)
    await _turn(world, ctx, "cu1 second", hours=6)
    curated = await world.memory(
        ctx, summary="cu1 curated", created_at=utcnow() - timedelta(hours=8),
        embedding_status="success",
    )  # fmt: skip
    judged = await _turn(world, ctx, "cu1 judged", hours=8, user_fact=False)
    pending = await _turn(world, ctx, "cu1 pending", hours=7, status="pending")
    fresh = await _turn(world, ctx, "cu1 fresh", hours=0.5)

    judge = _Judge(world)
    result = await judge.run()

    ours = [s for s in judge.judged if s.startswith("cu1")]
    assert ours == ["cu1 first", "cu1 second", "cu1 third"]
    assert result.judged >= 3
    for mid in (curated, pending, fresh):
        assert await _verdict(world, mid) is None
    assert await _verdict(world, judged) is False
    # The bulk key is the one spent, not the live or the turn lane.
    assert judge.counter.lane(ws, "bulk") == 3
    assert judge.counter.lane(ws, "live") == 0
    assert judge.counter.lane(ws, "turn") == 0


async def test_contexts_by_their_oldest_waiting_turn_round_robin(world: TurnWorld) -> None:
    owner, ws, newer = await _scope(world)
    older = await _context(world, ws, owner)
    for i in range(3):
        await _turn(world, newer, f"cu2 newer {i}", hours=5 - i * 0.1)
        await _turn(world, older, f"cu2 older {i}", hours=10 - i * 0.1)

    judge = _Judge(world)
    with patch.object(backfill, "CATCH_UP_STEP", 2):
        await judge.run()

    ours = [s for s in judge.judged if s.startswith("cu2")]
    assert ours == [
        "cu2 older 0", "cu2 older 1", "cu2 newer 0", "cu2 newer 1", "cu2 older 2", "cu2 newer 2",
    ]  # fmt: skip


# ---------------------------------------------------------------- 3


async def test_at_the_bulk_cap_the_workspace_is_done_and_another_goes_on(
    world: TurnWorld,
) -> None:
    owner, ws, first = await _scope(world)
    second = await _context(world, ws, owner)
    _owner2, other_ws, other = await _scope(world)
    for i in range(2):
        await _turn(world, first, f"cu3 first {i}", hours=10 - i * 0.1)
        await _turn(world, second, f"cu3 second {i}", hours=8 - i * 0.1)
        await _turn(world, other, f"cu3 other {i}", hours=9 - i * 0.1)

    judge = _Judge(world)
    settings = get_settings()
    with patch.object(settings, "user_fact_mark_max_bulk_calls_per_day", 2):
        result = await judge.run()

    ours = [s for s in judge.judged if s.startswith("cu3")]
    assert "cu3 first 0" in ours and "cu3 first 1" in ours
    assert not [s for s in ours if s.startswith("cu3 second")]
    assert [s for s in ours if s.startswith("cu3 other")] == ["cu3 other 0", "cu3 other 1"]
    assert result.capped_workspaces >= 1
    assert judge.counter.lane(other_ws, "bulk") == 2


# ---------------------------------------------------------------- 4


@pytest.mark.parametrize(
    ("scope", "gated"),
    [
        ({"lane": False}, False),
        ({"mark": "off"}, False),
        ({"plan": "free"}, True),
    ],
    ids=["lane-off", "context-off", "plan"],
)
async def test_a_blocked_context_gets_no_call(world: TurnWorld, scope, gated) -> None:
    from config.plan_tiers import has_feature

    if gated:
        assert not has_feature("free", "user_fact_mark")
    _owner, ws, blocked = await _scope(world, **scope)
    waiting = await _turn(world, blocked, "cu4 blocked", hours=6)

    judge = _Judge(world, gated=gated)
    result = await judge.run()

    assert "cu4 blocked" not in judge.judged
    assert await _verdict(world, waiting) is None
    assert result.blocked >= 1
    assert judge.counter.lane(ws, "bulk") == 0


# ---------------------------------------------------------------- 5


async def test_a_context_turned_off_with_rows_left_is_judged(world: TurnWorld) -> None:
    _owner, _ws, ctx = await _scope(world, store_turns=False)
    mid = await _turn(world, ctx, "about cu5 off", hours=6)
    assert get_settings().store_turns_enabled is False

    judge = _Judge(world)
    await judge.run()

    assert "about cu5 off" in judge.judged
    assert await _verdict(world, mid) is True


# ---------------------------------------------------------------- 6


async def test_a_past_deadline_ends_the_run_after_one_step(world: TurnWorld) -> None:
    _owner, _ws, ctx = await _scope(world)
    await _turn(world, ctx, "cu6 a", hours=40)
    await _turn(world, ctx, "cu6 b", hours=39)

    judge = _Judge(world)
    with patch.object(backfill, "CATCH_UP_STEP", 1):
        result = await judge.run(deadline=time.monotonic() - 1)

    assert result.truncated == 1
    assert len(judge.judged) == 1


# ---------------------------------------------------------------- 7


async def test_a_second_run_takes_only_what_is_left(world: TurnWorld) -> None:
    _owner, ws, ctx = await _scope(world)
    ok = await _turn(world, ctx, "cu7 ok", hours=9)
    failing = await _turn(world, ctx, "cu7 failing", hours=8)
    later = await _turn(world, ctx, "cu7 later", hours=7)

    first = _Judge(world, fail={"cu7 failing"})
    result = await first.run()
    assert [s for s in first.judged if s.startswith("cu7")] == [
        "cu7 ok",
        "cu7 failing",
        "cu7 later",
    ]
    assert result.failed >= 1
    assert await _verdict(world, ok) is False
    assert await _verdict(world, failing) is None
    assert await _verdict(world, later) is False

    second = _Judge(world)
    await second.run()
    assert [s for s in second.judged if s.startswith("cu7")] == ["cu7 failing"]
    assert await _verdict(world, failing) is False
    assert second.counter.lane(ws, "bulk") == 1


# ---------------------------------------------------------------- 8


async def test_a_failing_context_is_rolled_back_and_the_next_runs(world: TurnWorld) -> None:
    _o1, _w1, bad = await _scope(world)
    _o2, _w2, good = await _scope(world)
    await _turn(world, bad, "cu8 bad", hours=20)
    good_turn = await _turn(world, good, "cu8 good", hours=10)
    real = backfill.run_user_fact_backfill

    async def fail_for_bad(db, context_id, **kw):
        if context_id == bad:
            await db.execute(select(Memory.id).limit(1))
            raise RuntimeError("step failed")
        return await real(db, context_id, **kw)

    judge = _Judge(world)
    with patch.object(backfill, "run_user_fact_backfill", fail_for_bad):
        await judge.run()

    assert "cu8 bad" not in judge.judged
    assert "cu8 good" in judge.judged
    assert await _verdict(world, good_turn) is False


# ---------------------------------------------------------------- 9


async def _delete_workspace(world: TurnWorld, ws: UUID) -> None:
    """A soft delete as ``WorkspaceService.delete_workspace`` leaves it: the
    workspace row stamped, its contexts, configs and rows untouched."""
    from sqlalchemy import update

    from models.auth import Workspace

    await world.execute(update(Workspace).where(Workspace.id == ws).values(deleted_at=utcnow()))


async def test_a_deleted_workspace_gets_no_call(world: TurnWorld) -> None:
    """#3098: the stored turns of a soft-deleted workspace are never sent to the
    judge, by the catch-up or by the backfill command (the shared predicate)."""
    _owner, ws, ctx = await _scope(world)
    waiting = await _turn(world, ctx, "cu9 deleted", hours=6)
    _owner2, _ws2, live = await _scope(world)
    await _turn(world, live, "cu9 live", hours=6)
    await _delete_workspace(world, ws)

    async with world.maker() as db:
        listed = {
            row.context_id
            for row in (await db.execute(backfill.waiting_turn_contexts_stmt(utcnow()))).all()
        }
        await db.commit()
    assert ctx not in listed and live in listed

    judge = _Judge(world)
    await judge.run()
    assert "cu9 deleted" not in judge.judged
    assert "cu9 live" in judge.judged
    assert await _verdict(world, waiting) is None
    assert judge.counter.lane(ws, "bulk") == 0

    command = _Judge(world)
    with command.patches():
        async with world.maker() as db:
            result = await backfill.run_user_fact_backfill(
                db, ctx, dry_run=False, turns=backfill.TurnWalk(ws, utcnow())
            )
    assert result.blocked == "workspace_deleted"
    assert command.judged == []
    assert await _verdict(world, waiting) is None
