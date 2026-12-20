"""#3245: the experimental Sleep job switches and one-phase runs, on Postgres.

1. ``job_states`` with the real probes: the private-target rule, the sync
   fence, the creator's write access (a viewer's context is
   ``not_writable``), the plan and the stored Sleep mode.
2. The search-config PUT: a real change of a lane cap writes one
   ``context.updated`` operation-history event naming the field, committed
   with the write; sending the stored value writes none.
3. A one-phase run through the admin trigger's job: the named phase and the
   reindex run, every other phase is in the report as skipped with
   ``not_requested``, and the run completes.

Rows are committed through sessions of their own and deleted by id.
Not executed in the local unit run — needs the DB container.
"""

# ruff: noqa: F811 — the fixtures are shared with test_session_rollback_db
from __future__ import annotations

from collections.abc import AsyncIterator, Iterator
from contextlib import ExitStack
from datetime import timedelta
from typing import Any
from unittest.mock import AsyncMock, MagicMock, patch
from uuid import UUID, uuid4

import pytest
import pytest_asyncio
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from config.settings import get_settings
from models.auth import Context, ShareKey, Workspace
from models.config import ContextSearchConfig
from models.operation_history import OperationHistory
from models.schemas import ContextSearchConfigUpdate
from models.sleep import SleepReport
from services import sleep_jobs_policy
from tests.integration._turn_world import TurnWorld
from tests.integration.test_session_rollback_db import (  # noqa: F401 — fixtures
    World,
    _stubs,
    world,
)
from utils.datetime import utcnow

pytestmark = pytest.mark.asyncio(loop_scope="session")

_BASE = {
    "semantic_weight": 0.6,
    "bm25_weight": 0.4,
    "fetch_factor": 3,
    "use_rerank": False,
    "reranker_provider": "voyage",
    "reranker_model": "rerank-2",
}


@pytest_asyncio.fixture(loop_scope="session")
async def turns(async_engine) -> AsyncIterator[TurnWorld]:
    w = TurnWorld(async_sessionmaker(async_engine, class_=AsyncSession, expire_on_commit=False))
    try:
        yield w
    finally:
        await w.cleanup()


@pytest.fixture
def jobs_on(monkeypatch) -> None:
    monkeypatch.setattr(get_settings(), "sleep_experimental_jobs_enabled", True)


async def _config(turns: TurnWorld, ctx: UUID, **fields: Any) -> None:
    from repositories.config_repository import search_config_defaults

    async with turns.maker() as db:
        db.add(
            ContextSearchConfig(
                context_id=ctx, **{**search_config_defaults(get_settings()), **fields}
            )
        )
        await db.commit()


async def _states(turns: TurnWorld, ctx: UUID) -> dict[str, str]:
    async with turns.maker() as db:
        context = await db.get(Context, ctx)
        assert context is not None
        workspace = await db.get(Workspace, context.workspace_id)
        config = await db.scalar(
            select(ContextSearchConfig).where(ContextSearchConfig.context_id == ctx)
        )
        return await sleep_jobs_policy.job_states(db, context, workspace, config)


_ALL_ON = {
    "user_facts_lane": True,
    "sleep_lane_picker": True,
    "sleep_lane_questions": True,
    "sleep_topic_bundles": "timeline",
}


def _expect(lane: str, bundles: str = "on") -> dict[str, str]:
    return {
        "sleep_lane_picker": lane,
        "sleep_lane_questions": lane,
        "sleep_topic_bundles": bundles,
    }


# --------------------------------------------------------------- job_states


async def test_a_private_context_of_its_owner_is_on(turns, jobs_on):
    owner = await turns.user("jobs")
    ws = await turns.workspace(owner)
    ctx = await turns.context(ws, owner, sleep_mode="full")
    await _config(turns, ctx, **_ALL_ON)

    assert await _states(turns, ctx) == _expect("on")


async def test_the_stored_defaults_are_off(turns, jobs_on):
    owner = await turns.user("jobs")
    ws = await turns.workspace(owner)
    ctx = await turns.context(ws, owner, sleep_mode="full")
    await _config(turns, ctx, user_facts_lane=True)

    assert await _states(turns, ctx) == _expect("off", "off")
    async with turns.maker() as db:
        row = await db.scalar(
            select(ContextSearchConfig).where(ContextSearchConfig.context_id == ctx)
        )
        assert (row.sleep_lane_picker, row.sleep_lane_questions, row.sleep_topic_bundles) == (
            False,
            False,
            "off",
        )
        assert sleep_jobs_policy.stored_jobs(row) == sleep_jobs_policy.ALL_OFF


