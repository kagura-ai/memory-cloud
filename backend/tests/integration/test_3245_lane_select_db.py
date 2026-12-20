"""#3245: the ``lane_select`` phase on Postgres (one-phase Sleep runs).

A private, trusted context created by the run's user, with the user facts
lane and the lane picker on, the deployment switch on. The Sleep model is a
fake (no network): it answers every label of a batch with ``p`` from a table
keyed by the summary. The vector store is a recorder.

1. A one-phase pass picks rows up to the caps; each pick is a ``lane_pick``
   action with ``p``, a reason code and the old type; the row's version moves
   by one with one ``sleep`` revision (system actor, no agent, no session),
   ``updated_at`` stays NULL; ``changes_since`` does not list it; the next
   recall returns it under ``user_facts``. Excluded rows are never fetched
   and never written.
2. Every judge call raising while the lane is over its cap: no pick, but
   the no-model reconcile is written (the over-cap eviction, a pick whose
   text changed) and the rows tried are stored with no verdict; the report
   grades ``failed``.
3. ``update_memory`` back to the old type is ``declined`` on the next pass
   and never picked again; over the cap the least used pick leaves first.
4. A binding whose type filter answers differently for the old type and for
   ``fact``: nothing is picked (``binding_type_filter``) and an existing
   pick is evicted (``binding_filter``).
5. The listing: off (no switch, no ledger rows) the phase is not listed.
6. A live share key: a pass makes no model call and no pick and evicts the
   picks (``not_private``), also when the key is minted while the judge
   runs; a revoked or expired key does not count.

Not executed in the local unit run — needs the DB container.
"""

from __future__ import annotations

import contextlib
import json
import re
import time
from collections.abc import AsyncIterator, Iterator
from contextlib import contextmanager
from typing import Any
from unittest.mock import AsyncMock, MagicMock, patch
from uuid import UUID, uuid4

import pytest
import pytest_asyncio
from sqlalchemy import func, select, text, update
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from models.memory import (
    EDGE_ORIGIN_DECLARED,
    EDGE_TYPE_SUPERSEDES,
    TURN_SOURCE,
    Memory,
    MemoryRevision,
    NeuralMemoryEdge,
)
from models.sleep import SleepAction, SleepLaneDecision, SleepReport
from neural.config import NeuralMemoryConfig
from repositories.config_repository import ContextSearchConfigRepository
from services.llm_service import LLMResponse, LLMServiceError
from services.sleep.orchestrator import SleepOrchestrator
from services.supersede_verify import embedded_text_digest
from tests.integration._turn_world import TurnWorld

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


class FakeJudge:
    """``LLMService.complete_json``: every label of the prompt answered from
    ``table`` (summary -> p), reason ``preference``; ``raises`` fails every call."""

    def __init__(self, table: dict[str, float], *, raises: bool = False) -> None:
        self.table = table
        self.raises = raises
        self.prompts: list[str] = []

    async def complete_json(self, *, prompt: str, system_prompt: str, **_kw: Any) -> LLMResponse:
        self.prompts.append(prompt)
        if self.raises:
            raise RuntimeError("judge down")
        judgements = []
        for label, summary in re.findall(
            r"^\[([A-Z])\]\n    summary:\n\[BEGIN UNTRUSTED MEMORY CONTENT\]\n(.*)$",
            prompt,
            flags=re.M,
        ):
            judgements.append(
                {"label": label, "p": self.table.get(summary, 0.1), "reason": "preference"}
            )
        return LLMResponse(
            parsed={"judgements": judgements},
            total_tokens=10,
            input_tokens=8,
            output_tokens=2,
            cached_input_tokens=0,
            provider="openai",
            model="gpt-5-nano",
        )


def _config(calls: int = 10) -> NeuralMemoryConfig:
    return NeuralMemoryConfig(
        sleep_llm_provider="openai",
        sleep_llm_model="gpt-5-nano",
        sleep_max_llm_calls_per_run=calls,
        sleep_max_memories_per_run=200,
    )


@contextmanager
def _vector_store() -> Iterator[AsyncMock]:
    recorder = AsyncMock()
    with patch("db.qdrant.update_memory_payload_in_qdrant", new=recorder):
        yield recorder


async def _setup(world: TurnWorld, *, rows: int | None = None, picker: bool = True):
    owner = await world.user("lanesel")
    ws = await world.workspace(owner)
    ctx = await world.context(ws, owner, sleep_mode="full")
    async with world.maker() as db:
        config = await ContextSearchConfigRepository(db).create_or_get(ctx)
        config.user_facts_lane = True
        config.sleep_lane_picker = picker
        config.user_facts_lane_rows = rows
        await db.commit()
    return owner, ws, ctx


async def _row(world: TurnWorld, ctx: UUID, summary: str, **fields: Any) -> UUID:
    content = fields.pop("content", f"{summary}. More detail.")
    values: dict[str, Any] = {
        "summary": summary,
        "content": content,
        "type": "preference",
        "embedding_status": "success",
        "embedded_text_digest": embedded_text_digest(summary, content),
    }
    values.update(fields)
    return await world.memory(ctx, **values)


async def _run(
    world: TurnWorld, owner: str, ws: UUID, ctx: UUID, judge: FakeJudge, *, calls: int = 10
) -> SleepReport:
    async with world.maker() as db:
        llm = MagicMock()
        llm.complete_json = judge.complete_json
        with patch("services.sleep.orchestrator.LLMService", return_value=llm):
            orchestrator = SleepOrchestrator(db)
            await orchestrator.run(
                owner,
                str(ws),
                str(ctx),
                config=_config(calls),
                only_phases=frozenset({"lane_select"}),
            )
        await db.commit()
        await orchestrator.sync_committed_payloads()
        report = (
            await db.execute(
                select(SleepReport)
                .where(SleepReport.context_id == ctx)
                .order_by(SleepReport.started_at.desc())
                .limit(1)
            )
        ).scalar_one()
        return report


async def _actions(world: TurnWorld, report_id: UUID) -> list[SleepAction]:
    async with world.maker() as db:
        return list(
            (
                await db.execute(
                    select(SleepAction)
                    .where(SleepAction.report_id == report_id)
                    .order_by(SleepAction.id)
                )
            ).scalars()
        )


async def _types(world: TurnWorld, ids: list[UUID]) -> dict[UUID, tuple[str, int]]:
    async with world.maker() as db:
        rows = await db.execute(
            select(Memory.id, Memory.type, Memory.version).where(Memory.id.in_(ids))
        )
        return {r.id: (r.type, r.version) for r in rows.all()}


async def _ledger(world: TurnWorld, ctx: UUID) -> dict[UUID, str]:
    async with world.maker() as db:
        rows = await db.execute(
            select(SleepLaneDecision.memory_id, SleepLaneDecision.state).where(
                SleepLaneDecision.context_id == ctx
            )
        )
        return {r.memory_id: r.state for r in rows.all()}


def _blob(report: SleepReport) -> dict[str, Any]:
    blob = (report.importance_result or {}).get("lane_select")
    assert isinstance(blob, dict), report.importance_result
    return blob


async def test_a_one_phase_pass_picks_up_to_the_caps(world: TurnWorld) -> None:
    owner, ws, ctx = await _setup(world, rows=4)
    # Already in the lane: one row a person typed ``fact``.
    await _row(world, ctx, "The user is left-handed", type="fact")
    good = [await _row(world, ctx, f"The user cannot eat gluten {i}") for i in range(3)]
    low = await _row(world, ctx, "Meeting notes from Tuesday")
    other = await world.user("lanesel-other")
    excluded = [
        await _row(world, ctx, "Pinned preference", delivery_mode="always"),
        await _row(
            world,
            ctx,
            "A time row",
            type="time",
            details={"trigger": {"from": "2026-01-01T00:00:00", "until": "2026-01-02T00:00:00"}},
        ),
        await _row(world, ctx, "A connector row", source_type="connector"),
        await _row(world, ctx, "A tool guardrail", details={"tool_trigger": {"tool": "Bash"}}),
        await _row(world, ctx, "Another author's row", user_id=other),
        await _row(world, ctx, "An erased author's row", embedding_suppressed_at=_now()),
        await _row(world, ctx, "A forgotten row", deleted_at=_now()),
        await _row(world, ctx, "Not embedded yet", embedding_status="pending"),
        # The resource indexer's row (the full natural key, another point).
        await _row(
            world,
            ctx,
            "A resource-owned row",
            details={"resource_id": "lane-res", "doc_id": "doc-1", "version": "1"},
            summary_embedding_id=uuid4(),
        ),
        # A stored conversation turn typed as a preference (the turn
        # predicate, not the type, keeps it out).
        await _row(world, ctx, "A stored turn", source=TURN_SOURCE),
        # A row typed fact already.
        await _row(world, ctx, "Already a fact", type="fact"),
    ]
    # A row hidden by a live supersedes edge (the newer row is a note).
    newer = await _row(world, ctx, "The newer state", type="note")
    superseded = await _row(world, ctx, "A superseded row")
    excluded.append(superseded)
    async with world.maker() as db:
        db.add(
            NeuralMemoryEdge(
                workspace_id=ws,
                context_id=ctx,
                user_id=owner,
                src_id=newer,
                dst_id=superseded,
                edge_type=EDGE_TYPE_SUPERSEDES,
                origin=EDGE_ORIGIN_DECLARED,
                weight=1.0,
            )
        )
        await db.commit()
    table = {f"The user cannot eat gluten {i}": 0.95 - i * 0.01 for i in range(3)}
    table.update(
        dict.fromkeys(
            (
                "Pinned preference",
                "A time row",
                "A connector row",
                "A resource-owned row",
                "A stored turn",
                "A superseded row",
            ),
            0.99,
        )
    )
    judge = FakeJudge(table)

    with _vector_store() as store:
        report = await _run(world, owner, ws, ctx, judge)

    assert report.status == "completed", report.error_message
    blob = _blob(report)
    assert blob["skipped"] is False and blob["llm_calls"] == 1
    details = blob["details"]
    assert details["picked"] == 2 and details["judged"] == 5
    assert details["no_action_reasons"] == {"below_threshold": 2, "cap_rows": 1}
    assert details["lane"]["max_rows"] == 4 and details["policy"]["pick_p"] == 0.8
    # The size after the pass and before it, each for the same moment (two
    # rows a person typed fact, then two picks).
    lane = details["lane"]
    assert (lane["rows"], lane["fact_rows"]) == (4, 4)
    assert (lane["rows_before"], lane["fact_rows_before"]) == (2, 2)

    actions = await _actions(world, report.id)
    assert [a.action_type for a in actions] == ["lane_pick", "lane_pick"]
    assert [a.memory_id for a in actions] == good[:2]
    for action in actions:
        assert action.phase == "lane_select"
        assert action.details["old_type"] == "preference"
        assert action.details["new_type"] == "fact"
        assert action.details["reason"] == "preference" and action.details["p"] >= 0.9
        assert (action.details["version_from"], action.details["version_to"]) == (1, 2)
    assert {c.kwargs["memory_id"] for c in store.await_args_list} == set(good[:2])

    types = await _types(world, [*good, low, *excluded])
    assert [types[m] for m in good] == [("fact", 2), ("fact", 2), ("preference", 1)]
    assert types[low] == ("preference", 1)
    assert all(types[m][1] == 1 for m in excluded)
    ledger = await _ledger(world, ctx)
    assert ledger == {
        good[0]: "picked",
        good[1]: "picked",
        good[2]: "judged",
        low: "judged",
        newer: "judged",
    }
    # The excluded rows never reached the model.
    assert not any(
        s in judge.prompts[0]
        for s in (
            "Pinned",
            "time row",
            "connector",
            "guardrail",
            "Another author",
            "erased author",
            "forgotten",
            "Not embedded",
            "resource-owned",
            "stored turn",
            "Already a fact",
            "superseded",
        )
    )

    async with world.maker() as db:
        mem = await db.get(Memory, good[0])
        assert mem is not None
        assert mem.updated_at is None and mem.agent_id is None and mem.session_id is None
        (rev,) = (
            await db.execute(select(MemoryRevision).where(MemoryRevision.memory_id == good[0]))
        ).scalars()
        assert (rev.writer, rev.actor_user_id, rev.kind, rev.version) == (
            "sleep",
            "sleep_maintenance",
            "updated",
            2,
        )
        assert rev.agent_id is None and rev.session_id is None
        assert rev.prior == {"type": "preference", "sleep_report_id": str(report.id)}

    # The next recall returns a picked row under user_facts.
    from models.auth import Context, Workspace
    from tests.integration.test_3014_user_facts_lane_db import _run as recall
    from tests.integration.test_3014_user_facts_lane_db import _Search

    async with world.maker() as db:
        context = await db.get(Context, ctx)
        workspace = await db.get(Workspace, ws)
        response = await recall(
            db, owner, workspace, context, _Search(main=[], lane=[good[0]]), k=5
        )
    assert [r.memory_id for r in response.user_facts] == [good[0]]


async def test_a_pass_with_every_judge_call_failing_writes_the_reconcile_and_no_pick(
    world: TurnWorld,
) -> None:
    """Round 8 Q1: every judge call raises. The run grades ``failed``: no
    pick is written (a stored ``p`` 0.95 with room stays ``judged``), but the
    over-cap eviction is, and the row tried is stored with no verdict."""
    owner, ws, ctx = await _setup(world, rows=1)
    picked = [await _row(world, ctx, f"Picked before {i}") for i in range(2)]
    await _run(world, owner, ws, ctx, FakeJudge({f"Picked before {i}": 0.95 for i in range(2)}))
    first = await _types(world, picked)
    assert sorted(t for t, _v in first.values()) == ["fact", "preference"]
    (pick,) = [m for m, (t, _v) in first.items() if t == "fact"]
    # A person typed a fact since: the lane is over its cap of one row.
    await _row(world, ctx, "The user is a nurse", type="fact")
    bike = await _row(world, ctx, "The user rides a bike")

    with _vector_store() as store:
        report = await _run(world, owner, ws, ctx, FakeJudge({}, raises=True))

    assert report.status == "failed"
    actions = await _actions(world, report.id)
    assert [(a.action_type, a.memory_id, a.details["cause"]) for a in actions] == [
        ("lane_evict", pick, "over_cap")
    ]
    types = await _types(world, picked)
    assert types[pick] == ("preference", 3)
    assert {m: t for m, (t, _v) in types.items()} == dict.fromkeys(picked, "preference")
    ledger = await _ledger(world, ctx)
    assert ledger[pick] == "judged" and ledger[bike] == "judged"
    async with world.maker() as db:
        tried = await db.scalar(
            select(SleepLaneDecision).where(SleepLaneDecision.memory_id == bike)
        )
        assert tried is not None
        assert (tried.prompt_version, tried.judge_model) == (None, None)
    assert {c.kwargs["memory_id"] for c in store.await_args_list} == {pick}
    details = _blob(report)["details"]
    assert details["run_failed"] is True
    assert (details["picked"], details["evicted"]) == (0, 1)


