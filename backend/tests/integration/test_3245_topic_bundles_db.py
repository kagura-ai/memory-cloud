"""#3245: topic bundles (experimental Sleep job 3), on Postgres.

Memories are written through ``MemoryService.remember()`` and read back by
``MemoryService.recall()`` with the #3014 harness: the embedding task, the
Redis quota and ``SearchService.hybrid_search`` are stubbed; hydration, the
bundle tables and the bundle's own session run on the database. The Sleep
phase runs through ``SleepOrchestrator.run(only_phases={"topic_bundle"})``
with the vector search and the embedding faked (no model, no network).

Covers: the all-off invariant (no statement, no key, the phase not listed);
a one-phase pass writing bundles of 3-12 with ids-only actions and the
embedding spend on the report; delivery in date order with ids and current
summaries; delivery with the lane off; one pooled connection at a time;
each cause that stops delivery (edit, forget, hard delete, supersession,
creator transfer, erasure suppression) and a Sleep retype that does not; the
author rule, a binding denial and every skipped request shape; the failure
contract; the 2,000-character cut; the MCP fit and minimal verbosity; no
count, access counter or delivery stamp moves; rollback per mode through
``rollback_sleep_run``'s handler table; the list route's own-credential
rule; erasure; ``sleep_jobs_state`` on the search-config response.

Not executed in the local unit run — needs the DB container.
"""

from __future__ import annotations

import asyncio
from contextlib import ExitStack
from typing import Any
from unittest.mock import AsyncMock, MagicMock, patch
from uuid import UUID, uuid4

import pytest
from sqlalchemy import delete, func, select, update

from config.settings import get_settings
from models.auth import User, WorkspaceMember, WorkspaceRole
from models.config import ContextSearchConfig
from models.memory import EDGE_ORIGIN_DECLARED, EDGE_TYPE_SUPERSEDES, Memory, NeuralMemoryEdge
from models.schemas import RecallRequest
from models.sleep import SleepAction, SleepReport, SleepTopicBundle, SleepTopicBundleMember
from services.memory_service import MemoryService
from services.topic_bundles import TOPIC_BUNDLE_MAX_CHARS, current_bundle_ids
from tests.integration.test_3014_user_facts_lane_db import (
    _created,
    _delete_committed_rows,  # noqa: F401 — autouse fixture
    _patched,
    _remember,
    _scope,
    _Search,
    quiet_write,  # noqa: F401 — fixture
)
from utils.response_budget import json_chars

pytestmark = pytest.mark.usefixtures("quiet_write")


@pytest.fixture
def jobs_on(monkeypatch) -> None:
    monkeypatch.setattr(get_settings(), "sleep_experimental_jobs_enabled", True)


@pytest.fixture(autouse=True)
async def _delete_reports(db_session):
    """The Sleep reports the test wrote (their actions cascade)."""
    yield
    owners = [owner for owner, _ in _created]
    await db_session.rollback()
    await db_session.execute(delete(SleepReport).where(SleepReport.user_id.in_(owners)))
    await db_session.commit()


async def _bundles_on(db, context_id: UUID, form: str = "timeline") -> None:
    await db.execute(
        update(ContextSearchConfig)
        .where(ContextSearchConfig.context_id == context_id)
        .values(sleep_topic_bundles=form)
    )
    await db.commit()


async def _embedded(db, ids: list[UUID]) -> None:
    """The rows as a successful embed leaves them (status and text digest)."""
    await db.execute(
        update(Memory)
        .where(Memory.id.in_(ids))
        .values(
            embedding_status="success",
            embedded_text_digest=func.md5(Memory.summary + "\x1f" + Memory.content),
        )
    )
    await db.commit()


