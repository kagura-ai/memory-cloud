"""A suggestion whose target another memory already replaced (#3210), on Postgres.

A fact saved twice (A and a paraphrase A' carrying ``supersede_candidate`` →
A) and replaced once (B with ``supersedes=A``) used to leave A' current next
to B, and accepting A''s suggestion added a second superseder of A. Now:

* ``services.supersede_successor.target_successors`` tells whether a
  carrier's target has a live superseder other than the carrier, and which
  memory heads that chain;
* recall / reference show it as ``supersede_candidate.target_superseded_by``
  and ``acceptance.reason = "target_superseded"``;
* the accept is refused (409, ``SupersedeTargetError``), as is Sleep's apply;
* ``remember(supersedes=X)`` lists the memories still current for X as
  ``supersede_sibling`` lint entries.

Stubbed at the module boundary only: ``search_service.hybrid_search`` (the
candidate pool) and, for writes, the embedding task and the quota service.
"""

from __future__ import annotations

from datetime import timedelta
from typing import Any
from unittest.mock import AsyncMock
from uuid import UUID, uuid4

import pytest
from sqlalchemy import func, select, update

from models.auth import Context, User
from models.memory import EDGE_ORIGIN_DECLARED, EDGE_TYPE_SUPERSEDES, Memory, NeuralMemoryEdge
from models.schemas import RecallRequest, RememberRequest, UpdateMemoryRequest
from services.memory_service import MemoryService
from services.supersede_successor import MAX_CHAIN_DEPTH, target_successors
from tests.integration.test_2308_accept_supersede_candidate_db import (
    _scope,
    _store,
    _write,
    quiet_write,  # noqa: F401  (the fixture, applied to every test below)
)
from tests.integration.test_identity_link_writes_db import _seed
from utils.datetime import utcnow
from utils.exceptions import SupersedeTargetError

# remember() runs without its embedding task and Redis quota.
pytestmark = pytest.mark.usefixtures("quiet_write")


async def _mem(
    db,
    ctx: Context,
    author: User,
    *,
    age_minutes: int,
    summary: str = "a summary long enough",
    candidate: UUID | None = None,
) -> UUID:
    memory = Memory(
        id=uuid4(),
        user_id=author.user_id,
        workspace_id=ctx.workspace_id,
        context_id=ctx.id,
        summary=summary,
        content=summary,
        type="note",
        client="pytest",
        embedding_status="success",
        created_at=utcnow() - timedelta(minutes=age_minutes),
        supersede_candidate=(
            {"memory_id": str(candidate), "similarity": 0.93, "detected_at": "2026-12-01T00:00:00Z"}
            if candidate is not None
            else None
        ),
    )
    db.add(memory)
    await db.flush()
    return memory.id


async def _supersede(db, ctx: Context, author: User, newer: UUID, older: UUID, **extra: Any):
    db.add(
        NeuralMemoryEdge(
            user_id=author.user_id,
            src_id=newer,
            dst_id=older,
            edge_type=EDGE_TYPE_SUPERSEDES,
            weight=1.0,
            confidence=1.0,
            workspace_id=ctx.workspace_id,
            context_id=ctx.id,
            origin=extra.pop("origin", EDGE_ORIGIN_DECLARED),
            **extra,
        )
    )
    await db.flush()


async def _delete(db, memory_id: UUID) -> None:
    await db.execute(update(Memory).where(Memory.id == memory_id).values(deleted_at=utcnow()))
    await db.flush()


# --------------------------------------------------------------------------
# target_successors: the chain walk
# --------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_no_superseder_and_only_the_carrier_give_no_entry(db_session):
    a, _, _, ctx, _ = await _seed(db_session, private=False, link=False)
    x = await _mem(db_session, ctx, a, age_minutes=30)
    carrier = await _mem(db_session, ctx, a, age_minutes=20, candidate=x)
    assert await target_successors(db_session, {carrier: x}) == {}

    # The carrier already supersedes the target: an accept adds nothing.
    other = await _mem(db_session, ctx, a, age_minutes=10)
    await _supersede(db_session, ctx, a, carrier, x)
    await _supersede(db_session, ctx, a, other, x)
    assert await target_successors(db_session, {carrier: x}) == {}


@pytest.mark.asyncio
async def test_the_head_of_the_chain_is_reported(db_session):
    a, _, _, ctx, _ = await _seed(db_session, private=False, link=False)
    x = await _mem(db_session, ctx, a, age_minutes=50)
    carrier = await _mem(db_session, ctx, a, age_minutes=40, candidate=x)
    b = await _mem(db_session, ctx, a, age_minutes=30)
    c = await _mem(db_session, ctx, a, age_minutes=20)
    await _supersede(db_session, ctx, a, b, x)
    assert await target_successors(db_session, {carrier: x}) == {carrier: b}
    await _supersede(db_session, ctx, a, c, b)
    assert await target_successors(db_session, {carrier: x}) == {carrier: c}


@pytest.mark.asyncio
async def test_the_newest_superseder_is_followed_at_every_hop(db_session):
    a, _, _, ctx, _ = await _seed(db_session, private=False, link=False)
    x = await _mem(db_session, ctx, a, age_minutes=50)
    carrier = await _mem(db_session, ctx, a, age_minutes=45, candidate=x)
    older_b = await _mem(db_session, ctx, a, age_minutes=40)
    newer_b = await _mem(db_session, ctx, a, age_minutes=30)
    tail = await _mem(db_session, ctx, a, age_minutes=10)
    await _supersede(db_session, ctx, a, older_b, x)
    await _supersede(db_session, ctx, a, newer_b, x)
    await _supersede(db_session, ctx, a, tail, older_b)  # not on the newest path
    assert await target_successors(db_session, {carrier: x}) == {carrier: newer_b}


@pytest.mark.asyncio
async def test_a_deleted_superseder_breaks_the_chain(db_session):
    a, _, _, ctx, _ = await _seed(db_session, private=False, link=False)
    x = await _mem(db_session, ctx, a, age_minutes=50)
    carrier = await _mem(db_session, ctx, a, age_minutes=40, candidate=x)
    b = await _mem(db_session, ctx, a, age_minutes=30)
    c = await _mem(db_session, ctx, a, age_minutes=20)
    await _supersede(db_session, ctx, a, b, x)
    await _supersede(db_session, ctx, a, c, b)

    await _delete(db_session, c)
    assert await target_successors(db_session, {carrier: x}) == {carrier: b}
    # X <- B (deleted) <- C: X is current again.
    await _delete(db_session, b)
    assert await target_successors(db_session, {carrier: x}) == {}


