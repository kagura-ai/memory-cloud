"""The user-fact mark backfill (#3068), on Postgres.

``run_user_fact_backfill`` walks a context's memories and hands the ones
without a verdict for their current text to ``mark_memory`` on the bulk lane.
The walk, the row lock, the verdict writes and the ledger rows run on the
database. Stubbed at the module boundary only: the judge model, the vector
store's payload write, the daily counter's store (an in-memory stand-in for
``db.redis.incrby_counter``; the cap logic around it runs) and, through the
#3014 lane harness, the embedding task and the Redis quota. The harness
stubs the embedding task, so each test marks its rows embedded with an
UPDATE.

Not executed in the local unit run — needs the DB container.

These tests commit, so each deletes what it wrote.
"""

from __future__ import annotations

from datetime import datetime, timedelta
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock, patch
from uuid import UUID

import pytest
from sqlalchemy import update

from db.base import isolated_session
from models.memory import SOURCE_TYPE_CONNECTOR, Memory
from services.llm_service import LLMService
from services.supersede_verify import embedded_text_digest
from tasks import user_fact_backfill as backfill
from tasks.user_fact_backfill import UserFactBackfill, run_user_fact_backfill
from tests.integration.test_3014_user_facts_lane_db import (
    _delete_committed_rows,  # noqa: F401 — autouse fixture
    _remember,
    _scope,
    _switch,
    quiet_write,  # noqa: F401 — fixture
)
from tests.integration.test_3068_user_fact_mark_db import (
    _answer,
    _delete_extra_rows,  # noqa: F401 — autouse fixture
    _ledger,
    _row,
    _set_mark,
)
from tests.integration.test_3076_user_fact_mark_plan_db import _Counter
from utils.datetime import utcnow

pytestmark = pytest.mark.usefixtures("quiet_write")

BASE = datetime(2026, 11, 1, 12, 0)


class _Backfill:
    """``run_user_fact_backfill`` with the mark on and its outer edges stubbed.

    ``answers`` maps a summary to the judge's answer (a bool) or to an
    exception the call raises; ``during_call`` runs inside the call for that
    summary.
    """

    def __init__(
        self,
        answers: dict[str, Any] | None = None,
        *,
        default: Any = True,
        gated: bool = False,
        enabled: bool = True,
        counter: Any = None,
        during_call: dict[str, Any] | None = None,
        payload_error: bool = False,
    ) -> None:
        self.answers = answers or {}
        self.default = default
        self.gated = gated
        self.enabled = enabled
        self.counter = counter if counter is not None else _Counter()
        self.during_call = during_call or {}
        self.payload_error = payload_error
        self.judged: list[str] = []
        self.payloads: list[dict] = []

    async def run(self, db, context_id: UUID, **kw: Any) -> UserFactBackfill:
        from services import user_fact_mark

        async def complete_json(_llm, **kwargs):
            summary = next(s for s in self._summaries if s in kwargs["prompt"])
            self.judged.append(summary)
            hook = self.during_call.get(summary)
            if hook is not None:
                await hook()
            answer = self.answers.get(summary, self.default)
            if isinstance(answer, BaseException):
                raise answer
            return _answer(answer)

        async def payload(**kwargs):
            if self.payload_error:
                raise ConnectionError("vector store down")
            self.payloads.append(kwargs["payload_updates"])

        async def wait(_delay):
            return None

        async def sessions():
            async with isolated_session(db) as session:
                yield session

        config = SimpleNamespace(
            sleep_llm_provider="openai",
            sleep_llm_model="judge-model",
            sleep_llm_from_managed_lane=False,
        )
        self._summaries = await _summaries(db, context_id)
        with (
            patch.object(user_fact_mark, "mark_enabled", return_value=self.enabled),
            patch("services.user_fact_mark_policy.mark_gated", return_value=self.gated),
            patch("db.redis.incrby_counter", self.counter),
            patch("neural.config.NeuralMemoryConfig.from_db", AsyncMock(return_value=config)),
            patch.object(LLMService, "complete_json", complete_json),
            patch.object(LLMService, "resolve_paid_by", return_value="platform"),
            patch("db.qdrant.update_memory_payload_in_qdrant", payload),
            patch.object(user_fact_mark, "_retry_wait", wait),
        ):
            return await run_user_fact_backfill(
                db,
                context_id,
                dry_run=kw.pop("dry_run", False),
                session_factory=sessions,
                **kw,
            )