async def test_a_failed_run_takes_back_a_pick_whose_text_changed(world: TurnWorld) -> None:
    """Round 8 Q1: while the provider is broken, a pick whose text the
    person rewrote is evicted (``text_changed``) all the same: it does not
    stay ``fact`` with text nobody judged."""
    owner, ws, ctx = await _setup(world)
    mem = await _row(world, ctx, "The user is vegan")
    with _vector_store():
        await _run(world, owner, ws, ctx, FakeJudge({"The user is vegan": 0.95}))
    assert (await _types(world, [mem]))[mem] == ("fact", 2)
    await world.execute(
        update(Memory)
        .where(Memory.id == mem)
        .values(
            summary="The user was vegan until 2025",
            embedded_text_digest=embedded_text_digest("The user was vegan until 2025", "x"),
            version=3,
        )
    )
    # A row to judge, so the pass makes a call (that raises).
    await _row(world, ctx, "The user rides a bike")

    with _vector_store():
        report = await _run(world, owner, ws, ctx, FakeJudge({}, raises=True))

    assert report.status == "failed"
    actions = await _actions(world, report.id)
    assert [(a.action_type, a.details["cause"]) for a in actions] == [
        ("lane_evict", "text_changed")
    ]
    assert (await _types(world, [mem]))[mem][0] == "preference"
    # Back to ``judged`` on the old text: judged again once a run can call
    # the model.
    async with world.maker() as db:
        row = await db.scalar(select(SleepLaneDecision).where(SleepLaneDecision.memory_id == mem))
        assert row is not None and row.state == "judged"
        assert row.text_digest == embedded_text_digest(
            "The user is vegan", "The user is vegan. More detail."
        )


async def test_a_person_retyping_a_pick_back_declines_it(world: TurnWorld) -> None:
    owner, ws, ctx = await _setup(world)
    mem = await _row(world, ctx, "The user hates loud places")
    judge = FakeJudge({"The user hates loud places": 0.97})
    with _vector_store():
        await _run(world, owner, ws, ctx, judge)
    assert (await _types(world, [mem]))[mem] == ("fact", 2)
    # update_memory(type="preference"): a person's edit.
    await world.execute(update(Memory).where(Memory.id == mem).values(type="preference", version=3))
    with _vector_store():
        report = await _run(world, owner, ws, ctx, judge)
        again = await _run(world, owner, ws, ctx, judge)
    assert (await _ledger(world, ctx))[mem] == "declined"
    assert _blob(report)["details"]["declined_seen"] == 1
    assert await _actions(world, again.id) == []
    assert (await _types(world, [mem]))[mem] == ("preference", 3)


async def test_over_the_cap_the_least_used_pick_leaves_first(world: TurnWorld) -> None:
    owner, ws, ctx = await _setup(world, rows=2)
    busy = await _row(world, ctx, "Busy pick", access_count=9)
    idle = await _row(world, ctx, "Idle pick", access_count=0)
    with _vector_store():
        await _run(world, owner, ws, ctx, FakeJudge({"Busy pick": 0.9, "Idle pick": 0.95}))
    assert {m: t for m, (t, _v) in (await _types(world, [busy, idle])).items()} == {
        busy: "fact",
        idle: "fact",
    }
    await _row(world, ctx, "Typed by a person", type="fact")
    with _vector_store():
        report = await _run(world, owner, ws, ctx, FakeJudge({}))
    actions = await _actions(world, report.id)
    assert [(a.action_type, a.memory_id, a.details["cause"]) for a in actions] == [
        ("lane_evict", idle, "over_cap")
    ]
    assert (await _types(world, [idle]))[idle] == ("preference", 3)
    assert (await _ledger(world, ctx))[idle] == "judged"


async def test_evicting_a_hidden_pick_makes_no_room(world: TurnWorld) -> None:
    """A pick hidden by a ``supersedes`` edge is not in the lane's size:
    evicting it (its text changed) frees no row, so the pass picks nothing
    past the cap."""
    from models.config import ContextSearchConfig
    from models.memory import EDGE_ORIGIN_DECLARED, EDGE_TYPE_SUPERSEDES, NeuralMemoryEdge

    owner, ws, ctx = await _setup(world, rows=3)
    p1, p2 = await _row(world, ctx, "First pick"), await _row(world, ctx, "Second pick")
    with _vector_store():
        await _run(world, owner, ws, ctx, FakeJudge({"First pick": 0.95, "Second pick": 0.9}))
    assert {t for t, _v in (await _types(world, [p1, p2])).values()} == {"fact"}
    person = await _row(world, ctx, "A fact a person typed", type="fact")
    async with world.maker() as db:
        db.add(
            NeuralMemoryEdge(
                workspace_id=ws,
                context_id=ctx,
                user_id=owner,
                src_id=person,
                dst_id=p2,
                edge_type=EDGE_TYPE_SUPERSEDES,
                origin=EDGE_ORIGIN_DECLARED,
                weight=1.0,
            )
        )
        await db.execute(
            update(Memory).where(Memory.id == p2).values(embedded_text_digest="edited")
        )
        await db.execute(
            update(ContextSearchConfig)
            .where(ContextSearchConfig.context_id == ctx)
            .values(user_facts_lane_rows=2)
        )
        await db.commit()
    fresh = await _row(world, ctx, "A new strong candidate")

    with _vector_store():
        report = await _run(world, owner, ws, ctx, FakeJudge({"A new strong candidate": 0.97}))
    actions = await _actions(world, report.id)
    assert [(a.action_type, a.memory_id) for a in actions] == [("lane_evict", p2)]
    assert (await _types(world, [fresh]))[fresh] == ("preference", 1)
    details = _blob(report)["details"]
    assert details["no_action_reasons"]["cap_rows"] == 1
    assert details["lane"]["rows"] == 2


async def test_a_binding_type_filter_blocks_and_evicts(world: TurnWorld) -> None:
    from models.agent import Agent, AgentContextBinding

    owner, ws, ctx = await _setup(world)
    picked = await _row(world, ctx, "Picked before the binding")
    with _vector_store():
        await _run(world, owner, ws, ctx, FakeJudge({"Picked before the binding": 0.9}))
    assert (await _types(world, [picked]))[picked][0] == "fact"
    fresh = await _row(world, ctx, "A new preference row")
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

    with _vector_store():
        report = await _run(world, owner, ws, ctx, FakeJudge({"A new preference row": 0.95}))
    actions = await _actions(world, report.id)
    assert [(a.action_type, a.memory_id, a.details.get("cause")) for a in actions] == [
        ("lane_evict", picked, "binding_filter")
    ]
    details = _blob(report)["details"]
    assert details["no_action_reasons"]["binding_type_filter"] == 1
    types = await _types(world, [picked, fresh])
    assert types[picked][0] == "preference" and types[fresh] == ("preference", 1)
    assert (await _ledger(world, ctx))[picked] == "withdrawn"


async def test_the_safety_net_puts_back_a_forgotten_pick_and_keeps_a_persons_no(
    world: TurnWorld,
) -> None:
    """The context left private without the transition's withdrawal (the
    safety net): a forgotten pick gets its old type back (no payload patch),
    a pick the person retyped is ``declined``, a live pick is evicted."""
    from models.auth import Context

    owner, ws, ctx = await _setup(world, rows=3)
    live, forgotten, retyped = (
        await _row(world, ctx, "Live pick"),
        await _row(world, ctx, "Forgotten pick"),
        await _row(world, ctx, "Retyped pick"),
    )
    with _vector_store():
        await _run(
            world,
            owner,
            ws,
            ctx,
            FakeJudge({"Live pick": 0.9, "Forgotten pick": 0.91, "Retyped pick": 0.92}),
        )
    assert {t for t, _v in (await _types(world, [live, forgotten, retyped])).values()} == {"fact"}
    await world.execute(update(Memory).where(Memory.id == forgotten).values(deleted_at=_now()))
    await world.execute(update(Memory).where(Memory.id == retyped).values(type="note", version=3))
    await world.execute(update(Context).where(Context.id == ctx).values(is_private=False))

    with _vector_store() as store:
        report = await _run(world, owner, ws, ctx, FakeJudge({}))
    causes = {a.memory_id: a.details["cause"] for a in await _actions(world, report.id)}
    assert causes == {live: "not_private", forgotten: "not_private"}
    types = await _types(world, [live, forgotten, retyped])
    assert types == {live: ("preference", 3), forgotten: ("preference", 3), retyped: ("note", 3)}
    ledger = await _ledger(world, ctx)
    assert (ledger[live], ledger[forgotten], ledger[retyped]) == (
        "withdrawn",
        "withdrawn",
        "declined",
    )
    assert {c.kwargs["memory_id"] for c in store.await_args_list} == {live}
    # The lane was not measured in a shared context: no size is reported.
    assert _blob(report)["details"]["lane"] is None


async def _make_shared(world: TurnWorld, ctx: UUID) -> None:
    """The privacy transition as the six sites run it: the context leaves
    private and ``lane_picks.withdraw`` runs in that transaction."""
    from models.auth import Context
    from services import lane_picks

    async with world.maker() as db:
        await db.execute(update(Context).where(Context.id == ctx).values(is_private=False))
        await lane_picks.withdraw(db, ctx, cause=lane_picks.CAUSE_NOT_PRIVATE)
        await db.commit()


async def test_a_context_made_shared_while_the_judge_ran_gets_no_pick(world: TurnWorld) -> None:
    """The transition commits during the judge call (before the pick): the
    run reads the state again under the pick lock and writes no pick."""
    owner, ws, ctx = await _setup(world)
    mem = await _row(world, ctx, "Judged during the change")

    class _ChangingJudge(FakeJudge):
        async def complete_json(self, **kw: Any) -> LLMResponse:
            await _make_shared(world, ctx)
            return await super().complete_json(**kw)

    with _vector_store() as store:
        report = await _run(
            world, owner, ws, ctx, _ChangingJudge({"Judged during the change": 0.95})
        )
    assert await _actions(world, report.id) == []
    assert (await _types(world, [mem]))[mem] == ("preference", 1)
    assert (await _ledger(world, ctx))[mem] == "judged"
    assert _blob(report)["details"]["no_action_reasons"] == {"not_private": 1}
    assert store.await_count == 0


async def _share_key(world: TurnWorld, ctx: UUID, owner: str, **fields: Any) -> UUID:
    """A share key row bound to ``ctx`` (live unless ``fields`` say otherwise),
    written directly: the route's withdrawal is not run, so the phase's own
    check is what is tested."""
    from datetime import timedelta

    from models.auth import ShareKey

    async with world.maker() as db:
        key = ShareKey(
            key_hash=uuid4().hex + uuid4().hex,
            key_prefix="sk_test",
            name=f"k-{uuid4().hex[:6]}",
            user_id=owner,
            context_id=ctx,
            **{"expires_at": _now() + timedelta(days=7), **fields},
        )
        db.add(key)
        await db.commit()
        return key.id


async def test_a_live_share_key_picks_nothing_and_evicts_the_picks(world: TurnWorld) -> None:
    """A live share key's holder reads the context: a pass there makes no
    model call and no pick, and takes the existing picks back
    (``not_private``). Revoking the key restores nothing by itself; the next
    pass may pick again (a withdrawn row only once its text changes)."""
    from models.auth import ShareKey

    owner, ws, ctx = await _setup(world, rows=3)
    first = await _row(world, ctx, "The user is allergic to cats")
    with _vector_store():
        await _run(world, owner, ws, ctx, FakeJudge({"The user is allergic to cats": 0.95}))
    assert (await _types(world, [first]))[first] == ("fact", 2)

    key = await _share_key(world, ctx, owner)
    fresh = await _row(world, ctx, "The user works from home")
    judge = FakeJudge({"The user works from home": 0.95, "The user is allergic to cats": 0.95})
    with _vector_store() as store:
        report = await _run(world, owner, ws, ctx, judge)

    assert judge.prompts == []
    actions = await _actions(world, report.id)
    assert [(a.action_type, a.memory_id, a.details.get("cause")) for a in actions] == [
        ("lane_evict", first, "not_private")
    ]
    assert await _types(world, [first, fresh]) == {
        first: ("preference", 3),
        fresh: ("preference", 1),
    }
    assert await _ledger(world, ctx) == {first: "withdrawn"}
    assert {c.kwargs["memory_id"] for c in store.await_args_list} == {first}
    # The lane was not measured where it may not run.
    assert _blob(report)["details"]["lane"] is None

    # The key revoked: nothing comes back by itself, the next pass picks the
    # fresh row and leaves the withdrawn one (same text) alone.
    await world.execute(update(ShareKey).where(ShareKey.id == key).values(revoked_at=_now()))
    assert await _types(world, [first]) == {first: ("preference", 3)}
    with _vector_store():
        report = await _run(world, owner, ws, ctx, judge)
    assert [(a.action_type, a.memory_id) for a in await _actions(world, report.id)] == [
        ("lane_pick", fresh)
    ]
    assert await _types(world, [first, fresh]) == {first: ("preference", 3), fresh: ("fact", 2)}


async def test_a_share_key_minted_while_the_judge_ran_gets_no_pick(world: TurnWorld) -> None:
    """The key commits during the judge call (the route's withdrawal found
    nothing yet): the run reads the state again under the pick lock and
    writes no pick."""
    owner, ws, ctx = await _setup(world)
    mem = await _row(world, ctx, "Judged while a key was minted")

    class _MintingJudge(FakeJudge):
        async def complete_json(self, **kw: Any) -> LLMResponse:
            await _share_key(world, ctx, owner)
            return await super().complete_json(**kw)

    with _vector_store() as store:
        report = await _run(
            world, owner, ws, ctx, _MintingJudge({"Judged while a key was minted": 0.95})
        )
    assert await _actions(world, report.id) == []
    assert (await _types(world, [mem]))[mem] == ("preference", 1)
    assert (await _ledger(world, ctx))[mem] == "judged"
    assert _blob(report)["details"]["no_action_reasons"] == {"not_private": 1}
    assert store.await_count == 0


@contextmanager
def _after_the_fetch(change: Any) -> Iterator[None]:
    """``change()`` runs (and commits) right after the candidate fetch: after
    the preflight read, before the first judge call."""
    from services.sleep.lane_select import LaneSelectPhase

    fetch = LaneSelectPhase._candidates

    async def _fetch_then_change(self: Any, *args: Any, **kwargs: Any) -> Any:
        found = await fetch(self, *args, **kwargs)
        await change()
        return found

    with patch.object(LaneSelectPhase, "_candidates", _fetch_then_change):
        yield


async def _picker_off(world: TurnWorld, ctx: UUID) -> None:
    from models.config import ContextSearchConfig

    await world.execute(
        update(ContextSearchConfig)
        .where(ContextSearchConfig.context_id == ctx)
        .values(sleep_lane_picker=False)
    )


async def test_the_picker_turned_off_after_the_preflight_sends_no_text(
    world: TurnWorld,
) -> None:
    """The owner turns ``sleep_lane_picker`` off after the run's preflight
    read: no batch is sent to the model and no row is judged."""
    owner, ws, ctx = await _setup(world)
    mem = await _row(world, ctx, "The user prefers tea")
    judge = FakeJudge({"The user prefers tea": 0.95})
    with _vector_store(), _after_the_fetch(lambda: _picker_off(world, ctx)):
        report = await _run(world, owner, ws, ctx, judge)
    assert judge.prompts == []
    assert await _ledger(world, ctx) == {}
    assert (await _types(world, [mem]))[mem] == ("preference", 1)
    assert _blob(report)["details"]["no_action_reasons"] == {"picker_off": 1}


async def test_a_share_key_minted_after_the_preflight_sends_no_text(world: TurnWorld) -> None:
    """A share key minted after the preflight read: no batch is sent."""
    owner, ws, ctx = await _setup(world)
    mem = await _row(world, ctx, "The user rides a bike to work")
    judge = FakeJudge({"The user rides a bike to work": 0.95})
    with _vector_store(), _after_the_fetch(lambda: _share_key(world, ctx, owner)):
        report = await _run(world, owner, ws, ctx, judge)
    assert judge.prompts == []
    assert await _ledger(world, ctx) == {}
    assert (await _types(world, [mem]))[mem] == ("preference", 1)
    assert _blob(report)["details"]["no_action_reasons"] == {"not_private": 1}