async def _bundle(db, ws, ctx, seed: UUID, members: list[UUID]) -> UUID:
    """A bundle as the phase writes it: seed first, digests of now."""
    await _embedded(db, [seed, *members])
    bundle = SleepTopicBundle(
        workspace_id=ws.id,
        context_id=ctx.id,
        seed_memory_id=seed,
        member_count=1 + len(members),
        similarity_threshold=0.6,
    )
    db.add(bundle)
    await db.flush()
    digests = dict(
        (
            await db.execute(
                select(Memory.id, Memory.embedded_text_digest).where(
                    Memory.id.in_([seed, *members])
                )
            )
        ).all()
    )
    for memory_id in [seed, *members]:
        db.add(
            SleepTopicBundleMember(
                bundle_id=bundle.id,
                memory_id=memory_id,
                text_digest=digests[memory_id],
                was_superseded=False,
                similarity=1.0 if memory_id == seed else 0.7,
            )
        )
    await db.commit()
    return bundle.id


async def _three(db, owner, ws, ctx) -> list[UUID]:
    return [
        await _remember(db, owner, ws, ctx, f"Trip planning step {i}", f"Details {i}", "note")
        for i in range(3)
    ]


async def _recall(
    db,
    owner,
    ws,
    ctx,
    search: _Search,
    *,
    opt_in: bool = True,
    context_ids=None,
    **request_kw,
):
    with _patched(search):
        return await MemoryService(db).recall(
            RecallRequest(query="what is the trip plan", **request_kw),
            user_id=owner,
            current_context_id=ctx.id,
            current_workspace_id=ws.id,
            context_ids=context_ids,
            user_facts_lane=True,
            topic_bundles=opt_in,
        )


# ------------------------------------------------------------- all off


@pytest.mark.asyncio
@pytest.mark.parametrize("env_on", [False, True])
async def test_off_issues_no_statement_and_carries_no_key(db_session, monkeypatch, env_on):
    monkeypatch.setattr(get_settings(), "sleep_experimental_jobs_enabled", env_on)
    owner, ws, ctx = await _scope(db_session, lane=False)
    rows = await _three(db_session, owner, ws, ctx)
    await _bundle(db_session, ws, ctx, rows[0], rows[1:])
    if not env_on:
        await _bundles_on(db_session, ctx.id)
    # env on with the switch off, or the switch on with the env off.
    with patch("services.topic_bundles._find", AsyncMock()) as find:
        response = await _recall(db_session, owner, ws, ctx, _Search(main=rows, lane=[]))
    find.assert_not_awaited()
    assert response.topic_bundles is None
    assert "topic_bundles" not in response.model_dump(mode="json")


@pytest.mark.asyncio
async def test_a_caller_that_does_not_opt_in_gets_no_bundle(db_session, jobs_on):
    owner, ws, ctx = await _scope(db_session, lane=False)
    rows = await _three(db_session, owner, ws, ctx)
    await _bundle(db_session, ws, ctx, rows[0], rows[1:])
    await _bundles_on(db_session, ctx.id)

    response = await _recall(db_session, owner, ws, ctx, _Search(main=rows, lane=[]), opt_in=False)

    assert response.topic_bundles is None


# ------------------------------------------------------------- delivery


@pytest.mark.asyncio
async def test_a_member_on_the_page_brings_its_bundle_with_the_lane_off(db_session, jobs_on):
    owner, ws, ctx = await _scope(db_session, lane=False)
    rows = await _three(db_session, owner, ws, ctx)
    bundle_id = await _bundle(db_session, ws, ctx, rows[0], rows[1:])
    await _bundles_on(db_session, ctx.id)
    # The newest row is on the page; the bundle lists all three, oldest first.
    search = _Search(main=[rows[2]], lane=[])

    response = await _recall(db_session, owner, ws, ctx, search)

    assert response.user_facts is None  # the lane is off
    (bundle,) = response.topic_bundles
    assert bundle.bundle_id == str(bundle_id)
    assert (bundle.type, bundle.derived, bundle.form) == ("topic_bundle", True, "timeline")
    assert [item.memory_id for item in bundle.items] == [str(m) for m in rows]
    assert [item.summary for item in bundle.items] == [f"Trip planning step {i}" for i in range(3)]
    assert [item.on_page for item in bundle.items] == [None, None, True]
    assert bundle.total_items == 3 and bundle.truncated is None
    assert len(search.calls) == 1  # no lane search
    dumped = response.model_dump(mode="json", exclude_none=True)
    assert json_chars(dumped["topic_bundles"][0]) <= TOPIC_BUNDLE_MAX_CHARS


