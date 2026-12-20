"""#3245 job 2: Sleep's questions on Postgres (the ask branch of ``lane_select``,
``services.lane_questions``, the routes and the rollback).

A private, trusted context created by the run's user, with the user facts
lane on and ``sleep_lane_questions`` on, the deployment switch on. The Sleep
model is the fake of ``test_3245_lane_select_db`` (``p`` per summary).

The ask branch: a row whose ``p`` is unsure becomes an open question
(``asked``, a ``lane_ask`` action, its type untouched); with the picker off
every row from the ask threshold up is asked about; at most ten open per
context; never while a yes would not fit the lane's caps, under a binding a
yes would cross, in a run that grades ``failed``, for a declined row, a row
with no verdict or one Sleep may not pick; an expired question is not asked
again while its text is the same; one whose text changed is withdrawn and
judged again.

Not executed in the local unit run — needs the DB container.
"""

from __future__ import annotations

import contextlib
from collections.abc import AsyncIterator
from datetime import timedelta
from typing import Any
from unittest.mock import AsyncMock, patch
from uuid import UUID, uuid4

import pytest
import pytest_asyncio
from sqlalchemy import select, text, update
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from models.memory import Memory
from models.sleep import SleepAction, SleepLaneDecision
from repositories.config_repository import ContextSearchConfigRepository
from tests.integration._turn_world import TurnWorld
from tests.integration.test_3245_lane_select_db import (
    FakeJudge,
    _actions,
    _blob,
    _row,
    _run,
    _types,
    _vector_store,
)
from utils.datetime import utcnow

pytestmark = pytest.mark.asyncio(loop_scope="session")


@pytest_asyncio.fixture(loop_scope="session")
async def world(async_engine):
    w = TurnWorld(async_sessionmaker(async_engine, class_=AsyncSession, expire_on_commit=False))
    try:
        yield w
    finally:
        async with w.maker() as db:
            for ws_id in w.workspaces:
                await db.execute(
                    text("DELETE FROM sleep_reports WHERE workspace_id = :ws"), {"ws": ws_id}
                )
                await db.execute(text("DELETE FROM agents WHERE workspace_id = :ws"), {"ws": ws_id})
            await db.commit()
        await w.cleanup()


@pytest.fixture(autouse=True)
def jobs_on(monkeypatch):
    from config.settings import get_settings

    monkeypatch.setattr(get_settings(), "sleep_experimental_jobs_enabled", True)


async def _setup(
    world: TurnWorld, *, rows: int | None = 4, picker: bool = False, questions: bool = True
) -> tuple[str, UUID, UUID]:
    owner = await world.user("laneq")
    ws = await world.workspace(owner)
    ctx = await world.context(ws, owner, sleep_mode="full")
    async with world.maker() as db:
        config = await ContextSearchConfigRepository(db).create_or_get(ctx)
        config.user_facts_lane = True
        config.sleep_lane_picker = picker
        config.sleep_lane_questions = questions
        config.user_facts_lane_rows = rows
        await db.commit()
    return owner, ws, ctx


async def _ledger(world: TurnWorld, ctx: UUID) -> dict[UUID, dict[str, Any]]:
    async with world.maker() as db:
        rows = await db.execute(
            select(SleepLaneDecision).where(SleepLaneDecision.context_id == ctx)
        )
        return {
            r.memory_id: {
                "state": r.state,
                "asked_at": r.asked_at,
                "expires_at": r.expires_at,
                "asked_count": r.asked_count,
                "applied_report_id": r.applied_report_id,
                "id": r.id,
            }
            for r in rows.scalars()
        }


async def test_questions_alone_ask_about_unsure_and_likely_rows(world: TurnWorld) -> None:
    """With the picker off, nothing enters the lane without a yes: every row
    from the ask threshold up is asked about; the type is never changed."""
    owner, ws, ctx = await _setup(world)
    unsure = await _row(world, ctx, "The user may be vegetarian")
    likely = await _row(world, ctx, "The user cannot eat gluten")
    low = await _row(world, ctx, "Meeting notes from Tuesday")
    judge = FakeJudge(
        {
            "The user may be vegetarian": 0.6,
            "The user cannot eat gluten": 0.95,
            "Meeting notes from Tuesday": 0.1,
        }
    )
    with _vector_store() as store:
        report = await _run(world, owner, ws, ctx, judge)

    assert report.status == "completed", report.error_message
    details = _blob(report)["details"]
    assert details["picked"] == 0 and details["asked"] == 2 and details["judged"] == 3
    assert details["questions"] == {"open": 2, "max_open": 10}
    assert details["no_action_reasons"] == {"below_threshold": 1}
    ledger = await _ledger(world, ctx)
    assert {m: v["state"] for m, v in ledger.items()} == {
        unsure: "asked",
        likely: "asked",
        low: "judged",
    }
    for mem in (unsure, likely):
        row = ledger[mem]
        assert row["applied_report_id"] == report.id and row["asked_count"] == 0
        assert row["expires_at"] - row["asked_at"] == timedelta(days=30)
    # A question changes no memory and patches no payload.
    assert await _types(world, [unsure, likely, low]) == dict.fromkeys(
        (unsure, likely, low), ("preference", 1)
    )
    store.assert_not_awaited()
    actions = await _actions(world, report.id)
    assert {a.action_type for a in actions} == {"lane_ask"}
    by_memory = {a.memory_id: a.details for a in actions}
    assert set(by_memory) == {unsure, likely}
    assert by_memory[unsure]["decision_id"] == str(ledger[unsure]["id"])
    assert by_memory[unsure]["p"] == 0.6 and by_memory[unsure]["reason"] == "preference"
    assert by_memory[unsure]["expires_at"].endswith("Z")
    assert set(by_memory[unsure]) == {"decision_id", "p", "reason", "expires_at"}


async def test_with_the_picker_on_the_likely_row_is_picked_and_the_unsure_one_asked(
    world: TurnWorld,
) -> None:
    owner, ws, ctx = await _setup(world, picker=True)
    likely = await _row(world, ctx, "The user cannot eat gluten")
    unsure = await _row(world, ctx, "The user may be vegetarian")
    low = await _row(world, ctx, "Meeting notes from Tuesday")
    judge = FakeJudge(
        {
            "The user cannot eat gluten": 0.95,
            "The user may be vegetarian": 0.5,
            "Meeting notes from Tuesday": 0.39,
        }
    )
    with _vector_store():
        report = await _run(world, owner, ws, ctx, judge)
    details = _blob(report)["details"]
    assert (details["picked"], details["asked"]) == (1, 1)
    assert details["no_action_reasons"] == {"below_threshold": 1}
    states = {m: v["state"] for m, v in (await _ledger(world, ctx)).items()}
    assert states == {likely: "picked", unsure: "asked", low: "judged"}
    assert [a.action_type for a in await _actions(world, report.id)] == ["lane_pick", "lane_ask"]


async def test_at_most_ten_open_questions_per_context(world: TurnWorld) -> None:
    # A lane with room for a yes to every one of them (each open question
    # holds its room).
    owner, ws, ctx = await _setup(world, rows=12)
    mems = [await _row(world, ctx, f"The user may like hiking {i}") for i in range(12)]
    judge = FakeJudge({f"The user may like hiking {i}": 0.6 for i in range(12)})
    with _vector_store():
        report = await _run(world, owner, ws, ctx, judge, calls=5)
    details = _blob(report)["details"]
    assert details["asked"] == 10
    assert details["no_action_reasons"] == {"questions_full": 2}
    states = [v["state"] for v in (await _ledger(world, ctx)).values()]
    assert sorted(states) == ["asked"] * 10 + ["judged"] * 2

    # The next pass asks none (no model call: no question room).
    judge2 = FakeJudge({})
    with _vector_store():
        report2 = await _run(world, owner, ws, ctx, judge2)
    assert judge2.prompts == []
    assert _blob(report2)["details"]["asked"] == 0
    assert len(mems) == 12


async def test_no_question_while_a_yes_would_not_fit_the_lane(world: TurnWorld) -> None:
    """A run that names the phase judges with no room (every ``p`` lands in
    the ledger) but asks nothing a yes could not be recorded for."""
    owner, ws, ctx = await _setup(world, rows=1)
    await _row(world, ctx, "The user is left-handed", type="fact")
    unsure = await _row(world, ctx, "The user may be vegetarian")
    judge = FakeJudge({"The user may be vegetarian": 0.6})
    with _vector_store():
        report = await _run(world, owner, ws, ctx, judge)
    details = _blob(report)["details"]
    assert details["asked"] == 0 and details["judged"] == 1
    assert details["no_action_reasons"] == {"cap_rows": 1}
    assert (await _ledger(world, ctx))[unsure]["state"] == "judged"


async def test_open_questions_hold_the_room_a_yes_would_take(world: TurnWorld) -> None:
    """With one free row in the lane, one question is open at a time: each
    open question holds the room a yes to it would take, in the pass that
    asks it and in the passes after, so every yes to the open questions fits
    together and none answers ``no_room``."""
    owner, ws, ctx = await _setup(world, rows=4)
    for i in range(3):
        await _row(world, ctx, f"The user is left-handed {i}", type="fact")
    summaries = [f"The user may like hiking {i}" for i in range(8)]
    mems = [await _row(world, ctx, s) for s in summaries]
    with _vector_store():
        report = await _run(world, owner, ws, ctx, FakeJudge(dict.fromkeys(summaries, 0.6)))
    details = _blob(report)["details"]
    assert details["asked"] == 1
    assert details["no_action_reasons"] == {"cap_rows": 7}
    assert details["questions"] == {"open": 1, "max_open": 10}
    ledger = await _ledger(world, ctx)
    asked = [m for m in mems if ledger[m]["state"] == "asked"]
    assert len(asked) == 1

    # The next pass asks no other: the open one holds the free row.
    with _vector_store():
        report2 = await _run(world, owner, ws, ctx, FakeJudge({}))
    assert _blob(report2)["details"]["asked"] == 0
    # A yes to it fits.
    with _vector_store():
        items = await _answer(world, owner, ctx, [(asked[0], "yes")])
    assert items[0]["status"] == "recorded"