async def test_a_candidate_forgotten_after_the_fetch_is_never_sent(world: TurnWorld) -> None:
    """A row forgotten between the candidate fetch and its batch is left out
    of the prompt (the rest of the batch is judged)."""
    owner, ws, ctx = await _setup(world)
    kept = await _row(world, ctx, "The user speaks Portuguese")
    gone = await _row(world, ctx, "The user forgot this one")
    judge = FakeJudge({"The user speaks Portuguese": 0.95, "The user forgot this one": 0.95})

    async def _forget() -> None:
        await world.execute(update(Memory).where(Memory.id == gone).values(deleted_at=_now()))

    with _vector_store(), _after_the_fetch(_forget):
        report = await _run(world, owner, ws, ctx, judge)
    assert len(judge.prompts) == 1
    assert "The user speaks Portuguese" in judge.prompts[0]
    assert all("forgot this one" not in prompt for prompt in judge.prompts)
    assert await _ledger(world, ctx) == {kept: "picked"}
    assert _blob(report)["details"]["no_action_reasons"] == {"memory_gone": 1}


async def test_the_picker_turned_off_during_a_batch_stops_the_next_batches(
    world: TurnWorld,
) -> None:
    """The switch turned off while the first batch is judged: the batches
    after it are not sent."""
    from services.sleep.lane_select import LANE_BATCH

    owner, ws, ctx = await _setup(world)
    for i in range(LANE_BATCH + 2):
        await _row(world, ctx, f"The user owns plant {i}")

    class _SwitchingJudge(FakeJudge):
        async def complete_json(self, **kw: Any) -> LLMResponse:
            await _picker_off(world, ctx)
            return await super().complete_json(**kw)

    judge = _SwitchingJudge({})
    with _vector_store():
        report = await _run(world, owner, ws, ctx, judge)
    assert len(judge.prompts) == 1
    assert _blob(report)["details"]["no_action_reasons"]["picker_off"] >= 2


async def test_a_revoked_or_expired_share_key_does_not_block_a_pick(world: TurnWorld) -> None:
    from datetime import timedelta

    from models.auth import Context, Workspace
    from models.config import ContextSearchConfig
    from services import sleep_jobs_policy

    owner, ws, ctx = await _setup(world)
    await _share_key(world, ctx, owner, revoked_at=_now())
    await _share_key(world, ctx, owner, expires_at=_now() - timedelta(minutes=1))
    mem = await _row(world, ctx, "The user is a vegetarian")
    with _vector_store():
        report = await _run(world, owner, ws, ctx, FakeJudge({"The user is a vegetarian": 0.95}))
    assert [(a.action_type, a.memory_id) for a in await _actions(world, report.id)] == [
        ("lane_pick", mem)
    ]
    assert (await _types(world, [mem]))[mem] == ("fact", 2)
    # The state a person reads agrees with the run.
    async with world.maker() as db:
        context = await db.get(Context, ctx)
        workspace = await db.get(Workspace, ws)
        config = await db.scalar(
            select(ContextSearchConfig).where(ContextSearchConfig.context_id == ctx)
        )
        states = await sleep_jobs_policy.job_states(db, context, workspace, config)
    assert states[sleep_jobs_policy.SLEEP_LANE_PICKER] == sleep_jobs_policy.STATE_ON


async def test_a_withdrawal_waits_for_a_run_that_picked_and_takes_its_picks(
    world: TurnWorld, monkeypatch
) -> None:
    """The waiting withdrawal (``wait=True``, the revert route's mode) starts
    after the run wrote its pick but before the run committed: it waits on
    the pick lock, then reads and takes back the committed pick in its own
    transaction."""
    import asyncio

    from services import lane_picks as _lane_picks

    monkeypatch.setattr(_lane_picks, "LANE_LOCK_TIMEOUT", "10s")

    from tests.integration._turn_world import backend_pid, wait_blocked

    owner, ws, ctx = await _setup(world)
    mem = await _row(world, ctx, "Picked before the change")
    judge = FakeJudge({"Picked before the change": 0.95})
    with _vector_store():
        async with world.maker() as run_db:
            llm = MagicMock()
            llm.complete_json = judge.complete_json
            with patch("services.sleep.orchestrator.LLMService", return_value=llm):
                await SleepOrchestrator(run_db).run(
                    owner,
                    str(ws),
                    str(ctx),
                    config=_config(),
                    only_phases=frozenset({"lane_select"}),
                )
            # The run has written the pick and holds the lock, uncommitted.
            async with world.maker() as change_db:
                pid = await backend_pid(change_db)

                async def _change() -> None:
                    from models.auth import Context
                    from services import lane_picks

                    await change_db.execute(
                        update(Context).where(Context.id == ctx).values(is_private=False)
                    )
                    await lane_picks.withdraw(
                        change_db, ctx, cause=lane_picks.CAUSE_NOT_PRIVATE, wait=True
                    )
                    await change_db.commit()

                change = asyncio.create_task(_change())
                await wait_blocked(world.maker, pid)
                await run_db.commit()
                await asyncio.wait_for(change, timeout=10)
    assert (await _types(world, [mem]))[mem] == ("preference", 3)
    assert (await _ledger(world, ctx))[mem] == "withdrawn"


async def test_a_running_pass_leaves_the_workspace_row_free(world: TurnWorld) -> None:
    """The run's ledger rows (judged and picked, uncommitted) hold no lock on
    the workspace row: a memory create's quota check, which locks that row
    ``FOR UPDATE``, does not wait for the run's commit."""
    owner, ws, ctx = await _setup(world)
    await _row(world, ctx, "Judged yes")
    await _row(world, ctx, "Judged no")
    judge = FakeJudge({"Judged yes": 0.95})
    with _vector_store():
        async with world.maker() as run_db:
            llm = MagicMock()
            llm.complete_json = judge.complete_json
            with patch("services.sleep.orchestrator.LLMService", return_value=llm):
                await SleepOrchestrator(run_db).run(
                    owner,
                    str(ws),
                    str(ctx),
                    config=_config(),
                    only_phases=frozenset({"lane_select"}),
                )
            written = await run_db.scalar(
                select(func.count())
                .select_from(SleepLaneDecision)
                .where(SleepLaneDecision.context_id == ctx)
            )
            assert written == 2
            async with world.maker() as create_db:
                await create_db.execute(
                    text("SELECT id FROM workspaces WHERE id = :ws FOR UPDATE NOWAIT"), {"ws": ws}
                )
                await create_db.rollback()
            await run_db.rollback()


@contextlib.asynccontextmanager
async def _open_run(
    world: TurnWorld, owner: str, ws: UUID, ctx: UUID, judge: FakeJudge
) -> AsyncIterator[AsyncSession]:
    """A one-phase pass that has written and not committed: yields its session."""
    async with world.maker() as run_db:
        llm = MagicMock()
        llm.complete_json = judge.complete_json
        with patch("services.sleep.orchestrator.LLMService", return_value=llm):
            await SleepOrchestrator(run_db).run(
                owner,
                str(ws),
                str(ctx),
                config=_config(),
                only_phases=frozenset({"lane_select"}),
            )
        yield run_db


async def _withdraw_in(world: TurnWorld, ctx: UUID, **kw: Any) -> Any:
    """``withdraw`` in a session of its own, committed (``kw``: its options)."""
    from services import lane_picks

    async with world.maker() as db:
        try:
            result = await lane_picks.withdraw(db, ctx, cause=lane_picks.CAUSE_REVERT, **kw)
        except Exception:
            await db.rollback()
            raise
        await db.commit()
        return result


async def _evicting_pass_setup(world: TurnWorld) -> tuple[str, UUID, UUID, UUID]:
    """A committed pick, then a row a person typed ``fact`` that puts the
    lane over its one-row cap: the next pass evicts the pick (no pick lock)."""
    owner, ws, ctx = await _setup(world, rows=1)
    picked = await _row(world, ctx, "Evicted while reverting")
    with _vector_store():
        await _run(world, owner, ws, ctx, FakeJudge({"Evicted while reverting": 0.9}))
    await _row(world, ctx, "A fact a person typed", type="fact")
    return owner, ws, ctx, picked


async def test_a_withdrawal_behind_a_picking_run_answers_busy(world: TurnWorld) -> None:
    """A run that picked holds the pick lock until its commit: a withdrawal
    that holds the workspace row (every site but the revert route) does not
    wait at all and answers ``LockBusyError``; the revert route waits at most
    ``LANE_LOCK_TIMEOUT``; the revert and share-key routes answer 409 with
    ``Retry-After`` and the share-key route mints no key."""
    from models.auth import ShareKey
    from services import lane_picks
    from services.turn_store import refuse_if_turns
    from utils.exceptions import LockBusyError

    owner, ws, ctx = await _setup(world)
    mem = await _row(world, ctx, "Picked and held")
    with _vector_store():
        async with _open_run(world, owner, ws, ctx, FakeJudge({"Picked and held": 0.95})) as run:
            async with world.maker() as db:
                await refuse_if_turns(db, ctx)  # the workspace row, as the routes hold it
                started = time.monotonic()
                with pytest.raises(LockBusyError):
                    await lane_picks.withdraw(db, ctx, cause=lane_picks.CAUSE_NOT_PRIVATE)
                assert time.monotonic() - started < 0.4
                await db.rollback()
            started = time.monotonic()
            with pytest.raises(LockBusyError):
                await _withdraw_in(world, ctx, wait=True)
            assert time.monotonic() - started < 3
            revert = await _http(
                world, owner, "POST", f"/api/v1/contexts/{ctx}/lane-decisions/revert"
            )
            assert revert.status_code == 409, revert.text
            assert revert.headers.get("retry-after")
            minted = await _http(
                world,
                owner,
                "POST",
                "/api/v1/config/share-keys",
                json={"name": "busy", "context_id": str(ctx), "ttl_days": 1},
            )
            assert minted.status_code == 409, minted.text
            assert minted.headers.get("retry-after")
            await run.commit()
    # Nothing was taken back, and no key was minted.
    assert (await _types(world, [mem]))[mem][0] == "fact"
    assert (await _ledger(world, ctx))[mem] == "picked"
    async with world.maker() as db:
        keys = await db.scalar(
            select(func.count()).select_from(ShareKey).where(ShareKey.context_id == ctx)
        )
    assert keys == 0


@pytest.mark.parametrize("wait", [False, True])
async def test_a_withdrawal_behind_an_evicting_run_answers_busy(
    world: TurnWorld, monkeypatch, wait: bool
) -> None:
    """A run that only evicted holds no pick lock but holds the rows it
    wrote: the withdrawal reads them ``NOWAIT`` (or, waiting, for at most
    ``LANE_LOCK_TIMEOUT``) and answers busy."""
    from services import lane_picks
    from utils.exceptions import LockBusyError

    monkeypatch.setattr(lane_picks, "LANE_LOCK_TIMEOUT", "200ms")
    owner, ws, ctx, picked = await _evicting_pass_setup(world)
    with _vector_store():
        async with _open_run(world, owner, ws, ctx, FakeJudge({})) as run:
            with pytest.raises(LockBusyError):
                await _withdraw_in(world, ctx, user_id=owner, wait=wait)
            await run.commit()
    assert (await _ledger(world, ctx))[picked] == "judged"


async def test_a_withdrawal_that_waited_on_an_eviction_reads_the_ledger_again(
    world: TurnWorld, monkeypatch
) -> None:
    """The revert starts while a run's eviction is uncommitted: it waits on
    the rows, then reads the ledger row as the run left it (``judged``, no
    longer a pick) instead of taking the evicted row for a person's retype
    (``declined``)."""
    import asyncio

    from services import lane_picks as _lane_picks
    from tests.integration._turn_world import backend_pid, wait_blocked

    monkeypatch.setattr(_lane_picks, "LANE_LOCK_TIMEOUT", "10s")
    owner, ws, ctx, picked = await _evicting_pass_setup(world)
    with _vector_store():
        async with _open_run(world, owner, ws, ctx, FakeJudge({})) as run:
            async with world.maker() as revert_db:
                from models.memory import REVISION_WRITER_API
                from services import lane_picks

                pid = await backend_pid(revert_db)

                async def _revert() -> Any:
                    result = await lane_picks.withdraw(
                        revert_db,
                        ctx,
                        cause=lane_picks.CAUSE_REVERT,
                        user_id=owner,
                        include_relayed=False,
                        writer=REVISION_WRITER_API,
                        actor_user_id=owner,
                        wait=True,
                    )
                    await revert_db.commit()
                    return result

                task = asyncio.create_task(_revert())
                await wait_blocked(world.maker, pid)
                await run.commit()
                result = await asyncio.wait_for(task, timeout=10)
    assert (result.reverted, result.declined) == (0, 0)
    assert (await _ledger(world, ctx))[picked] == "judged"
    assert (await _types(world, [picked]))[picked][0] == "preference"


async def test_a_stale_plan_never_overwrites_a_newer_ledger_state(world: TurnWorld) -> None:
    """The pass planned on a read where the row was ``picked``; a withdrawal
    committed ``withdrawn`` since: the plan's ``declined`` is not written."""
    from services.sleep.lane_select import LaneSelectPhase, Plan
    from services.sleep_jobs_policy import ALL_OFF

    owner, ws, ctx = await _setup(world)
    mem = await _row(world, ctx, "Withdrawn under a stale plan")
    with _vector_store():
        await _run(world, owner, ws, ctx, FakeJudge({"Withdrawn under a stale plan": 0.95}))
    async with world.maker() as db:
        decision = await db.scalar(
            select(SleepLaneDecision.id).where(SleepLaneDecision.memory_id == mem)
        )
        assert decision is not None
    await _withdraw_in(world, ctx)
    async with world.maker() as db:
        phase = LaneSelectPhase(
            db, MagicMock(), jobs=ALL_OFF, search_config=None, preflight_result=None
        )
        plan = Plan(ledger={decision: ("declined", "edit")})
        await phase._write_ledger(plan, {decision: "picked"})
        await db.commit()
    assert (await _ledger(world, ctx))[mem] == "withdrawn"


def _committed_type_recorder(world: TurnWorld) -> tuple[AsyncMock, dict[UUID, str]]:
    """A vector store whose payload patch records the type Postgres holds,
    committed, when the patch is made (read in a session of its own)."""
    seen: dict[UUID, str] = {}

    async def _patch(*, memory_id: UUID, payload_updates: dict, **_kw: Any) -> None:
        async with world.maker() as db:
            seen[memory_id] = await db.scalar(select(Memory.type).where(Memory.id == memory_id))
        assert payload_updates["type"] == seen[memory_id], "payload patched before the commit"

    return AsyncMock(side_effect=_patch), seen


async def test_a_pass_that_rolls_back_leaves_the_payload_alone(world: TurnWorld) -> None:
    """The payload is patched after the run's commit only: a run rolled back
    after its pick leaves the payload as Postgres has it (the old type); a
    committed run patches it with the type Postgres holds then."""
    owner, ws, ctx = await _setup(world)
    mem = await _row(world, ctx, "Picked then rolled back")
    judge = FakeJudge({"Picked then rolled back": 0.95})
    store, seen = _committed_type_recorder(world)
    with patch("db.qdrant.update_memory_payload_in_qdrant", new=store):
        async with world.maker() as db:
            llm = MagicMock()
            llm.complete_json = judge.complete_json
            with patch("services.sleep.orchestrator.LLMService", return_value=llm):
                orchestrator = SleepOrchestrator(db)
                await orchestrator.run(
                    owner,
                    str(ws),
                    str(ctx),
                    config=_config(),
                    only_phases=frozenset({"lane_select"}),
                )
            assert orchestrator.pending_type_syncs  # the pick is queued, not patched
            await db.rollback()
        store.assert_not_awaited()
        assert (await _types(world, [mem]))[mem] == ("preference", 1)

        await _run(world, owner, ws, ctx, judge)
    assert seen == {mem: "fact"}