@pytest.mark.asyncio
async def test_the_bundle_holds_one_pooled_connection_at_a_time(db_session, jobs_on):
    """The recall's session is committed before the bundle's own opens."""
    import services.topic_bundles as topic_bundles
    from db.base import isolated_session as real

    owner, ws, ctx = await _scope(db_session, lane=False)
    rows = await _three(db_session, owner, ws, ctx)
    await _bundle(db_session, ws, ctx, rows[0], rows[1:])
    await _bundles_on(db_session, ctx.id)
    seen: list[bool] = []

    def spy(db):
        seen.append(db.in_transaction())
        return real(db)

    with patch("db.base.isolated_session", spy):
        response = await _recall(db_session, owner, ws, ctx, _Search(main=[rows[0]], lane=[]))

    assert response.topic_bundles is not None
    # Every isolated session (the bundle's among them) opened with the
    # recall's own transaction already committed.
    assert seen and not any(seen)
    assert topic_bundles  # imported for the patch target's module


@pytest.mark.asyncio
async def test_with_the_lane_on_both_steps_run(db_session, jobs_on):
    owner, ws, ctx = await _scope(db_session, lane=True)
    rows = await _three(db_session, owner, ws, ctx)
    knee = await _remember(db_session, owner, ws, ctx, "The user injured a knee", "Stairs.")
    await _bundle(db_session, ws, ctx, rows[0], rows[1:])
    await _bundles_on(db_session, ctx.id)

    response = await _recall(db_session, owner, ws, ctx, _Search(main=[rows[1]], lane=[knee]))

    assert [r.memory_id for r in response.user_facts] == [knee]
    assert response.topic_bundles is not None


@pytest.mark.asyncio
async def test_the_highest_ranked_member_decides_and_one_bundle_is_served(db_session, jobs_on):
    owner, ws, ctx = await _scope(db_session, lane=False)
    first = await _three(db_session, owner, ws, ctx)
    second = await _three(db_session, owner, ws, ctx)
    await _bundle(db_session, ws, ctx, first[0], first[1:])
    other = await _bundle(db_session, ws, ctx, second[0], second[1:])
    await _bundles_on(db_session, ctx.id)

    response = await _recall(
        db_session, owner, ws, ctx, _Search(main=[second[2], first[0]], lane=[])
    )

    (bundle,) = response.topic_bundles
    assert bundle.bundle_id == str(other)


@pytest.mark.asyncio
async def test_over_two_thousand_characters_the_oldest_items_go_first(db_session, jobs_on):
    owner, ws, ctx = await _scope(db_session, lane=False)
    rows = [
        await _remember(db_session, owner, ws, ctx, f"{i:02d} " + "x" * 300, "body", "note")
        for i in range(12)
    ]
    await _bundle(db_session, ws, ctx, rows[0], rows[1:])
    await _bundles_on(db_session, ctx.id)

    response = await _recall(db_session, owner, ws, ctx, _Search(main=[rows[11]], lane=[]))

    (bundle,) = response.topic_bundles
    dumped = bundle.model_dump(mode="json")
    assert json_chars(dumped) <= TOPIC_BUNDLE_MAX_CHARS
    assert bundle.truncated is True and bundle.total_items == 12
    kept = [item.memory_id for item in bundle.items]
    # The newest items stay; each summary is cut to 200 characters.
    assert kept == [str(m) for m in rows[12 - len(kept) :]]
    assert all(len(item.summary) == 200 for item in bundle.items)