@pytest.mark.asyncio
async def test_the_head_may_be_the_carrier_itself(db_session):
    a, _, _, ctx, _ = await _seed(db_session, private=False, link=False)
    x = await _mem(db_session, ctx, a, age_minutes=50)
    b = await _mem(db_session, ctx, a, age_minutes=40)
    carrier = await _mem(db_session, ctx, a, age_minutes=30, candidate=x)
    await _supersede(db_session, ctx, a, b, x)
    await _supersede(db_session, ctx, a, carrier, b)
    assert await target_successors(db_session, {carrier: x}) == {carrier: carrier}


@pytest.mark.asyncio
async def test_a_cycle_heads_at_the_last_unvisited_memory(db_session):
    a, _, _, ctx, _ = await _seed(db_session, private=False, link=False)
    x = await _mem(db_session, ctx, a, age_minutes=50)
    carrier = await _mem(db_session, ctx, a, age_minutes=45, candidate=x)
    b = await _mem(db_session, ctx, a, age_minutes=40)
    c = await _mem(db_session, ctx, a, age_minutes=30)
    await _supersede(db_session, ctx, a, b, x)
    await _supersede(db_session, ctx, a, c, b)
    await _supersede(db_session, ctx, a, b, c)
    assert await target_successors(db_session, {carrier: x}) == {carrier: c}


@pytest.mark.asyncio
async def test_a_chain_past_the_depth_bound_is_still_replaced_with_no_head(db_session):
    a, _, _, ctx, _ = await _seed(db_session, private=False, link=False)
    x = await _mem(db_session, ctx, a, age_minutes=10_000)
    carrier = await _mem(db_session, ctx, a, age_minutes=9_999, candidate=x)
    previous = x
    chain: list[UUID] = []
    for i in range(MAX_CHAIN_DEPTH + 1):
        node = await _mem(db_session, ctx, a, age_minutes=9_000 - i)
        await _supersede(db_session, ctx, a, node, previous)
        chain.append(node)
        previous = node
    assert await target_successors(db_session, {carrier: x}) == {carrier: None}

    # Exactly at the bound the head is known.
    await _delete(db_session, chain[-1])
    assert await target_successors(db_session, {carrier: x}) == {carrier: chain[-2]}


@pytest.mark.asyncio
async def test_any_author_and_sleep_links_count(db_session):
    from models.memory import EDGE_ORIGIN_SEMANTIC, EDGE_SOURCE_SLEEP_SUPERSEDE_APPLY

    a, b_user, _, ctx, _ = await _seed(db_session, private=False, link=False)
    x = await _mem(db_session, ctx, a, age_minutes=50)
    carrier = await _mem(db_session, ctx, a, age_minutes=40, candidate=x)
    by_other = await _mem(db_session, ctx, b_user, age_minutes=30)
    await _supersede(
        db_session,
        ctx,
        b_user,
        by_other,
        x,
        origin=EDGE_ORIGIN_SEMANTIC,
        edge_metadata={"source": EDGE_SOURCE_SLEEP_SUPERSEDE_APPLY, "report_id": str(uuid4())},
    )
    assert await target_successors(db_session, {carrier: x}) == {carrier: by_other}


@pytest.mark.asyncio
async def test_many_pairs_are_answered_together(db_session):
    a, _, _, ctx, _ = await _seed(db_session, private=False, link=False)
    x = await _mem(db_session, ctx, a, age_minutes=50)
    y = await _mem(db_session, ctx, a, age_minutes=50)
    first = await _mem(db_session, ctx, a, age_minutes=40, candidate=x)
    second = await _mem(db_session, ctx, a, age_minutes=40, candidate=x)
    free = await _mem(db_session, ctx, a, age_minutes=40, candidate=y)
    b = await _mem(db_session, ctx, a, age_minutes=30)
    await _supersede(db_session, ctx, a, b, x)
    assert await target_successors(db_session, {first: x, second: x, free: y}) == {
        first: b,
        second: b,
    }
    assert await target_successors(db_session, {}) == {}


# --------------------------------------------------------------------------
# End to end: remember(supersedes=) hint, recall annotation, accept refusal
# --------------------------------------------------------------------------


def _cand(target: UUID) -> dict[str, Any]:
    return {"memory_id": str(target), "similarity": 0.93, "detected_at": "2026-12-01T00:00:00Z"}


async def _replace(db, owner, ws, ctx, summary: str, supersedes: UUID):
    return await MemoryService(db).remember(
        RememberRequest(
            summary=summary, content=summary, type="fact", importance=0.5, supersedes=supersedes
        ),
        user_id=owner,
        client="pytest",
        current_context_id=ctx.id,
        current_workspace_id=ws.id,
    )


async def _recall_rows(db, owner, ws, ctx, pool: list[UUID], **request: Any):
    svc = MemoryService(db)
    svc.search_service.hybrid_search = AsyncMock(  # type: ignore[method-assign]
        return_value=[{"id": str(m), "score": 0.9 - 0.01 * i} for i, m in enumerate(pool)]
    )
    response = await svc.recall(
        RecallRequest(query="breakfast time", k=10, **request),
        user_id=owner,
        current_context_id=ctx.id,
        current_workspace_id=ws.id,
    )
    return {r.memory_id: r for r in response.results}


async def _accept(db, owner, ws, ctx, memory_id: UUID):
    return await MemoryService(db).update_memory(
        UpdateMemoryRequest(memory_id=memory_id, accept_supersede_candidate=True),
        user_id=owner,
        client="pytest",
        current_context_id=ctx.id,
        current_workspace_id=ws.id,
    )


async def _superseder_count(db, older: UUID) -> int:
    return (
        await db.execute(
            select(func.count())
            .select_from(NeuralMemoryEdge)
            .where(
                NeuralMemoryEdge.dst_id == older,
                NeuralMemoryEdge.edge_type == EDGE_TYPE_SUPERSEDES,
            )
        )
    ).scalar_one()


def _siblings(response) -> list[dict[str, Any]]:
    return [
        hint.model_dump(exclude_none=True)
        for hint in response.lint
        if hint.code == "supersede_sibling"
    ]