async def test_an_edit_before_the_payload_patch_still_gets_the_lane_type(
    world: TurnWorld,
) -> None:
    """A tags-only edit lands between the run's commit and the payload patch:
    the edit patches only the tags, so the patch must still write ``fact``
    (it used to skip a row whose version moved, leaving the payload saying
    the old type for good, and the lane, which filters the vector store on
    ``fact``, never delivered the row). The mirror: an eviction queued
    ``preference`` but the row is ``fact`` again by the patch; the payload
    gets what Postgres holds."""
    from services import lane_picks

    owner, ws, ctx = await _setup(world)
    mem = await _row(world, ctx, "Picked then tagged")
    judge = FakeJudge({"Picked then tagged": 0.95})
    store, seen = _committed_type_recorder(world)
    with patch("db.qdrant.update_memory_payload_in_qdrant", new=store):
        async with world.maker() as db:
            llm = MagicMock()
            llm.complete_json = judge.complete_json
            with patch("services.sleep.orchestrator.LLMService", return_value=llm):
                orchestrator = SleepOrchestrator(db)
                await orchestrator.run(
                    owner,
                    str(ws),
                    str(ctx),
                    config=_config(),
                    only_phases=frozenset({"lane_select"}),
                )
            await db.commit()
            assert (await _types(world, [mem]))[mem] == ("fact", 2)
            await world.execute(
                update(Memory)
                .where(Memory.id == mem)
                .values(tags=["edited"], version=Memory.version + 1)
            )
            await orchestrator.sync_committed_payloads()
        assert seen == {mem: "fact"}
        store.reset_mock()
        seen.clear()

        async with world.maker() as db:
            await lane_picks.sync_types_after_commit(
                db,
                [lane_picks.TypeSync(mem, ctx, 2, "preference")],
                event_prefix="lane_test_payload",
                reason="lane_test",
            )
    assert seen == {mem: "fact"}
    store.assert_awaited_once()


async def test_a_rollback_patches_the_payload_after_its_commit(world: TurnWorld) -> None:
    owner, ws, ctx = await _setup(world)
    mem = await _row(world, ctx, "Picked then undone")
    with _vector_store():
        report = await _run(world, owner, ws, ctx, FakeJudge({"Picked then undone": 0.95}))
    store, seen = _committed_type_recorder(world)
    import json

    from mcp_server.tools.sleep import handle_rollback_sleep_run

    async with world.maker() as db:

        async def _get_db():
            yield db

        with (
            patch("db.base.get_db", new=_get_db),
            patch("mcp_server.tools.sleep._log_tool_usage", new=AsyncMock()),
            patch("db.qdrant.update_memory_payload_in_qdrant", new=store),
            _credential(True),
        ):
            response = await handle_rollback_sleep_run({"report_id": str(report.id)}, owner, None)
    assert json.loads(response[0].text)["rollback_summary"]["lane_picks_reversed"] == 1
    assert seen == {mem: "preference"}


async def test_an_unresolved_payload_target_requeues_the_rows(world: TurnWorld) -> None:
    """The payload target (collection, chunk cascade) cannot be read after the
    commit: the retyped rows go back to the embedding queue, whose upsert
    rewrites the payload from the row, instead of keeping the old type in
    the payload with nothing to repair it."""
    from services import lane_picks

    owner, ws, ctx = await _setup(world)
    mem = await _row(world, ctx, "Picked, target unreadable")
    with _vector_store():
        await _run(world, owner, ws, ctx, FakeJudge({"Picked, target unreadable": 0.95}))
    version = (await _types(world, [mem]))[mem][1]
    store = AsyncMock()
    async with world.maker() as db:
        with (
            patch(
                "services.context_routing.resolve_collection_name",
                new=AsyncMock(side_effect=RuntimeError("routing read failed")),
            ),
            patch("db.qdrant.update_memory_payload_in_qdrant", new=store),
        ):
            await lane_picks.sync_types_after_commit(
                db,
                [lane_picks.TypeSync(mem, ctx, version, "fact")],
                event_prefix="lane_test_payload",
                reason="lane_test",
            )
    store.assert_not_awaited()
    async with world.maker() as db:
        status = await db.scalar(select(Memory.embedding_status).where(Memory.id == mem))
    assert status == "pending"


async def test_off_the_phase_is_not_listed(world: TurnWorld) -> None:
    owner, ws, ctx = await _setup(world, picker=False)
    await _row(world, ctx, "The user likes jazz")
    judge = FakeJudge({"The user likes jazz": 0.99})
    with _vector_store():
        report = await _run(world, owner, ws, ctx, judge)
    assert "lane_select" not in (report.importance_result or {})
    assert judge.prompts == []


def _now():
    from utils.datetime import utcnow

    return utcnow()


@contextmanager
def _credential(own: bool) -> Iterator[None]:
    """The MCP request's credential: the person's own (``True``) or not."""
    from mcp_server.auth import get_mcp_notice_eligible, set_mcp_notice_eligible

    before = get_mcp_notice_eligible()
    set_mcp_notice_eligible(own)
    try:
        yield
    finally:
        set_mcp_notice_eligible(before)


async def _rollback(
    world: TurnWorld, owner: str, report_id: UUID, *, own: bool = True
) -> dict[str, Any]:
    import json

    from mcp_server.tools.sleep import handle_rollback_sleep_run

    async with world.maker() as db:

        async def _get_db():
            yield db

        with (
            patch("db.base.get_db", new=_get_db),
            patch("mcp_server.tools.sleep._log_tool_usage", new=AsyncMock()),
            _vector_store(),
            _credential(own),
        ):
            response = await handle_rollback_sleep_run({"report_id": str(report_id)}, owner, None)
    return json.loads(response[0].text)


async def _report(world: TurnWorld, owner: str, report_id: UUID, *, own: bool) -> dict[str, Any]:
    import json

    from mcp_server.tools.sleep import handle_get_sleep_report

    async with world.maker() as db:

        async def _get_db():
            yield db

        with (
            patch("db.base.get_db", new=_get_db),
            patch("mcp_server.tools.sleep._log_tool_usage", new=AsyncMock()),
            _credential(own),
        ):
            response = await handle_get_sleep_report({"report_id": str(report_id)}, owner, None)
    return json.loads(response[0].text)


async def test_other_credentials_neither_see_nor_undo_the_lane_actions(world: TurnWorld) -> None:
    """An agent-bound, delegated or connector credential gets the report
    without the lane picker's actions and blob (only how many were left
    out), and its rollback is refused before anything is undone (the report
    stays rollback-able); the person's own credential sees and undoes them."""
    owner, ws, ctx = await _setup(world, rows=3)
    rows = [await _row(world, ctx, f"Withheld pick {i}") for i in range(2)]
    with _vector_store():
        report = await _run(
            world, owner, ws, ctx, FakeJudge({f"Withheld pick {i}": 0.9 for i in range(2)})
        )

    other = await _report(world, owner, report.id, own=False)
    assert other["status"] == "success", other
    assert all(a["phase"] != "lane_select" for a in other["actions"])
    assert "lane_select" not in (other["report"]["importance_result"] or {})
    assert other["withheld"]["lane_select_actions"] == 2
    assert other["withheld"]["reason"] == "own_credential_required"
    assert other["action_count"] == len(other["actions"])
    mine = await _report(world, owner, report.id, own=True)
    assert [a["action_type"] for a in mine["actions"]] == ["lane_pick", "lane_pick"]
    assert "lane_select" in mine["report"]["importance_result"] and "withheld" not in mine

    data = await _rollback(world, owner, report.id, own=False)
    assert (data["status"], data["error"]) == ("error", "permission_denied"), data
    assert data["reason"] == "own_credential_required" and data["help"]
    assert "rollback_summary" not in data
    types = await _types(world, rows)
    assert {types[m][0] for m in rows} == {"fact"}
    assert set((await _ledger(world, ctx)).values()) == {"picked"}
    async with world.maker() as db:
        stored = await db.get(SleepReport, report.id)
        assert stored is not None and stored.status == report.status

    data = await _rollback(world, owner, report.id, own=True)
    assert data["status"] == "rolled_back", data
    assert data["rollback_summary"]["lane_picks_reversed"] == 2
    types = await _types(world, rows)
    assert {types[m][0] for m in rows} == {"preference"}


async def test_another_member_with_their_own_credential_gets_report_not_found(
    world: TurnWorld,
) -> None:
    """The report is loaded for its own user only: another member of the
    workspace, with their own credential (which would show lane details),
    gets ``report_not_found`` for the report and for its rollback, and the
    picks stay."""
    owner, ws, ctx = await _setup(world, rows=3)
    mem = await _row(world, ctx, "Another member's view")
    with _vector_store():
        report = await _run(world, owner, ws, ctx, FakeJudge({"Another member's view": 0.9}))
    member = await world.user("lanemember")
    await world.member(ws, member, role="admin")

    other = await _report(world, member, report.id, own=True)
    assert (other["status"], other["error"]) == ("error", "report_not_found"), other
    assert "actions" not in other and "report" not in other
    undo = await _rollback(world, member, report.id, own=True)
    assert (undo["status"], undo["error"]) == ("error", "report_not_found"), undo
    assert (await _types(world, [mem]))[mem][0] == "fact"


async def test_lane_actions_under_a_report_without_the_blob_stay_withheld(
    world: TurnWorld,
) -> None:
    """The withholding follows the credential alone: lane actions under a
    report whose ``lane_select`` blob is gone (stripped, or a later job that
    writes no blob) are still left out for another credential."""
    owner, ws, ctx = await _setup(world, rows=3)
    rows = [await _row(world, ctx, f"Blobless pick {i}") for i in range(2)]
    with _vector_store():
        report = await _run(
            world, owner, ws, ctx, FakeJudge({f"Blobless pick {i}": 0.9 for i in range(2)})
        )
    async with world.maker() as db:
        stored = await db.get(SleepReport, report.id)
        assert stored is not None
        stored.importance_result = {
            k: v for k, v in (stored.importance_result or {}).items() if k != "lane_select"
        }
        await db.commit()

    other = await _report(world, owner, report.id, own=False)
    assert other["status"] == "success", other
    assert all(a["phase"] != "lane_select" for a in other["actions"])
    assert other["action_count"] == len(other["actions"])
    assert other["withheld"]["lane_select_actions"] == 2
    mine = await _report(world, owner, report.id, own=True)
    assert [a["action_type"] for a in mine["actions"]] == ["lane_pick", "lane_pick"]
    assert len(rows) == 2


async def test_rollback_restores_the_picks_and_withdraws_them(world: TurnWorld) -> None:
    owner, ws, ctx = await _setup(world, rows=3)
    rows = [await _row(world, ctx, f"Rolled back pick {i}") for i in range(2)]
    judge = FakeJudge({f"Rolled back pick {i}": 0.9 for i in range(2)})
    with _vector_store():
        report = await _run(world, owner, ws, ctx, judge)
    # A person retyped one of them since: that one is theirs.
    await world.execute(update(Memory).where(Memory.id == rows[1]).values(type="note", version=3))

    data = await _rollback(world, owner, report.id)

    assert data["status"] == "rolled_back", data
    summary = data["rollback_summary"]
    assert (summary["lane_picks_reversed"], summary["lane_picks_kept"]) == (1, 1)
    assert "lane_evictions_reversed" not in summary
    types = await _types(world, rows)
    assert types[rows[0]] == ("preference", 3) and types[rows[1]] == ("note", 3)
    ledger = await _ledger(world, ctx)
    assert ledger[rows[0]] == "withdrawn" and ledger[rows[1]] == "picked"
    # A withdrawn row is not picked again while its text is the same.
    with _vector_store():
        again = await _run(world, owner, ws, ctx, judge)
    assert [a.memory_id for a in await _actions(world, again.id)] == []
    assert (await _ledger(world, ctx))[rows[0]] == "withdrawn"


@contextmanager
def _statements(db: AsyncSession) -> Iterator[list[str]]:
    """Every SQL statement ``db`` sends while the block runs."""
    from sqlalchemy import event

    sent: list[str] = []

    def _record(_conn, _cursor, statement, *_args) -> None:
        sent.append(" ".join(statement.split()))

    sync_engine = db.bind.sync_engine  # type: ignore[union-attr]
    event.listen(sync_engine, "before_cursor_execute", _record)
    try:
        yield sent
    finally:
        event.remove(sync_engine, "before_cursor_execute", _record)


def _first(sent: list[str], table: str, lock: str) -> int:
    """The index of the first statement that locks rows of ``table``."""
    for index, statement in enumerate(sent):
        if f"FROM {table}" in statement and lock in statement:
            return index
    raise AssertionError(f"no {lock} on {table}: {sent}")


async def test_the_undo_of_a_pick_locks_the_memory_row_before_the_ledger_row(
    world: TurnWorld,
) -> None:
    """The lane phase writes a pick's memory row, then its ledger row; the
    undo used to lock the ledger row first, so a rollback racing a run's
    eviction of that pick could deadlock. Memory row first, then the ledger
    row, in the undo of a pick and in a withdrawal alike."""
    import json

    from mcp_server.tools.sleep import handle_rollback_sleep_run
    from services import lane_picks

    owner, ws, ctx = await _setup(world, rows=3)
    mem = await _row(world, ctx, "Lock order pick")
    with _vector_store():
        report = await _run(world, owner, ws, ctx, FakeJudge({"Lock order pick": 0.9}))
    async with world.maker() as db:

        async def _get_db():
            yield db

        with (
            patch("db.base.get_db", new=_get_db),
            patch("mcp_server.tools.sleep._log_tool_usage", new=AsyncMock()),
            _vector_store(),
            _credential(True),
            _statements(db) as sent,
        ):
            response = await handle_rollback_sleep_run({"report_id": str(report.id)}, owner, None)
    data = json.loads(response[0].text)
    assert data["rollback_summary"]["lane_picks_reversed"] == 1, data
    memory_lock = _first(sent, "memories", "FOR NO KEY UPDATE")
    ledger_lock = _first(sent, "sleep_lane_decisions", "FOR UPDATE")
    assert memory_lock < ledger_lock, sent
    assert (await _types(world, [mem]))[mem][0] == "preference"

    # A withdrawal: the memory rows, then the ledger rows.
    other = await _row(world, ctx, "Lock order withdrawal")
    with _vector_store():
        await _run(world, owner, ws, ctx, FakeJudge({"Lock order withdrawal": 0.9}))
    async with world.maker() as db:
        with _statements(db) as sent:
            result = await lane_picks.withdraw(db, ctx, cause=lane_picks.CAUSE_NOT_PRIVATE)
        await db.rollback()
    assert result.reverted == 1
    memory_lock = _first(sent, "memories JOIN sleep_lane_decisions", "FOR NO KEY UPDATE")
    ledger_lock = _first(sent, "sleep_lane_decisions JOIN memories", "FOR UPDATE")
    assert memory_lock < ledger_lock, sent
    assert "OF memories" in sent[memory_lock] and "OF sleep_lane_decisions" in sent[ledger_lock]
    assert other