# -------------------------------------------------- what stops delivery


async def _stop_by(cause: str, db, owner, ws, ctx, rows: list[UUID]) -> None:
    member = rows[1]
    if cause == "edit":
        from models.schemas import UpdateMemoryRequest

        await MemoryService(db).update_memory(
            UpdateMemoryRequest(memory_id=member, summary="Trip planning step 1, changed"),
            owner,
            current_context_id=ctx.id,
            current_workspace_id=ws.id,
        )
        await db.commit()
    elif cause == "forget":
        await db.execute(update(Memory).where(Memory.id == member).values(deleted_at=func.now()))
    elif cause == "hard_delete":
        await db.execute(delete(Memory).where(Memory.id == member))
    elif cause == "supersession":
        newer = await _remember(db, owner, ws, ctx, "Trip plan replaced", "New plan", "note")
        db.add(
            NeuralMemoryEdge(
                user_id=owner,
                workspace_id=ws.id,
                context_id=ctx.id,
                src_id=newer,
                dst_id=member,
                edge_type=EDGE_TYPE_SUPERSEDES,
                origin=EDGE_ORIGIN_DECLARED,
                weight=1.0,
            )
        )
    elif cause == "creator_transfer":
        await db.execute(update(Memory).where(Memory.id == member).values(user_id="someone-else"))
    elif cause == "erasure_suppression":
        await db.execute(
            update(Memory).where(Memory.id == member).values(embedding_suppressed_at=func.now())
        )
    await db.commit()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "cause",
    [
        "edit",
        "forget",
        "hard_delete",
        "supersession",
        "creator_transfer",
        "erasure_suppression",
    ],
)
async def test_each_change_of_a_member_stops_delivery_at_once(db_session, jobs_on, cause):
    owner, ws, ctx = await _scope(db_session, lane=False)
    rows = await _three(db_session, owner, ws, ctx)
    bundle_id = await _bundle(db_session, ws, ctx, rows[0], rows[1:])
    await _bundles_on(db_session, ctx.id)
    assert await current_bundle_ids(db_session, [bundle_id]) == {bundle_id}

    await _stop_by(cause, db_session, owner, ws, ctx, rows)

    assert await current_bundle_ids(db_session, [bundle_id]) == set()
    response = await _recall(db_session, owner, ws, ctx, _Search(main=[rows[0]], lane=[]))
    assert response.topic_bundles is None


@pytest.mark.asyncio
async def test_a_sleep_retype_of_a_member_does_not_stop_delivery(db_session, jobs_on):
    owner, ws, ctx = await _scope(db_session, lane=False)
    rows = await _three(db_session, owner, ws, ctx)
    bundle_id = await _bundle(db_session, ws, ctx, rows[0], rows[1:])
    await _bundles_on(db_session, ctx.id)
    # A lane pick changes the type and the version, not the text.
    await db_session.execute(
        update(Memory).where(Memory.id == rows[1]).values(type="fact", version=Memory.version + 1)
    )
    await db_session.commit()

    assert await current_bundle_ids(db_session, [bundle_id]) == {bundle_id}
    response = await _recall(db_session, owner, ws, ctx, _Search(main=[rows[0]], lane=[]))
    assert response.topic_bundles is not None
    assert [i.type for i in response.topic_bundles[0].items][1] == "fact"


# ------------------------------------------------------ who, and when


@pytest.mark.asyncio
async def test_another_member_of_a_shared_context_gets_no_bundle(db_session, jobs_on):
    owner, ws, ctx = await _scope(db_session, lane=False)
    other = f"other_{uuid4().hex[:8]}"
    db_session.add(User(email=f"{other}@test.example", user_id=other, name=other, role="user"))
    await db_session.flush()
    db_session.add(WorkspaceMember(workspace_id=ws.id, user_id=other, role=WorkspaceRole.MEMBER))
    await db_session.commit()
    _created.append((other, ws.id))
    rows = await _three(db_session, owner, ws, ctx)
    await _bundle(db_session, ws, ctx, rows[0], rows[1:])
    await _bundles_on(db_session, ctx.id)

    response = await _recall(db_session, other, ws, ctx, _Search(main=[rows[0]], lane=[]))

    assert response.results and response.topic_bundles is None