@pytest.mark.asyncio
async def test_the_issue_scenario_end_to_end(db_session):
    owner, ws, ctx = await _scope(db_session)
    a = await _write(db_session, owner, ws, ctx, "Breakfast is at 7 every morning.", age_days=3)
    a2 = await _write(db_session, owner, ws, ctx, "Every morning breakfast is at 7.", age_days=2)
    await _store(db_session, a2, _cand(a))

    b = await _replace(db_session, owner, ws, ctx, "Moved breakfast from 7 to 8.", a)

    siblings = _siblings(b)
    assert [s["subject"] for s in siblings] == [str(a2)]
    assert siblings[0]["summary"] == "Every morning breakfast is at 7."
    assert f'create_edge(source_id="{b.memory_id}", target_id="{a2}"' in siblings[0]["hint"]

    rows = await _recall_rows(db_session, owner, ws, ctx, [b.memory_id, a2, a])
    assert a not in rows  # shadowed by B
    candidate = rows[a2].supersede_candidate
    assert candidate is not None and candidate.memory_id == a
    assert candidate.target_superseded_by == b.memory_id
    assert candidate.acceptance is not None
    assert candidate.acceptance.model_dump(exclude_none=True) == {
        "allowed": False,
        "reason": "target_superseded",
    }
    # The MCP rows drop None: the key is on this row only.
    dumped = rows[a2].model_dump(mode="json", exclude_none=True)["supersede_candidate"]
    assert dumped["target_superseded_by"] == str(b.memory_id)

    with pytest.raises(SupersedeTargetError) as refused:
        await _accept(db_session, owner, ws, ctx, a2)
    await db_session.rollback()
    await db_session.refresh(ws)
    await db_session.refresh(ctx)
    assert refused.value.reason == "target_superseded"
    assert refused.value.target_superseded_by == b.memory_id
    assert refused.value.details == {
        "reason": "target_superseded",
        "target_superseded_by": str(b.memory_id),
    }
    assert await _superseder_count(db_session, a) == 1
    # The refused accept left recall as it was: same rows, order and suggestion.
    after = await _recall_rows(db_session, owner, ws, ctx, [b.memory_id, a2, a])
    assert list(after) == list(rows)
    assert after[a2].supersede_candidate == candidate

    # The remedy the hint names: B supersedes A' too, and only B stays.
    from tests.integration.test_2427_supersede_acceptance_db import _declare

    owner_user = (await db_session.execute(select(User).where(User.user_id == owner))).scalar_one()
    await _declare(
        db_session,
        owner_user,
        ws,
        ctx,
        b.memory_id,
        a2,
        edge_type=EDGE_TYPE_SUPERSEDES,
        weight=1.0,
        confidence=1.0,
    )
    rows = await _recall_rows(db_session, owner, ws, ctx, [b.memory_id, a2, a])
    assert list(rows) == [b.memory_id]


@pytest.mark.asyncio
async def test_a_memory_replaced_twice_lists_the_first_replacement(db_session):
    owner, ws, ctx = await _scope(db_session)
    x = await _write(db_session, owner, ws, ctx, "The office opens at nine.", age_days=3)
    first = await _replace(db_session, owner, ws, ctx, "The office opens at ten now.", x)
    assert _siblings(first) == []

    second = await _replace(db_session, owner, ws, ctx, "The office opens at eleven now.", x)

    siblings = _siblings(second)
    assert [s["subject"] for s in siblings] == [str(first.memory_id)]
    assert "also replaces" in siblings[0]["hint"]

    # The read side agrees: a carrier naming X sees the newest as current.
    carrier = await _write(db_session, owner, ws, ctx, "Office opening time is nine.", age_days=1)
    await _store(db_session, carrier, _cand(x))
    rows = await _recall_rows(db_session, owner, ws, ctx, [carrier])
    assert rows[carrier].supersede_candidate.target_superseded_by == second.memory_id


# --------------------------------------------------------------------------
# A head the caller may not see is not named (read and accept)
# --------------------------------------------------------------------------


async def _other_context(db, ws, owner: str) -> Context:
    ctx = Context(
        id=uuid4(),
        workspace_id=ws.id,
        name=f"other-{uuid4().hex[:8]}",
        created_by=owner,
        is_private=False,
    )
    db.add(ctx)
    await db.commit()
    return ctx


async def _hidden_case(db, how: str):
    """A, A' (suggesting A) and a successor of A the caller may not see."""
    owner, ws, ctx = await _scope(db)
    owner_user = (await db.execute(select(User).where(User.user_id == owner))).scalar_one()
    a = await _mem(db, ctx, owner_user, age_minutes=60)
    a2 = await _mem(db, ctx, owner_user, age_minutes=50, candidate=a)
    home = await _other_context(db, ws, owner) if how == "other_context" else ctx
    successor = await _mem(db, home, owner_user, age_minutes=40)
    await _supersede(db, home, owner_user, successor, a)
    if how == "connector":
        await db.execute(
            update(Memory).where(Memory.id == successor).values(source_type="connector")
        )
    await db.commit()
    await db.refresh(ws)
    await db.refresh(ctx)
    return owner, ws, ctx, a, a2, successor


@pytest.mark.asyncio
@pytest.mark.parametrize("how", ["other_context", "binding"])
async def test_an_invisible_successor_is_not_named_on_read_or_accept(db_session, how):
    from contextlib import ExitStack
    from unittest.mock import patch

    owner, ws, ctx, a, a2, successor = await _hidden_case(db_session, how)

    async def deny_heads(db, rows, *, operation, user_id):
        return [r for r in rows if r.id != successor], 1

    with ExitStack() as stack:
        if how == "binding":
            stack.enter_context(
                patch("services.agent_binding_service.filter_memory_rows_by_binding", deny_heads)
            )
        rows = await _recall_rows(db_session, owner, ws, ctx, [a2])
        candidate = rows[a2].supersede_candidate
        assert candidate.acceptance.reason == "target_superseded"
        assert candidate.target_superseded_by is None
        assert (
            "target_superseded_by"
            not in rows[a2].model_dump(exclude_none=True)["supersede_candidate"]
        )

        with pytest.raises(SupersedeTargetError) as refused:
            await _accept(db_session, owner, ws, ctx, a2)
        await db_session.rollback()
    assert refused.value.target_superseded_by is None
    assert refused.value.details == {"reason": "target_superseded"}
    assert await _superseder_count(db_session, a) == 1


@pytest.mark.asyncio
async def test_a_head_outside_the_trusted_filter_is_not_named(db_session):
    from services.supersede_successor import visible_heads

    owner, ws, ctx, _a, a2, successor = await _hidden_case(db_session, "connector")
    await db_session.execute(
        update(Context).where(Context.id == ctx.id).values(trust_tier="trusted")
    )
    await db_session.commit()
    carrier = (await db_session.execute(select(Memory).where(Memory.id == a2))).scalar_one()

    trusted = await visible_heads(
        db_session,
        {a2: successor},
        {a2: carrier},
        filters={"trust_tier": "trusted"},
        user_id=owner,
    )
    unfiltered = await visible_heads(
        db_session, {a2: successor}, {a2: carrier}, filters=None, user_id=owner
    )

    assert trusted == {}
    assert unfiltered == {a2: successor}