async def test_rollback_leaves_every_eviction_in_place(world: TurnWorld) -> None:
    """An eviction is never undone, room or not: the row keeps its old type
    and the ledger stays as the later passes left it, reported under
    ``lane_evictions_kept``. Re-picking it would need the ledger row as it is
    now (a judgement since may say the text is no user fact) and every gate
    of a pick checked again; the next pass may pick it on its own."""
    owner, ws, ctx = await _setup(world, rows=1)
    picked = await _row(world, ctx, "Evicted pick")
    with _vector_store():
        first = await _run(world, owner, ws, ctx, FakeJudge({"Evicted pick": 0.9}))
    person = await _row(world, ctx, "A fact a person typed", type="fact")
    with _vector_store():
        report = await _run(world, owner, ws, ctx, FakeJudge({}))
    (evict,) = await _actions(world, report.id)
    assert (evict.action_type, evict.details["cause"]) == ("lane_evict", "over_cap")
    # Room again (the person retyped their row): still nothing is put back.
    await world.execute(update(Memory).where(Memory.id == person).values(type="note"))
    # A judgement since says the row states no user fact; the embedding
    # sweep re-embedded the evicted row.
    await world.execute(
        update(SleepLaneDecision).where(SleepLaneDecision.memory_id == picked).values(p=0.05)
    )
    await world.execute(
        update(Memory).where(Memory.id == picked).values(embedding_status="success")
    )

    data = await _rollback(world, owner, report.id)

    assert data["status"] == "rolled_back", data
    summary = data["rollback_summary"]
    assert summary["lane_evictions_kept"] == 1 and "lane_evictions_reversed" not in summary
    assert (await _types(world, [picked]))[picked] == ("preference", 3)
    assert (await _ledger(world, ctx))[picked] == "judged"
    # The run that picked it no longer holds the pick: nothing to undo there.
    data = await _rollback(world, owner, first.id)
    assert data["rollback_summary"]["lane_picks_kept"] == 1
    assert (await _types(world, [picked]))[picked] == ("preference", 3)


# ------------------------------------------------------------- REST routes


async def _http(world: TurnWorld, user_id: str, method: str, path: str, **kw: Any):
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

    principal = {
        "user_id": user_id,
        "sub": user_id,
        "email": f"{user_id}@x.example",
        "role": "user",
    }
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


async def test_the_ledger_lists_the_callers_rows_and_the_revert_takes_them_back(
    world: TurnWorld,
) -> None:
    owner, ws, ctx = await _setup(world, rows=5)
    rows = [await _row(world, ctx, f"Listed pick {i}") for i in range(3)]
    low = await _row(world, ctx, "Listed no")
    judge = FakeJudge({f"Listed pick {i}": 0.9 + i / 100 for i in range(3)})
    with _vector_store():
        report = await _run(world, owner, ws, ctx, judge)
    # One pick became a relayed yes (as the question job will record it).
    await world.execute(
        update(SleepLaneDecision)
        .where(SleepLaneDecision.memory_id == rows[2])
        .values(state="confirmed", answer="yes", answered_via="mcp")
    )
    # Another author's pick in the same context (a ledger row the owner's
    # calls must neither list nor take back).
    member = await world.user("lanesel-member")
    await world.member(ws, member)
    theirs = await _row(world, ctx, "Another author's pick", user_id=member, type="fact")
    async with world.maker() as db:
        db.add(
            SleepLaneDecision(
                memory_id=theirs,
                workspace_id=ws,
                context_id=ctx,
                text_digest="d",
                p=0.9,
                reason="preference",
                judged_at=_now(),
                state="picked",
                prior_type="preference",
            )
        )
        await db.commit()

    base = f"/api/v1/contexts/{ctx}/lane-decisions"
    r = await _http(world, owner, "GET", base, params={"limit": 2})
    assert r.status_code == 200, r.text
    page = r.json()
    assert len(page["decisions"]) == 2 and page["next_cursor"]
    r2 = await _http(world, owner, "GET", base, params={"cursor": page["next_cursor"]})
    listed = page["decisions"] + r2.json()["decisions"]
    assert {d["memory_id"] for d in listed} == {str(m) for m in [*rows, low]}
    assert all("summary" not in d and "content" not in d for d in listed)
    picked = (await _http(world, owner, "GET", base, params={"state": "picked"})).json()
    assert {d["memory_id"] for d in picked["decisions"]} == {str(rows[0]), str(rows[1])}
    assert all(d["prior_type"] == "preference" for d in picked["decisions"])
    by_report = await _http(world, owner, "GET", base, params={"report_id": str(report.id)})
    assert len(by_report.json()["decisions"]) == 4

    # Another member of the workspace sees none of the owner's rows.
    other = await _http(world, member, "GET", base)
    assert other.status_code in (403, 404) or other.json()["decisions"] == []

    with _vector_store() as store:
        r = await _http(world, owner, "POST", f"{base}/revert", json={})
    assert r.status_code == 200, r.text
    assert r.json() == {"reverted": 2, "kept": 1}
    assert {c.kwargs["payload_updates"]["type"] for c in store.await_args_list} == {"preference"}
    types = await _types(world, rows)
    assert [types[m][0] for m in rows] == ["preference", "preference", "fact"]
    # The revert is the person's own change, not a Sleep event.
    async with world.maker() as db:
        rev = (
            await db.execute(
                select(MemoryRevision)
                .where(MemoryRevision.memory_id == rows[0])
                .order_by(MemoryRevision.version.desc())
                .limit(1)
            )
        ).scalar_one()
    assert (rev.writer, rev.actor_user_id, rev.prior) == (
        "api",
        owner,
        {"type": "fact", "lane_revert": True},
    )
    with _vector_store():
        r = await _http(world, owner, "POST", f"{base}/revert", json={"include_relayed": True})
    assert r.json() == {"reverted": 1, "kept": 0}
    ledger = await _ledger(world, ctx)
    assert ledger.pop(theirs) == "picked"
    assert set(ledger.values()) == {"withdrawn", "judged"}
    assert (await _types(world, [theirs]))[theirs] == ("fact", 1)


@pytest.mark.parametrize("method", ["GET", "POST"])
async def test_the_routes_need_the_persons_own_credential(world: TurnWorld, method) -> None:
    owner, _ws, ctx = await _setup(world)
    path = f"/api/v1/contexts/{ctx}/lane-decisions" + ("/revert" if method == "POST" else "")
    with patch("services.sleep_jobs_policy.own_credential", return_value=False):
        r = await _http(world, owner, method, path, **({"json": {}} if method == "POST" else {}))
    from services.sleep_jobs_policy import OWN_CREDENTIAL_MESSAGE

    assert r.status_code == 403, r.text
    assert r.json()["message"] == OWN_CREDENTIAL_MESSAGE


async def _http_key(world: TurnWorld, key: str, method: str, path: str, **kw: Any):
    """A request authenticated by a real API key (the key branch of the
    dependency verifies it and sets the agent scope / delegation flags)."""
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
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url="http://t"
        ) as client:
            return await client.request(
                method, path, headers={"Authorization": f"Bearer {key}"}, **kw
            )
    finally:
        app.dependency_overrides.clear()


@pytest.mark.parametrize("method", ["GET", "POST"])
async def test_an_agent_bound_or_delegated_key_is_refused(world: TurnWorld, method) -> None:
    """Real keys: the owner's own workspace key reads and reverts; the
    owner's key bound to an agent (bound to the context, where it may read
    and write, so the binding does not decide) gets the own-credential
    403; a key someone else issued for the owner is refused (it never
    reaches the holder's private context). A refused call reverts nothing."""
    from auth.api_keys import APIKeyManager
    from models.agent import BINDING_WRITE_POLICY_DIRECT, Agent, AgentContextBinding
    from services.sleep_jobs_policy import OWN_CREDENTIAL_MESSAGE

    owner, ws, ctx = await _setup(world)
    mem = await _row(world, ctx, "Key-gated pick")
    with _vector_store():
        await _run(world, owner, ws, ctx, FakeJudge({"Key-gated pick": 0.95}))
    assert (await _types(world, [mem]))[mem][0] == "fact"
    issuer = await world.user("lanesel-issuer")
    await world.member(ws, issuer, role="admin")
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
                write_policy=BINDING_WRITE_POLICY_DIRECT,
            )
        )
        manager = APIKeyManager(db)
        own, _ = await manager.create_key(name="own", user_id=owner, workspace_id=ws)
        bound, _ = await manager.create_key(
            name="bound", user_id=owner, workspace_id=ws, agent_id=agent.id
        )
        delegated, _ = await manager.create_key(
            name="delegated", user_id=owner, workspace_id=ws, issued_by_user_id=issuer
        )
        await db.commit()

    path = f"/api/v1/contexts/{ctx}/lane-decisions" + ("/revert" if method == "POST" else "")
    kw: dict[str, Any] = {"json": {}} if method == "POST" else {}
    refused = await _http_key(world, bound, method, path, **kw)
    assert refused.status_code == 403, refused.text
    assert refused.json()["message"] == OWN_CREDENTIAL_MESSAGE
    other = await _http_key(world, delegated, method, path, **kw)
    assert other.status_code in (403, 404), other.text
    assert (await _types(world, [mem]))[mem][0] == "fact"

    with _vector_store():
        allowed = await _http_key(world, own, method, path, **kw)
    assert allowed.status_code == 200, allowed.text
    if method == "GET":
        assert [d["memory_id"] for d in allowed.json()["decisions"]] == [str(mem)]
    else:
        assert allowed.json() == {"reverted": 1, "kept": 0}


async def test_list_revisions_shows_the_sleep_writer(world: TurnWorld) -> None:
    import json

    from auth.agent_scope import AgentScope, set_agent_scope
    from mcp_server.tools.revisions import handle_list_revisions
    from models.agent import Agent, AgentContextBinding
    from services.memory_service import MemoryService

    owner, ws, ctx = await _setup(world)
    mem = await _row(world, ctx, "Revision log pick")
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
        # Both types allowed: the binding answers the same, so Sleep may pick.
        db.add(
            AgentContextBinding(
                id=uuid4(),
                agent_id=agent.id,
                context_id=ctx,
                created_by=owner,
                allowed_memory_types=["preference", "fact"],
            )
        )
        await db.commit()
        agent_id = agent.id
    with _vector_store():
        await _run(world, owner, ws, ctx, FakeJudge({"Revision log pick": 0.9}))

    async with world.maker() as db:
        page = await MemoryService(db).list_revisions(mem, user_id=owner, context_id=ctx)
    latest = page.revisions[0]
    assert (latest.version, latest.writer, latest.changed_fields, latest.by_you) == (
        2,
        "sleep",
        ["type"],
        False,
    )

    async with world.maker() as db:

        async def _get_db():
            yield db

        set_agent_scope(AgentScope(agent_id=agent_id, enforcement_mode="enforce", workspace_id=ws))
        try:
            with (
                patch("db.base.get_db", new=_get_db),
                patch("mcp_server.tools.revisions._log_tool_usage", new=AsyncMock()),
            ):
                response = await handle_list_revisions(
                    {"memory_id": str(mem), "context_id": str(ctx)}, owner, ws
                )
        finally:
            set_agent_scope(None)
    data = json.loads(response[0].text)
    assert data["revisions"][0]["writer"] == "sleep", data
    # Both historical types are readable for this agent: the event names the field.
    assert data["revisions"][0]["changed_fields"] == ["type"]
    assert "agent_id" not in data["revisions"][0]


async def test_get_context_info_counts_the_picks_and_names_the_job_state(
    world: TurnWorld,
) -> None:
    from mcp_server.auth import set_mcp_notice_eligible
    from mcp_server.tools.context import _sleep_jobs_fields, _user_facts_lane_stats
    from models.auth import Context
    from models.config import ContextSearchConfig

    owner, ws, ctx = await _setup(world)
    mem = await _row(world, ctx, "Counted pick")
    with _vector_store():
        await _run(world, owner, ws, ctx, FakeJudge({"Counted pick": 0.9}))
    async with world.maker() as db:
        context = await db.get(Context, ctx)
        config = await db.scalar(
            select(ContextSearchConfig).where(ContextSearchConfig.context_id == ctx)
        )
        set_mcp_notice_eligible(True)
        try:
            stats = await _user_facts_lane_stats(db, owner, context, config)
        finally:
            set_mcp_notice_eligible(False)
        jobs = await _sleep_jobs_fields(db, context, config)
    # No cap is set: the picker being on is what lists the lane's size.
    assert stats is not None
    assert (stats["rows"], stats["fact_rows"], stats["max_rows"], stats["picked"]) == (1, 1, 2, 1)
    assert "confirmed" not in stats and "max_chars" not in stats
    assert jobs == {"sleep_jobs": {"sleep_lane_picker": "on"}}
    assert mem


@pytest.mark.parametrize("credential", ["own", "delegated", "connector", "agent"])
async def test_get_context_info_counts_the_picks_for_the_persons_own_credential_only(
    world: TurnWorld, credential: str
) -> None:
    """``picked`` / ``confirmed`` come from the picker's ledger: the person's
    own credential only. A delegated or connector key still sees the lane's
    size; an agent-bound key sees no lane stats at all."""
    from auth.agent_scope import AgentScope, set_agent_scope
    from auth.credential_delegation import set_credential_connector, set_credential_delegated
    from mcp_server.auth import set_mcp_notice_eligible
    from mcp_server.tools.context import _user_facts_lane_stats
    from models.auth import Context
    from models.config import ContextSearchConfig

    owner, ws, ctx = await _setup(world)
    await _row(world, ctx, "Counted for whom")
    with _vector_store():
        await _run(world, owner, ws, ctx, FakeJudge({"Counted for whom": 0.9}))
    # As the MCP auth seam sets them for each credential.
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
    finally:
        set_mcp_notice_eligible(False)
        set_credential_delegated(False)
        set_credential_connector(False)
        set_agent_scope(None)
    if credential == "agent":
        assert stats is None
        return
    assert stats is not None
    assert (stats["rows"], stats["fact_rows"]) == (1, 1)
    if credential == "own":
        assert stats["picked"] == 1
    else:
        assert "picked" not in stats and "confirmed" not in stats


async def test_a_pick_is_not_a_change_and_carries_no_admins_session(world: TurnWorld) -> None:
    """An admin-triggered run inherits the request's correlation: the pick's
    revision still names no agent and no session, and neither changes_since
    nor changes_since(by_me=true) lists it."""
    from datetime import timedelta

    from api.correlation import CorrelationContext, set_correlation
    from services.memory_listing import changes_in_session, changes_since
    from services.write_provenance import SessionPrincipal

    owner, ws, ctx = await _setup(world)
    mem = await _row(world, ctx, "A pick outside the change log")
    since = _now() - timedelta(minutes=1)
    # The row's own creation is in the window; the pick must add nothing.
    set_correlation(CorrelationContext(trace_id="t", span_id="s", session_id="admin-session"))
    try:
        with _vector_store():
            await _run(world, owner, ws, ctx, FakeJudge({"A pick outside the change log": 0.9}))
    finally:
        set_correlation(None)
    assert (await _types(world, [mem]))[mem] == ("fact", 2)
    async with world.maker() as db:
        rev = (
            await db.execute(
                select(MemoryRevision).where(
                    MemoryRevision.memory_id == mem, MemoryRevision.writer == "sleep"
                )
            )
        ).scalar_one()
        assert rev.session_id is None and rev.agent_id is None
        page = await changes_since(db, context_id=ctx, owner_user_id=None, since=since, until=None)
        assert [(c.memory_id, c.kind) for c in page.changes] == [(mem, "created")]
        mine = await changes_in_session(
            db,
            context_id=ctx,
            session_id=None,
            principal=SessionPrincipal(actor_user_id=owner, agent_id=None),
            owner_user_id=None,
            since=since,
            until=None,
        )
        assert all(c.kind != "updated" for c in mine.changes)
        sleeps = await changes_in_session(
            db,
            context_id=ctx,
            session_id="admin-session",
            principal=None,
            owner_user_id=None,
            since=since,
            until=None,
        )
        assert sleeps.changes == []