async def test_with_the_picker_on_a_pick_leaves_an_open_questions_room(world: TurnWorld) -> None:
    """An open question holds the lane's free row against the picks too: a
    later likely row is not picked into it (``cap_rows``), and the person's
    yes to the question is recorded, not ``no_room``."""
    owner, ws, ctx = await _setup(world, rows=2, picker=True)
    await _row(world, ctx, "The user is left-handed", type="fact")
    unsure = await _row(world, ctx, "The user may be vegetarian")
    with _vector_store():
        report = await _run(world, owner, ws, ctx, FakeJudge({"The user may be vegetarian": 0.6}))
    assert _blob(report)["details"]["asked"] == 1
    assert (await _ledger(world, ctx))[unsure]["state"] == "asked"

    likely = await _row(world, ctx, "The user cannot eat gluten")
    with _vector_store():
        report2 = await _run(world, owner, ws, ctx, FakeJudge({"The user cannot eat gluten": 0.9}))
    details = _blob(report2)["details"]
    assert (details["picked"], details["asked"]) == (0, 0)
    assert details["no_action_reasons"] == {"cap_rows": 1}
    # The report's lane size is the lane's own: the held room is not in it.
    assert details["lane"]["rows"] == 1
    assert (await _ledger(world, ctx))[likely]["state"] == "judged"

    with _vector_store():
        items = await _answer(world, owner, ctx, [(unsure, "yes")])
    assert items[0]["status"] == "recorded"
    assert (await _decision(world, unsure)).state == "confirmed"


async def test_a_pass_with_no_row_in_the_band_reads_no_question_gate(world: TurnWorld) -> None:
    """Rows below the band are counted under ``below_threshold`` with no
    pick lock taken and no state read for the questions."""
    from services.sleep.lane_select import LaneSelectPhase

    owner, ws, ctx = await _setup(world, picker=True)
    for i in range(3):
        await _row(world, ctx, f"The user may like jazz {i}")
    judge = FakeJudge({f"The user may like jazz {i}": 0.1 for i in range(3)})
    gate = AsyncMock(side_effect=AssertionError("no gate read"))
    with _vector_store(), patch.object(LaneSelectPhase, "_pick_gate", new=gate):
        report = await _run(world, owner, ws, ctx, judge)
    details = _blob(report)["details"]
    assert details["asked"] == 0
    assert details["no_action_reasons"] == {"below_threshold": 3}


async def test_a_pass_that_can_ask_nothing_takes_no_pick_lock(world: TurnWorld) -> None:
    """Rows in the band that could not be asked about (the lane full with the
    person's own facts) are decided on the unlocked read: no pick lock, no
    gate read, counted under ``cap_rows``."""
    from services.sleep.lane_select import LaneSelectPhase

    owner, ws, ctx = await _setup(world, rows=1)
    await _row(world, ctx, "The user is left-handed", type="fact")
    for i in range(2):
        await _row(world, ctx, f"The user may like jazz {i}")
    judge = FakeJudge({f"The user may like jazz {i}": 0.6 for i in range(2)})
    gate = AsyncMock(side_effect=AssertionError("no gate read"))
    with _vector_store(), patch.object(LaneSelectPhase, "_pick_gate", new=gate):
        report = await _run(world, owner, ws, ctx, judge)
    details = _blob(report)["details"]
    assert details["asked"] == 0
    assert details["no_action_reasons"] == {"cap_rows": 2}
    gate.assert_not_awaited()


async def test_a_question_about_a_forgotten_or_pinned_memory_is_withdrawn(
    world: TurnWorld,
) -> None:
    """A question that can be neither delivered nor answered does not hold
    a place among the open questions until it expires."""
    owner, ws, ctx = await _setup(world)
    forgotten = await _asked(world, ctx, "The user may be vegetarian")
    pinned = await _asked(world, ctx, "The user may cycle")
    waiting = await _asked(world, ctx, "The user may like tea")
    kept = await _asked(world, ctx, "The user may like jazz")
    await world.execute(update(Memory).where(Memory.id == forgotten).values(deleted_at=utcnow()))
    await world.execute(update(Memory).where(Memory.id == pinned).values(delivery_mode="always"))
    # Waiting for a re-embed (same text): not pickable for that moment only.
    await world.execute(
        update(Memory).where(Memory.id == waiting).values(embedding_status="pending")
    )
    with _vector_store():
        await _run(world, owner, ws, ctx, FakeJudge({}))
    ledger = await _ledger(world, ctx)
    assert ledger[forgotten]["state"] == "withdrawn"
    assert ledger[pinned]["state"] == "withdrawn"
    assert ledger[waiting]["state"] == "asked"
    assert ledger[kept]["state"] == "asked"


async def test_a_question_whose_embedding_failed_is_withdrawn_and_a_yes_is_not_open(
    world: TurnWorld,
) -> None:
    """A row whose embedding failed is no row Sleep may pick, as a pinned
    one: it is not listed, a yes to it is ``not_open``, and the next pass
    withdraws its question instead of keeping it in an open slot (and its
    room held) until it expires."""
    owner, ws, ctx = await _setup(world)
    broken = await _asked(world, ctx, "The user may like tea")
    kept = await _asked(world, ctx, "The user may like jazz")
    await world.execute(
        update(Memory)
        .where(Memory.id == broken)
        .values(embedding_status="failed", embedding_error="provider down")
    )
    assert [q.memory_id for q in await _read(world, owner, ctx)] == [kept]
    with _vector_store():
        items = await _answer(world, owner, ctx, [(broken, "yes")])
    assert items[0]["status"] == "not_open"
    assert await _types(world, [broken]) == {broken: ("preference", 1)}
    with _vector_store():
        await _run(world, owner, ws, ctx, FakeJudge({}))
    ledger = await _ledger(world, ctx)
    assert ledger[broken]["state"] == "withdrawn"
    assert ledger[kept]["state"] == "asked"


async def test_a_binding_a_yes_would_cross_gets_no_question(world: TurnWorld) -> None:
    from models.agent import Agent, AgentContextBinding

    owner, ws, ctx = await _setup(world)
    unsure = await _row(world, ctx, "The user may be vegetarian")
    async with world.maker() as db:
        agent = Agent(
            id=uuid4(),
            workspace_id=ws,
            name=f"agent-{uuid4().hex[:6]}",
            owner_user_id=owner,
            status="active",
            enforcement_mode="enforce",
        )
        db.add(agent)
        await db.flush()
        db.add(
            AgentContextBinding(
                id=uuid4(),
                agent_id=agent.id,
                context_id=ctx,
                created_by=owner,
                allowed_memory_types=["preference"],
            )
        )
        await db.commit()
    judge = FakeJudge({"The user may be vegetarian": 0.6})
    with _vector_store():
        report = await _run(world, owner, ws, ctx, judge)
    details = _blob(report)["details"]
    assert details["asked"] == 0
    assert details["no_action_reasons"] == {"binding_type_filter": 1}
    assert (await _ledger(world, ctx))[unsure]["state"] == "judged"


async def test_a_failed_run_asks_nothing(world: TurnWorld) -> None:
    """Every judge call raised: the run grades failed and ``rollback_sleep_run``
    would not take it, so no question is written, not even from a stored
    judgement in the band."""
    owner, ws, ctx = await _setup(world)
    stored = await _row(world, ctx, "The user may be vegetarian")
    with _vector_store():
        await _run(world, owner, ws, ctx, FakeJudge({}))
    # A stored judgement in the band, left judged (the switch was off then).
    async with world.maker() as db:
        await db.execute(
            update(SleepLaneDecision)
            .where(SleepLaneDecision.memory_id == stored)
            .values(state="judged", p=0.6, prompt_version=1)
        )
        await db.commit()
    await _row(world, ctx, "A new row to judge")
    with _vector_store():
        report = await _run(world, owner, ws, ctx, FakeJudge({}, raises=True))
    assert report.status == "failed"
    details = _blob(report)["details"]
    assert details.get("run_failed") is True and details["asked"] == 0
    assert (await _ledger(world, ctx))[stored]["state"] == "judged"


async def test_stored_judgements_in_the_band_are_asked_with_no_model_call(
    world: TurnWorld,
) -> None:
    """A row judged while the questions were off is asked about once they are
    on, from its stored ``p``; a row with no verdict, a declined row and one
    Sleep may no longer pick are never asked."""
    owner, ws, ctx = await _setup(world, questions=False)
    banded = await _row(world, ctx, "The user may be vegetarian")
    pinned = await _row(world, ctx, "The user may like tea")
    declined = await _row(world, ctx, "The user may own a car")
    no_verdict = await _row(world, ctx, "The user may cycle")
    judge = FakeJudge(
        {
            "The user may be vegetarian": 0.6,
            "The user may like tea": 0.6,
            "The user may own a car": 0.6,
            "The user may cycle": 0.6,
        }
    )
    async with world.maker() as db:
        config = await ContextSearchConfigRepository(db).create_or_get(ctx)
        config.sleep_lane_picker = True  # listed and judging; nothing above 0.8
        await db.commit()
    with _vector_store():
        await _run(world, owner, ws, ctx, judge)
    first = await _ledger(world, ctx)
    assert len(first) == 4 and all(v["state"] == "judged" for v in first.values())
    async with world.maker() as db:
        await db.execute(update(Memory).where(Memory.id == pinned).values(delivery_mode="always"))
        await db.execute(
            update(SleepLaneDecision)
            .where(SleepLaneDecision.memory_id == declined)
            .values(state="declined", answered_via="edit")
        )
        await db.execute(
            update(SleepLaneDecision)
            .where(SleepLaneDecision.memory_id == no_verdict)
            .values(prompt_version=None, p=0.6)
        )
        config = await ContextSearchConfigRepository(db).create_or_get(ctx)
        config.sleep_lane_questions = True
        config.sleep_lane_picker = False
        await db.commit()

    judge2 = FakeJudge({"The user may cycle": 0.1})
    with _vector_store():
        report = await _run(world, owner, ws, ctx, judge2)
    states = {m: v["state"] for m, v in (await _ledger(world, ctx)).items()}
    assert states[banded] == "asked"
    assert states[pinned] == "judged"
    assert states[declined] == "declined"
    # The no-verdict row was sent again (alone) and judged below the band.
    assert states[no_verdict] == "judged"
    assert [a.memory_id for a in await _actions(world, report.id)] == [banded]