@pytest.mark.asyncio
async def test_a_member_a_binding_denies_hides_the_bundle(db_session, jobs_on):
    owner, ws, ctx = await _scope(db_session, lane=False)
    rows = await _three(db_session, owner, ws, ctx)
    await _bundle(db_session, ws, ctx, rows[0], rows[1:])
    await _bundles_on(db_session, ctx.id)

    async def deny_one(db, rows_, *, operation, user_id):
        return rows_[1:], 1

    with patch("services.agent_binding_service.filter_memory_rows_by_binding", deny_one):
        response = await _recall(db_session, owner, ws, ctx, _Search(main=[rows[0]], lane=[]))

    assert response.topic_bundles is None


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "request_kw",
    [
        {"filters": {"tags": ["trip"]}},
        {"filters": {"type": "note"}},
        {"order": "date"},
        {"context_ids": "self"},
    ],
)
async def test_a_request_that_narrows_or_reorders_its_page_gets_no_bundle(
    db_session, jobs_on, request_kw
):
    owner, ws, ctx = await _scope(db_session, lane=False)
    rows = await _three(db_session, owner, ws, ctx)
    await _bundle(db_session, ws, ctx, rows[0], rows[1:])
    await _bundles_on(db_session, ctx.id)
    if request_kw.get("context_ids") == "self":
        request_kw = {"context_ids": [ctx.id, ctx.id]}

    with patch("services.topic_bundles._find", AsyncMock()) as find:
        await _recall(db_session, owner, ws, ctx, _Search(main=rows, lane=[]), **request_kw)

    find.assert_not_awaited()


@pytest.mark.asyncio
async def test_the_rest_routes_context_filter_does_not_skip_it(db_session, jobs_on):
    owner, ws, ctx = await _scope(db_session, lane=False)
    rows = await _three(db_session, owner, ws, ctx)
    await _bundle(db_session, ws, ctx, rows[0], rows[1:])
    await _bundles_on(db_session, ctx.id)

    response = await _recall(
        db_session,
        owner,
        ws,
        ctx,
        _Search(main=[rows[0]], lane=[]),
        filters={"context_id": str(ctx.id)},
    )

    assert response.topic_bundles is not None


@pytest.mark.asyncio
@pytest.mark.parametrize("failure", ["error", "timeout"])
async def test_an_error_or_a_timeout_returns_the_page_without_the_key(db_session, jobs_on, failure):
    owner, ws, ctx = await _scope(db_session, lane=False)
    rows = await _three(db_session, owner, ws, ctx)
    await _bundle(db_session, ws, ctx, rows[0], rows[1:])
    await _bundles_on(db_session, ctx.id)

    async def broken(*args, **kwargs):
        if failure == "timeout":
            await asyncio.sleep(10)
        raise RuntimeError("bundle read failed")

    with (
        patch("services.topic_bundles._find", broken),
        patch("services.topic_bundles.TOPIC_BUNDLE_TIMEOUT_SECONDS", 0.05),
    ):
        response = await _recall(db_session, owner, ws, ctx, _Search(main=[rows[0]], lane=[]))

    assert [r.memory_id for r in response.results] == [rows[0]]
    assert response.topic_bundles is None


# --------------------------------------------------------------- the MCP