# ------------------------------------------------- binding writers (#3245)


async def _agent(world: TurnWorld, ws: UUID, owner: str) -> UUID:
    from models.agent import Agent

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
        await db.commit()
        return agent.id


async def _bind(
    world: TurnWorld, agent_id: UUID, ctx: UUID, owner: str, types: list[str] | None
) -> UUID:
    """``AgentBindingService.create_binding`` (what the REST route and the
    MCP tool call), committed."""
    from models.agent import Agent
    from services.agent_binding_service import AgentBindingService

    async with world.maker() as db:
        agent = await db.get(Agent, agent_id)
        assert agent is not None
        binding = await AgentBindingService(db).create_binding(
            agent=agent, context_id=ctx, created_by=owner, allowed_memory_types=types
        )
        await db.commit()
        return binding.id


async def _rebind(world: TurnWorld, binding_id: UUID, types: list[str] | None) -> None:
    from models.agent import AgentContextBinding
    from services.agent_binding_service import AgentBindingService

    async with world.maker() as db:
        binding = await db.get(AgentContextBinding, binding_id)
        assert binding is not None
        await AgentBindingService(db).update_binding(binding, {"allowed_memory_types": types})
        await db.commit()


async def test_a_binding_created_with_a_crossing_filter_takes_the_pick_back(
    world: TurnWorld,
) -> None:
    """A binding whose type filter answers differently for a pick's old type
    and for ``fact`` takes the pick back in its own transaction (it used to
    wait for the next Sleep pass, or for good when no pass came); a filter
    that answers the same for both leaves the pick."""
    owner, ws, ctx = await _setup(world)
    picked = await _row(world, ctx, "Picked before the create")
    with _vector_store():
        await _run(world, owner, ws, ctx, FakeJudge({"Picked before the create": 0.9}))
    assert (await _types(world, [picked]))[picked] == ("fact", 2)

    await _bind(world, await _agent(world, ws, owner), ctx, owner, ["preference", "fact"])
    assert (await _types(world, [picked]))[picked] == ("fact", 2)
    assert (await _ledger(world, ctx))[picked] == "picked"

    await _bind(world, await _agent(world, ws, owner), ctx, owner, ["preference"])
    assert (await _types(world, [picked]))[picked] == ("preference", 3)
    assert (await _ledger(world, ctx))[picked] == "withdrawn"


async def test_a_binding_updated_to_a_crossing_filter_takes_the_pick_back(
    world: TurnWorld,
) -> None:
    owner, ws, ctx = await _setup(world)
    picked = await _row(world, ctx, "Picked before the update")
    with _vector_store():
        await _run(world, owner, ws, ctx, FakeJudge({"Picked before the update": 0.9}))
    binding = await _bind(world, await _agent(world, ws, owner), ctx, owner, None)
    assert (await _ledger(world, ctx))[picked] == "picked"

    # ``fact`` allowed, ``preference`` not: the pick made the row readable.
    await _rebind(world, binding, ["fact", "decision"])
    assert (await _types(world, [picked]))[picked] == ("preference", 3)
    assert (await _ledger(world, ctx))[picked] == "withdrawn"
    async with world.maker() as db:
        status = await db.scalar(select(Memory.embedding_status).where(Memory.id == picked))
    assert status == "pending"  # re-queued: the upsert rewrites the payload


async def test_a_binding_committed_while_the_judge_ran_blocks_the_pick(
    world: TurnWorld,
) -> None:
    """The filters a run uses were read at preflight; one committed during
    the judge calls is read again under the pick lock and the pick that
    would cross it is not written (``binding_type_filter``)."""
    owner, ws, ctx = await _setup(world)
    mem = await _row(world, ctx, "Judged during the binding")
    agent_id = await _agent(world, ws, owner)

    class _BindingJudge(FakeJudge):
        async def complete_json(self, **kw: Any) -> LLMResponse:
            await _bind(world, agent_id, ctx, owner, ["preference"])
            return await super().complete_json(**kw)

    with _vector_store():
        report = await _run(
            world, owner, ws, ctx, _BindingJudge({"Judged during the binding": 0.95})
        )
    assert await _actions(world, report.id) == []
    assert (await _types(world, [mem]))[mem] == ("preference", 1)
    assert (await _ledger(world, ctx))[mem] == "judged"
    assert _blob(report)["details"]["no_action_reasons"] == {"binding_type_filter": 1}


async def test_a_binding_behind_a_picking_run_answers_busy(world: TurnWorld, monkeypatch) -> None:
    """A run that picked holds the pick lock until its commit: a binding
    whose filter would take its picks back waits at most
    ``LANE_LOCK_TIMEOUT`` and answers ``LockBusyError`` (409 with
    ``Retry-After``); nothing is written."""
    from models.agent import AgentContextBinding
    from services import lane_picks
    from utils.exceptions import LockBusyError

    monkeypatch.setattr(lane_picks, "LANE_LOCK_TIMEOUT", "200ms")
    owner, ws, ctx = await _setup(world)
    mem = await _row(world, ctx, "Picked and bound")
    agent_id = await _agent(world, ws, owner)
    with _vector_store():
        async with _open_run(world, owner, ws, ctx, FakeJudge({"Picked and bound": 0.95})) as run:
            started = time.monotonic()
            with pytest.raises(LockBusyError):
                await _bind(world, agent_id, ctx, owner, ["preference"])
            assert time.monotonic() - started < 3
            await run.commit()
    assert (await _types(world, [mem]))[mem][0] == "fact"
    async with world.maker() as db:
        bindings = await db.scalar(
            select(func.count())
            .select_from(AgentContextBinding)
            .where(AgentContextBinding.context_id == ctx)
        )
    assert bindings == 0


async def test_a_binding_write_with_the_switch_off_reads_the_ledger_once(
    world: TurnWorld, monkeypatch
) -> None:
    """Deployment switch off, no pick: a binding with a type filter adds one
    indexed read of the ledger and no lock; one without a filter adds
    nothing."""
    from config.settings import get_settings
    from models.agent import Agent
    from services.agent_binding_service import AgentBindingService

    monkeypatch.setattr(get_settings(), "sleep_experimental_jobs_enabled", False)
    owner, ws, ctx = await _setup(world)
    for types, expected in ((["preference"], 1), (None, 0)):
        agent_id = await _agent(world, ws, owner)
        async with world.maker() as db:
            agent = await db.get(Agent, agent_id)
            assert agent is not None
            with _statements(db) as sent:
                await AgentBindingService(db).create_binding(
                    agent=agent, context_id=ctx, created_by=owner, allowed_memory_types=types
                )
            await db.rollback()
        lane = [s for s in sent if "sleep_lane_decisions" in s or "advisory" in s]
        assert len(lane) == expected, sent
        assert all("FOR UPDATE" not in s and "lock_timeout" not in s for s in lane)


async def test_a_retype_undone_while_the_judge_ran_is_not_recorded_as_a_no(
    world: TurnWorld,
) -> None:
    """The pass read a pick the person had retyped to note (plan:
    ``declined``); while its judge calls ran, the row became ``fact`` again
    (the ledger still ``picked``). The pass's ``declined`` mark is guarded
    on the memory's type as it is then: no ``declined`` is written over a
    row typed ``fact``; the next pass reads it as it is then."""
    owner, ws, ctx = await _setup(world)
    picked = await _row(world, ctx, "Picked then retyped")
    with _vector_store():
        await _run(world, owner, ws, ctx, FakeJudge({"Picked then retyped": 0.9}))
    assert (await _ledger(world, ctx))[picked] == "picked"
    await world.execute(update(Memory).where(Memory.id == picked).values(type="note", version=3))
    await _row(world, ctx, "Judged while the rollback lands")

    class _RollbackJudge(FakeJudge):
        async def complete_json(self, **kw: Any) -> LLMResponse:
            await world.execute(
                update(Memory).where(Memory.id == picked).values(type="fact", version=4)
            )
            return await super().complete_json(**kw)

    with _vector_store():
        report = await _run(world, owner, ws, ctx, _RollbackJudge({}))
    assert (await _types(world, [picked]))[picked] == ("fact", 4)
    assert (await _ledger(world, ctx))[picked] == "picked"
    assert _blob(report)["details"]["declined_seen"] == 1  # planned, not written


async def test_a_pass_locks_its_write_set_before_any_ledger_row(world: TurnWorld) -> None:
    """The write block locks the memory rows it may write (its evictions and
    planned picks) in id order before it writes a ledger row: it used to
    upsert a candidate's ledger row and only then lock its memory row with
    the pick, the other way round from every other lane writer."""
    owner, ws, ctx = await _setup(world, rows=3)
    rows = [await _row(world, ctx, f"Write set {i}") for i in range(2)]
    async with world.maker() as db:
        llm = MagicMock()
        llm.complete_json = FakeJudge({f"Write set {i}": 0.9 for i in range(2)}).complete_json
        with (
            patch("services.sleep.orchestrator.LLMService", return_value=llm),
            _vector_store(),
            _statements(db) as sent,
        ):
            await SleepOrchestrator(db).run(
                owner,
                str(ws),
                str(ctx),
                config=_config(),
                only_phases=frozenset({"lane_select"}),
            )
        await db.commit()
    assert {t for t, _v in (await _types(world, rows)).values()} == {"fact"}
    prelock = next(
        i
        for i, s in enumerate(sent)
        if s.startswith("SELECT memories.id FROM memories WHERE memories.id IN")
        and "ORDER BY memories.id FOR NO KEY UPDATE" in s
    )
    first_ledger = next(i for i, s in enumerate(sent) if "INTO sleep_lane_decisions" in s)
    first_pick = next(i for i, s in enumerate(sent) if s.startswith("UPDATE memories"))
    assert prelock < first_ledger < first_pick, sent


async def test_a_rollback_locks_the_lane_rows_in_id_order_before_undoing(
    world: TurnWorld,
) -> None:
    """``rollback_sleep_run`` locks the memory rows of the run's lane actions
    in id order, in one statement, before the first undo: undone one by one
    in reverse action order they used to be locked in an order a pass
    writing them in plan order could cross."""
    import json

    from mcp_server.tools.sleep import handle_rollback_sleep_run

    owner, ws, ctx = await _setup(world, rows=3)
    rows = [await _row(world, ctx, f"Undo order {i}") for i in range(2)]
    with _vector_store():
        report = await _run(
            world, owner, ws, ctx, FakeJudge({f"Undo order {i}": 0.9 for i in range(2)})
        )
    async with world.maker() as db:

        async def _get_db():
            yield db

        with (
            patch("db.base.get_db", new=_get_db),
            patch("mcp_server.tools.sleep._log_tool_usage", new=AsyncMock()),
            _vector_store(),
            _credential(True),
            _statements(db) as sent,
        ):
            response = await handle_rollback_sleep_run({"report_id": str(report.id)}, owner, None)
    data = json.loads(response[0].text)
    assert data["rollback_summary"]["lane_picks_reversed"] == 2, data
    prelock = _first(sent, "memories", "FOR NO KEY UPDATE")
    assert "memories.id IN" in sent[prelock] and "ORDER BY memories.id" in sent[prelock]
    first_ledger = next(i for i, s in enumerate(sent) if "sleep_lane_decisions" in s)
    assert prelock < first_ledger, sent
    assert {t for t, _v in (await _types(world, rows)).values()} == {"preference"}


async def _person_retypes(world: TurnWorld, memory_id: UUID, owner: str, *types: str) -> None:
    """The person's own edits of the row's type, one revision each (writer
    ``api``), as ``update_memory`` records them."""
    async with world.maker() as db:
        for new_type in types:
            memory = await db.get(Memory, memory_id)
            assert memory is not None
            prior = memory.type
            memory.type = new_type
            memory.version += 1
            db.add(
                MemoryRevision(
                    memory_id=memory_id,
                    context_id=memory.context_id,
                    version=memory.version,
                    kind="updated",
                    writer="api",
                    actor_user_id=owner,
                    prior={"type": prior},
                    at=_now(),
                )
            )
            await db.flush()
        await db.commit()


async def _ledger_answer(world: TurnWorld, memory_id: UUID) -> tuple[str, str | None]:
    async with world.maker() as db:
        row = (
            await db.execute(
                select(SleepLaneDecision.state, SleepLaneDecision.answered_via).where(
                    SleepLaneDecision.memory_id == memory_id
                )
            )
        ).one()
        return row[0], row[1]


async def test_a_fact_the_person_typed_again_is_not_evicted_over_the_cap(
    world: TurnWorld,
) -> None:
    """Sleep picked the row; before the next pass the person retyped it to
    note and then typed ``fact`` themself. Over the cap the pass records it
    as theirs (``confirmed`` via ``edit``) and evicts nothing: it used to
    read a ``picked`` row still ``fact`` and put Sleep's old type back over
    the person's ``fact``."""
    owner, ws, ctx = await _setup(world, rows=1)
    mem = await _row(world, ctx, "Typed fact again")
    with _vector_store():
        await _run(world, owner, ws, ctx, FakeJudge({"Typed fact again": 0.9}))
    await _person_retypes(world, mem, owner, "note", "fact")
    await _row(world, ctx, "A fact a person typed first", type="fact")

    with _vector_store():
        report = await _run(world, owner, ws, ctx, FakeJudge({}))
    assert await _actions(world, report.id) == []
    assert (await _types(world, [mem]))[mem] == ("fact", 4)
    assert await _ledger_answer(world, mem) == ("confirmed", "edit")


async def test_a_withdrawal_and_a_rollback_keep_a_fact_the_person_typed_again(
    world: TurnWorld,
) -> None:
    """The same row reached by a run's rollback and by a withdrawal (the
    context leaving private) before any pass saw it: both leave the
    person's ``fact``; the withdrawal records it as theirs."""
    from services import lane_picks

    owner, ws, ctx = await _setup(world, rows=3)
    mem = await _row(world, ctx, "Typed fact before the rollback")
    with _vector_store():
        report = await _run(
            world, owner, ws, ctx, FakeJudge({"Typed fact before the rollback": 0.9})
        )
    await _person_retypes(world, mem, owner, "note", "fact")

    data = await _rollback(world, owner, report.id)
    assert data["rollback_summary"]["lane_picks_kept"] == 1, data
    assert (await _types(world, [mem]))[mem] == ("fact", 4)
    assert (await _ledger(world, ctx))[mem] == "picked"

    async with world.maker() as db:
        result = await lane_picks.withdraw(db, ctx, cause=lane_picks.CAUSE_NOT_PRIVATE)
        await db.commit()
    assert (result.reverted, result.confirmed) == (0, 1)
    assert (await _types(world, [mem]))[mem] == ("fact", 4)
    assert await _ledger_answer(world, mem) == ("confirmed", "edit")


async def test_a_merge_and_an_erasure_keep_a_fact_the_person_typed_again(
    world: TurnWorld,
) -> None:
    """A context merge copies Sleep's pick with its old type, and account
    erasure puts it back, but neither touches a ``fact`` the person typed
    themself after retyping the pick away."""
    from services import lane_picks

    owner, ws, ctx = await _setup(world, rows=3)
    sleeps = await _row(world, ctx, "Still Sleep's pick")
    persons = await _row(world, ctx, "The person's own fact")
    with _vector_store():
        await _run(
            world,
            owner,
            ws,
            ctx,
            FakeJudge({"Still Sleep's pick": 0.9, "The person's own fact": 0.9}),
        )
    await _person_retypes(world, persons, owner, "note", "fact")

    async with world.maker() as db:
        assert await lane_picks.managed_prior_types(db, ctx) == {sleeps: "preference"}
        counts = await lane_picks.erase_subject(db, owner, actor_user_id="erased-pseudonym")
        await db.commit()
    assert counts["lane_picks_reverted"] == 1
    types = await _types(world, [sleeps, persons])
    assert types[sleeps][0] == "preference" and types[persons] == ("fact", 4)