async def test_an_expired_question_is_not_asked_again_until_its_text_changes(
    world: TurnWorld,
) -> None:
    owner, ws, ctx = await _setup(world)
    mem = await _row(world, ctx, "The user may be vegetarian")
    judge = FakeJudge({"The user may be vegetarian": 0.6, "The user is vegetarian now": 0.6})
    with _vector_store():
        await _run(world, owner, ws, ctx, judge)
    assert (await _ledger(world, ctx))[mem]["state"] == "asked"
    await world.execute(
        update(SleepLaneDecision)
        .where(SleepLaneDecision.memory_id == mem)
        .values(expires_at=utcnow() - timedelta(minutes=1))
    )
    with _vector_store():
        report = await _run(world, owner, ws, ctx, judge)
    assert _blob(report)["details"]["expired"] == 1
    assert (await _ledger(world, ctx))[mem]["state"] == "expired"
    with _vector_store():
        report = await _run(world, owner, ws, ctx, judge)
    assert (await _ledger(world, ctx))[mem]["state"] == "expired"
    assert await _actions(world, report.id) == []

    # A text change: judged again, and asked again.
    from services.supersede_verify import embedded_text_digest

    summary, content = "The user is vegetarian now", "The user is vegetarian now. More."
    await world.execute(
        update(Memory)
        .where(Memory.id == mem)
        .values(
            summary=summary,
            content=content,
            embedded_text_digest=embedded_text_digest(summary, content),
        )
    )
    with _vector_store():
        report = await _run(world, owner, ws, ctx, judge)
    assert (await _ledger(world, ctx))[mem]["state"] == "asked"
    assert [a.action_type for a in await _actions(world, report.id)] == ["lane_ask"]


async def test_an_open_question_whose_text_changed_is_withdrawn_and_judged_again(
    world: TurnWorld,
) -> None:
    from services.supersede_verify import embedded_text_digest

    owner, ws, ctx = await _setup(world)
    mem = await _row(world, ctx, "The user may be vegetarian")
    judge = FakeJudge({"The user may be vegetarian": 0.6, "Lunch notes": 0.1})
    with _vector_store():
        await _run(world, owner, ws, ctx, judge)
    summary, content = "Lunch notes", "Lunch notes. More."
    await world.execute(
        update(Memory)
        .where(Memory.id == mem)
        .values(
            summary=summary,
            content=content,
            embedded_text_digest=embedded_text_digest(summary, content),
        )
    )
    with _vector_store():
        await _run(world, owner, ws, ctx, judge)
    # Withdrawn by the reconcile (the candidates were read before it was
    # written); the next pass judges the new text.
    assert (await _ledger(world, ctx))[mem]["state"] == "withdrawn"
    with _vector_store():
        await _run(world, owner, ws, ctx, judge)
    assert (await _ledger(world, ctx))[mem]["state"] == "judged"


async def test_off_the_questions_switch_nothing_is_asked(world: TurnWorld) -> None:
    owner, ws, ctx = await _setup(world, picker=True, questions=False)
    unsure = await _row(world, ctx, "The user may be vegetarian")
    judge = FakeJudge({"The user may be vegetarian": 0.6})
    with _vector_store():
        report = await _run(world, owner, ws, ctx, judge)
    details = _blob(report)["details"]
    assert details["asked"] == 0 and "questions" not in details
    assert (await _ledger(world, ctx))[unsure]["state"] == "judged"
    async with world.maker() as db:
        kinds = (
            await db.execute(
                select(SleepAction.action_type).where(SleepAction.report_id == report.id)
            )
        ).scalars()
        assert list(kinds) == []


# ------------------------------------------------------ reading, answering


async def _asked(
    world: TurnWorld,
    ctx: UUID,
    summary: str,
    *,
    p: float = 0.6,
    used: int = 0,
    expires_in: timedelta = timedelta(days=30),
    **fields: Any,
) -> UUID:
    """A ``preference`` row with an open question about it."""
    mem = await _row(world, ctx, summary, access_count=used, **fields)
    async with world.maker() as db:
        row = await db.get(Memory, mem)
        assert row is not None
        now = utcnow()
        db.add(
            SleepLaneDecision(
                memory_id=mem,
                workspace_id=row.workspace_id,
                context_id=ctx,
                text_digest=row.embedded_text_digest,
                p=p,
                reason="preference",
                judged_at=now,
                prompt_version=1,
                state="asked",
                asked_at=now,
                expires_at=now + expires_in,
            )
        )
        await db.commit()
    return mem


async def _read(world: TurnWorld, owner: str, ctx: UUID) -> list[Any]:
    from services.lane_questions import read_open

    async with world.maker() as db:
        return await read_open(db, user_id=owner, context_id=ctx)


async def _answer(
    world: TurnWorld,
    owner: str,
    ctx: UUID,
    answers: list[tuple[UUID, str]],
    *,
    confirmed: bool = True,
    via: str = "mcp",
) -> list[dict[str, str]]:
    from services.lane_questions import Answer, answer, sync_answer_payloads

    async with world.maker() as db:
        result = await answer(
            db,
            user_id=owner,
            context_id=ctx,
            answers=[Answer(m, a) for m, a in answers],
            confirmed_by_user=confirmed,
            via=via,
            client="api_key" if via != "web" else "web",
        )
        # The payload patch after the commit, as the tool and the route do.
        await sync_answer_payloads(db, result)
    return result.items


async def _decision(world: TurnWorld, mem: UUID) -> SleepLaneDecision:
    async with world.maker() as db:
        row = await db.scalar(select(SleepLaneDecision).where(SleepLaneDecision.memory_id == mem))
        assert row is not None
        return row


async def _revisions(world: TurnWorld, mem: UUID) -> list[Any]:
    from models.memory import MemoryRevision

    async with world.maker() as db:
        return list(
            (
                await db.execute(
                    select(MemoryRevision)
                    .where(MemoryRevision.memory_id == mem)
                    .order_by(MemoryRevision.version)
                )
            ).scalars()
        )


async def test_read_open_lists_answerable_questions_by_value(world: TurnWorld) -> None:
    from models.auth import User

    owner, ws, ctx = await _setup(world)
    low = await _asked(world, ctx, "The user may like jazz", p=0.9)
    high = await _asked(world, ctx, "The user may be vegetarian", p=0.5, used=3)
    mid = await _asked(world, ctx, "The user may cycle", p=0.5)
    other = await world.user("laneq-other")
    await world.member(ws, other)
    await _asked(world, ctx, "Another author's row", user_id=other)
    await _asked(world, ctx, "An expired one", expires_in=timedelta(minutes=-1))
    gone = await _asked(world, ctx, "A forgotten one")
    await world.execute(update(Memory).where(Memory.id == gone).values(deleted_at=utcnow()))
    edited = await _asked(world, ctx, "A rewritten one")
    await world.execute(
        update(Memory).where(Memory.id == edited).values(embedded_text_digest="x" * 32)
    )
    typed = await _asked(world, ctx, "Typed fact since")
    await world.execute(update(Memory).where(Memory.id == typed).values(type="fact"))

    questions = await _read(world, owner, ctx)
    assert [q.memory_id for q in questions] == [high, mid, low]
    item = questions[0].item()
    assert set(item) == {"memory_id", "question", "about", "asked_at", "expires_at"}
    assert item["about"] == "The user may be vegetarian"
    assert item["question"].startswith("Is this a lasting fact about you")
    assert item["asked_at"].endswith("Z")
    # To the whole second (a stored time carries microseconds).
    assert "." not in item["asked_at"] and "." not in item["expires_at"]

    # The person's UI language picks the sentence.
    await world.execute(update(User).where(User.user_id == owner).values(locale="ja"))
    assert (await _read(world, owner, ctx))[0].question.startswith("これは")
    # Nobody else sees them.
    assert await _read(world, other, ctx) == []


@pytest.mark.parametrize(
    "change",
    [
        {"sleep_lane_questions": False},
        {"user_facts_lane": False},
    ],
)
async def test_read_open_is_empty_with_the_job_or_the_lane_off(world: TurnWorld, change) -> None:
    owner, _ws, ctx = await _setup(world)
    await _asked(world, ctx, "The user may be vegetarian")
    async with world.maker() as db:
        config = await ContextSearchConfigRepository(db).create_or_get(ctx)
        for key, value in change.items():
            setattr(config, key, value)
        await db.commit()
    assert await _read(world, owner, ctx) == []


async def test_read_open_is_empty_outside_a_private_context_or_with_a_share_key(
    world: TurnWorld,
) -> None:
    from models.auth import Context, ShareKey

    owner, _ws, ctx = await _setup(world)
    await _asked(world, ctx, "The user may be vegetarian")
    assert len(await _read(world, owner, ctx)) == 1
    async with world.maker() as db:
        db.add(
            ShareKey(
                key_hash=uuid4().hex + uuid4().hex,
                key_prefix="sk_test",
                name=f"k-{uuid4().hex[:6]}",
                user_id=owner,
                context_id=ctx,
                expires_at=utcnow() + timedelta(days=7),
            )
        )
        await db.commit()
    assert await _read(world, owner, ctx) == []
    async with world.maker() as db:
        await db.execute(ShareKey.__table__.delete().where(ShareKey.context_id == ctx))
        await db.execute(update(Context).where(Context.id == ctx).values(is_private=False))
        await db.commit()
    assert await _read(world, owner, ctx) == []


async def test_read_open_reads_nothing_with_the_deployment_switch_off(
    world: TurnWorld, monkeypatch
) -> None:
    from config.settings import get_settings

    owner, _ws, ctx = await _setup(world)
    await _asked(world, ctx, "The user may be vegetarian")
    monkeypatch.setattr(get_settings(), "sleep_experimental_jobs_enabled", False)
    assert await _read(world, owner, ctx) == []


