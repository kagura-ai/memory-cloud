"""The user-fact mark as a plan feature (#3076), on Postgres.

With ``USER_FACT_MARK_REQUIRE_PLAN`` on, a workspace whose plan lacks the
``user_fact_mark`` feature is never judged (no model call, no count on the
daily cap, no ledger row, no row or payload write) and its user facts lane
reads ``fact`` rows only; marks stored earlier are kept and read again once
the plan has the feature. With the gate off a free workspace is judged as in
v0.189.0. The plan is the one of the CONTEXT's workspace, read through
``contexts``. Stubbed at the module boundary only: the judge model, the vector
store's payload write, the daily counter's store (an in-memory stand-in for
``db.redis.incrby_counter``; the cap logic around it runs) and, through the
#3014 lane harness, the embedding task, the Redis quota and
``SearchService.hybrid_search``.

Not executed in the local unit run — needs the DB container.

These tests commit, so each deletes what it wrote.
"""

from __future__ import annotations

from types import SimpleNamespace
from unittest.mock import AsyncMock, patch
from uuid import UUID, uuid4

import pytest
from sqlalchemy import delete, update

from db.base import isolated_session
from models.auth import Workspace, WorkspaceMember, WorkspaceRole
from models.schemas import RememberRequest
from services.llm_service import LLMService
from services.memory_service import MemoryService
from services.supersede_verify import embedded_text_digest
from tests.integration.test_3014_user_facts_lane_db import (
    _delete_committed_rows,  # noqa: F401 — autouse fixture
    _remember,
    _run,
    _scope,
    _Search,
    quiet_write,  # noqa: F401 — fixture
)
from tests.integration.test_3068_user_fact_mark_db import (
    KNEE,
    KNEE_BODY,
    _answer,
    _delete_extra_rows,  # noqa: F401 — autouse fixture
    _ledger,
    _link,
    _row,
    _set_mark,
    _user,
)
from utils.user_facts_arm import USER_FACTS_ARM_FILTER_KEY

pytestmark = pytest.mark.usefixtures("quiet_write", "_delete_own_workspaces")

# Workspaces the test's extra users own, beside the #3014 harness's scopes.
_own_workspaces: list[UUID] = []


@pytest.fixture
async def _delete_own_workspaces(db_session, _delete_committed_rows, _delete_extra_rows):  # noqa: F811
    """Delete the extra users' own workspaces before the harnesses' teardowns run."""
    _own_workspaces.clear()
    yield
    await db_session.rollback()
    if _own_workspaces:
        await db_session.execute(
            delete(WorkspaceMember).where(WorkspaceMember.workspace_id.in_(_own_workspaces))
        )
        await db_session.execute(delete(Workspace).where(Workspace.id.in_(_own_workspaces)))
        await db_session.commit()
    _own_workspaces.clear()


class _Counter:
    """The daily counter's store: ``incrby_counter`` over a dict."""

    def __init__(self) -> None:
        self.values: dict[str, int] = {}

    async def __call__(self, key: str, amount: int, ttl: int | None = None) -> int:
        self.values[key] = self.values.get(key, 0) + amount
        return self.values[key]


class _Judge:
    """``mark_memory`` with the mark on, the gate as given, the model, the
    payload write and the counter's store stubbed."""

    def __init__(self, *, gated: bool, counter: _Counter | None = None) -> None:
        self.gated = gated
        self.counter = counter if counter is not None else _Counter()
        self.calls = 0
        self.payloads: list[dict] = []

    async def mark(self, db, memory_id: UUID) -> str:
        from services import user_fact_mark

        async def complete_json(_llm, **kwargs):
            self.calls += 1
            return _answer(True)

        async def payload(**kwargs):
            self.payloads.append(kwargs["payload_updates"])

        async def sessions():
            async with isolated_session(db) as session:
                yield session

        config = SimpleNamespace(
            sleep_llm_provider="openai",
            sleep_llm_model="judge-model",
            sleep_llm_from_managed_lane=False,
        )
        with (
            patch.object(user_fact_mark, "mark_enabled", return_value=True),
            patch("services.user_fact_mark_policy.mark_gated", return_value=self.gated),
            patch("db.redis.incrby_counter", self.counter),
            patch("neural.config.NeuralMemoryConfig.from_db", AsyncMock(return_value=config)),
            patch.object(LLMService, "complete_json", complete_json),
            patch.object(LLMService, "resolve_paid_by", return_value="platform"),
            patch("db.qdrant.update_memory_payload_in_qdrant", payload),
        ):
            return await user_fact_mark.mark_memory(memory_id, session_factory=sessions)