@pytest.mark.asyncio
async def test_on_mcp_the_bundle_goes_whole_before_any_row_loses_content(db_session, jobs_on):
    from mcp_server.tools.memory import _recall_reply

    owner, ws, ctx = await _scope(db_session, lane=False)
    rows = [
        await _remember(db_session, owner, ws, ctx, f"Trip step {i} " + "y" * 150, "z" * 400)
        for i in range(10)
    ]
    await _bundle(db_session, ws, ctx, rows[0], rows[1:])
    await _bundles_on(db_session, ctx.id)
    response = await _recall(
        db_session, owner, ws, ctx, _Search(main=rows[:3], lane=[]), k=3, full=3
    )
    assert response.topic_bundles is not None

    roomy = _recall_reply(response, ctx, "compact", 20_000)
    assert "topic_bundles" in roomy
    assert list(roomy).index("topic_bundles") > list(roomy).index("count")
    # A budget the page with its content fits, and the page with the bundle does not.
    without = json_chars({k: v for k, v in roomy.items() if k != "topic_bundles"})
    assert json_chars(roomy) - without > 200
    tight = _recall_reply(response, ctx, "compact", without + 100)
    assert "topic_bundles" not in tight
    assert all("content" in item for item in tight["results"])
    assert "full_applied" not in tight and "truncated" not in tight
    minimal = _recall_reply(response, ctx, "minimal", 20_000)
    assert "topic_bundles" not in minimal


def test_the_recall_description_is_not_edited():
    from mcp_server.tools._definitions import get_tool_definitions

    recall = next(t for t in get_tool_definitions() if t["name"] == "recall")
    # The design names the sentence "decline only at confidence.level none/low";
    # the released description words it as below, and it stays as it was.
    assert "none/low suggests an external source" in recall["description"]
    assert "topic_bundle" not in recall["description"]


# ------------------------------------------------------ nothing counted


@pytest.mark.asyncio
async def test_no_memory_row_count_access_counter_or_stamp_moves(db_session, jobs_on):
    owner, ws, ctx = await _scope(db_session, lane=False)
    rows = await _three(db_session, owner, ws, ctx)
    await _bundle(db_session, ws, ctx, rows[0], rows[1:])
    await _bundles_on(db_session, ctx.id)

    context_id = ctx.id

    async def state():
        return (
            await db_session.execute(
                select(
                    Memory.id, Memory.access_count, Memory.first_delivered_at, Memory.last_used_at
                )
                .where(Memory.id.in_(rows[1:]))
                .order_by(Memory.id)
            )
        ).all(), (
            await db_session.execute(
                select(func.count(Memory.id)).where(Memory.context_id == context_id)
            )
        ).scalar_one()

    before = await state()
    response = await _recall(db_session, owner, ws, ctx, _Search(main=[rows[0]], lane=[]))
    assert response.topic_bundles is not None

    assert await state() == before


# ------------------------------------------------------- the Sleep pass