async def test_an_erasure_in_its_real_order_keeps_a_fact_the_person_typed_again(
    world: TurnWorld,
) -> None:
    """Round 7 P3: account erasure runs ``erase_subject_details`` first, which
    adds ``{"scrubbed": ["details"]}`` to every ``updated`` revision of the
    subject's memories, Sleep's retypes included. ``erase_subject`` still
    recognises Sleep's pick: it puts Sleep's pick back and leaves the
    ``fact`` the person typed themself after retyping the pick away."""
    from services import lane_picks
    from services.erasure_details import erase_subject_details
    from services.memory_versions import PRIOR_SCRUBBED_KEY, lane_retype_revision

    owner, ws, ctx = await _setup(world, rows=3)
    sleeps = await _row(world, ctx, "Sleep's pick before the erasure")
    persons = await _row(world, ctx, "The person's fact before the erasure")
    with _vector_store():
        await _run(
            world,
            owner,
            ws,
            ctx,
            FakeJudge(
                {
                    "Sleep's pick before the erasure": 0.9,
                    "The person's fact before the erasure": 0.9,
                }
            ),
        )
    await _person_retypes(world, persons, owner, "note", "fact")

    async with world.maker() as db:
        await erase_subject_details(db, owner, actor="erased-pseudonym", erased_actors=[])
        scrubbed = (
            await db.execute(
                select(func.count())
                .select_from(MemoryRevision)
                .where(
                    MemoryRevision.memory_id == persons,
                    MemoryRevision.writer == "sleep",
                    MemoryRevision.prior.has_key(PRIOR_SCRUBBED_KEY),
                )
            )
        ).scalar_one()
        assert scrubbed == 1
        # The SQL twin (``rollback_session``'s) reads it as a lane retype too.
        lane_retypes = (
            await db.execute(
                select(func.count())
                .select_from(MemoryRevision)
                .where(MemoryRevision.memory_id == persons, lane_retype_revision())
            )
        ).scalar_one()
        assert lane_retypes == 1
        counts = await lane_picks.erase_subject(db, owner, actor_user_id="erased-pseudonym")
        await db.commit()
    assert counts["lane_picks_reverted"] == 1, counts
    types = await _types(world, [sleeps, persons])
    assert types[sleeps][0] == "preference" and types[persons] == ("fact", 4)


@pytest.mark.parametrize("why", ["pinned", "superseded"])
async def test_a_stored_judgement_no_longer_pickable_takes_no_slot(
    world: TurnWorld, why: str
) -> None:
    """Cap 2 with one row a person typed ``fact``: a stored judgement S (p
    0.95) whose row became pinned or superseded since is not offered to the
    plan (its guarded write would refuse it every pass), so the fresh
    candidate C (p 0.9) takes the free slot. S used to be planned first and
    C counted ``deferred``, pass after pass."""
    owner, ws, ctx = await _setup(world, rows=2)
    await _row(world, ctx, "The user is a person-typed fact", type="fact")
    stored = await _row(world, ctx, "Stored judgement row")
    fresh = await _row(world, ctx, "Fresh candidate row")
    async with world.maker() as db:
        memory = await db.get(Memory, stored)
        assert memory is not None
        db.add(
            SleepLaneDecision(
                memory_id=stored,
                workspace_id=ws,
                context_id=ctx,
                text_digest=memory.embedded_text_digest,
                p=0.95,
                reason="preference",
                judged_at=_now(),
                state="judged",
            )
        )
        if why == "pinned":
            memory.delivery_mode = "always"
        else:
            newer = await _row(world, ctx, "The newer row", type="note")
            db.add(
                NeuralMemoryEdge(
                    workspace_id=ws,
                    context_id=ctx,
                    user_id=owner,
                    src_id=newer,
                    dst_id=stored,
                    edge_type=EDGE_TYPE_SUPERSEDES,
                    origin=EDGE_ORIGIN_DECLARED,
                    weight=1.0,
                )
            )
        await db.commit()

    judge = FakeJudge({"Fresh candidate row": 0.9})
    with _vector_store():
        report = await _run(world, owner, ws, ctx, judge)
    types = await _types(world, [stored, fresh])
    assert types[fresh][0] == "fact"
    assert types[stored][0] == "preference"
    reasons = _blob(report)["details"].get("no_action_reasons") or {}
    assert "deferred" not in reasons and "changed_since_fetch" not in reasons
    assert (await _ledger(world, ctx))[stored] == "judged"


async def test_a_stored_judgement_the_mark_delivers_takes_no_slot(world: TurnWorld) -> None:
    """The lane reads marks, cap 3, one row a person typed ``fact``: a
    stored judgement S (p 0.95) got a valid user-fact mark since, so the
    lane delivers it already. As in the candidate fetch, S is not offered
    (no retype for no gain, no slot taken): the fresh candidate C (p 0.9)
    is picked in this pass."""
    owner, ws, ctx = await _setup(world, rows=3)
    await _row(world, ctx, "The user is a person-typed fact", type="fact")
    stored = await _row(world, ctx, "Stored judgement row")
    fresh = await _row(world, ctx, "Fresh candidate row")
    async with world.maker() as db:
        memory = await db.get(Memory, stored)
        assert memory is not None
        db.add(
            SleepLaneDecision(
                memory_id=stored,
                workspace_id=ws,
                context_id=ctx,
                text_digest=memory.embedded_text_digest,
                p=0.95,
                reason="preference",
                judged_at=_now(),
                state="judged",
            )
        )
        memory.user_fact = True
        memory.user_fact_digest = memory.embedded_text_digest
        await db.commit()

    judge = FakeJudge({"Fresh candidate row": 0.9})
    with (
        patch("services.user_fact_mark.mark_enabled", return_value=True),
        patch("services.user_fact_mark_policy.mark_gated", return_value=False),
        _vector_store(),
    ):
        report = await _run(world, owner, ws, ctx, judge)
    types = await _types(world, [stored, fresh])
    assert types[fresh][0] == "fact"
    assert types[stored][0] == "preference"
    reasons = _blob(report)["details"].get("no_action_reasons") or {}
    assert "cap_rows" not in reasons and "deferred" not in reasons
    assert (await _ledger(world, ctx))[stored] == "judged"


async def test_a_raising_preflight_leaves_the_rest_of_the_run(world: TurnWorld) -> None:
    """The lane phase's preflight fails on the database (an aborted
    statement): in its savepoint, so the lane phase is skipped with
    ``preflight_failed`` and the other phases and the report complete."""
    owner, ws, ctx = await _setup(world)
    row = await _row(world, ctx, "Never judged")

    async def _failing(db: AsyncSession, **_kw: Any) -> Any:
        await db.execute(text("SELECT 1 / 0"))

    async with world.maker() as db:
        llm = MagicMock()
        llm.complete_json = FakeJudge({"Never judged": 0.99}).complete_json
        with (
            patch("services.sleep.orchestrator.LLMService", return_value=llm),
            patch("services.sleep.orchestrator.lane_select_preflight", new=_failing),
            _vector_store(),
        ):
            await SleepOrchestrator(db).run(
                owner,
                str(ws),
                str(ctx),
                config=_config(),
                only_phases=frozenset({"lane_select", "consolidation"}),
            )
        await db.commit()
        report = (
            await db.execute(
                select(SleepReport)
                .where(SleepReport.context_id == ctx)
                .order_by(SleepReport.started_at.desc())
                .limit(1)
            )
        ).scalar_one()
    assert report.status == "completed", report.error_message
    lane = _blob(report)
    assert (lane["skipped"], lane["skip_reason"]) == (True, "preflight_failed")
    # A phase that reads the database after the failed preflight ran on the
    # same transaction (without the savepoint it would have been aborted).
    consolidation = report.consolidation_result or {}
    assert consolidation.get("success") is True, consolidation
    assert consolidation.get("skipped") is False, consolidation
    assert (await _types(world, [row]))[row][0] == "preference"
    assert await _ledger(world, ctx) == {}


# ------------------------------------------ round 4: durable payload, FK, marks


async def _status(world: TurnWorld, mem: UUID) -> tuple[str, str, str | None]:
    async with world.maker() as db:
        row = (
            await db.execute(
                select(Memory.type, Memory.embedding_status, Memory.embedded_text_digest).where(
                    Memory.id == mem
                )
            )
        ).one()
        return row[0], row[1], row[2]


async def test_a_pick_whose_payload_patch_never_ran_is_repaired_by_the_embedding_sweep(
    world: TurnWorld,
) -> None:
    """The process stops after the run's commit, before the payload patch
    (``sync_committed_payloads``): the pick itself put the row back in the
    embedding queue, so the sweep's upsert writes the point from the row,
    type ``fact``. The re-embed keeps the digest: the next pass sees the
    same text (no ``text_changed`` eviction). The undo of the pick re-queues
    the row the same way."""
    owner, ws, ctx = await _setup(world, rows=3)
    mem = await _row(world, ctx, "The user is allergic to peanuts")
    before = await _status(world, mem)
    judge = FakeJudge({"The user is allergic to peanuts": 0.95})
    with _vector_store() as store:
        async with world.maker() as db:
            llm = MagicMock()
            llm.complete_json = judge.complete_json
            with patch("services.sleep.orchestrator.LLMService", return_value=llm):
                orchestrator = SleepOrchestrator(db)
                await orchestrator.run(
                    owner,
                    str(ws),
                    str(ctx),
                    config=_config(),
                    only_phases=frozenset({"lane_select"}),
                )
            await db.commit()
            # The process stops here: no ``sync_committed_payloads``.
    store.assert_not_awaited()
    assert await _status(world, mem) == ("fact", "pending", before[2])

    # The embedding sweep: the point is written from the row as it is now.
    from services.memory_service import process_pending_embedding

    written: list[str] = []

    async def _write_point(_db: Any, memory: Memory, **_kw: Any) -> None:
        written.append(memory.type)
        return None

    async def _get_db():
        async with world.maker() as db:
            yield db

    with (
        patch("db.base.get_db", new=_get_db),
        patch("services.memory_service.write_memory_point", new=_write_point),
        patch(
            "services.context_routing.resolve_context_routing",
            new=AsyncMock(return_value=("lane-collection", MagicMock())),
        ),
        patch("services.user_fact_mark.spawn_user_fact_mark", new=MagicMock()),
    ):
        await process_pending_embedding(mem)
    assert written == ["fact"]
    assert await _status(world, mem) == ("fact", "success", before[2])

    # The next pass reads the same text: nothing evicted.
    with _vector_store():
        again = await _run(world, owner, ws, ctx, FakeJudge({}))
    assert await _actions(world, again.id) == []
    assert (await _ledger(world, ctx))[mem] == "picked"

    # Rolling the picking run back re-queues the row too.
    first = await _actions(world, (await _reports(world, ctx))[-1])
    assert [a.action_type for a in first] == ["lane_pick"]
    data = await _rollback(world, owner, first[0].report_id)
    assert data["rollback_summary"]["lane_picks_reversed"] == 1, data
    assert await _status(world, mem) == ("preference", "pending", before[2])


async def _reports(world: TurnWorld, ctx: UUID) -> list[UUID]:
    """The context's report ids, newest first."""
    async with world.maker() as db:
        return list(
            (
                await db.execute(
                    select(SleepReport.id)
                    .where(SleepReport.context_id == ctx)
                    .order_by(SleepReport.started_at.desc())
                )
            ).scalars()
        )


async def test_a_candidate_deleted_during_the_judge_call_is_skipped(world: TurnWorld) -> None:
    """A judged candidate hard-deleted while the judge call ran: its ledger
    INSERT fails on the foreign key inside its own savepoint; the pass skips
    it (``memory_gone``, once) and writes the rest, the pick included."""
    owner, ws, ctx = await _setup(world, rows=3)
    gone = await _row(world, ctx, "Deleted while judged")
    kept = await _row(world, ctx, "Kept and picked")

    class DeletingJudge(FakeJudge):
        async def complete_json(self, **kw: Any) -> LLMResponse:
            async with world.maker() as db:
                await db.execute(text("DELETE FROM memories WHERE id = :id"), {"id": gone})
                await db.commit()
            return await super().complete_json(**kw)

    judge = DeletingJudge({"Deleted while judged": 0.95, "Kept and picked": 0.9})
    with _vector_store():
        report = await _run(world, owner, ws, ctx, judge)

    assert report.status == "completed", report.error_message
    blob = _blob(report)
    assert blob["skipped"] is False and blob.get("error") is None, blob
    details = blob["details"]
    assert details["no_action_reasons"].get("memory_gone") == 1, details
    # Counted once: the pick loop does not count it again.
    assert "changed_since_fetch" not in details["no_action_reasons"], details
    assert details["picked"] == 1
    assert (await _types(world, [kept]))[kept][0] == "fact"
    assert set(await _ledger(world, ctx)) == {kept}


async def test_an_eviction_that_stays_marked_frees_nothing(world: TurnWorld) -> None:
    """The lane reads marks, cap 2: two picks, then a person types a third
    ``fact`` (over the cap). The least used pick carries a valid user-fact
    mark: evicting it would only move it to the marked arm, freeing
    nothing. The pass evicts the other pick instead, the lane is back at its
    cap, and the blob says what ``lane_size`` reads."""
    from services.memory_counts import lane_size

    owner, ws, ctx = await _setup(world, rows=2)
    busy = await _row(world, ctx, "Busy marked pick", access_count=9)
    idle = await _row(world, ctx, "Idle marked pick", access_count=0)
    mark = (
        patch("services.user_fact_mark.mark_enabled", return_value=True),
        patch("services.user_fact_mark_policy.mark_gated", return_value=False),
    )
    with mark[0], mark[1], _vector_store():
        await _run(
            world, owner, ws, ctx, FakeJudge({"Busy marked pick": 0.9, "Idle marked pick": 0.95})
        )
    assert {t for t, _v in (await _types(world, [busy, idle])).values()} == {"fact"}
    async with world.maker() as db:
        # The idle pick got a valid mark since; the sweep re-embedded both.
        await db.execute(
            update(Memory)
            .where(Memory.id == idle)
            .values(user_fact=True, user_fact_digest=Memory.embedded_text_digest)
        )
        await db.execute(
            update(Memory).where(Memory.id.in_([busy, idle])).values(embedding_status="success")
        )
        await db.commit()
    await _row(world, ctx, "Typed by a person", type="fact")

    with mark[0], mark[1], _vector_store():
        report = await _run(world, owner, ws, ctx, FakeJudge({}))

    actions = await _actions(world, report.id)
    assert [(a.action_type, a.memory_id, a.details["cause"]) for a in actions] == [
        ("lane_evict", busy, "over_cap")
    ]
    # The eviction re-queued the row for embedding (H1).
    assert (await _status(world, busy))[:2] == ("preference", "pending")
    assert (await _types(world, [idle]))[idle][0] == "fact"
    async with world.maker() as db:
        size = await lane_size(db, ctx, fact_authors=[owner], mark_authors=[owner])
    lane = _blob(report)["details"]["lane"]
    assert (lane["rows"], lane["chars"]) == (size.rows, size.chars) == (2, lane["chars"])
    assert (lane["fact_rows"], lane["marked_rows"]) == (size.fact_rows, size.marked_rows)