async def _summaries(db, context_id: UUID) -> list[str]:
    from sqlalchemy import select

    rows = (await db.execute(select(Memory.summary).where(Memory.context_id == context_id))).all()
    await db.commit()
    # Longest first, so a summary that contains another is found first.
    return sorted((r.summary for r in rows), key=len, reverse=True)


async def _note(db, owner, ws, ctx, summary: str, *, age: int, type_: str = "note") -> UUID:
    """An embedded memory created ``age`` minutes before ``BASE``."""
    memory_id = await _remember(db, owner, ws, ctx, summary, f"{summary} (body)", type_)
    await db.execute(
        update(Memory)
        .where(Memory.id == memory_id)
        .values(embedding_status="success", created_at=BASE - timedelta(minutes=age))
    )
    await db.commit()
    return memory_id


def _digest(summary: str) -> str:
    return embedded_text_digest(summary, f"{summary} (body)")


async def _mark_valid(db, memory_id: UUID, summary: str, value: bool) -> None:
    await _set_mark(db, memory_id, value=value, digest=_digest(summary))


# ---------------------------------------------------------------- the pass


@pytest.mark.asyncio
async def test_the_plan_counts_and_the_apply_judges_only_memories_without_a_verdict(db_session):
    owner, ws, ctx = await _scope(db_session)
    ctx_id = ctx.id
    never = await _note(db_session, owner, ws, ctx, "The user has a knee injury", age=1)
    judged = await _note(db_session, owner, ws, ctx, "How to boil rice", age=2)
    await _mark_valid(db_session, judged, "How to boil rice", False)
    changed = await _note(db_session, owner, ws, ctx, "Shopping list", age=3)
    old = _digest("Shopping list")
    await db_session.execute(
        update(Memory)
        .where(Memory.id == changed)
        .values(
            user_fact=False,
            user_fact_digest=old,
            embedded_text_digest=old,
            summary="The user cannot climb stairs",
            content="The user cannot climb stairs (body)",
        )
    )
    await db_session.commit()
    fact = await _note(db_session, owner, ws, ctx, "The user is vegetarian", age=4, type_="fact")
    pending = await _note(db_session, owner, ws, ctx, "Pending note", age=5)
    await db_session.execute(
        update(Memory).where(Memory.id == pending).values(embedding_status="pending")
    )
    connector = await _note(db_session, owner, ws, ctx, "Connector note", age=6)
    await db_session.execute(
        update(Memory).where(Memory.id == connector).values(source_type=SOURCE_TYPE_CONNECTOR)
    )
    erased = await _note(db_session, owner, ws, ctx, "Erased author note", age=7)
    await db_session.execute(
        update(Memory)
        .where(Memory.id == erased)
        .values(embedding_status="failed", embedding_suppressed_at=utcnow())
    )
    await db_session.commit()

    planner = _Backfill()
    plan = await planner.run(db_session, ctx_id, dry_run=True)
    assert plan.due == 2 and plan.planned == 2 and plan.complete is True
    assert planner.judged == [] and planner.counter.values == {}
    assert await _ledger(db_session, owner) == []

    judge = _Backfill()
    applied = await judge.run(db_session, ctx_id)
    assert sorted(judge.judged) == sorted(
        ["The user has a knee injury", "The user cannot climb stairs"]
    )
    assert applied.marked == 2 and applied.processed == 2 and applied.complete is True
    for memory_id, summary in [
        (never, "The user has a knee injury"),
        (changed, "The user cannot climb stairs"),
    ]:
        row = await _row(db_session, memory_id)
        assert row.user_fact is True and row.user_fact_digest == _digest(summary)
    for memory_id in (fact, pending, connector, erased):
        assert (await _row(db_session, memory_id)).user_fact is None
    assert (await _row(db_session, judged)).user_fact is False
    ledger = await _ledger(db_session, owner)
    assert len(ledger) == 2
    assert {row.call_metadata["lane"] for row in ledger} == {"bulk"}
    assert len(judge.counter.values) == 1
    (key,) = judge.counter.values
    assert key.endswith(":bulk") and judge.counter.values[key] == 2