async def test_a_relayed_yes_retypes_the_row_and_stays_sleep_managed(world: TurnWorld) -> None:
    from api.correlation import CorrelationContext, set_correlation

    owner, _ws, ctx = await _setup(world)
    mem = await _asked(world, ctx, "The user may be vegetarian")
    set_correlation(CorrelationContext(trace_id="t" * 32, span_id="s" * 16, session_id="sess-1"))
    try:
        with _vector_store() as store:
            items = await _answer(world, owner, ctx, [(mem, "yes")])
    finally:
        set_correlation(None)
    assert items == [{"memory_id": str(mem), "answer": "yes", "status": "recorded"}]
    assert await _types(world, [mem]) == {mem: ("fact", 2)}
    decision = await _decision(world, mem)
    assert (decision.state, decision.answer, decision.answered_via) == ("confirmed", "yes", "mcp")
    assert decision.answered_by == owner and decision.answered_client == "api_key"
    assert decision.answered_session_id == "sess-1" and decision.answered_agent_id is None
    assert decision.prior_type == "preference" and decision.answered_at is not None
    # Sleep's revision: a relayed yes stays revocable.
    revisions = await _revisions(world, mem)
    assert [(r.writer, r.actor_user_id, r.prior) for r in revisions[-1:]] == [
        ("sleep", "sleep_maintenance", {"type": "preference"})
    ]
    assert {c.kwargs["memory_id"] for c in store.await_args_list} == {mem}
    assert store.await_args_list[0].kwargs["payload_updates"] == {"type": "fact"}
    # The revert route's withdrawal takes it back with include_relayed only.
    from services import lane_picks

    async with world.maker() as db:
        kept = await lane_picks.withdraw(
            db, ctx, cause="revert", user_id=owner, include_relayed=False, wait=True
        )
        await db.commit()
    assert kept.kept == 1 and (await _types(world, [mem]))[mem][0] == "fact"
    async with world.maker() as db:
        taken = await lane_picks.withdraw(
            db, ctx, cause="revert", user_id=owner, include_relayed=True, wait=True
        )
        await db.commit()
    assert taken.reverted == 1 and (await _types(world, [mem]))[mem][0] == "preference"


async def test_a_web_yes_is_the_persons_own(world: TurnWorld) -> None:
    from services import lane_picks

    owner, _ws, ctx = await _setup(world)
    mem = await _asked(world, ctx, "The user may be vegetarian")
    with _vector_store():
        items = await _answer(world, owner, ctx, [(mem, "yes")], via="web")
    assert items[0]["status"] == "recorded"
    decision = await _decision(world, mem)
    assert (decision.state, decision.answered_via) == ("confirmed", "web")
    revision = (await _revisions(world, mem))[-1]
    # The person's retype: writer api, their id, not marked as a revert.
    assert (revision.writer, revision.actor_user_id) == ("api", owner)
    assert revision.prior == {"type": "preference"}
    # Firm: no withdrawal takes it back.
    async with world.maker() as db:
        result = await lane_picks.withdraw(
            db, ctx, cause="revert", user_id=owner, include_relayed=True, wait=True
        )
        await db.commit()
    assert result.reverted == 0 and (await _types(world, [mem]))[mem] == ("fact", 2)


async def test_a_no_is_recorded_and_never_asked_or_picked_again(world: TurnWorld) -> None:
    owner, ws, ctx = await _setup(world, picker=True)
    mem = await _asked(world, ctx, "The user may be vegetarian", p=0.6)
    items = await _answer(world, owner, ctx, [(mem, "no")])
    assert items[0]["status"] == "recorded"
    decision = await _decision(world, mem)
    assert (decision.state, decision.answer) == ("declined", "no")
    assert await _types(world, [mem]) == {mem: ("preference", 1)}
    # Repeating it: not open any more.
    again = await _answer(world, owner, ctx, [(mem, "no"), (mem, "yes")])
    assert again == [{"memory_id": str(mem), "answer": "no", "status": "not_open"}]
    # A later pass (even a sure judgement) leaves it alone.
    with _vector_store():
        report = await _run(world, owner, ws, ctx, FakeJudge({"The user may be vegetarian": 0.99}))
    assert await _actions(world, report.id) == []
    assert (await _decision(world, mem)).state == "declined"


async def test_without_confirmed_by_user_nothing_is_recorded(world: TurnWorld) -> None:
    owner, _ws, ctx = await _setup(world)
    mem = await _asked(world, ctx, "The user may be vegetarian")
    items = await _answer(world, owner, ctx, [(mem, "yes")], confirmed=False)
    assert items == [{"memory_id": str(mem), "answer": "yes", "status": "unconfirmed"}]
    assert (await _decision(world, mem)).state == "asked"
    assert await _types(world, [mem]) == {mem: ("preference", 1)}


async def test_only_the_memorys_author_may_answer(world: TurnWorld) -> None:
    owner, ws, ctx = await _setup(world)
    mem = await _asked(world, ctx, "The user may be vegetarian")
    other = await world.user("laneq-other")
    await world.member(ws, other)
    items = await _answer(world, other, ctx, [(mem, "yes")])
    assert items[0]["status"] == "not_open"
    assert (await _decision(world, mem)).state == "asked"


async def test_a_yes_that_would_pass_a_cap_is_no_room_and_the_question_stays(
    world: TurnWorld,
) -> None:
    owner, _ws, ctx = await _setup(world, rows=1)
    await _row(world, ctx, "The user is left-handed", type="fact")
    mem = await _asked(world, ctx, "The user may be vegetarian")
    items = await _answer(world, owner, ctx, [(mem, "yes")])
    assert items[0]["status"] == "no_room"
    assert (await _decision(world, mem)).state == "asked"
    assert await _types(world, [mem]) == {mem: ("preference", 1)}


async def test_a_binding_a_yes_would_cross_refuses_the_yes(world: TurnWorld) -> None:
    from models.agent import Agent, AgentContextBinding

    owner, ws, ctx = await _setup(world)
    mem = await _asked(world, ctx, "The user may be vegetarian")
    async with world.maker() as db:
        agent = Agent(
            id=uuid4(),
            workspace_id=ws,
            name=f"agent-{uuid4().hex[:6]}",
            owner_user_id=owner,
            status="active",
            enforcement_mode="enforce",
        )
        db.add(agent)
        await db.flush()
        db.add(
            AgentContextBinding(
                id=uuid4(),
                agent_id=agent.id,
                context_id=ctx,
                created_by=owner,
                allowed_memory_types=["preference"],
            )
        )
        await db.commit()
    items = await _answer(world, owner, ctx, [(mem, "yes")])
    assert items[0]["status"] == "binding_type_filter"
    assert (await _decision(world, mem)).state == "asked"


async def test_a_yes_in_a_context_no_longer_private_is_refused(world: TurnWorld) -> None:
    from models.auth import Context

    owner, _ws, ctx = await _setup(world)
    mem = await _asked(world, ctx, "The user may be vegetarian")
    await world.execute(update(Context).where(Context.id == ctx).values(is_private=False))
    items = await _answer(world, owner, ctx, [(mem, "yes")])
    assert items[0]["status"] == "not_private"
    assert await _types(world, [mem]) == {mem: ("preference", 1)}


async def test_a_yes_with_the_questions_off_is_not_open(world: TurnWorld) -> None:
    owner, _ws, ctx = await _setup(world)
    mem = await _asked(world, ctx, "The user may be vegetarian")
    async with world.maker() as db:
        config = await ContextSearchConfigRepository(db).create_or_get(ctx)
        config.sleep_lane_questions = False
        await db.commit()
    items = await _answer(world, owner, ctx, [(mem, "yes")])
    assert items[0]["status"] == "not_open"


async def test_a_no_with_the_questions_off_is_not_open(world: TurnWorld) -> None:
    owner, _ws, ctx = await _setup(world)
    mem = await _asked(world, ctx, "The user may be vegetarian")
    async with world.maker() as db:
        config = await ContextSearchConfigRepository(db).create_or_get(ctx)
        config.sleep_lane_questions = False
        await db.commit()
    items = await _answer(world, owner, ctx, [(mem, "no")])
    assert items[0]["status"] == "not_open"
    assert (await _decision(world, mem)).state == "asked"


async def test_a_no_in_a_context_no_longer_private_is_refused(world: TurnWorld) -> None:
    from models.auth import Context

    owner, _ws, ctx = await _setup(world)
    mem = await _asked(world, ctx, "The user may be vegetarian")
    await world.execute(update(Context).where(Context.id == ctx).values(is_private=False))
    items = await _answer(world, owner, ctx, [(mem, "no")])
    assert items[0]["status"] == "not_private"
    assert (await _decision(world, mem)).state == "asked"


@contextlib.asynccontextmanager
async def _managed(world: TurnWorld, ws: UUID, ctx: UUID, mode: str) -> AsyncIterator[None]:
    """Make ``ctx`` feed-owned in ``mode`` (``retained``: an installation not
    enrolled yet, which the guard reads as ``feed`` while
    ``SYNC_MANAGED_ENABLED`` is on), as ``test_sync_edge_fence_db`` does."""
    from sqlalchemy import delete

    from models.sync_installation import SyncInstallation, SyncService
    from models.sync_management import SyncManagedTarget

    service_id = "laneq-" + uuid4().hex[:12]
    resource_pk = uuid4()
    async with world.maker() as db:
        db.add(
            SyncService(
                service_id=service_id,
                browser_client_id=service_id + "-browser",
                service_client_id=service_id + "-service",
            )
        )
        await db.flush()
        installation = SyncInstallation(
            workspace_id=ws,
            service_id=service_id,
            service_client_id=service_id + "-service",
            authorization_id=uuid4(),
            application_id="laneq",
            operations=[],
            resource_pk=resource_pk,
            context_id=ctx,
            endpoint_id=uuid4(),
            resource_id="laneq-resource",
        )
        db.add(installation)
        await db.flush()
        if mode != "retained":
            db.add(
                SyncManagedTarget(
                    installation_id=installation.id,
                    resource_pk=resource_pk,
                    context_id=ctx,
                    mode=mode,
                    generation=2 if mode == "stopping" else 1,
                    drain_generation=1 if mode == "stopping" else None,
                )
            )
        await db.commit()
    try:
        yield
    finally:
        async with world.maker() as db:
            await db.execute(delete(SyncInstallation).where(SyncInstallation.workspace_id == ws))
            await db.execute(delete(SyncService).where(SyncService.service_id == service_id))
            await db.commit()