@pytest.mark.asyncio
async def test_a_one_phase_pass_writes_bundles_with_ids_only(db_session, jobs_on):
    from neural.config import NeuralMemoryConfig
    from services.sleep.orchestrator import SleepOrchestrator

    owner, ws, ctx = await _scope(db_session, lane=False)
    await _bundles_on(db_session, ctx.id)
    ctx.sleep_mode = "full"
    await db_session.commit()
    group = await _three(db_session, owner, ws, ctx)
    group.append(await _remember(db_session, owner, ws, ctx, "Trip planning step 3", "x", "note"))
    lone = await _remember(db_session, owner, ws, ctx, "Unrelated memory", "x", "note")
    await _embedded(db_session, [*group, lone])
    by_summary = {}
    for memory_id in [*group, lone]:
        memory = await db_session.get(Memory, memory_id)
        by_summary[memory.summary] = memory_id

    async def embed(summary, **kwargs):
        return [float(list(by_summary).index(summary))], 3

    async def search(**kwargs):
        me = list(by_summary.values())[int(kwargs["query_vector"][0])]
        if me == lone:
            return []
        return [{"id": str(m), "score": 0.8} for m in group if m != me]

    report_holder: dict[str, Any] = {}
    with ExitStack() as stack:
        stack.enter_context(patch("services.sleep.topic_bundle.search_memories_qdrant", search))
        embedding = MagicMock(
            embed_with_usage=AsyncMock(side_effect=embed), provider="p", model="m"
        )
        stack.enter_context(
            patch("services.sleep.topic_bundle.EmbeddingService", return_value=embedding)
        )
        stack.enter_context(
            patch("services.sleep.orchestrator.sleep_suspended", return_value=False)
        )
        stack.enter_context(patch("db.qdrant.get_qdrant_client", return_value=MagicMock()))
        llm = stack.enter_context(patch("services.sleep.orchestrator.LLMService"))
        orchestrator = SleepOrchestrator(db_session)
        await orchestrator.run(
            owner,
            str(ws.id),
            str(ctx.id),
            config=NeuralMemoryConfig(),
            only_phases=frozenset({"topic_bundle"}),
        )
        await db_session.commit()
        report_holder["llm"] = llm

    report = (
        await db_session.execute(select(SleepReport).where(SleepReport.user_id == owner))
    ).scalar_one()
    assert report.status == "completed", report.error_message
    blob = report.consolidation_result["topic_bundle"]
    assert blob["success"] is True and blob["details"]["bundles_written"] == 1
    assert blob["embedding_calls"] >= 1 and report.embedding_calls_made >= 1
    assert report.llm_calls_made == 0
    assert report.consolidation_result["skip_reason"] == "not_requested"
    (bundle,) = (
        (
            await db_session.execute(
                select(SleepTopicBundle).where(SleepTopicBundle.context_id == ctx.id)
            )
        )
        .scalars()
        .all()
    )
    assert 3 <= bundle.member_count <= 12
    assert bundle.report_id == report.id
    (action,) = (
        (await db_session.execute(select(SleepAction).where(SleepAction.report_id == report.id)))
        .scalars()
        .all()
    )
    assert action.action_type == "bundle_write"
    assert set(action.details) == {"bundle_id", "mode", "added_member_ids"}
    # Ids and a mode only: no memory text anywhere in the action.
    assert "Trip" not in str(action.details)

    # rollback_sleep_run's table reverses it.
    from mcp_server.tools.sleep import _UNDO_HANDLERS, NOT_UNDONE_ACTION_TYPES

    assert "bundle_drop" in NOT_UNDONE_ACTION_TYPES
    summary: dict[str, Any] = {}
    ctx_ns = MagicMock(user_id=owner)
    await _UNDO_HANDLERS["bundle_write"](db_session, action, ctx_ns, summary)
    await db_session.commit()
    assert summary == {"bundles_reverted": 1}
    assert await current_bundle_ids(db_session, [bundle.id]) == set()


# ----------------------------------------------------- the list route


@pytest.mark.asyncio
async def test_the_list_route_needs_the_persons_own_credential(db_session, jobs_on):
    from api.routes.context_topic_bundles import list_topic_bundles
    from auth.agent_scope import set_agent_scope
    from utils.exceptions import AuthorizationError

    owner, ws, ctx = await _scope(db_session, lane=False)
    rows = await _three(db_session, owner, ws, ctx)
    bundle_id = await _bundle(db_session, ws, ctx, rows[0], rows[1:])
    user = {"user_id": owner}

    page = await list_topic_bundles(ctx.id, user, db=db_session, limit=20, cursor=None)
    (item,) = page.bundles
    assert item.bundle_id == str(bundle_id) and item.current is True
    assert [i.memory_id for i in item.items] == [str(m) for m in rows]

    set_agent_scope(MagicMock())
    try:
        with pytest.raises(AuthorizationError) as refused:
            await list_topic_bundles(ctx.id, user, db=db_session, limit=20, cursor=None)
    finally:
        set_agent_scope(None)
    assert refused.value.reason == "own_credential_required"


# ------------------------------------------------------------- erasure