@pytest.mark.asyncio
async def test_a_viewer_sees_the_successor_too(db_session):
    """``target_superseded_by`` is set whatever the acceptance reason."""
    from tests.integration.test_2427_supersede_acceptance_db import _viewer

    owner, ws, ctx = await _scope(db_session)
    owner_user = (await db_session.execute(select(User).where(User.user_id == owner))).scalar_one()
    a = await _mem(db_session, ctx, owner_user, age_minutes=60)
    a2 = await _mem(db_session, ctx, owner_user, age_minutes=50, candidate=a)
    b = await _mem(db_session, ctx, owner_user, age_minutes=40)
    await _supersede(db_session, ctx, owner_user, b, a)
    await db_session.commit()
    viewer = await _viewer(db_session, ws)

    rows = await _recall_rows(db_session, viewer.user_id, ws, ctx, [a2])

    candidate = rows[a2].supersede_candidate
    assert candidate.acceptance.reason == "not_writable"
    assert candidate.target_superseded_by == b


@pytest.mark.asyncio
@pytest.mark.parametrize("request_extra", [{"include_superseded": True}, {"order": "date"}])
async def test_include_superseded_and_date_order_rows_carry_the_successor(
    db_session, request_extra
):
    owner, ws, ctx = await _scope(db_session)
    owner_user = (await db_session.execute(select(User).where(User.user_id == owner))).scalar_one()
    a = await _mem(db_session, ctx, owner_user, age_minutes=60)
    a2 = await _mem(db_session, ctx, owner_user, age_minutes=50, candidate=a)
    b = await _mem(db_session, ctx, owner_user, age_minutes=40)
    c = await _mem(db_session, ctx, owner_user, age_minutes=30)
    await _supersede(db_session, ctx, owner_user, b, a)
    await _supersede(db_session, ctx, owner_user, c, b)
    await db_session.commit()

    rows = await _recall_rows(db_session, owner, ws, ctx, [c, b, a2, a], **request_extra)

    # superseded_by is the direct superseder, target_superseded_by the head.
    assert rows[a2].supersede_candidate.target_superseded_by == c
    if request_extra.get("include_superseded"):
        assert rows[a].superseded_by == b
        assert rows[b].superseded_by == c


@pytest.mark.asyncio
async def test_reference_reports_the_successor(db_session):
    owner, ws, ctx = await _scope(db_session)
    owner_user = (await db_session.execute(select(User).where(User.user_id == owner))).scalar_one()
    a = await _mem(db_session, ctx, owner_user, age_minutes=60)
    a2 = await _mem(db_session, ctx, owner_user, age_minutes=50, candidate=a)
    b = await _mem(db_session, ctx, owner_user, age_minutes=40)
    await _supersede(db_session, ctx, owner_user, b, a)
    await db_session.commit()

    referenced = await MemoryService(db_session).reference(a2, owner)

    candidate = referenced.supersede_candidate
    assert candidate is not None
    assert candidate.target_superseded_by == b
    assert candidate.acceptance.reason == "target_superseded"


# --------------------------------------------------------------------------
# remember(supersedes=X): which memories are listed
# --------------------------------------------------------------------------


async def _owner(db, owner: str) -> User:
    return (await db.execute(select(User).where(User.user_id == owner))).scalar_one()


@pytest.mark.asyncio
async def test_only_siblings_whose_suggestion_would_surface_are_listed(db_session):
    from services.supersede_dismissal import build_tombstone
    from tests.integration._supersede_apply_support import verified_candidate

    owner, ws, ctx = await _scope(db_session)
    me = await _owner(db_session, owner)
    x = await _mem(db_session, ctx, me, age_minutes=100, summary="the fact as first stated")
    listed = await _mem(db_session, ctx, me, age_minutes=90, candidate=x)
    dismissed = await _mem(db_session, ctx, me, age_minutes=89)
    await _store(db_session, dismissed, build_tombstone(_cand(x)))
    parallel = await _mem(db_session, ctx, me, age_minutes=88, summary="a parallel fact here")
    x_row = (await db_session.execute(select(Memory).where(Memory.id == x))).scalar_one()
    await _store(
        db_session,
        parallel,
        verified_candidate(
            x_row,
            newer_summary="a parallel fact here",
            newer_content="a parallel fact here",
            verdict="parallel",
        ),
    )
    weak = await _mem(db_session, ctx, me, age_minutes=87)
    await _store(db_session, weak, {**_cand(x), "similarity": 0.80})
    deleted = await _mem(db_session, ctx, me, age_minutes=86, candidate=x)
    await _delete(db_session, deleted)
    replaced = await _mem(db_session, ctx, me, age_minutes=85, candidate=x)
    replacer = await _mem(db_session, ctx, me, age_minutes=84)
    await _supersede(db_session, ctx, me, replacer, replaced)
    elsewhere_ctx = await _other_context(db_session, ws, owner)
    elsewhere = await _mem(db_session, elsewhere_ctx, me, age_minutes=83, candidate=x)
    unrelated = await _mem(db_session, ctx, me, age_minutes=82, candidate=replacer)
    await db_session.commit()
    await db_session.refresh(ws)
    await db_session.refresh(ctx)

    response = await _replace(db_session, owner, ws, ctx, "the fact as stated now", x)

    siblings = _siblings(response)
    subjects = [s["subject"] for s in siblings]
    # The replaced carrier is hidden; the head of its chain is listed instead.
    assert subjects == [str(replacer), str(listed)]
    assert "was replaced since" in siblings[0]["hint"]
    for absent in (dismissed, parallel, weak, deleted, replaced, elsewhere, unrelated):
        assert str(absent) not in subjects


@pytest.mark.asyncio
async def test_at_most_five_siblings_newest_first(db_session):
    owner, ws, ctx = await _scope(db_session)
    me = await _owner(db_session, owner)
    x = await _mem(db_session, ctx, me, age_minutes=100)
    carriers = [await _mem(db_session, ctx, me, age_minutes=90 - i, candidate=x) for i in range(7)]
    await db_session.commit()
    await db_session.refresh(ws)
    await db_session.refresh(ctx)

    response = await _replace(db_session, owner, ws, ctx, "the fact as stated now", x)

    assert [s["subject"] for s in _siblings(response)] == [str(c) for c in reversed(carriers[-5:])]


@pytest.mark.asyncio
async def test_another_members_sibling_is_named_with_its_author_as_the_one_to_act(
    db_session,
):
    a, b, ws, ctx, _ = await _seed(db_session, private=False, link=False)
    x = await _mem(db_session, ctx, a, age_minutes=100)
    theirs = await _mem(db_session, ctx, b, age_minutes=90, candidate=x)
    await db_session.commit()
    await db_session.refresh(ws)
    await db_session.refresh(ctx)

    response = await _replace(db_session, a.user_id, ws, ctx, "the fact as stated now", x)

    (sibling,) = _siblings(response)
    assert sibling["subject"] == str(theirs)
    assert "another member's" in sibling["hint"]
    assert "create_edge" not in sibling["hint"]