async def _open_everywhere(world: TurnWorld, owner: str, ctx: UUID) -> tuple[int, int, int]:
    """How many questions the listing, the bootstrap read and the
    ``get_context_info`` count see."""
    from services.lane_questions import open_count, read_for_bootstrap

    async with world.maker() as db:
        boot = await read_for_bootstrap(db, user_id=owner, context_id=ctx)
        count = await open_count(db, user_id=owner, context_id=ctx)
    return len(await _read(world, owner, ctx)), len(boot), count


@pytest.mark.parametrize("mode", ["feed", "stopping", "retained"])
async def test_a_feed_managed_context_lists_no_question_and_takes_no_answer(
    world: TurnWorld, monkeypatch, mode: str
) -> None:
    """Questions asked while the context was unmanaged, then the context
    became feed-managed: every ordinary writer is refused there
    (``sync_managed_guard.assert_context_mutable``) and Sleep no longer
    runs, so nothing withdraws them. They are not listed, delivered or
    counted, and a yes or a no is ``not_writable`` with nothing written."""
    from config.settings import get_settings

    monkeypatch.setattr(get_settings(), "sync_managed_enabled", True)
    owner, ws, ctx = await _setup(world)
    yes = await _asked(world, ctx, "The user may be vegetarian")
    no = await _asked(world, ctx, "The user may cycle")
    assert await _open_everywhere(world, owner, ctx) == (2, 2, 2)
    async with _managed(world, ws, ctx, mode):
        assert await _open_everywhere(world, owner, ctx) == (0, 0, 0)
        with _vector_store() as store:
            items = await _answer(world, owner, ctx, [(yes, "yes"), (no, "no")])
        assert {i["memory_id"]: i["status"] for i in items} == {
            str(yes): "not_writable",
            str(no): "not_writable",
        }
        store.assert_not_awaited()
        assert await _types(world, [yes, no]) == {
            yes: ("preference", 1),
            no: ("preference", 1),
        }
        assert await _revisions(world, yes) == []
        assert (await _decision(world, yes)).state == "asked"
        assert (await _decision(world, no)).state == "asked"
    # Back to unmanaged (the feed stopped and its binding is gone): open again.
    assert await _open_everywhere(world, owner, ctx) == (2, 2, 2)


async def test_a_manual_context_keeps_its_questions_answerable(
    world: TurnWorld, monkeypatch
) -> None:
    """``manual`` is the mode an ordinary writer may write in: the questions
    are listed and answered as in an unmanaged context."""
    from config.settings import get_settings

    monkeypatch.setattr(get_settings(), "sync_managed_enabled", True)
    owner, ws, ctx = await _setup(world)
    yes = await _asked(world, ctx, "The user may be vegetarian")
    no = await _asked(world, ctx, "The user may cycle")
    async with _managed(world, ws, ctx, "manual"):
        assert await _open_everywhere(world, owner, ctx) == (2, 2, 2)
        with _vector_store():
            items = await _answer(world, owner, ctx, [(yes, "yes"), (no, "no")])
        assert {i["status"] for i in items} == {"recorded"}
        assert (await _types(world, [yes]))[yes][0] == "fact"


async def test_a_feed_managed_context_is_refused_over_rest_and_mcp(world: TurnWorld) -> None:
    """The REST twin and the MCP tool share the service: an empty list and
    ``not_writable``."""
    owner, ws, ctx = await _setup(world)
    mem = await _asked(world, ctx, "The user may be vegetarian")
    base = f"/api/v1/contexts/{ctx}/lane-questions"
    body = {"answers": [{"memory_id": str(mem), "answer": "yes"}], "confirmed_by_user": True}
    async with _managed(world, ws, ctx, "feed"):
        listed = await _http(world, _browser(owner), "GET", base)
        with _vector_store():
            answered = await _http(world, _browser(owner), "POST", f"{base}/answers", json=body)
        tool_list = await _tool(world, owner, {"context_id": str(ctx)})
        tool_answer = await _tool(world, owner, {"context_id": str(ctx), **body})
    assert listed.status_code == 200 and listed.json()["count"] == 0
    assert answered.status_code == 200, answered.text
    assert answered.json()["answered"][0]["status"] == "not_writable"
    assert tool_list["count"] == 0
    assert tool_answer["answered"][0]["status"] == "not_writable"
    assert await _types(world, [mem]) == {mem: ("preference", 1)}
    assert (await _decision(world, mem)).state == "asked"


async def test_a_yes_while_another_writer_holds_the_pick_lock_is_busy(world: TurnWorld) -> None:
    """A yes holds the context's pick lock exclusively: while a pass's picks
    (or another yes) hold it, the yes answers ``busy`` at once and the lane
    never takes two rows into one free row. A no needs it only shared."""
    import time

    from sqlalchemy import text as sql

    owner, _ws, ctx = await _setup(world, rows=1)
    yes = await _asked(world, ctx, "The user may be vegetarian")
    no = await _asked(world, ctx, "The user may cycle")
    async with world.maker() as holder:
        await holder.execute(
            sql("SELECT pg_advisory_xact_lock_shared(hashtextextended(:k, 0))"),
            {"k": f"lane_picks:{ctx}"},
        )
        started = time.monotonic()
        with _vector_store():
            items = await _answer(world, owner, ctx, [(yes, "yes"), (no, "no")])
        elapsed = time.monotonic() - started
        await holder.rollback()
    assert {i["memory_id"]: i["status"] for i in items} == {
        str(yes): "busy",
        str(no): "recorded",
    }
    assert elapsed < 2
    assert await _types(world, [yes]) == {yes: ("preference", 1)}
    assert (await _decision(world, yes)).state == "asked"


async def test_a_row_another_session_holds_answers_busy_at_once(world: TurnWorld) -> None:
    import time

    owner, _ws, ctx = await _setup(world)
    mem = await _asked(world, ctx, "The user may be vegetarian")
    other = await _asked(world, ctx, "The user may cycle")
    async with world.maker() as holder:
        await holder.execute(select(Memory.id).where(Memory.id == mem).with_for_update())
        started = time.monotonic()
        with _vector_store():
            items = await _answer(world, owner, ctx, [(mem, "yes"), (other, "no")])
        elapsed = time.monotonic() - started
        await holder.rollback()
    assert {i["memory_id"]: i["status"] for i in items} == {
        str(mem): "busy",
        str(other): "recorded",
    }
    assert elapsed < 2
    assert (await _decision(world, mem)).state == "asked"
    assert (await _decision(world, other)).state == "declined"


@pytest.mark.parametrize("status", ["pending", "processing"])
async def test_a_yes_while_the_memory_waits_for_a_re_embed_is_busy(
    world: TurnWorld, status: str
) -> None:
    """The reconcile keeps the question of a row waiting for a re-embed (same
    text): a yes then is ``busy`` (send it again), not ``not_open``, and it
    is recorded once the row is embedded again. A no is taken meanwhile."""
    owner, _ws, ctx = await _setup(world)
    mem = await _asked(world, ctx, "The user may be vegetarian")
    other = await _asked(world, ctx, "The user may cycle")
    await world.execute(
        update(Memory).where(Memory.id.in_([mem, other])).values(embedding_status=status)
    )
    with _vector_store() as store:
        items = await _answer(world, owner, ctx, [(mem, "yes"), (other, "no")])
    assert {i["memory_id"]: i["status"] for i in items} == {
        str(mem): "busy",
        str(other): "recorded",
    }
    store.assert_not_awaited()
    assert await _types(world, [mem]) == {mem: ("preference", 1)}
    assert (await _decision(world, mem)).state == "asked"
    assert await _revisions(world, mem) == []
    await world.execute(update(Memory).where(Memory.id == mem).values(embedding_status="success"))
    with _vector_store():
        again = await _answer(world, owner, ctx, [(mem, "yes")])
    assert again[0]["status"] == "recorded"
    assert await _types(world, [mem]) == {mem: ("fact", 2)}


async def _related_index(world: TurnWorld, ws: UUID, ctx: UUID, owner: str, mem: UUID) -> int:
    """A Sleep related-index row naming ``mem`` (and the edge it indexes)."""
    from models.memory import NeuralMemoryEdge
    from models.sleep import SleepRelatedIndex

    target = await _row(world, ctx, "Fictional neighbour note", type="note")
    async with world.maker() as db:
        edge = NeuralMemoryEdge(
            user_id=owner,
            workspace_id=ws,
            context_id=ctx,
            src_id=mem,
            dst_id=target,
            origin="semantic",
            edge_type="related_to",
            weight=0.8,
        )
        db.add(edge)
        await db.flush()
        db.add(
            SleepRelatedIndex(
                edge_id=edge.id,
                source_id=mem,
                target_id=target,
                context_id=ctx,
                workspace_id=ws,
                evidence={},
            )
        )
        await db.commit()
        return int(edge.id)


async def test_a_yes_never_waits_on_an_index_row_a_sleep_run_deleted(world: TurnWorld) -> None:
    """A Sleep run's dedup that deletes an edge of the memory deletes its
    related-index row by cascade, uncommitted until the run commits. The
    yes's retype deletes that row too: it waits at most the lane's lock
    timeout, answers ``busy`` with nothing written, and the batch goes on
    with the next answer in the same transaction."""
    import asyncio
    import time

    owner, ws, ctx = await _setup(world)
    first, second = sorted(
        [
            await _asked(world, ctx, "The user may be vegetarian"),
            await _asked(world, ctx, "The user may cycle"),
        ]
    )
    edge = await _related_index(world, ws, ctx, owner, first)
    async with world.maker() as holder:
        await holder.execute(text("DELETE FROM neural_memory_edges WHERE id = :e"), {"e": edge})
        started = time.monotonic()
        try:
            with _vector_store():
                items = await asyncio.wait_for(
                    _answer(world, owner, ctx, [(first, "yes"), (second, "yes")]), timeout=10
                )
        finally:
            elapsed = time.monotonic() - started
            await holder.rollback()
    assert {i["memory_id"]: i["status"] for i in items} == {
        str(first): "busy",
        str(second): "recorded",
    }
    assert elapsed < 3
    assert await _types(world, [first, second]) == {
        first: ("preference", 1),
        second: ("fact", 2),
    }
    assert (await _decision(world, first)).state == "asked"
    assert await _revisions(world, first) == []