async def _plan(db, ws_id: UUID, plan: str) -> None:
    await db.execute(update(Workspace).where(Workspace.id == ws_id).values(plan_name=plan))
    await db.commit()


async def _lane(db, owner, ws, ctx, lane: list[UUID], *, gated: bool = True):
    search = _Search(main=[], lane=lane)
    with (
        patch("services.user_fact_mark.mark_enabled", return_value=True),
        patch("services.user_fact_mark_policy.mark_gated", return_value=gated),
    ):
        response = await _run(db, owner, ws, ctx, search)
    return [row.memory_id for row in response.user_facts or []], search.lane_calls[0]


async def _scoped(db) -> tuple[str, SimpleNamespace, SimpleNamespace]:
    """A #3014 scope as plain ids (``_row`` expires the session's ORM objects)."""
    owner, ws, ctx = await _scope(db)
    return owner, SimpleNamespace(id=ws.id), SimpleNamespace(id=ctx.id, workspace_id=ws.id)


def _counter_key(ws_id: UUID) -> str:
    from services.user_fact_mark import counter_key

    return counter_key(str(ws_id))


# ------------------------------------------------- the judgement, per plan


@pytest.mark.asyncio
async def test_gate_on_and_a_free_workspace_costs_nothing_and_ignores_stored_marks(db_session):
    owner, ws, ctx = await _scoped(db_session)
    await _plan(db_session, ws.id, "free")
    note = await _remember(db_session, owner, ws, ctx, KNEE, KNEE_BODY, "note")
    # A mark stored before (an earlier entitled period, or the gate set late).
    earlier = await _remember(db_session, owner, ws, ctx, "My back hurts", "Since May", "note")
    await _set_mark(
        db_session,
        earlier,
        value=True,
        digest=embedded_text_digest("My back hurts", "Since May"),
    )
    fact = await _remember(db_session, owner, ws, ctx, "The user is vegetarian", "No meat.")

    judge = _Judge(gated=True)
    assert await judge.mark(db_session, note) == "plan"
    assert await judge.mark(db_session, earlier) == "plan"
    assert judge.calls == 0
    assert await _ledger(db_session, owner) == []
    assert _counter_key(ws.id) not in judge.counter.values
    assert judge.counter.values == {}
    row = await _row(db_session, note)
    assert row.user_fact is None and row.user_fact_digest is None
    # No payload write: the point never gets the key, not even a re-assert.
    assert judge.payloads == []
    # The stored mark is kept, and the lane does not read it.
    assert (await _row(db_session, earlier)).user_fact is True
    ids, call = await _lane(db_session, owner, ws, ctx, [earlier, note, fact])
    assert ids == [fact]
    assert call["filters"] == {"type": "fact"}


@pytest.mark.asyncio
async def test_gate_off_judges_a_free_workspace_as_released(db_session):
    owner, ws, ctx = await _scoped(db_session)
    await _plan(db_session, ws.id, "free")
    note = await _remember(db_session, owner, ws, ctx, KNEE, KNEE_BODY, "note")

    judge = _Judge(gated=False)
    assert await judge.mark(db_session, note) == "marked"
    assert judge.calls == 1
    assert len(await _ledger(db_session, owner)) == 1
    assert judge.counter.values == {_counter_key(ws.id): 1}
    assert judge.payloads == [{"user_fact": True}]
    ids, call = await _lane(db_session, owner, ws, ctx, [note], gated=False)
    assert ids == [note]
    assert call["filters"] == {USER_FACTS_ARM_FILTER_KEY: [owner]}


@pytest.mark.asyncio
async def test_gate_on_and_a_basic_workspace_is_judged(db_session):
    owner, ws, ctx = await _scoped(db_session)
    await _plan(db_session, ws.id, "basic")
    note = await _remember(db_session, owner, ws, ctx, KNEE, KNEE_BODY, "note")

    judge = _Judge(gated=True)
    assert await judge.mark(db_session, note) == "marked"
    assert judge.calls == 1
    assert len(await _ledger(db_session, owner)) == 1
    assert judge.counter.values == {_counter_key(ws.id): 1}
    ids, _call = await _lane(db_session, owner, ws, ctx, [note])
    assert ids == [note]


# --------------------------------------------------------- plan changes


