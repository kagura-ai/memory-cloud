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

from datetime import timedelta
from typing import Any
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
    owner, ws, ctx = await _setup(world)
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