async def test_a_failing_ledger_write_leaves_the_type_too(world: TurnWorld) -> None:
    """The retype and the ledger change commit together: a failure after the
    retype rolls both back (``failed``)."""
    from unittest.mock import patch

    owner, _ws, ctx = await _setup(world)
    mem = await _asked(world, ctx, "The user may be vegetarian")
    with (
        _vector_store() as store,
        patch(
            "services.lane_questions._mark_answered",
            side_effect=RuntimeError("ledger down"),
        ),
    ):
        items = await _answer(world, owner, ctx, [(mem, "yes")])
    assert items[0]["status"] == "failed"
    assert await _types(world, [mem]) == {mem: ("preference", 1)}
    assert (await _decision(world, mem)).state == "asked"
    assert [r.writer for r in await _revisions(world, mem)] == []
    store.assert_not_awaited()


async def test_privacy_exits_and_a_share_key_withdraw_open_questions(world: TurnWorld) -> None:
    """The base branch's withdrawal (``lane_picks.withdraw``) takes open
    questions with the picks: making the context shared, and minting a
    share key for it."""
    from tests.integration.test_3245_lane_leave_private_db import _client, _principal

    owner, _ws, ctx = await _setup(world)
    first = await _asked(world, ctx, "The user may be vegetarian")
    async with _client(world, _principal(owner)) as c:
        r = await c.post("/api/v1/config/share-keys", json={"name": "k", "context_id": str(ctx)})
        assert r.status_code == 201, r.text
    assert (await _decision(world, first)).state == "withdrawn"

    owner2, _ws2, ctx2 = await _setup(world)
    second = await _asked(world, ctx2, "The user may cycle")
    async with _client(world, _principal(owner2)) as c:
        r = await c.put(f"/api/v1/contexts/{ctx2}", json={"is_private": False})
        assert r.status_code == 200, r.text
    assert (await _decision(world, second)).state == "withdrawn"


async def test_a_binding_write_withdraws_the_open_questions_it_crosses(world: TurnWorld) -> None:
    """A binding's type filter takes back at once (``withdraw_binding_conflicts``)
    the picks it crosses and the open questions a yes to which it would
    refuse; a question it does not cross stays, and the list no longer shows
    the withdrawn one."""
    from services import lane_picks

    owner, ws, ctx = await _setup(world)
    crossed = await _asked(world, ctx, "The user may be vegetarian")
    kept = await _asked(world, ctx, "The user may cycle", type="note")
    async with world.maker() as db:
        result = await lane_picks.withdraw_binding_conflicts(db, ctx, ["preference"])
        await db.commit()
    assert result.questions_withdrawn == 1
    assert (await _decision(world, crossed)).state == "withdrawn"
    assert (await _decision(world, kept)).state == "asked"
    assert [q.memory_id for q in await _read(world, owner, ctx)] == [kept]

    # A filter that allows ``fact`` crosses a question about a type it leaves out.
    async with world.maker() as db:
        result = await lane_picks.withdraw_binding_conflicts(db, ctx, ["fact", "preference"])
        await db.commit()
    assert result.questions_withdrawn == 1
    assert (await _decision(world, kept)).state == "withdrawn"


async def test_a_binding_write_with_the_deployment_switch_off_withdraws_crossed_questions(
    world: TurnWorld, monkeypatch
) -> None:
    from config.settings import get_settings
    from services import lane_picks

    owner, ws, ctx = await _setup(world)
    mem = await _asked(world, ctx, "The user may be vegetarian")
    monkeypatch.setattr(get_settings(), "sleep_experimental_jobs_enabled", False)
    async with world.maker() as db:
        # Nothing crossed: the one indexed read, no lock, nothing written.
        assert (
            await lane_picks.withdraw_binding_conflicts(db, ctx, ["note"])
        ).questions_withdrawn == 0
        result = await lane_picks.withdraw_binding_conflicts(db, ctx, ["preference"])
        await db.commit()
    assert result.questions_withdrawn == 1
    assert (await _decision(world, mem)).state == "withdrawn"


async def test_erasure_deletes_the_subjects_questions(world: TurnWorld) -> None:
    from services import lane_picks

    owner, _ws, ctx = await _setup(world)
    mem = await _asked(world, ctx, "The user may be vegetarian")
    async with world.maker() as db:
        counts = await lane_picks.erase_subject(db, owner, actor_user_id="erased-pseudonym")
        await db.commit()
    assert counts["lane_decisions_deleted"] == 1
    async with world.maker() as db:
        assert (
            await db.scalar(select(SleepLaneDecision).where(SleepLaneDecision.memory_id == mem))
        ) is None


@pytest.mark.parametrize("credential", ["own", "delegated", "connector", "agent"])
async def test_get_context_info_counts_open_questions_for_the_own_credential(
    world: TurnWorld, credential: str
) -> None:
    from auth.agent_scope import AgentScope, set_agent_scope
    from auth.credential_delegation import set_credential_connector, set_credential_delegated
    from mcp_server.auth import set_mcp_notice_eligible
    from mcp_server.tools.context import _sleep_jobs_fields, _user_facts_lane_stats
    from models.auth import Context
    from models.config import ContextSearchConfig

    owner, ws, ctx = await _setup(world, rows=None)
    await _asked(world, ctx, "The user may be vegetarian")
    await _asked(world, ctx, "The user may cycle")
    await _asked(world, ctx, "An expired one", expires_in=timedelta(minutes=-1))
    set_mcp_notice_eligible(credential == "own")
    set_credential_delegated(credential == "delegated")
    set_credential_connector(credential == "connector")
    if credential == "agent":
        set_agent_scope(AgentScope(agent_id=uuid4(), enforcement_mode="enforce", workspace_id=ws))
    try:
        async with world.maker() as db:
            context = await db.get(Context, ctx)
            config = await db.scalar(
                select(ContextSearchConfig).where(ContextSearchConfig.context_id == ctx)
            )
            stats = await _user_facts_lane_stats(db, owner, context, config)
            jobs = await _sleep_jobs_fields(db, context, config)
    finally:
        set_mcp_notice_eligible(False)
        set_credential_delegated(False)
        set_credential_connector(False)
        set_agent_scope(None)
    assert jobs == {"sleep_jobs": {"sleep_lane_questions": "on"}}
    if credential == "agent":
        assert stats is None
        return
    # No cap is set: the questions job being on is what lists the lane.
    assert stats is not None and stats["max_rows"] == 2
    if credential == "own":
        assert stats["questions_open"] == 2
    else:
        assert "questions_open" not in stats


# ------------------------------------------------------------ REST twins


async def _http(world: TurnWorld, principal: dict, method: str, path: str, **kw: Any):
    from unittest.mock import AsyncMock, patch

    import httpx

    import api.routes.context_lane as lane_routes
    from api.main import app
    from db.base import get_db as orig_get_db

    async def _db():
        async with world.maker() as db:
            try:
                yield db
                await db.commit()
            except Exception:
                await db.rollback()
                raise

    for fn in {orig_get_db, lane_routes.get_db}:
        app.dependency_overrides[fn] = _db
    try:
        with patch("auth.dependencies.get_current_user", AsyncMock(return_value=principal)):
            async with httpx.AsyncClient(
                transport=httpx.ASGITransport(app=app), base_url="http://t"
            ) as client:
                return await client.request(method, path, **kw)
    finally:
        app.dependency_overrides.clear()


def _browser(user_id: str) -> dict:
    return {"user_id": user_id, "sub": user_id, "email": f"{user_id}@x.example", "role": "user"}


async def test_rest_a_yes_never_waits_on_an_index_row_a_sleep_run_deleted(
    world: TurnWorld,
) -> None:
    """The REST route answers through the same bounded wait: ``busy``, at
    once, while a Sleep run holds a row the yes would delete."""
    import asyncio
    import time

    owner, ws, ctx = await _setup(world)
    mem = await _asked(world, ctx, "The user may be vegetarian")
    edge = await _related_index(world, ws, ctx, owner, mem)
    payload = {"answers": [{"memory_id": str(mem), "answer": "yes"}], "confirmed_by_user": True}
    async with world.maker() as holder:
        await holder.execute(text("DELETE FROM neural_memory_edges WHERE id = :e"), {"e": edge})
        started = time.monotonic()
        try:
            with _vector_store():
                r = await asyncio.wait_for(
                    _http(
                        world,
                        _browser(owner),
                        "POST",
                        f"/api/v1/contexts/{ctx}/lane-questions/answers",
                        json=payload,
                    ),
                    timeout=10,
                )
        finally:
            elapsed = time.monotonic() - started
            await holder.rollback()
    assert r.status_code == 200, r.text
    assert r.json()["answered"][0]["status"] == "busy"
    assert elapsed < 3
    assert await _types(world, [mem]) == {mem: ("preference", 1)}


async def test_rest_lists_and_a_browser_answer_is_firm(world: TurnWorld) -> None:
    owner, _ws, ctx = await _setup(world)
    yes = await _asked(world, ctx, "The user may be vegetarian")
    no = await _asked(world, ctx, "The user may cycle")
    base = f"/api/v1/contexts/{ctx}/lane-questions"
    r = await _http(world, _browser(owner), "GET", base)
    assert r.status_code == 200, r.text
    body = r.json()
    assert body["count"] == 2 and {q["memory_id"] for q in body["questions"]} == {
        str(yes),
        str(no),
    }
    assert set(body["questions"][0]) == {"memory_id", "question", "about", "asked_at", "expires_at"}

    payload = {
        "answers": [
            {"memory_id": str(yes), "answer": "yes"},
            {"memory_id": str(no), "answer": "no"},
        ]
    }
    # Without confirmed_by_user nothing is recorded.
    r = await _http(world, _browser(owner), "POST", f"{base}/answers", json=payload)
    assert r.status_code == 200, r.text
    assert {a["status"] for a in r.json()["answered"]} == {"unconfirmed"}
    with _vector_store():
        r = await _http(
            world,
            _browser(owner),
            "POST",
            f"{base}/answers",
            json={**payload, "confirmed_by_user": True},
        )
    assert r.status_code == 200, r.text
    assert {a["memory_id"]: a["status"] for a in r.json()["answered"]} == {
        str(yes): "recorded",
        str(no): "recorded",
    }
    decision = await _decision(world, yes)
    assert (decision.state, decision.answered_via, decision.answered_client) == (
        "confirmed",
        "web",
        "web",
    )
    assert (await _decision(world, no)).state == "declined"
    assert (await _http(world, _browser(owner), "GET", base)).json()["count"] == 0