@pytest.mark.asyncio
async def test_erasure_removes_the_subjects_bundles_and_its_phase_actions(db_session, jobs_on):
    from services.topic_bundles import erase_subject_bundles

    owner, ws, ctx = await _scope(db_session, lane=False)
    rows = await _three(db_session, owner, ws, ctx)
    bundle_id = await _bundle(db_session, ws, ctx, rows[0], rows[1:])
    report = SleepReport(user_id=owner, workspace_id=ws.id, context_id=ctx.id, status="completed")
    db_session.add(report)
    await db_session.flush()
    db_session.add(
        SleepAction(
            report_id=report.id,
            phase="topic_bundle",
            action_type="bundle_write",
            memory_id=rows[0],
            details={"bundle_id": str(bundle_id)},
        )
    )
    db_session.add(
        SleepAction(
            report_id=report.id, phase="dedup_merge", action_type="merge", memory_id=rows[0]
        )
    )
    await db_session.commit()

    counts = await erase_subject_bundles(db_session, owner)
    await db_session.commit()

    assert counts == {"sleep_topic_bundles": 1, "sleep_topic_bundle_actions": 1}
    left = (
        (
            await db_session.execute(
                select(SleepAction.phase).where(SleepAction.report_id == report.id)
            )
        )
        .scalars()
        .all()
    )
    assert left == ["dedup_merge"]
    assert (
        await db_session.execute(
            select(func.count())
            .select_from(SleepTopicBundleMember)
            .where(SleepTopicBundleMember.bundle_id == bundle_id)
        )
    ).scalar_one() == 0
    # The memories themselves are the erasure's own steps, not this one.
    assert (
        await db_session.execute(select(func.count(Memory.id)).where(Memory.id.in_(rows)))
    ).scalar_one() == 3


def test_erasure_and_user_deletion_call_it_before_the_rows_lose_their_author():
    from pathlib import Path

    src = Path(__file__).resolve().parents[2] / "src" / "services"
    erasure = (src / "account_erasure_service.py").read_text()
    assert erasure.index("erase_subject_bundles(self.db, user_id)") < erasure.index(
        "self._scrub_surviving_memories(user_id)"
    )
    assert erasure.index("erase_subject_bundles(self.db, user_id)") < erasure.index(
        "SleepReport, SleepReport.user_id, user_id"
    )
    deletion = (src / "user_deletion_service.py").read_text()
    assert deletion.index("await erase_subject_bundles(db, user_id)") < deletion.index(
        "delete(Memory).where(Memory.id.in_(locked_ids(Memory, lambda m: (m.user_id == user_id,))))"
    )


def test_both_tables_are_derived():
    from models.data_boundary import DERIVED_MOAT_TABLES

    assert {"sleep_topic_bundles", "sleep_topic_bundle_members"} <= DERIVED_MOAT_TABLES


# ------------------------------------------------ the search-config fields


@pytest.mark.asyncio
async def test_the_search_config_reports_the_switch_and_its_state(db_session, monkeypatch):
    from api.routes.context_search_config import reported_sleep_jobs_state

    owner, ws, ctx = await _scope(db_session, lane=False)
    config = (
        await db_session.execute(
            select(ContextSearchConfig).where(ContextSearchConfig.context_id == ctx.id)
        )
    ).scalar_one()
    off = await reported_sleep_jobs_state(db_session, ctx.id, config)
    assert off["sleep_topic_bundles"] == "off"
    await _bundles_on(db_session, ctx.id)
    await db_session.refresh(config)
    monkeypatch.setattr(get_settings(), "sleep_experimental_jobs_enabled", False)
    assert (await reported_sleep_jobs_state(db_session, ctx.id, config))[
        "sleep_topic_bundles"
    ] == "deployment_off"
    monkeypatch.setattr(get_settings(), "sleep_experimental_jobs_enabled", True)
    with patch("services.plan_suspension.sleep_suspended", return_value=False):
        state = await reported_sleep_jobs_state(db_session, ctx.id, config)
    # The scope's context keeps its default Sleep mode.
    assert state["sleep_topic_bundles"] in ("on", "sleep_off")