@pytest.mark.asyncio
async def test_a_binding_denied_sibling_is_not_listed(db_session):
    from unittest.mock import patch

    owner, ws, ctx = await _scope(db_session)
    me = await _owner(db_session, owner)
    x = await _mem(db_session, ctx, me, age_minutes=100)
    hidden = await _mem(db_session, ctx, me, age_minutes=90, candidate=x)
    shown = await _mem(db_session, ctx, me, age_minutes=80, candidate=x)
    await db_session.commit()
    await db_session.refresh(ws)
    await db_session.refresh(ctx)

    async def deny(db, rows, *, operation, user_id):
        return [r for r in rows if r.id != hidden], 1

    with patch("services.agent_binding_service.filter_memory_rows_by_binding", deny):
        response = await _replace(db_session, owner, ws, ctx, "the fact as stated now", x)

    assert [s["subject"] for s in _siblings(response)] == [str(shown)]


@pytest.mark.asyncio
async def test_a_failed_lookup_leaves_the_write_successful(db_session):
    from unittest.mock import patch

    owner, ws, ctx = await _scope(db_session)
    me = await _owner(db_session, owner)
    x = await _mem(db_session, ctx, me, age_minutes=100)
    await _mem(db_session, ctx, me, age_minutes=90, candidate=x)
    await db_session.commit()
    await db_session.refresh(ws)
    await db_session.refresh(ctx)

    with patch.object(
        MemoryService,
        "_resolve_supersede_candidates",
        AsyncMock(side_effect=RuntimeError("lookup down")),
    ):
        response = await _replace(db_session, owner, ws, ctx, "the fact as stated now", x)

    assert response.status == "success"
    assert _siblings(response) == []
    assert await _superseder_count(db_session, x) == 1


@pytest.mark.asyncio
async def test_no_supersedes_means_no_lookup(db_session):
    from unittest.mock import patch

    owner, ws, ctx = await _scope(db_session)
    probe = AsyncMock(return_value=[])
    with patch.object(MemoryService, "_supersede_sibling_hints", probe):
        await _write(db_session, owner, ws, ctx, "a plain memory without a link", age_days=0)
    probe.assert_not_awaited()


@pytest.mark.asyncio
async def test_an_atomic_batch_item_lists_its_siblings(db_session):
    owner, ws, ctx = await _scope(db_session)
    me = await _owner(db_session, owner)
    x = await _mem(db_session, ctx, me, age_minutes=100)
    sibling = await _mem(db_session, ctx, me, age_minutes=90, candidate=x)
    await db_session.commit()
    await db_session.refresh(ws)
    await db_session.refresh(ctx)

    responses = await MemoryService(db_session).remember_many(
        [
            RememberRequest(
                summary="the fact as stated now",
                content="the fact as stated now",
                type="fact",
                importance=0.5,
                supersedes=x,
            ),
            RememberRequest(
                summary="an unrelated memory", content="x", type="fact", importance=0.5
            ),
        ],
        user_id=owner,
        client="pytest",
        current_context_id=ctx.id,
        current_workspace_id=ws.id,
    )

    assert [s["subject"] for s in _siblings(responses[0])] == [str(sibling)]
    assert _siblings(responses[1]) == []


# --------------------------------------------------------------------------
# Two sessions
# --------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_an_accept_while_the_target_is_held_is_busy_then_refused(db_session):
    """A second accept on one X meets the first's lock (busy), and once the
    first has committed, ``target_superseded``."""
    from sqlalchemy.ext.asyncio import AsyncSession

    owner, ws, ctx = await _scope(db_session)
    me = await _owner(db_session, owner)
    x = await _mem(db_session, ctx, me, age_minutes=100)
    first = await _mem(db_session, ctx, me, age_minutes=90, candidate=x)
    second = await _mem(db_session, ctx, me, age_minutes=80, candidate=x)
    await db_session.commit()
    ws_id, ctx_id = ws.id, ctx.id

    async with AsyncSession(bind=db_session.bind) as other:
        await other.execute(select(Memory.id).where(Memory.id == x).with_for_update())
        with pytest.raises(SupersedeTargetError) as busy:
            await _accept(db_session, owner, ws, ctx, second)
        await db_session.rollback()
        await other.rollback()
    assert busy.value.reason == "supersede_target_busy"
    assert busy.value.response_headers == {"Retry-After": "1"}

    ws = await db_session.get(type(ws), ws_id)
    ctx = await db_session.get(Context, ctx_id)
    # As the app's sessions: attributes stay loaded across the commit.
    async with AsyncSession(bind=db_session.bind, expire_on_commit=False) as other:
        accepted = await MemoryService(other).update_memory(
            UpdateMemoryRequest(memory_id=first, accept_supersede_candidate=True),
            user_id=owner,
            client="pytest",
            current_context_id=ctx_id,
            current_workspace_id=ws_id,
        )
    assert accepted.superseded_memory_id == x

    with pytest.raises(SupersedeTargetError) as refused:
        await _accept(db_session, owner, ws, ctx, second)
    await db_session.rollback()
    assert refused.value.reason == "target_superseded"
    assert refused.value.target_superseded_by == first
    assert await _superseder_count(db_session, x) == 1


@pytest.mark.asyncio
async def test_a_write_after_an_accept_lists_the_accepted_carrier(db_session):
    owner, ws, ctx = await _scope(db_session)
    me = await _owner(db_session, owner)
    x = await _mem(db_session, ctx, me, age_minutes=100)
    carrier = await _mem(db_session, ctx, me, age_minutes=90, candidate=x)
    await db_session.commit()
    ws_id, ctx_id = ws.id, ctx.id
    await _accept(db_session, owner, ws, ctx, carrier)
    ws = await db_session.get(type(ws), ws_id)
    ctx = await db_session.get(Context, ctx_id)

    response = await _replace(db_session, owner, ws, ctx, "the fact as stated now", x)

    (sibling,) = _siblings(response)
    assert sibling["subject"] == str(carrier)
    assert "also replaces" in sibling["hint"]


# --------------------------------------------------------------------------
# The other direction: the replaced memory's own suggestion names a live one
# --------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_replacing_the_paraphrase_lists_the_memory_it_restates(db_session):
    """B replaces A' (the newer paraphrase, carrying a suggestion → A): A
    still reads as current next to B, and A' is hidden, so its suggestion is
    never shown. The reply names A."""
    owner, ws, ctx = await _scope(db_session)
    a = await _write(db_session, owner, ws, ctx, "Breakfast is at 7 every morning.", age_days=3)
    a2 = await _write(db_session, owner, ws, ctx, "Every morning breakfast is at 7.", age_days=2)
    await _store(db_session, a2, _cand(a))

    b = await _replace(db_session, owner, ws, ctx, "Moved breakfast from 7 to 8.", a2)

    (sibling,) = _siblings(b)
    assert sibling["subject"] == str(a)
    assert sibling["summary"] == "Breakfast is at 7 every morning."
    assert "suggestion" in sibling["hint"] and "restates" in sibling["hint"]
    assert (
        f'create_edge(source_id="{b.memory_id}", target_id="{a}", edge_type="supersedes")'
        in sibling["hint"]
    )
    assert "dismiss_supersede_candidate" not in sibling["hint"]

    # The remedy the hint names leaves B alone as current.
    from tests.integration.test_2427_supersede_acceptance_db import _declare

    await _declare(
        db_session,
        await _owner(db_session, owner),
        ws,
        ctx,
        b.memory_id,
        a,
        edge_type=EDGE_TYPE_SUPERSEDES,
        weight=1.0,
        confidence=1.0,
    )
    rows = await _recall_rows(db_session, owner, ws, ctx, [b.memory_id, a2, a])
    assert list(rows) == [b.memory_id]