async def test_the_deployment_switch_off_is_deployment_off(turns):
    owner = await turns.user("jobs")
    ws = await turns.workspace(owner)
    ctx = await turns.context(ws, owner, sleep_mode="full")
    await _config(turns, ctx, **_ALL_ON)

    assert await _states(turns, ctx) == _expect("deployment_off", "deployment_off")


async def test_a_context_outside_full_mode_is_sleep_off(turns, jobs_on):
    owner = await turns.user("jobs")
    ws = await turns.workspace(owner)
    ctx = await turns.context(ws, owner, sleep_mode="edges_only")
    await _config(turns, ctx, **_ALL_ON)

    assert await _states(turns, ctx) == _expect("sleep_off", "sleep_off")


async def test_a_plan_without_sleep_is_sleep_off(turns, jobs_on):
    owner = await turns.user("jobs")
    ws = await turns.workspace(owner, plan="free")
    ctx = await turns.context(ws, owner, sleep_mode="full")
    await _config(turns, ctx, **_ALL_ON)

    assert await _states(turns, ctx) == _expect("sleep_off", "sleep_off")


async def test_a_shared_context_is_not_private_for_the_lane_jobs(turns, jobs_on):
    owner = await turns.user("jobs")
    ws = await turns.workspace(owner)
    ctx = await turns.context(ws, owner, sleep_mode="full", is_private=False)
    await _config(turns, ctx, **_ALL_ON)

    assert await _states(turns, ctx) == _expect("not_private")


async def _share_key(turns: TurnWorld, ctx: UUID, user: str, **fields: Any) -> None:
    async with turns.maker() as db:
        db.add(
            ShareKey(
                key_hash=uuid4().hex + uuid4().hex,
                key_prefix="sk_test",
                name=f"k-{uuid4().hex[:6]}",
                user_id=user,
                context_id=ctx,
                **{"expires_at": utcnow() + timedelta(days=7), **fields},
            )
        )
        await db.commit()


async def test_a_live_share_key_is_not_private_for_the_lane_jobs(turns, jobs_on):
    owner = await turns.user("jobs")
    ws = await turns.workspace(owner)
    ctx = await turns.context(ws, owner, sleep_mode="full")
    await _config(turns, ctx, **_ALL_ON)
    await _share_key(turns, ctx, owner)

    assert await _states(turns, ctx) == _expect("not_private")


async def test_a_revoked_or_expired_share_key_leaves_the_lane_jobs_on(turns, jobs_on):
    owner = await turns.user("jobs")
    ws = await turns.workspace(owner)
    ctx = await turns.context(ws, owner, sleep_mode="full")
    await _config(turns, ctx, **_ALL_ON)
    await _share_key(turns, ctx, owner, revoked_at=utcnow())
    await _share_key(turns, ctx, owner, expires_at=utcnow() - timedelta(minutes=1))

    assert await _states(turns, ctx) == _expect("on")


async def test_the_lane_off_is_lane_off(turns, jobs_on):
    owner = await turns.user("jobs")
    ws = await turns.workspace(owner)
    ctx = await turns.context(ws, owner, sleep_mode="full")
    await _config(turns, ctx, **{**_ALL_ON, "user_facts_lane": False})

    assert await _states(turns, ctx) == _expect("lane_off")


async def test_a_viewers_context_is_not_writable(turns, jobs_on):
    owner = await turns.user("jobs")
    viewer = await turns.user("jobs-viewer")
    ws = await turns.workspace(owner)
    await turns.member(ws, viewer, role="viewer")
    ctx = await turns.context(ws, viewer, sleep_mode="full")
    await _config(turns, ctx, **_ALL_ON)

    assert await _states(turns, ctx) == _expect("not_writable")


# ------------------------------------------------------------- history


async def _put(turns: TurnWorld, ctx: UUID, user: str, **fields: Any) -> None:
    from api.routes.context_search_config import update_context_search_config

    async with turns.maker() as db:
        await update_context_search_config(
            ctx, ContextSearchConfigUpdate(**_BASE, **fields), {"user_id": user}, db=db
        )


async def _events(turns: TurnWorld, ctx: UUID) -> list[OperationHistory]:
    async with turns.maker() as db:
        return list(
            (
                await db.execute(select(OperationHistory).where(OperationHistory.context_id == ctx))
            ).scalars()
        )