@pytest.mark.asyncio
async def test_a_failed_call_does_not_stop_the_next_row_and_a_later_run_takes_it_again(
    db_session,
):
    owner, ws, ctx = await _scope(db_session)
    ctx_id = ctx.id
    newest = await _note(db_session, owner, ws, ctx, "The user has a knee injury", age=1)
    older = await _note(db_session, owner, ws, ctx, "The user cannot climb stairs", age=2)

    first = _Backfill({"The user has a knee injury": RuntimeError("refused")})
    result = await first.run(db_session, ctx_id)
    assert result.failed == 1 and result.marked == 1
    assert (await _row(db_session, newest)).user_fact is None
    assert (await _row(db_session, older)).user_fact is True

    second = _Backfill()
    again = await second.run(db_session, ctx_id)
    assert second.judged == ["The user has a knee injury"] and again.marked == 1


@pytest.mark.asyncio
async def test_resume_continues_after_the_cursor(db_session):
    owner, ws, ctx = await _scope(db_session)
    ctx_id = ctx.id
    await _note(db_session, owner, ws, ctx, "Memory row one", age=1)
    await _note(db_session, owner, ws, ctx, "Memory row two", age=2)
    await _note(db_session, owner, ws, ctx, "Memory row three", age=3)

    first = _Backfill({"Memory row one": RuntimeError("refused")})
    result = await first.run(db_session, ctx_id, limit=2)
    assert first.judged == ["Memory row one", "Memory row two"] and result.complete is False

    second = _Backfill()
    resumed = await second.run(db_session, ctx_id, resume=(result.last_created_at, result.last_id))
    # "Memory row one" is still due, and behind the cursor.
    assert second.judged == ["Memory row three"]
    assert resumed.examined == 1 and resumed.complete is True


@pytest.mark.asyncio
async def test_pages_cross_ties_in_created_at_by_id(db_session):
    owner, ws, ctx = await _scope(db_session)
    ctx_id = ctx.id
    ids: dict[str, UUID] = {}
    for i, summary in enumerate(
        ["Memory row a", "Memory row b", "Memory row c", "Memory row d", "Memory row e"]
    ):
        ids[summary] = await _note(db_session, owner, ws, ctx, summary, age=i)
    tie = BASE - timedelta(minutes=2)
    await db_session.execute(
        update(Memory)
        .where(Memory.id.in_([ids["Memory row c"], ids["Memory row d"]]))
        .values(created_at=tie)
    )
    await db_session.commit()
    created = {
        "Memory row a": BASE,
        "Memory row b": BASE - timedelta(minutes=1),
        "Memory row c": tie,
        "Memory row d": tie,
        "Memory row e": BASE - timedelta(minutes=4),
    }
    expected = sorted(created, key=lambda s: (created[s], ids[s]), reverse=True)

    judge = _Backfill()
    with patch.object(backfill, "PAGE_ROWS", 2), patch.object(backfill, "TEXT_ROWS", 1):
        result = await judge.run(db_session, ctx_id)
    assert judge.judged == expected
    assert result.marked == 5 and result.complete is True


@pytest.mark.asyncio
async def test_the_bulk_cap_stops_the_run_before_the_row_it_refused(db_session):
    owner, ws, ctx = await _scope(db_session)
    ctx_id = ctx.id
    newest = await _note(db_session, owner, ws, ctx, "Memory row one", age=1)
    older = await _note(db_session, owner, ws, ctx, "Memory row two", age=2)

    class _Full(_Counter):
        async def __call__(self, key, amount, ttl=None):
            value = await super().__call__(key, amount, ttl)
            return value if value < 2 else 10_000

    judge = _Backfill(counter=_Full())
    result = await judge.run(db_session, ctx_id)
    assert result.stopped == "cap" and result.marked == 1
    assert (await _row(db_session, older)).user_fact is None
    assert result.last_id == newest

    later = _Backfill()
    again = await later.run(db_session, ctx_id)
    assert later.judged == ["Memory row two"] and again.marked == 1


@pytest.mark.asyncio
async def test_an_edit_during_the_call_is_skipped(db_session):
    owner, ws, ctx = await _scope(db_session)
    ctx_id = ctx.id
    note = await _note(db_session, owner, ws, ctx, "The user has a knee injury", age=1)

    async def edit():
        async with isolated_session(db_session) as other:
            await other.execute(update(Memory).where(Memory.id == note).values(summary="Groceries"))
            await other.commit()

    judge = _Backfill(during_call={"The user has a knee injury": edit})
    result = await judge.run(db_session, ctx_id)
    assert result.skipped == 1 and result.marked == 0
    row = await _row(db_session, note)
    assert row.user_fact is None and row.user_fact_digest is None
    assert judge.payloads == []