@pytest.mark.asyncio
@pytest.mark.parametrize("how", ["dismissed", "weak", "deleted", "elsewhere"])
async def test_a_restated_memory_that_would_not_surface_is_not_listed(db_session, how):
    from services.supersede_dismissal import build_tombstone

    owner, ws, ctx = await _scope(db_session)
    me = await _owner(db_session, owner)
    target_ctx = await _other_context(db_session, ws, owner) if how == "elsewhere" else ctx
    a = await _mem(db_session, target_ctx, me, age_minutes=100)
    a2 = await _mem(db_session, ctx, me, age_minutes=90)
    stored = {
        "dismissed": build_tombstone(_cand(a)),
        "weak": {**_cand(a), "similarity": 0.80},
    }.get(how, _cand(a))
    await _store(db_session, a2, stored)
    if how == "deleted":
        await _delete(db_session, a)
    await db_session.commit()
    await db_session.refresh(ws)
    await db_session.refresh(ctx)

    response = await _replace(db_session, owner, ws, ctx, "the fact as stated now", a2)

    assert _siblings(response) == []


@pytest.mark.asyncio
async def test_another_members_restated_memory_names_its_author(db_session):
    a_user, b_user, ws, ctx, _ = await _seed(db_session, private=False, link=False)
    theirs = await _mem(db_session, ctx, b_user, age_minutes=100)
    mine = await _mem(db_session, ctx, a_user, age_minutes=90, candidate=theirs)
    await db_session.commit()
    await db_session.refresh(ws)
    await db_session.refresh(ctx)

    response = await _replace(db_session, a_user.user_id, ws, ctx, "the fact as stated now", mine)

    (sibling,) = _siblings(response)
    assert sibling["subject"] == str(theirs)
    assert "another member's" in sibling["hint"]
    assert "create_edge" not in sibling["hint"]


# --------------------------------------------------------------------------
# A fact already updated through a chain: the head is the one still current
# --------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_a_memory_replaced_through_a_chain_lists_the_head(db_session):
    """X <- S <- H: an agent still holding X's id replaces it. S is hidden,
    but H reads as current next to the new memory, and the reply names it."""
    owner, ws, ctx = await _scope(db_session)
    me = await _owner(db_session, owner)
    x = await _mem(db_session, ctx, me, age_minutes=100, summary="the office opens at nine")
    s = await _mem(db_session, ctx, me, age_minutes=90, summary="the office opens at ten")
    await _supersede(db_session, ctx, me, s, x)
    h = await _mem(db_session, ctx, me, age_minutes=80, summary="the office opens at eleven")
    await _supersede(db_session, ctx, me, h, s)
    await db_session.commit()
    await db_session.refresh(ws)
    await db_session.refresh(ctx)

    response = await _replace(db_session, owner, ws, ctx, "the office opens at noon", x)

    (sibling,) = _siblings(response)
    assert sibling["subject"] == str(h)
    assert sibling["summary"] == "the office opens at eleven"
    assert "current version" in sibling["hint"]
    # Declared edges link it to the fact just updated: one of the two goes.
    assert "Keep one" in sibling["hint"]
    assert "separate fact" not in sibling["hint"]
    assert (
        f'create_edge(source_id="{response.memory_id}", target_id="{h}", '
        'edge_type="supersedes")' in sibling["hint"]
    )
    rows = await _recall_rows(db_session, owner, ws, ctx, [response.memory_id, h, s, x])
    assert set(rows) == {response.memory_id, h}  # the two the hint is about


@pytest.mark.asyncio
async def test_a_chain_head_and_a_direct_superseder_are_both_listed_once(db_session):
    """X has two superseders: S (since replaced by H) and T (current)."""
    owner, ws, ctx = await _scope(db_session)
    me = await _owner(db_session, owner)
    x = await _mem(db_session, ctx, me, age_minutes=100)
    s = await _mem(db_session, ctx, me, age_minutes=90)
    await _supersede(db_session, ctx, me, s, x)
    t = await _mem(db_session, ctx, me, age_minutes=85)
    await _supersede(db_session, ctx, me, t, x)
    h = await _mem(db_session, ctx, me, age_minutes=80)
    await _supersede(db_session, ctx, me, h, s)
    await db_session.commit()
    await db_session.refresh(ws)
    await db_session.refresh(ctx)

    response = await _replace(db_session, owner, ws, ctx, "the fact as stated now", x)

    siblings = _siblings(response)
    assert [s_["subject"] for s_ in siblings] == [str(h), str(t)]
    assert "current version" in siblings[0]["hint"]
    assert "also replaces" in siblings[1]["hint"]


@pytest.mark.asyncio
@pytest.mark.parametrize("how", ["other_context", "binding"])
async def test_a_chain_head_the_caller_may_not_see_is_not_listed(db_session, how):
    from unittest.mock import patch

    owner, ws, ctx = await _scope(db_session)
    me = await _owner(db_session, owner)
    x = await _mem(db_session, ctx, me, age_minutes=100)
    s = await _mem(db_session, ctx, me, age_minutes=90)
    await _supersede(db_session, ctx, me, s, x)
    home = await _other_context(db_session, ws, owner) if how == "other_context" else ctx
    h = await _mem(db_session, home, me, age_minutes=80)
    await _supersede(db_session, home, me, h, s)
    await db_session.commit()
    await db_session.refresh(ws)
    await db_session.refresh(ctx)

    async def deny(db, rows, *, operation, user_id):
        return [r for r in rows if r.id != h], 1

    if how == "binding":
        with patch("services.agent_binding_service.filter_memory_rows_by_binding", deny):
            response = await _replace(db_session, owner, ws, ctx, "the fact as stated now", x)
    else:
        response = await _replace(db_session, owner, ws, ctx, "the fact as stated now", x)

    assert _siblings(response) == []


def _assert_conditional_head_hint(hint: str) -> None:
    """A head linked to the fact just updated only through a suggestion: the
    link is near, not declared, so the hint is conditional and offers leaving
    a separate fact alone."""
    assert "suggestion" in hint
    assert "If it states the old fact" in hint
    assert "separate fact" in hint
    assert "Keep one" not in hint
    assert "is the current version of that update" not in hint