async def test_a_pick_drops_its_related_index_rows_for_a_later_rebuild(
    world: TurnWorld, monkeypatch
) -> None:
    """Round 5 L1: a pick changes the row's type and version, both in the
    related index's evidence. Its index rows go in the pick's transaction,
    and a later ``related_index`` pass indexes the edge again, current."""
    from models.sleep import SleepRelatedIndex
    from services.sleep.related_index import RelatedIndexPhase, current
    from services.sleep.reporter import SleepBudget, SleepReporter

    monkeypatch.setenv("SLEEP_RELATED_INDEX_ENABLED", "true")
    owner, ws, ctx = await _setup(world)
    picked = await _row(world, ctx, "The user is allergic to nuts")
    other = await _row(world, ctx, "A list of nut-free bakeries", type="note")
    async with world.maker() as db:
        edge = NeuralMemoryEdge(
            user_id=owner,
            workspace_id=ws,
            context_id=ctx,
            src_id=picked,
            dst_id=other,
            origin="semantic",
            edge_type="related_to",
            weight=0.8,
        )
        db.add(edge)
        await db.commit()
        edge_id = edge.id

    async def index() -> dict[str, Any]:
        async with world.maker() as db:
            report = await SleepReporter(db).create_report(owner, str(ws), str(ctx))
            result = await RelatedIndexPhase(db).execute(
                None, owner, str(ws), str(ctx), SleepBudget(max_memories=200), report_id=report.id
            )
            await db.commit()
            return result.details

    async def index_rows() -> list[SleepRelatedIndex]:
        async with world.maker() as db:
            return list(
                (
                    await db.execute(
                        select(SleepRelatedIndex).where(SleepRelatedIndex.edge_id == edge_id)
                    )
                ).scalars()
            )

    assert (await index())["indexed"] == 1
    assert len(await index_rows()) == 1

    with _vector_store():
        await _run(world, owner, ws, ctx, FakeJudge({"The user is allergic to nuts": 0.95}))
    assert (await _types(world, [picked]))[picked] == ("fact", 2)
    assert await index_rows() == []

    assert (await index())["indexed"] == 1
    (row,) = await index_rows()
    async with world.maker() as db:
        source, target = await db.get(Memory, picked), await db.get(Memory, other)
        assert source is not None and target is not None
        assert current(row, source, target)


class _PoisonJudge(FakeJudge):
    """Fails on any prompt that holds a "Poison row": the model answers text
    that would not parse (``LLMServiceError`` from a ``JSONDecodeError``, as
    ``LLMService.complete_json`` raises it), or with ``transport`` the call
    raises with no answer (a rate limit)."""

    def __init__(self, table: dict[str, float], *, transport: bool = False) -> None:
        super().__init__(table)
        self.transport = transport

    async def complete_json(self, *, prompt: str, system_prompt: str, **kw: Any) -> Any:
        if "Poison row" in prompt:
            self.prompts.append(prompt)
            if self.transport:
                raise RuntimeError("429 rate limited")
            usage = LLMResponse(
                parsed={},
                total_tokens=10,
                input_tokens=8,
                output_tokens=2,
                cached_input_tokens=0,
                provider="openai",
                model="gpt-5-nano",
            )
            try:
                json.loads("not json")
            except json.JSONDecodeError as e:
                raise LLMServiceError("LLM JSON parse failed", usage=usage) from e
        return await super().complete_json(prompt=prompt, system_prompt=system_prompt, **kw)


def _labels(prompt: str) -> list[str]:
    return re.findall(
        r"^\[[A-Z]\]\n    summary:\n\[BEGIN UNTRUSTED MEMORY CONTENT\]\n(.*)$", prompt, flags=re.M
    )


async def _decisions(world: TurnWorld, ctx: UUID) -> dict[UUID, tuple[Any, ...]]:
    async with world.maker() as db:
        return {
            r.memory_id: (r.state, r.p, r.reason, r.prompt_version, r.judge_model)
            for r in (
                await db.execute(
                    select(SleepLaneDecision).where(SleepLaneDecision.context_id == ctx)
                )
            ).scalars()
        }


async def test_one_poisonous_row_does_not_fail_its_batch_mates(world: TurnWorld) -> None:
    """Round 8 Q2 / round 9: a batch of ten whose call raises because of one
    row. The rows are sent again alone in the same pass: the nine others get
    real verdicts; the bad row, first tried in this pass, keeps the
    no-verdict mark. The next pass sends it alone, first; it fails again and
    is stored as a verdict (``p`` 0, ``unclear``, with the prompt version)
    that is not fetched again."""
    owner, ws, ctx = await _setup(world)
    poison = await _row(world, ctx, "Poison row", access_count=50)
    plain = [await _row(world, ctx, f"Plain row {i}", access_count=10) for i in range(9)]

    judge = _PoisonJudge({})
    with _vector_store():
        report = await _run(world, owner, ws, ctx, judge, calls=20)
    assert report.status in ("completed", "degraded"), report.error_message
    assert [len(_labels(p)) for p in judge.prompts] == [10, *[1] * 10]
    rows = await _decisions(world, ctx)
    assert rows[poison][3:] == (None, None)
    assert {rows[m] for m in plain} == {("judged", 0.1, "preference", 1, "gpt-5-nano")}
    details = _blob(report)["details"]
    assert details["no_action_reasons"]["no_verdict"] == 1 and details["judged"] == 9
    assert not details["no_action_reasons"].get("judge_failed")

    fresh = await _row(world, ctx, "Fresh row", access_count=90)
    second = _PoisonJudge({})
    with _vector_store():
        report = await _run(world, owner, ws, ctx, second, calls=20)
    assert [_labels(p) for p in second.prompts] == [["Poison row"], ["Fresh row"]]
    rows = await _decisions(world, ctx)
    assert rows[poison] == ("judged", 0.0, "unclear", 1, "gpt-5-nano")
    assert rows[fresh][3] == 1
    assert _blob(report)["details"]["no_action_reasons"]["judge_failed"] == 1

    again = _PoisonJudge({})
    with _vector_store():
        await _run(world, owner, ws, ctx, again, calls=20)
    assert again.prompts == []
    assert (await _decisions(world, ctx))[poison] == rows[poison]


async def test_a_row_whose_call_raises_two_nights_keeps_no_verdict(world: TurnWorld) -> None:
    """Round 10 R1: the provider raises (a rate limit) on the batch holding the
    bad row on night 1 and on its call alone on night 2, while other calls
    answer. No made-up verdict: the row keeps the no-verdict mark and night 3
    still sends it alone."""
    owner, ws, ctx = await _setup(world)
    poison = await _row(world, ctx, "Poison row", access_count=50)
    await _row(world, ctx, "Plain row", access_count=10)

    for night in (1, 2):
        await _row(world, ctx, f"Fresh row {night}", access_count=90)
        judge = _PoisonJudge({}, transport=True)
        with _vector_store():
            report = await _run(world, owner, ws, ctx, judge, calls=20)
        alone = [_labels(p) for p in judge.prompts if len(_labels(p)) == 1]
        assert ["Poison row"] in alone
        if night == 2:
            assert _labels(judge.prompts[0]) == ["Poison row"]
        details = _blob(report)["details"]
        assert details["no_action_reasons"]["no_verdict"] == 1
        assert not details["no_action_reasons"].get("judge_failed")
        assert (await _decisions(world, ctx))[poison][3:] == (None, None)

    third = _PoisonJudge({}, transport=True)
    with _vector_store():
        await _run(world, owner, ws, ctx, third, calls=20)
    assert [_labels(p) for p in third.prompts] == [["Poison row"]]


async def test_rows_left_without_a_verdict_are_sent_alone_next_pass(world: TurnWorld) -> None:
    """Round 8 Q2 / round 9: four calls: the failing batch and three rows
    alone (the bad row first). The bad row and the seven rows left keep the
    no-verdict mark; the next pass sends each of them alone, before the
    untried rows' batch, and settles the bad row on its second failure."""
    owner, ws, ctx = await _setup(world)
    poison = await _row(world, ctx, "Poison row", access_count=50)
    plain = [await _row(world, ctx, f"Plain row {i}", access_count=10) for i in range(9)]

    first = _PoisonJudge({})
    with _vector_store():
        await _run(world, owner, ws, ctx, first, calls=4)
    assert [len(_labels(p)) for p in first.prompts] == [10, 1, 1, 1]
    assert _labels(first.prompts[1]) == ["Poison row"]
    rows = await _decisions(world, ctx)
    assert rows[poison][3:] == (None, None)
    with_verdict = [m for m in plain if rows[m][3] == 1]
    left = [m for m in plain if rows[m][3] is None]
    assert (len(with_verdict), len(left)) == (2, 7)

    fresh = [await _row(world, ctx, f"Fresh row {i}", access_count=90) for i in range(3)]
    second = _PoisonJudge({})
    with _vector_store():
        await _run(world, owner, ws, ctx, second, calls=20)
    sizes = [len(_labels(p)) for p in second.prompts]
    assert sizes == [1] * 8 + [3]
    async with world.maker() as db:
        summaries = dict(
            (
                await db.execute(
                    select(Memory.summary, Memory.id).where(Memory.id.in_([poison, *left, *fresh]))
                )
            ).all()
        )
    assert {summaries[_labels(p)[0]] for p in second.prompts[:8]} == {poison, *left}
    assert {summaries[s] for s in _labels(second.prompts[8])} == set(fresh)
    rows = await _decisions(world, ctx)
    assert all(rows[m][3] == 1 for m in [*left, *fresh])
    assert rows[poison] == ("judged", 0.0, "unclear", 1, "gpt-5-nano")


async def test_a_fact_stored_after_the_preflight_takes_its_room(world: TurnWorld) -> None:
    """Round 5 L3: the lane is empty at the preflight (cap 2); a person
    stores a ``fact`` while the judge runs. The gate reads the size again:
    one pick, not two."""
    owner, ws, ctx = await _setup(world, rows=2)
    good = [await _row(world, ctx, f"The user owns a dog {i}") for i in range(2)]

    class _StoringJudge(FakeJudge):
        async def complete_json(self, **kw: Any) -> LLMResponse:
            await _row(world, ctx, "The user is a nurse", type="fact")
            return await super().complete_json(**kw)

    with _vector_store():
        report = await _run(
            world,
            owner,
            ws,
            ctx,
            _StoringJudge({f"The user owns a dog {i}": 0.95 - i * 0.01 for i in range(2)}),
        )
    details = _blob(report)["details"]
    assert details["picked"] == 1, details
    assert details["no_action_reasons"].get("cap_rows") == 1, details
    assert [t for t, _v in (await _types(world, good)).values()].count("fact") == 1
    assert details["lane"]["rows"] == 2


async def test_switching_the_picker_off_while_the_judge_ran_stops_the_picks(
    world: TurnWorld,
) -> None:
    """Round 5 L4: the picker is switched off during the judge call. The
    gate reads the switch again under the pick lock: no pick
    (``picker_off``)."""
    from models.config import ContextSearchConfig

    owner, ws, ctx = await _setup(world)
    mem = await _row(world, ctx, "The user is a night owl")

    class _SwitchingJudge(FakeJudge):
        async def complete_json(self, **kw: Any) -> LLMResponse:
            await world.execute(
                update(ContextSearchConfig)
                .where(ContextSearchConfig.context_id == ctx)
                .values(sleep_lane_picker=False)
            )
            return await super().complete_json(**kw)

    with _vector_store() as store:
        report = await _run(
            world, owner, ws, ctx, _SwitchingJudge({"The user is a night owl": 0.95})
        )
    assert await _actions(world, report.id) == []
    assert (await _types(world, [mem]))[mem] == ("preference", 1)
    assert (await _ledger(world, ctx))[mem] == "judged"
    assert _blob(report)["details"]["no_action_reasons"] == {"picker_off": 1}
    assert store.await_count == 0


async def test_a_fact_forgotten_after_the_preflight_frees_its_room(world: TurnWorld) -> None:
    """Round 7 P1: the preflight reads 3 rows against cap 2 (two picks and a
    person's ``fact``); the person forgets their fact before the phase runs
    (an earlier phase's merge does the same). The phase plans from the size
    read now: no eviction, the lane stays at 2."""
    from services.sleep import orchestrator as orchestrator_module

    owner, ws, ctx = await _setup(world, rows=2)
    picks = [await _row(world, ctx, f"The user plays chess {i}") for i in range(2)]
    with _vector_store():
        await _run(
            world, owner, ws, ctx, FakeJudge({f"The user plays chess {i}": 0.95 for i in range(2)})
        )
    assert [t for t, _v in (await _types(world, picks)).values()] == ["fact", "fact"]
    typed = await _row(world, ctx, "The user is a teacher", type="fact")
    real_preflight = orchestrator_module.lane_select_preflight

    async def _preflight_then_forget(*args: Any, **kwargs: Any) -> Any:
        pf = await real_preflight(*args, **kwargs)
        assert pf.rows == 3
        await world.execute(update(Memory).where(Memory.id == typed).values(deleted_at=_now()))
        return pf

    with (
        _vector_store(),
        patch.object(orchestrator_module, "lane_select_preflight", _preflight_then_forget),
    ):
        report = await _run(world, owner, ws, ctx, FakeJudge({}))
    assert await _actions(world, report.id) == []
    assert [t for t, _v in (await _types(world, picks)).values()] == ["fact", "fact"]
    lane = _blob(report)["details"]["lane"]
    assert (lane["rows_before"], lane["rows"]) == (2, 2), lane


async def test_a_failed_pick_taken_back_at_a_privacy_exit_is_embedded_again(
    world: TurnWorld,
) -> None:
    """Round 7 P2: a pick whose embedding ended ``failed`` (retry budget
    spent) is withdrawn when the context leaves private. The privacy exits
    run no payload patch after their commit: the withdrawal itself puts the
    row back in the queue (``pending``, retry budget reset), and the sweep
    writes the old type to the payload."""
    from config.constants import MAX_EMBEDDING_RETRIES
    from services.memory_service import process_pending_embedding

    owner, ws, ctx = await _setup(world, rows=3)
    mem = await _row(world, ctx, "The user is allergic to shellfish")
    with _vector_store():
        await _run(world, owner, ws, ctx, FakeJudge({"The user is allergic to shellfish": 0.95}))
    await world.execute(
        update(Memory)
        .where(Memory.id == mem)
        .values(
            embedding_status="failed",
            embedding_error="provider down",
            embedding_retry_count=MAX_EMBEDDING_RETRIES,
        )
    )
    with _vector_store() as store:
        await _make_shared(world, ctx)
    store.assert_not_awaited()
    async with world.maker() as db:
        row = (
            await db.execute(
                select(
                    Memory.type,
                    Memory.embedding_status,
                    Memory.embedding_error,
                    Memory.embedding_retry_count,
                ).where(Memory.id == mem)
            )
        ).one()
    assert tuple(row) == ("preference", "pending", None, 0)

    written: list[str] = []

    async def _write_point(_db: Any, memory: Memory, **_kw: Any) -> None:
        written.append(memory.type)
        return None

    async def _get_db():
        async with world.maker() as db:
            yield db

    with (
        patch("db.base.get_db", new=_get_db),
        patch("services.memory_service.write_memory_point", new=_write_point),
        patch(
            "services.context_routing.resolve_context_routing",
            new=AsyncMock(return_value=("lane-collection", MagicMock())),
        ),
        patch("services.user_fact_mark.spawn_user_fact_mark", new=MagicMock()),
    ):
        await process_pending_embedding(mem)
    assert written == ["preference"]
    assert (await _status(world, mem))[:2] == ("preference", "success")