async def test_a_cap_change_writes_one_history_event_and_the_stored_value_none(turns):
    owner = await turns.user("jobs")
    ws = await turns.workspace(owner)
    ctx = await turns.context(ws, owner, sleep_mode="full")
    await _config(turns, ctx, user_facts_lane=True, user_facts_lane_chars=4000)

    await _put(turns, ctx, owner, user_facts_lane_rows=5, user_facts_lane_chars=4000)

    events = await _events(turns, ctx)
    assert [(e.operation, e.changed_fields, e.actor_user_id) for e in events] == [
        ("context.updated", ["user_facts_lane_rows"], owner)
    ]
    async with turns.maker() as db:
        stored = await db.scalar(
            select(ContextSearchConfig.user_facts_lane_rows).where(
                ContextSearchConfig.context_id == ctx
            )
        )
    assert stored == 5

    # Sending the stored values again is no change and writes no event.
    await _put(turns, ctx, owner, user_facts_lane_rows=5, user_facts_lane_chars=4000)
    assert len(await _events(turns, ctx)) == 1

    # Clearing a cap is a change.
    await _put(turns, ctx, owner, user_facts_lane_chars=None)
    assert sorted(tuple(e.changed_fields) for e in await _events(turns, ctx)) == [
        ("user_facts_lane_chars",),
        ("user_facts_lane_rows",),
    ]


async def test_the_questions_switch_is_set_and_reported_through_the_put(turns, jobs_on):
    """#3245 PR 5: ``sleep_lane_questions`` is a REST field: an owner's change is
    stored, named in one history event, and its state is in the response."""
    from api.routes.context_search_config import update_context_search_config

    owner = await turns.user("jobs")
    ws = await turns.workspace(owner)
    ctx = await turns.context(ws, owner, sleep_mode="full")
    await _config(turns, ctx, user_facts_lane=True)

    async with turns.maker() as db:
        response = await update_context_search_config(
            ctx,
            ContextSearchConfigUpdate(**_BASE, sleep_lane_questions=True),
            {"user_id": owner},
            db=db,
        )
    assert response.sleep_lane_questions is True
    assert response.sleep_jobs_state == {
        "sleep_lane_picker": "off",
        "sleep_lane_questions": "on",
        "sleep_topic_bundles": "off",
    }
    events = await _events(turns, ctx)
    assert [e.changed_fields for e in events] == [["sleep_lane_questions"]]
    async with turns.maker() as db:
        stored = await db.scalar(
            select(ContextSearchConfig.sleep_lane_questions).where(
                ContextSearchConfig.context_id == ctx
            )
        )
    assert stored is True


# ---------------------------------------------------------- one-phase run


@pytest.fixture(autouse=True)
def _vector_client() -> Iterator[MagicMock]:
    fake = MagicMock()
    fake.delete = AsyncMock()
    with (
        patch("db.qdrant.get_qdrant_client", return_value=fake),
        patch("db.qdrant._active_store", return_value=None),
    ):
        yield fake


async def test_a_one_phase_run_runs_that_phase_and_the_reindex(world: World, _stubs) -> None:
    from api.routes.admin_sleep import _run_sleep_job

    context = await world.session.get(Context, world.context_id)
    assert context is not None
    context.sleep_mode = "full"
    report = SleepReport(
        user_id=world.owner, workspace_id=world.workspace_id, context_id=world.context_id
    )
    world.session.add(report)
    await world.session.commit()
    report_id = report.id

    async def get_db() -> AsyncIterator[Any]:
        yield world.session

    with ExitStack() as stack:
        stack.enter_context(patch("db.base.get_db", get_db))
        stack.enter_context(
            patch("services.sleep.orchestrator.sleep_suspended", return_value=False)
        )
        await _run_sleep_job(
            report_id,
            world.owner,
            str(world.workspace_id),
            str(world.context_id),
            only_phases=frozenset({"forget_retention"}),
        )

    world.session.expire_all()
    done = await world.session.get(SleepReport, report_id)
    assert done is not None
    assert done.status == "completed", done.error_message
    for blob in (done.edge_discovery_result, done.dedup_result, done.importance_result):
        assert blob["skipped"] is True and blob["skip_reason"] == "not_requested"
    assert done.consolidation_result["skip_reason"] == "not_requested"
    retention = done.merge_retention_result
    assert retention["skip_reason"] == "not_requested"
    assert retention["measurement_retention"]["skip_reason"] == "not_requested"
    # The requested phase ran and reported its own outcome (with no window
    # configured it reports itself skipped for that reason, not this one).
    assert retention["forget_retention"]["skip_reason"] != "not_requested"
    assert retention["forget_retention"]["success"] is True
    assert done.reindex_result is not None and done.reindex_result["skipped"] is False
    assert done.llm_calls_made == 0