@pytest.mark.asyncio
async def test_the_issue_scenario_updated_again_lists_the_current_version(db_session):
    """A, A' (suggesting A), B with supersedes=A; then C with supersedes=A'.
    A is what A' restates but is already replaced by B, so B is named."""
    owner, ws, ctx = await _scope(db_session)
    a = await _write(db_session, owner, ws, ctx, "Breakfast is at 7 every morning.", age_days=3)
    a2 = await _write(db_session, owner, ws, ctx, "Every morning breakfast is at 7.", age_days=2)
    await _store(db_session, a2, _cand(a))
    b = await _replace(db_session, owner, ws, ctx, "Moved breakfast from 7 to 8.", a)

    c = await _replace(db_session, owner, ws, ctx, "Moved breakfast from 8 to 9.", a2)

    (sibling,) = _siblings(c)
    assert sibling["subject"] == str(b.memory_id)
    assert sibling["summary"] == "Moved breakfast from 7 to 8."
    _assert_conditional_head_hint(sibling["hint"])
    assert (
        f'create_edge(source_id="{c.memory_id}", target_id="{b.memory_id}", '
        'edge_type="supersedes")' in sibling["hint"]
    )
    rows = await _recall_rows(db_session, owner, ws, ctx, [c.memory_id, b.memory_id, a2, a])
    assert set(rows) == {c.memory_id, b.memory_id}  # the two the hint is about


@pytest.mark.asyncio
async def test_a_restated_memory_replaced_twice_lists_the_head(db_session):
    owner, ws, ctx = await _scope(db_session)
    me = await _owner(db_session, owner)
    a = await _mem(db_session, ctx, me, age_minutes=100)
    a2 = await _mem(db_session, ctx, me, age_minutes=90, candidate=a)
    r1 = await _mem(db_session, ctx, me, age_minutes=80)
    await _supersede(db_session, ctx, me, r1, a)
    r2 = await _mem(db_session, ctx, me, age_minutes=70)
    await _supersede(db_session, ctx, me, r2, r1)
    await db_session.commit()
    await db_session.refresh(ws)
    await db_session.refresh(ctx)

    response = await _replace(db_session, owner, ws, ctx, "the fact as stated now", a2)

    assert [s["subject"] for s in _siblings(response)] == [str(r2)]


@pytest.mark.asyncio
async def test_another_members_chain_head_names_its_author(db_session):
    a_user, b_user, ws, ctx, _ = await _seed(db_session, private=False, link=False)
    x = await _mem(db_session, ctx, a_user, age_minutes=100)
    s = await _mem(db_session, ctx, a_user, age_minutes=90)
    await _supersede(db_session, ctx, a_user, s, x)
    theirs = await _mem(db_session, ctx, b_user, age_minutes=80)
    await _supersede(db_session, ctx, b_user, theirs, s)
    await db_session.commit()
    await db_session.refresh(ws)
    await db_session.refresh(ctx)

    response = await _replace(db_session, a_user.user_id, ws, ctx, "the fact as stated now", x)

    (sibling,) = _siblings(response)
    assert sibling["subject"] == str(theirs)
    assert "another member's" in sibling["hint"]
    assert "create_edge" not in sibling["hint"]


@pytest.mark.asyncio
async def test_a_head_reached_only_through_the_replaced_memorys_suggestion_is_conditional(
    db_session,
):
    """A; X carries a suggestion naming A; B supersedes A. Replacing X lists
    B, but only a near-duplicate suggestion ties B to X's fact: B may state
    a different fact, so the hint does not tell the caller to keep one."""
    owner, ws, ctx = await _scope(db_session)
    me = await _owner(db_session, owner)
    a = await _mem(db_session, ctx, me, age_minutes=100, summary="Alice parks in bay 12")
    x = await _mem(db_session, ctx, me, age_minutes=90, summary="Bob parks in bay 12", candidate=a)
    b = await _mem(db_session, ctx, me, age_minutes=80, summary="Alice parks in bay 14")
    await _supersede(db_session, ctx, me, b, a)
    await db_session.commit()
    await db_session.refresh(ws)
    await db_session.refresh(ctx)

    response = await _replace(db_session, owner, ws, ctx, "Bob parks in bay 15", x)

    (sibling,) = _siblings(response)
    assert sibling["subject"] == str(b)
    assert "carried a supersede suggestion" in sibling["hint"]
    _assert_conditional_head_hint(sibling["hint"])
    assert (
        f'create_edge(source_id="{response.memory_id}", target_id="{b}", '
        'edge_type="supersedes")' in sibling["hint"]
    )
    rows = await _recall_rows(db_session, owner, ws, ctx, [response.memory_id, b, x, a])
    assert set(rows) == {response.memory_id, b}


@pytest.mark.asyncio
async def test_a_head_reached_through_declared_edges_too_keeps_the_keep_one_hint(db_session):
    """X carries a suggestion naming A; X <- S1 <- H and A <- S2 <- H. H is
    the head of X's own chain, so the declared wording wins."""
    owner, ws, ctx = await _scope(db_session)
    me = await _owner(db_session, owner)
    a = await _mem(db_session, ctx, me, age_minutes=100)
    x = await _mem(db_session, ctx, me, age_minutes=90, candidate=a)
    s1 = await _mem(db_session, ctx, me, age_minutes=80)
    await _supersede(db_session, ctx, me, s1, x)
    s2 = await _mem(db_session, ctx, me, age_minutes=75)
    await _supersede(db_session, ctx, me, s2, a)
    h = await _mem(db_session, ctx, me, age_minutes=70)
    await _supersede(db_session, ctx, me, h, s1)
    await _supersede(db_session, ctx, me, h, s2)
    await db_session.commit()
    await db_session.refresh(ws)
    await db_session.refresh(ctx)

    response = await _replace(db_session, owner, ws, ctx, "the fact as stated now", x)

    (sibling,) = _siblings(response)
    assert sibling["subject"] == str(h)
    assert "Keep one" in sibling["hint"]
    assert "separate fact" not in sibling["hint"]


# --------------------------------------------------------------------------
# A paraphrase naming the replaced memory was itself replaced since
# --------------------------------------------------------------------------