async def test_rest_an_api_key_answer_is_relayed(world: TurnWorld) -> None:
    owner, ws, ctx = await _setup(world)
    mem = await _asked(world, ctx, "The user may be vegetarian")
    principal = {"user_id": owner, "role": "user", "api_key_workspace_id": None}
    with _vector_store():
        r = await _http(
            world,
            principal,
            "POST",
            f"/api/v1/contexts/{ctx}/lane-questions/answers",
            json={"answers": [{"memory_id": str(mem), "answer": "yes"}], "confirmed_by_user": True},
        )
    assert r.status_code == 200, r.text
    decision = await _decision(world, mem)
    assert (decision.answered_via, decision.answered_client) == ("rest", "api_key")
    assert ws


@pytest.mark.parametrize("method", ["GET", "POST"])
async def test_rest_question_routes_need_the_persons_own_credential(
    world: TurnWorld, method: str
) -> None:
    from unittest.mock import patch

    from services.sleep_jobs_policy import OWN_CREDENTIAL_MESSAGE

    owner, _ws, ctx = await _setup(world)
    mem = await _asked(world, ctx, "The user may be vegetarian")
    path = f"/api/v1/contexts/{ctx}/lane-questions" + ("/answers" if method == "POST" else "")
    kw: dict[str, Any] = {}
    if method == "POST":
        kw["json"] = {
            "answers": [{"memory_id": str(mem), "answer": "yes"}],
            "confirmed_by_user": True,
        }
    with patch("services.sleep_jobs_policy.own_credential", return_value=False):
        r = await _http(world, _browser(owner), method, path, **kw)
    assert r.status_code == 403, r.text
    assert r.json()["message"] == OWN_CREDENTIAL_MESSAGE
    assert (await _decision(world, mem)).state == "asked"


async def test_rest_another_member_sees_and_answers_nothing(world: TurnWorld) -> None:
    owner, ws, ctx = await _setup(world)
    mem = await _asked(world, ctx, "The user may be vegetarian")
    member = await world.user("laneq-member")
    await world.member(ws, member, role="admin")
    r = await _http(world, _browser(member), "GET", f"/api/v1/contexts/{ctx}/lane-questions")
    assert r.status_code in (403, 404) or r.json()["count"] == 0
    assert owner
    assert (await _decision(world, mem)).state == "asked"


# ------------------------------------------------------- the MCP tool, rollback


async def _tool(world: TurnWorld, owner: str, args: dict[str, Any], *, own: bool = True):
    import json
    from unittest.mock import AsyncMock, patch

    from mcp_server.tools.sleep import handle_lane_questions
    from tests.integration.test_3245_lane_select_db import _credential

    async with world.maker() as db:

        async def _get_db():
            yield db

        with (
            patch("db.base.get_db", new=_get_db),
            patch("mcp_server.tools.sleep._log_tool_usage", new=AsyncMock()),
            _vector_store(),
            _credential(own),
        ):
            response = await handle_lane_questions(args, owner, None)
    return json.loads(response[0].text)


async def test_the_tool_lists_and_records_a_relayed_answer(world: TurnWorld) -> None:
    owner, _ws, ctx = await _setup(world)
    mem = await _asked(world, ctx, "The user may be vegetarian")
    listed = await _tool(world, owner, {"context_id": str(ctx)})
    assert listed["status"] == "success" and listed["count"] == 1
    assert listed["questions"][0]["memory_id"] == str(mem)
    assert listed["context_id"] == str(ctx)

    unconfirmed = await _tool(
        world,
        owner,
        {"context_id": str(ctx), "answers": [{"memory_id": str(mem), "answer": "yes"}]},
    )
    assert unconfirmed["answered"] == [
        {"memory_id": str(mem), "answer": "yes", "status": "unconfirmed"}
    ]
    assert "never answer for them" in unconfirmed["help"]
    assert (await _decision(world, mem)).state == "asked"

    recorded = await _tool(
        world,
        owner,
        {
            "context_id": str(ctx),
            "answers": [{"memory_id": str(mem), "answer": "yes"}],
            "confirmed_by_user": True,
        },
    )
    assert recorded["answered"][0]["status"] == "recorded" and "help" not in recorded
    decision = await _decision(world, mem)
    assert (decision.state, decision.answered_via) == ("confirmed", "mcp")


@pytest.mark.parametrize(
    ("kind", "client"), [("api_key", "api_key"), ("oauth", "oauth"), ("session", "session")]
)
async def test_the_tool_records_the_credential_kind_that_relayed_an_answer(
    world: TurnWorld, kind: str, client: str
) -> None:
    from auth.history_principal import set_history_principal

    owner, _ws, ctx = await _setup(world)
    mem = await _asked(world, ctx, "The user may be vegetarian")
    set_history_principal(kind)  # type: ignore[arg-type]
    try:
        reply = await _tool(
            world,
            owner,
            {
                "context_id": str(ctx),
                "answers": [{"memory_id": str(mem), "answer": "no"}],
                "confirmed_by_user": True,
            },
        )
    finally:
        set_history_principal()
    assert reply["answered"][0]["status"] == "recorded"
    decision = await _decision(world, mem)
    assert (decision.answered_via, decision.answered_client) == ("mcp", client)


@pytest.mark.parametrize("answers", [None, [{"memory_id": "x", "answer": "no"}]])
async def test_the_tool_refuses_a_credential_not_the_persons_own(world: TurnWorld, answers) -> None:
    owner, _ws, ctx = await _setup(world)
    mem = await _asked(world, ctx, "The user may be vegetarian")
    args: dict[str, Any] = {"context_id": str(ctx)}
    if answers is not None:
        args.update(answers=[{"memory_id": str(mem), "answer": "no"}], confirmed_by_user=True)
    reply = await _tool(world, owner, args, own=False)
    assert reply["status"] == "error" and reply["error"] == "permission_denied"
    assert reply["reason"] == "own_credential_required"
    assert (await _decision(world, mem)).state == "asked"


async def test_the_tool_answers_within_its_timeout(world: TurnWorld, monkeypatch) -> None:
    """The tool's answers run under ``execute_with_timeout`` (the
    ``lane_questions`` entry of ``TOOL_TIMEOUTS``), as its sibling tools: a
    call that cannot finish ends at that timeout, nothing committed."""
    import asyncio
    import time

    from mcp_server.tools import _constants

    owner, _ws, ctx = await _setup(world)
    mem = await _asked(world, ctx, "The user may be vegetarian")
    monkeypatch.setitem(_constants.TOOL_TIMEOUTS, "lane_questions", 0.3)

    async def stuck(*_args: Any, **_kwargs: Any) -> Any:
        await asyncio.sleep(30)

    started = time.monotonic()
    with patch("services.lane_questions.answer", new=stuck), pytest.raises(TimeoutError):
        await asyncio.wait_for(
            _tool(
                world,
                owner,
                {
                    "context_id": str(ctx),
                    "answers": [{"memory_id": str(mem), "answer": "yes"}],
                    "confirmed_by_user": True,
                },
            ),
            timeout=5,
        )
    assert time.monotonic() - started < 2
    assert (await _decision(world, mem)).state == "asked"


async def test_the_tool_reports_a_committed_yes_when_the_payload_patch_is_slow(
    world: TurnWorld, monkeypatch
) -> None:
    """The payload patch runs after the answers committed, outside the
    tool's timeout: a slow vector store never turns a recorded yes into a
    timeout (a retry would then answer ``not_open``)."""
    import asyncio

    from mcp_server.tools import _constants
    from services import lane_picks

    owner, _ws, ctx = await _setup(world)
    mem = await _asked(world, ctx, "The user may be vegetarian")
    monkeypatch.setitem(_constants.TOOL_TIMEOUTS, "lane_questions", 0.5)
    real = lane_picks.sync_types_after_commit

    async def slow(*args: Any, **kwargs: Any) -> None:
        await asyncio.sleep(1.0)
        await real(*args, **kwargs)

    with patch("services.lane_picks.sync_types_after_commit", new=slow):
        reply = await asyncio.wait_for(
            _tool(
                world,
                owner,
                {
                    "context_id": str(ctx),
                    "answers": [{"memory_id": str(mem), "answer": "yes"}],
                    "confirmed_by_user": True,
                },
            ),
            timeout=10,
        )
    assert reply["status"] == "success", reply
    assert reply["answered"][0]["status"] == "recorded"
    assert (await _decision(world, mem)).state == "confirmed"


@contextlib.asynccontextmanager
async def _row_held_after_the_commit(world: TurnWorld, mem: UUID) -> AsyncIterator[None]:
    """Another session (a Sleep run) locks the memory row right after the
    answers committed, before their payload patch reads it ``FOR SHARE``."""
    from services import lane_picks

    real = lane_picks.sync_types_after_commit
    async with world.maker() as holder:

        async def held(*args: Any, **kwargs: Any) -> None:
            await holder.execute(select(Memory.id).where(Memory.id == mem).with_for_update())
            await real(*args, **kwargs)

        try:
            with patch("services.lane_picks.sync_types_after_commit", new=held):
                yield
        finally:
            await holder.rollback()


async def _embedding_status(world: TurnWorld, mem: UUID) -> str:
    async with world.maker() as db:
        return str(await db.scalar(select(Memory.embedding_status).where(Memory.id == mem)))