@pytest.mark.asyncio
async def test_a_row_erased_after_the_read_is_not_judged(db_session):
    owner, ws, ctx = await _scope(db_session)
    ctx_id = ctx.id
    await _note(db_session, owner, ws, ctx, "Memory row one", age=1)
    second = await _note(db_session, owner, ws, ctx, "Memory row two", age=2)

    async def erase():
        async with isolated_session(db_session) as other:
            await other.execute(
                update(Memory)
                .where(Memory.id == second)
                .values(embedding_status="failed", embedding_suppressed_at=utcnow())
            )
            await other.commit()

    judge = _Backfill(during_call={"Memory row one": erase})
    result = await judge.run(db_session, ctx_id)
    assert judge.judged == ["Memory row one"]
    assert result.marked == 1 and result.skipped == 1
    assert (await _row(db_session, second)).user_fact is None


# --------------------------------------------------------------- blocked


@pytest.mark.asyncio
async def test_a_free_workspace_under_the_plan_gate_is_blocked(db_session):
    owner, ws, ctx = await _scope(db_session)
    ctx_id, ws_id = ctx.id, ws.id
    from models.auth import Workspace

    await db_session.execute(
        update(Workspace).where(Workspace.id == ws_id).values(plan_name="free")
    )
    await db_session.commit()
    await _note(db_session, owner, ws, ctx, "The user has a knee injury", age=1)

    judge = _Backfill(gated=True)
    result = await judge.run(db_session, ctx_id)
    assert result.blocked == "plan" and result.processed == 0
    assert judge.judged == [] and judge.counter.values == {}
    assert await _ledger(db_session, owner) == []

    await db_session.execute(
        update(Workspace).where(Workspace.id == ws_id).values(plan_name="basic")
    )
    await db_session.commit()
    entitled = _Backfill(gated=True)
    result = await entitled.run(db_session, ctx_id)
    assert result.blocked is None and result.marked == 1


@pytest.mark.asyncio
async def test_lane_off_and_mark_off_are_blocked(db_session):
    owner, ws, ctx = await _scope(db_session)
    ctx_id = ctx.id
    await _note(db_session, owner, ws, ctx, "The user has a knee injury", age=1)

    judge = _Backfill(enabled=False)
    assert (await judge.run(db_session, ctx_id)).blocked == "mark_off"
    await _switch(db_session, ctx_id, on=False)
    lane_off = _Backfill()
    assert (await lane_off.run(db_session, ctx_id)).blocked == "lane_off"
    assert judge.judged == [] and lane_off.judged == []


# --------------------------------------------------------------- reassert


@pytest.mark.asyncio
async def test_reassert_writes_the_payload_of_valid_marks_only(db_session):
    owner, ws, ctx = await _scope(db_session)
    ctx_id = ctx.id
    a = await _note(db_session, owner, ws, ctx, "Marked memory a", age=1)
    b = await _note(db_session, owner, ws, ctx, "Marked memory b", age=2)
    due = await _note(db_session, owner, ws, ctx, "Due memory row", age=3)
    await _mark_valid(db_session, a, "Marked memory a", True)
    await _mark_valid(db_session, b, "Marked memory b", True)

    reasserter = _Backfill()
    result = await reasserter.run(db_session, ctx_id, reassert=True)
    assert result.reasserted == 2 and result.processed == 2
    assert reasserter.payloads == [{"user_fact": True}, {"user_fact": True}]
    assert reasserter.judged == [] and reasserter.counter.values == {}
    assert await _ledger(db_session, owner) == []
    assert (await _row(db_session, due)).user_fact is None

    judge = _Backfill(default=False)
    result = await judge.run(db_session, ctx_id)
    assert judge.judged == ["Due memory row"] and result.unmarked == 1
    assert judge.payloads == []


@pytest.mark.asyncio
async def test_reassert_against_a_failing_vector_store_stops(db_session):
    owner, ws, ctx = await _scope(db_session)
    ctx_id = ctx.id
    rows = []
    for i in range(4):
        summary = f"Marked memory {i}"
        memory_id = await _note(db_session, owner, ws, ctx, summary, age=i)
        await _mark_valid(db_session, memory_id, summary, True)
        rows.append((memory_id, summary))

    judge = _Backfill(payload_error=True)
    result = await judge.run(db_session, ctx_id, reassert=True)
    assert result.stopped == "vector_store"
    assert result.payload_failed == 3 and result.reasserted == 0
    for memory_id, summary in rows:
        row = await _row(db_session, memory_id)
        assert row.user_fact is True and row.user_fact_digest == _digest(summary)