@pytest.mark.asyncio
async def test_a_downgrade_stops_reads_and_writes_and_an_upgrade_restores_them(db_session):
    owner, ws, ctx = await _scoped(db_session)
    await _plan(db_session, ws.id, "basic")
    note = await _remember(db_session, owner, ws, ctx, KNEE, KNEE_BODY, "note")
    fact = await _remember(db_session, owner, ws, ctx, "The user is vegetarian", "No meat.")
    judge = _Judge(gated=True)
    assert await judge.mark(db_session, note) == "marked"

    await _plan(db_session, ws.id, "free")
    later = await _remember(db_session, owner, ws, ctx, "My back hurts", "Since May", "note")
    assert await judge.mark(db_session, later) == "plan"
    ids, _call = await _lane(db_session, owner, ws, ctx, [note, fact])
    assert ids == [fact]
    # The stored mark is never changed by the downgrade.
    assert (await _row(db_session, note)).user_fact is True

    await _plan(db_session, ws.id, "basic")
    ids, _call = await _lane(db_session, owner, ws, ctx, [note, fact])
    assert set(ids) == {note, fact}
    assert judge.calls == 1
    assert len(await _ledger(db_session, owner)) == 1


@pytest.mark.asyncio
async def test_an_upgrade_leaves_rows_written_before_unjudged_until_judged(db_session):
    owner, ws, ctx = await _scoped(db_session)
    await _plan(db_session, ws.id, "free")
    note = await _remember(db_session, owner, ws, ctx, KNEE, KNEE_BODY, "note")
    judge = _Judge(gated=True)
    assert await judge.mark(db_session, note) == "plan"

    await _plan(db_session, ws.id, "basic")
    assert (await _row(db_session, note)).user_fact is None
    assert await judge.mark(db_session, note) == "marked"
    assert (await _row(db_session, note)).user_fact is True
    assert judge.calls == 1


# ----------------------------------------------------- whose plan decides


@pytest.mark.asyncio
async def test_the_contexts_workspace_decides_not_the_readers(db_session):
    """A reader linked to the author, who also owns a workspace on the top
    tier, gets no marked row of a context whose workspace lacks the feature."""
    owner, ws, ctx = await _scoped(db_session)
    await _plan(db_session, ws.id, "free")
    linked = await _user(db_session, ws.id)
    await _link(db_session, owner, linked)
    own_ws = await _own_workspace(db_session, linked, "promax")
    note = await _remember(db_session, owner, ws, ctx, KNEE, KNEE_BODY, "note")
    await _set_mark(db_session, note, value=True, digest=embedded_text_digest(KNEE, KNEE_BODY))
    fact = await _remember(db_session, owner, ws, ctx, "The user is vegetarian", "No meat.")

    ids, call = await _lane(db_session, linked, ws, ctx, [note, fact])
    assert ids == [fact]
    assert call["filters"] == {"type": "fact"}

    await _plan(db_session, ws.id, "basic")
    ids, _call = await _lane(db_session, linked, ws, ctx, [note, fact])
    assert set(ids) == {note, fact}
    assert own_ws != ws.id


@pytest.mark.asyncio
async def test_the_gate_and_the_cost_use_the_same_workspace(db_session):
    """A row written into the context by a member whose own workspace is
    another one carries the context's workspace: the daily cap key and the
    ledger row (``memory.workspace_id``) and the plan read (through
    ``contexts``) name the same workspace."""
    owner, ws, ctx = await _scoped(db_session)
    # A tier with members (the single-member tiers pause a second member).
    await _plan(db_session, ws.id, "pro")
    member = await _user(db_session, ws.id, WorkspaceRole.ADMIN)
    own_ws = await _own_workspace(db_session, member, "free")
    result = await MemoryService(db_session).remember(
        RememberRequest(summary=KNEE, content=KNEE_BODY, type="note", importance=0.6),
        user_id=member,
        client="pytest",
        current_context_id=ctx.id,
        current_workspace_id=own_ws,
    )
    row = await _row(db_session, result.memory_id)
    assert row.workspace_id == ctx.workspace_id == ws.id

    judge = _Judge(gated=True)
    assert await judge.mark(db_session, result.memory_id) == "marked"
    assert judge.counter.values == {_counter_key(ws.id): 1}
    (ledger,) = await _ledger(db_session, member)
    assert ledger.workspace_id == ws.id


async def _own_workspace(db, user_id: str, plan: str) -> UUID:
    """A workspace ``user_id`` owns, deleted by ``_delete_own_workspaces``."""
    ws = Workspace(
        id=uuid4(),
        name=f"facts-own-{uuid4().hex[:8]}",
        plan_name=plan,
        owner_user_id=user_id,
        daily_api_limit=5000,
        weekly_api_limit=25000,
    )
    db.add(ws)
    await db.flush()
    db.add(WorkspaceMember(workspace_id=ws.id, user_id=user_id, role=WorkspaceRole.OWNER))
    await db.commit()
    _own_workspaces.append(ws.id)
    return ws.id