async def _replaced_paraphrase(db, *, head_elsewhere: bool = False, dismissed: bool = False):
    """A; A' carrying a suggestion naming A; D supersedes A'."""
    from services.supersede_dismissal import build_tombstone

    owner, ws, ctx = await _scope(db)
    me = await _owner(db, owner)
    a = await _mem(db, ctx, me, age_minutes=100, summary="Breakfast is at 7 every morning.")
    a2 = await _mem(db, ctx, me, age_minutes=90, summary="Every morning breakfast is at 7.")
    await _store(db, a2, build_tombstone(_cand(a)) if dismissed else _cand(a))
    home = await _other_context(db, ws, owner) if head_elsewhere else ctx
    d = await _mem(db, home, me, age_minutes=80, summary="Moved breakfast from 7 to 8.")
    await _supersede(db, home, me, d, a2)
    await db.commit()
    await db.refresh(ws)
    await db.refresh(ctx)
    return owner, ws, ctx, a, a2, d


@pytest.mark.asyncio
async def test_a_replaced_paraphrase_naming_the_replaced_memory_lists_its_head(db_session):
    """The mirror of replacing the paraphrase: A' (suggesting A) was replaced
    by D, then A is replaced. D still reads as current next to the new
    memory, and only A''s suggestion ties it to A's fact."""
    owner, ws, ctx, a, a2, d = await _replaced_paraphrase(db_session)

    response = await _replace(db_session, owner, ws, ctx, "Moved breakfast from 7 to 9.", a)

    (sibling,) = _siblings(response)
    assert sibling["subject"] == str(d)
    assert sibling["summary"] == "Moved breakfast from 7 to 8."
    assert "was replaced since" in sibling["hint"]
    _assert_conditional_head_hint(sibling["hint"])
    assert (
        f'create_edge(source_id="{response.memory_id}", target_id="{d}", '
        'edge_type="supersedes")' in sibling["hint"]
    )
    rows = await _recall_rows(db_session, owner, ws, ctx, [response.memory_id, d, a2, a])
    assert set(rows) == {response.memory_id, d}  # the two the hint is about


@pytest.mark.asyncio
@pytest.mark.parametrize("how", ["dismissed", "other_context", "binding"])
async def test_a_replaced_paraphrases_head_is_not_listed_when_hidden(db_session, how):
    from unittest.mock import patch

    owner, ws, ctx, a, _, d = await _replaced_paraphrase(
        db_session,
        dismissed=how == "dismissed",
        head_elsewhere=how == "other_context",
    )

    async def deny(db, rows, *, operation, user_id):
        return [r for r in rows if r.id != d], 1

    if how == "binding":
        with patch("services.agent_binding_service.filter_memory_rows_by_binding", deny):
            response = await _replace(db_session, owner, ws, ctx, "the fact as stated now", a)
    else:
        response = await _replace(db_session, owner, ws, ctx, "the fact as stated now", a)

    assert _siblings(response) == []


@pytest.mark.asyncio
async def test_another_members_replaced_paraphrase_head_names_its_author(db_session):
    a_user, b_user, ws, ctx, _ = await _seed(db_session, private=False, link=False)
    a = await _mem(db_session, ctx, a_user, age_minutes=100)
    a2 = await _mem(db_session, ctx, a_user, age_minutes=90, candidate=a)
    theirs = await _mem(db_session, ctx, b_user, age_minutes=80)
    await _supersede(db_session, ctx, b_user, theirs, a2)
    await db_session.commit()
    await db_session.refresh(ws)
    await db_session.refresh(ctx)

    response = await _replace(db_session, a_user.user_id, ws, ctx, "the fact as stated now", a)

    (sibling,) = _siblings(response)
    assert sibling["subject"] == str(theirs)
    assert "another member's" in sibling["hint"]
    assert "create_edge" not in sibling["hint"]


# --------------------------------------------------------------------------
# The carrier heads the chain: it is already the current version
# --------------------------------------------------------------------------


async def _carrier_heads_the_chain(db):
    """X <- B <- carrier, the carrier's suggestion naming X."""
    owner, ws, ctx = await _scope(db)
    owner_user = await _owner(db, owner)
    x = await _mem(db, ctx, owner_user, age_minutes=60)
    b = await _mem(db, ctx, owner_user, age_minutes=50)
    carrier = await _mem(db, ctx, owner_user, age_minutes=40, candidate=x)
    await _supersede(db, ctx, owner_user, b, x)
    await _supersede(db, ctx, owner_user, carrier, b)
    await db.commit()
    return owner, ws, ctx, x, b, carrier


def _assert_already_current(candidate, x: UUID) -> None:
    assert candidate is not None and candidate.memory_id == x
    # Never this memory's own id: there is nothing to compare it with.
    assert candidate.target_superseded_by is None
    assert candidate.already_current is True
    assert candidate.acceptance.model_dump(exclude_none=True) == {
        "allowed": False,
        "reason": "target_superseded",
    }


@pytest.mark.asyncio
async def test_a_carrier_heading_the_chain_is_already_current_on_recall(db_session):
    owner, ws, ctx, x, b, carrier = await _carrier_heads_the_chain(db_session)

    rows = await _recall_rows(db_session, owner, ws, ctx, [carrier, b, x])

    _assert_already_current(rows[carrier].supersede_candidate, x)
    dumped = rows[carrier].model_dump(mode="json", exclude_none=True)["supersede_candidate"]
    assert dumped["already_current"] is True
    assert "target_superseded_by" not in dumped


@pytest.mark.asyncio
async def test_a_carrier_heading_the_chain_is_already_current_on_reference(db_session):
    owner, _, _, x, _, carrier = await _carrier_heads_the_chain(db_session)

    referenced = await MemoryService(db_session).reference(carrier, owner)

    _assert_already_current(referenced.supersede_candidate, x)


@pytest.mark.asyncio
async def test_a_carrier_heading_the_chain_still_cannot_accept(db_session):
    owner, ws, ctx, x, _, carrier = await _carrier_heads_the_chain(db_session)

    with pytest.raises(SupersedeTargetError) as refused:
        await _accept(db_session, owner, ws, ctx, carrier)
    await db_session.rollback()

    assert refused.value.reason == "target_superseded"
    # Never the carrier's own id: there is nothing to link it to.
    assert refused.value.target_superseded_by is None
    assert refused.value.already_current is True
    assert refused.value.details == {"reason": "target_superseded", "already_current": True}
    assert str(carrier) not in refused.value.message
    assert "already replaces the suggested" in refused.value.message
    assert await _superseder_count(db_session, x) == 1


@pytest.mark.asyncio
async def test_another_successor_is_not_already_current(db_session):
    owner, ws, ctx = await _scope(db_session)
    owner_user = await _owner(db_session, owner)
    a = await _mem(db_session, ctx, owner_user, age_minutes=60)
    a2 = await _mem(db_session, ctx, owner_user, age_minutes=50, candidate=a)
    b = await _mem(db_session, ctx, owner_user, age_minutes=40)
    await _supersede(db_session, ctx, owner_user, b, a)
    await db_session.commit()

    candidate = (await MemoryService(db_session).reference(a2, owner)).supersede_candidate

    assert candidate.target_superseded_by == b
    assert candidate.already_current is None