async def test_the_tool_reports_a_committed_yes_while_a_run_holds_the_row(
    world: TurnWorld, monkeypatch
) -> None:
    """The payload patch's read waits at most half a second on a row lock;
    the row stays queued for embedding (the retype queued it), whose upsert
    rewrites the payload: the yes is reported recorded, at once."""
    import asyncio
    import time

    from mcp_server.tools import _constants

    owner, _ws, ctx = await _setup(world)
    mem = await _asked(world, ctx, "The user may be vegetarian")
    monkeypatch.setitem(_constants.TOOL_TIMEOUTS, "lane_questions", 3.0)
    started = time.monotonic()
    async with _row_held_after_the_commit(world, mem):
        reply = await asyncio.wait_for(
            _tool(
                world,
                owner,
                {
                    "context_id": str(ctx),
                    "answers": [{"memory_id": str(mem), "answer": "yes"}],
                    "confirmed_by_user": True,
                },
            ),
            timeout=10,
        )
        elapsed = time.monotonic() - started
    assert reply["status"] == "success", reply
    assert reply["answered"][0]["status"] == "recorded"
    assert elapsed < 2.5
    assert await _types(world, [mem]) == {mem: ("fact", 2)}
    assert (await _decision(world, mem)).state == "confirmed"
    assert await _embedding_status(world, mem) == "pending"


async def test_rest_reports_a_committed_yes_while_a_run_holds_the_row(world: TurnWorld) -> None:
    import asyncio
    import time

    owner, _ws, ctx = await _setup(world)
    mem = await _asked(world, ctx, "The user may be vegetarian")
    body = {"answers": [{"memory_id": str(mem), "answer": "yes"}], "confirmed_by_user": True}
    started = time.monotonic()
    async with _row_held_after_the_commit(world, mem):
        with _vector_store():
            r = await asyncio.wait_for(
                _http(
                    world,
                    _browser(owner),
                    "POST",
                    f"/api/v1/contexts/{ctx}/lane-questions/answers",
                    json=body,
                ),
                timeout=5,
            )
        elapsed = time.monotonic() - started
    assert r.status_code == 200, r.text
    assert r.json()["answered"][0]["status"] == "recorded"
    assert elapsed < 2.5
    assert await _types(world, [mem]) == {mem: ("fact", 2)}
    assert await _embedding_status(world, mem) == "pending"


async def test_the_tool_validates_its_answers(world: TurnWorld) -> None:
    owner, _ws, ctx = await _setup(world)
    for answers in ([], [{"memory_id": "nope", "answer": "yes"}], [{"answer": "maybe"}]):
        reply = await _tool(world, owner, {"context_id": str(ctx), "answers": answers})
        assert reply["error"] == "validation_error" and reply["argument"] == "answers"
    reply = await _tool(world, owner, {"context_id": str(ctx), "confirmed_by_user": "yes"})
    assert reply["argument"] == "confirmed_by_user"


async def test_rollback_withdraws_the_runs_open_questions_and_keeps_answers(
    world: TurnWorld,
) -> None:
    """``lane_ask`` is undone: an open question the run asked becomes
    ``withdrawn`` (not asked again until its text changes); an answered one
    stands with the retype its yes made; one a later run asked is not this
    run's."""
    from tests.integration.test_3245_lane_select_db import _rollback

    owner, ws, ctx = await _setup(world)
    open_one = await _row(world, ctx, "The user may be vegetarian")
    answered = await _row(world, ctx, "The user may cycle")
    judge = FakeJudge({"The user may be vegetarian": 0.6, "The user may cycle": 0.6})
    with _vector_store():
        report = await _run(world, owner, ws, ctx, judge)
    assert {a.action_type for a in await _actions(world, report.id)} == {"lane_ask"}
    with _vector_store():
        items = await _answer(world, owner, ctx, [(answered, "yes")])
    assert items[0]["status"] == "recorded"

    result = await _rollback(world, owner, report.id)
    summary = result["rollback_summary"]
    assert summary["lane_questions_withdrawn"] == 1 and summary["lane_answers_kept"] == 1
    assert summary["errors"] == []
    assert (await _decision(world, open_one)).state == "withdrawn"
    assert (await _decision(world, answered)).state == "confirmed"
    assert (await _types(world, [answered]))[answered][0] == "fact"
    # Not asked again while the text is the same.
    with _vector_store():
        report2 = await _run(world, owner, ws, ctx, FakeJudge({}))
    assert await _actions(world, report2.id) == []
    assert (await _decision(world, open_one)).state == "withdrawn"


async def test_another_credential_cannot_roll_back_a_run_that_asked(world: TurnWorld) -> None:
    from tests.integration.test_3245_lane_select_db import _rollback

    owner, ws, ctx = await _setup(world)
    mem = await _row(world, ctx, "The user may be vegetarian")
    with _vector_store():
        report = await _run(world, owner, ws, ctx, FakeJudge({"The user may be vegetarian": 0.6}))
    result = await _rollback(world, owner, report.id, own=False)
    assert result["error"] == "permission_denied"
    assert (await _decision(world, mem)).state == "asked"


# ------------------------------------------------------- bootstrap delivery


async def _deliver(world: TurnWorld, owner: str, ctx: UUID) -> list[UUID]:
    from services.lane_questions import claim_deliveries, read_for_bootstrap

    async with world.maker() as db:
        found = await read_for_bootstrap(db, user_id=owner, context_id=ctx)
    async with world.maker() as db:
        won = await claim_deliveries(db, user_id=owner, decision_ids=[q.decision_id for q in found])
    return [q.memory_id for q in found if q.decision_id in won]


async def test_bootstrap_delivers_three_per_person_per_twelve_hours(world: TurnWorld) -> None:
    owner, ws, ctx = await _setup(world)
    mems = [await _asked(world, ctx, f"The user may like {i}", used=i) for i in range(5)]
    first = await _deliver(world, owner, ctx)
    # The three most valuable (most used, same p).
    assert first == [mems[4], mems[3], mems[2]]
    for mem in first:
        decision = await _decision(world, mem)
        assert decision.asked_count == 1 and decision.last_asked_at is not None
    # Right after: none, in the same context or in another of the person's.
    assert await _deliver(world, owner, ctx) == []
    ctx2 = await world.context(ws, owner, sleep_mode="full")
    async with world.maker() as db:
        config = await ContextSearchConfigRepository(db).create_or_get(ctx2)
        config.user_facts_lane = True
        config.sleep_lane_questions = True
        await db.commit()
    await _asked(world, ctx2, "The user may like tea")
    assert await _deliver(world, owner, ctx2) == []

    # Thirteen hours on: delivered again, each question at most three times.
    async def _later() -> None:
        await world.execute(
            update(SleepLaneDecision)
            .where(SleepLaneDecision.last_asked_at.is_not(None))
            .where(SleepLaneDecision.context_id.in_([ctx, ctx2]))
            .values(last_asked_at=SleepLaneDecision.last_asked_at - timedelta(hours=13))
        )

    await _later()
    assert await _deliver(world, owner, ctx) == [mems[4], mems[3], mems[2]]
    await _later()
    assert await _deliver(world, owner, ctx) == [mems[4], mems[3], mems[2]]
    await _later()
    # Three deliveries each: the other two now.
    assert await _deliver(world, owner, ctx) == [mems[1], mems[0]]


async def test_a_claim_after_another_claim_stamps_nothing(world: TurnWorld) -> None:
    """Two bootstraps read at once: the second claim sees the first one's
    stamp under the person's claim lock and places nothing."""
    from services.lane_questions import claim_deliveries, read_for_bootstrap

    owner, _ws, ctx = await _setup(world)
    await _asked(world, ctx, "The user may like jazz")
    async with world.maker() as db:
        first = await read_for_bootstrap(db, user_id=owner, context_id=ctx)
    async with world.maker() as db:
        second = await read_for_bootstrap(db, user_id=owner, context_id=ctx)
    ids = [q.decision_id for q in first]
    async with world.maker() as db:
        assert await claim_deliveries(db, user_id=owner, decision_ids=ids) == set(ids)
    async with world.maker() as db:
        assert (
            await claim_deliveries(db, user_id=owner, decision_ids=[q.decision_id for q in second])
            == set()
        )


async def test_a_held_claim_lock_stamps_nothing(world: TurnWorld) -> None:
    from sqlalchemy import text as sql

    from services.lane_questions import claim_deliveries, read_for_bootstrap

    owner, _ws, ctx = await _setup(world)
    await _asked(world, ctx, "The user may like jazz")
    async with world.maker() as db:
        found = await read_for_bootstrap(db, user_id=owner, context_id=ctx)
    async with world.maker() as holder:
        await holder.execute(
            sql("SELECT pg_advisory_xact_lock(hashtextextended(:k, 0))"),
            {"k": f"lane_questions:{owner}"},
        )
        async with world.maker() as db:
            won = await claim_deliveries(
                db, user_id=owner, decision_ids=[q.decision_id for q in found]
            )
        await holder.rollback()
    assert won == set()


async def test_a_claim_skips_a_ledger_row_another_transaction_holds(world: TurnWorld) -> None:
    """The delivery stamp never waits on a ledger row (a rollback or a pass
    holds it until its commit): that row is not stamped nor placed, the
    others are, at once."""
    import asyncio
    import time

    from services.lane_questions import claim_deliveries, read_for_bootstrap

    owner, _ws, ctx = await _setup(world)
    held = await _asked(world, ctx, "The user may like jazz", used=2)
    free = await _asked(world, ctx, "The user may like tea")
    async with world.maker() as db:
        found = await read_for_bootstrap(db, user_id=owner, context_id=ctx)
    ids = {q.memory_id: q.decision_id for q in found}
    assert set(ids) == {held, free}
    async with world.maker() as holder:
        await holder.execute(
            select(SleepLaneDecision.id).where(SleepLaneDecision.id == ids[held]).with_for_update()
        )
        started = time.monotonic()
        async with world.maker() as db:
            won = await asyncio.wait_for(
                claim_deliveries(db, user_id=owner, decision_ids=list(ids.values())),
                timeout=10,
            )
        elapsed = time.monotonic() - started
        await holder.rollback()
    assert won == {ids[free]}
    assert elapsed < 2
    assert (await _decision(world, held)).asked_count == 0
    assert (await _decision(world, free)).asked_count == 1
