"""Two current versions of one fact, marked on recall (#3217), on Postgres.

Before #3210 a memory could end up with two live superseders that each head
their own chain (A' accepted over A after B already replaced A). Recall showed
both as current with nothing to tell them apart. Now each such head carries
``also_current {memory_ids, hint}`` naming the other head(s) the caller may
see; a declared ``related_to`` edge (or a dismissal) between the two sides says
"both are right" and ends the mark. Nothing is written and the order is kept.

Stubbed at the module boundary only: ``search_service.hybrid_search`` (the
candidate pool).
"""

from __future__ import annotations

from collections.abc import Iterator
from contextlib import contextmanager
from typing import Any
from unittest.mock import AsyncMock, patch
from uuid import UUID, uuid4

import pytest
from sqlalchemy import event, func, select, text, update

from models.auth import Context
from models.memory import (
    EDGE_ORIGIN_DECLARED,
    EDGE_ORIGIN_HEBBIAN,
    EDGE_ORIGIN_SEMANTIC,
    EDGE_SOURCE_SLEEP_SUPERSEDE_APPLY,
    EDGE_TYPE_CONTRADICTS,
    EDGE_TYPE_RELATED_TO,
    EDGE_TYPE_SUPERSEDES,
    Memory,
    NeuralMemoryEdge,
)
from models.schemas import ALSO_CURRENT_HINT, RecallRequest
from repositories.neural_edge import NeuralEdgeRepository
from services.memory_service import MemoryService
from services.supersede_successor import ALSO_CURRENT_LIMIT, MAX_CHAIN_DEPTH, current_siblings
from tests.integration.test_2427_supersede_acceptance_db import _declare as _declare_edge
from tests.integration.test_3210_supersede_siblings_db import (
    _delete,
    _mem,
    _other_context,
    _supersede,
)
from tests.integration.test_identity_link_writes_db import _seed
from utils.datetime import to_utc_iso


async def _declare(db, owner, ws, ctx, src: UUID, dst: UUID, *, edge_type: str) -> None:
    """``create_edge`` as a caller sends it: a full-confidence declared edge."""
    await _declare_edge(
        db, owner, ws, ctx, src, dst, edge_type=edge_type, weight=1.0, confidence=1.0
    )


async def _recall_rows(db, owner: str, ws, ctx, pool: list[UUID], k: int = 10, **request: Any):
    svc = MemoryService(db)
    svc.search_service.hybrid_search = AsyncMock(  # type: ignore[method-assign]
        return_value=[{"id": str(m), "score": 0.9 - 0.001 * i} for i, m in enumerate(pool)]
    )
    response = await svc.recall(
        RecallRequest(query="breakfast time", k=k, **request),
        user_id=owner,
        current_context_id=ctx.id,
        current_workspace_id=ws.id,
    )
    return {r.memory_id: r for r in response.results}


def _marks(rows: dict[UUID, Any]) -> dict[UUID, list[UUID]]:
    """The rows that carry ``also_current``, with the ids they name."""
    return {mid: list(r.also_current.memory_ids) for mid, r in rows.items() if r.also_current}


async def _counts(db) -> tuple[int, int, Any]:
    edges = (await db.execute(select(func.count()).select_from(NeuralMemoryEdge))).scalar_one()
    memories = (await db.execute(select(func.count()).select_from(Memory))).scalar_one()
    newest = (await db.execute(select(func.max(Memory.updated_at)))).scalar_one()
    return edges, memories, newest


async def _double_heads(db):
    """X replaced twice: B (the new fact) and A' (a copy accepted later)."""
    a, b_user, ws, ctx, _ = await _seed(db, private=False, link=False)
    x = await _mem(db, ctx, a, age_minutes=60, summary="Breakfast is at 7.")
    a2 = await _mem(db, ctx, a, age_minutes=50, summary="Every morning breakfast is at 7.")
    b = await _mem(db, ctx, a, age_minutes=40, summary="Moved breakfast from 7 to 8.")
    await _supersede(db, ctx, a, b, x)
    await _supersede(db, ctx, a, a2, x)
    await db.commit()
    return a, b_user, ws, ctx, x, a2, b


# --------------------------------------------------------------------------
# The issue scenario
# --------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_both_heads_name_each_other_and_nothing_changes(db_session):
    a, _, ws, ctx, x, a2, b = await _double_heads(db_session)
    before = await _counts(db_session)

    rows = await _recall_rows(db_session, a.user_id, ws, ctx, [a2, b, x])

    assert list(rows) == [a2, b]  # X shadowed; the order is the pool's
    assert _marks(rows) == {a2: [b], b: [a2]}
    assert rows[b].also_current.hint == ALSO_CURRENT_HINT
    assert await _counts(db_session) == before
    # The serialized row carries the key; an unmarked row does not.
    dumped = rows[b].model_dump(mode="json")
    assert dumped["also_current"]["memory_ids"] == [str(a2)]
    assert dumped["also_current"]["hint"] == ALSO_CURRENT_HINT


@pytest.mark.asyncio
async def test_a_head_off_the_page_is_named_too(db_session):
    a, _, ws, ctx, _x, a2, b = await _double_heads(db_session)

    rows = await _recall_rows(db_session, a.user_id, ws, ctx, [b])

    assert _marks(rows) == {b: [a2]}


@pytest.mark.asyncio
async def test_a_plain_chain_is_not_marked(db_session):
    a, _, ws, ctx, _ = await _seed(db_session, private=False, link=False)
    x = await _mem(db_session, ctx, a, age_minutes=60)
    b = await _mem(db_session, ctx, a, age_minutes=40)
    c = await _mem(db_session, ctx, a, age_minutes=20)
    await _supersede(db_session, ctx, a, b, x)
    await _supersede(db_session, ctx, a, c, b)
    await db_session.commit()

    rows = await _recall_rows(db_session, a.user_id, ws, ctx, [c, b, x])

    assert list(rows) == [c]
    assert _marks(rows) == {}
    assert "also_current" not in rows[c].model_dump(mode="json")


# --------------------------------------------------------------------------
# Chains
# --------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_heads_are_found_through_chains(db_session):
    a, _, ws, ctx, _ = await _seed(db_session, private=False, link=False)
    x = await _mem(db_session, ctx, a, age_minutes=60)
    b = await _mem(db_session, ctx, a, age_minutes=50)
    a2 = await _mem(db_session, ctx, a, age_minutes=40)
    b2 = await _mem(db_session, ctx, a, age_minutes=30)
    await _supersede(db_session, ctx, a, b, x)
    await _supersede(db_session, ctx, a, a2, x)
    await _supersede(db_session, ctx, a, b2, b)
    await db_session.commit()

    rows = await _recall_rows(db_session, a.user_id, ws, ctx, [b2, a2, b, x])

    assert _marks(rows) == {b2: [a2], a2: [b2]}


@pytest.mark.asyncio
async def test_three_heads_name_each_other_newest_first(db_session):
    a, _, ws, ctx, _ = await _seed(db_session, private=False, link=False)
    x = await _mem(db_session, ctx, a, age_minutes=60)
    first = await _mem(db_session, ctx, a, age_minutes=50)
    second = await _mem(db_session, ctx, a, age_minutes=40)
    third = await _mem(db_session, ctx, a, age_minutes=30)
    for head in (first, second, third):
        await _supersede(db_session, ctx, a, head, x)
    await db_session.commit()

    rows = await _recall_rows(db_session, a.user_id, ws, ctx, [first, second, third])

    assert _marks(rows) == {
        first: [third, second],
        second: [third, first],
        third: [second, first],
    }


@pytest.mark.asyncio
async def test_at_most_five_newest_first(db_session):
    a, _, ws, ctx, _ = await _seed(db_session, private=False, link=False)
    x = await _mem(db_session, ctx, a, age_minutes=100)
    heads = []
    for i in range(ALSO_CURRENT_LIMIT + 2):
        head = await _mem(db_session, ctx, a, age_minutes=90 - i)
        await _supersede(db_session, ctx, a, head, x)
        heads.append(head)
    await db_session.commit()

    rows = await _recall_rows(db_session, a.user_id, ws, ctx, [heads[0]])

    assert _marks(rows) == {heads[0]: list(reversed(heads[1:]))[:ALSO_CURRENT_LIMIT]}


# --------------------------------------------------------------------------
# Settling the pair
# --------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_a_supersedes_edge_between_the_heads_ends_both_marks(db_session):
    a, _, ws, ctx, x, a2, b = await _double_heads(db_session)
    await _declare(db_session, a, ws, ctx, b, a2, edge_type="supersedes")

    rows = await _recall_rows(db_session, a.user_id, ws, ctx, [a2, b, x])

    assert list(rows) == [b]
    assert _marks(rows) == {}


@pytest.mark.asyncio
@pytest.mark.parametrize("direction", ["forward", "backward"])
async def test_a_declared_related_to_says_both_are_right(db_session, direction):
    a, _, ws, ctx, x, a2, b = await _double_heads(db_session)
    src, dst = (b, a2) if direction == "forward" else (a2, b)
    await _declare(db_session, a, ws, ctx, src, dst, edge_type=EDGE_TYPE_RELATED_TO)

    rows = await _recall_rows(db_session, a.user_id, ws, ctx, [a2, b, x])

    assert list(rows) == [a2, b]
    assert _marks(rows) == {}


@pytest.mark.asyncio
@pytest.mark.parametrize("origin", [EDGE_ORIGIN_SEMANTIC, EDGE_ORIGIN_HEBBIAN])
async def test_related_to_over_an_automatic_edge_settles_the_pair(db_session, origin):
    a, _, ws, ctx, _x, a2, b = await _double_heads(db_session)
    db_session.add(
        NeuralMemoryEdge(
            user_id=a.user_id,
            src_id=b,
            dst_id=a2,
            edge_type="neural_association",
            weight=0.4,
            confidence=0.8,
            workspace_id=ctx.workspace_id,
            context_id=ctx.id,
            origin=origin,
        )
    )
    await db_session.commit()
    assert _marks(await _recall_rows(db_session, a.user_id, ws, ctx, [a2, b])) == {
        a2: [b],
        b: [a2],
    }

    await _declare(db_session, a, ws, ctx, b, a2, edge_type=EDGE_TYPE_RELATED_TO)

    assert _marks(await _recall_rows(db_session, a.user_id, ws, ctx, [a2, b])) == {}


@pytest.mark.asyncio
async def test_a_non_declared_related_to_does_not_settle(db_session):
    a, _, ws, ctx, _x, a2, b = await _double_heads(db_session)
    db_session.add(
        NeuralMemoryEdge(
            user_id=a.user_id,
            src_id=b,
            dst_id=a2,
            edge_type=EDGE_TYPE_RELATED_TO,
            weight=1.0,
            confidence=1.0,
            workspace_id=ctx.workspace_id,
            context_id=ctx.id,
            origin=EDGE_ORIGIN_SEMANTIC,
        )
    )
    await db_session.commit()

    rows = await _recall_rows(db_session, a.user_id, ws, ctx, [a2, b])

    assert _marks(rows) == {a2: [b], b: [a2]}


@pytest.mark.asyncio
async def test_another_members_related_to_settles_it_for_everyone(db_session):
    a, b_user, ws, ctx, _x, a2, b = await _double_heads(db_session)
    from models.auth import WorkspaceMember, WorkspaceRole

    if (
        await db_session.execute(
            select(WorkspaceMember).where(
                WorkspaceMember.workspace_id == ws.id,
                WorkspaceMember.user_id == b_user.user_id,
            )
        )
    ).scalar_one_or_none() is None:
        db_session.add(
            WorkspaceMember(workspace_id=ws.id, user_id=b_user.user_id, role=WorkspaceRole.MEMBER)
        )
        await db_session.commit()
    await _declare(db_session, b_user, ws, ctx, a2, b, edge_type=EDGE_TYPE_RELATED_TO)

    rows = await _recall_rows(db_session, a.user_id, ws, ctx, [a2, b])

    assert _marks(rows) == {}


@pytest.mark.asyncio
async def test_the_pair_stays_settled_when_one_half_is_updated(db_session):
    a, _, ws, ctx, x, a2, b = await _double_heads(db_session)
    await _declare(db_session, a, ws, ctx, b, a2, edge_type=EDGE_TYPE_RELATED_TO)
    b2 = await _mem(db_session, ctx, a, age_minutes=10)
    await _supersede(db_session, ctx, a, b2, b)
    a3 = await _mem(db_session, ctx, a, age_minutes=5)
    await _supersede(db_session, ctx, a, a3, a2)
    await db_session.commit()

    rows = await _recall_rows(db_session, a.user_id, ws, ctx, [b2, a3, b, a2, x])

    assert list(rows) == [b2, a3]
    assert _marks(rows) == {}


@pytest.mark.asyncio
async def test_a_dismissal_naming_the_other_head_settles_the_pair(db_session):
    a, _, ws, ctx, _x, a2, b = await _double_heads(db_session)
    await db_session.execute(
        update(Memory)
        .where(Memory.id == a2)
        .values(supersede_candidate={"dismissed": {"memory_id": str(b), "dismissed_at": "x"}})
    )
    await db_session.commit()

    assert _marks(await _recall_rows(db_session, a.user_id, ws, ctx, [a2, b])) == {}


@pytest.mark.asyncio
async def test_the_wildcard_dismissal_does_not_settle(db_session):
    a, _, ws, ctx, _x, a2, b = await _double_heads(db_session)
    await db_session.execute(
        update(Memory)
        .where(Memory.id == a2)
        .values(supersede_candidate={"dismissed": {"memory_id": "*", "dismissed_at": "x"}})
    )
    await db_session.commit()

    rows = await _recall_rows(db_session, a.user_id, ws, ctx, [a2, b])

    assert _marks(rows) == {a2: [b], b: [a2]}


# --------------------------------------------------------------------------
# A head the caller may not see is not named
# --------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_a_deleted_head_is_not_named(db_session):
    a, _, ws, ctx, x, a2, b = await _double_heads(db_session)
    await _delete(db_session, a2)
    await db_session.commit()

    rows = await _recall_rows(db_session, a.user_id, ws, ctx, [b, x])

    assert _marks(rows) == {}


@pytest.mark.asyncio
async def test_a_head_in_another_context_is_not_named(db_session):
    a, _, ws, ctx, _ = await _seed(db_session, private=False, link=False)
    other = await _other_context(db_session, ws, a.user_id)
    x = await _mem(db_session, ctx, a, age_minutes=60)
    b = await _mem(db_session, ctx, a, age_minutes=50)
    elsewhere = await _mem(db_session, other, a, age_minutes=40)
    await _supersede(db_session, ctx, a, b, x)
    await _supersede(db_session, other, a, elsewhere, x)
    await db_session.commit()

    rows = await _recall_rows(db_session, a.user_id, ws, ctx, [b])

    assert _marks(rows) == {}


@pytest.mark.asyncio
async def test_an_untrusted_head_is_not_named_under_the_trusted_filter(db_session):
    a, _, ws, ctx, _x, a2, b = await _double_heads(db_session)
    await db_session.execute(update(Memory).where(Memory.id == a2).values(source_type="connector"))
    await db_session.execute(
        update(Context).where(Context.id == ctx.id).values(trust_tier="trusted")
    )
    await db_session.commit()

    trusted = await _recall_rows(
        db_session, a.user_id, ws, ctx, [b], filters={"trust_tier": "trusted"}
    )
    unfiltered = await _recall_rows(db_session, a.user_id, ws, ctx, [b])

    assert _marks(trusted) == {}
    assert _marks(unfiltered) == {b: [a2]}


@pytest.mark.asyncio
async def test_a_binding_denied_head_is_not_named(db_session):
    a, _, ws, ctx, _x, a2, b = await _double_heads(db_session)
    seen: list[Any] = []

    async def deny(db, rows, *, operation, user_id):
        seen.append(operation)
        return [r for r in rows if r.id != a2], 1

    with patch("services.agent_binding_service.filter_memory_rows_by_binding", deny):
        rows = await _recall_rows(db_session, a.user_id, ws, ctx, [b])

    assert _marks(rows) == {}
    assert None in seen  # the head read writes no second audit row


# --------------------------------------------------------------------------
# Cycles, the chain bound and Sleep links
# --------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_a_cycle_names_no_head(db_session):
    a, _, ws, ctx, _ = await _seed(db_session, private=False, link=False)
    x = await _mem(db_session, ctx, a, age_minutes=60)
    a2 = await _mem(db_session, ctx, a, age_minutes=55)
    b = await _mem(db_session, ctx, a, age_minutes=50)
    c = await _mem(db_session, ctx, a, age_minutes=40)
    await _supersede(db_session, ctx, a, a2, x)
    await _supersede(db_session, ctx, a, b, x)
    await _supersede(db_session, ctx, a, c, b)
    await _supersede(db_session, ctx, a, b, c)
    await db_session.commit()

    rows = await _recall_rows(db_session, a.user_id, ws, ctx, [a2, b, c, x])

    assert list(rows) == [a2]
    assert _marks(rows) == {}


@pytest.mark.asyncio
async def test_a_head_past_the_chain_bound_is_not_named(db_session):
    a, _, ws, ctx, _ = await _seed(db_session, private=False, link=False)
    x = await _mem(db_session, ctx, a, age_minutes=10_000)
    a2 = await _mem(db_session, ctx, a, age_minutes=9_999)
    await _supersede(db_session, ctx, a, a2, x)
    previous, chain = x, []
    for i in range(MAX_CHAIN_DEPTH + 1):
        node = await _mem(db_session, ctx, a, age_minutes=9_000 - i)
        await _supersede(db_session, ctx, a, node, previous)
        chain.append(node)
        previous = node
    await db_session.commit()

    assert _marks(await _recall_rows(db_session, a.user_id, ws, ctx, [a2])) == {}

    # Exactly at the bound the head is known.
    await _delete(db_session, chain[-1])
    await db_session.commit()
    assert _marks(await _recall_rows(db_session, a.user_id, ws, ctx, [a2])) == {a2: [chain[-2]]}


@pytest.mark.asyncio
async def test_a_sleep_link_counts_and_its_older_row_is_unmarked(db_session):
    a, _, ws, ctx, _ = await _seed(db_session, private=False, link=False)
    x = await _mem(db_session, ctx, a, age_minutes=60)
    a2 = await _mem(db_session, ctx, a, age_minutes=50)
    b = await _mem(db_session, ctx, a, age_minutes=40)
    await _supersede(
        db_session,
        ctx,
        a,
        b,
        x,
        origin=EDGE_ORIGIN_SEMANTIC,
        edge_metadata={"source": EDGE_SOURCE_SLEEP_SUPERSEDE_APPLY, "report_id": str(uuid4())},
    )
    await _supersede(db_session, ctx, a, a2, x)
    await db_session.commit()

    rows = await _recall_rows(db_session, a.user_id, ws, ctx, [x, a2, b])

    # A2's declared edge hides X; with Sleep's link alone X would stay.
    assert _marks(rows) == {a2: [b], b: [a2]}


@pytest.mark.asyncio
async def test_a_sleep_links_older_row_stays_unmarked(db_session):
    a, _, ws, ctx, _ = await _seed(db_session, private=False, link=False)
    w = await _mem(db_session, ctx, a, age_minutes=70)
    x = await _mem(db_session, ctx, a, age_minutes=60)
    a2 = await _mem(db_session, ctx, a, age_minutes=50)
    b = await _mem(db_session, ctx, a, age_minutes=40)
    # X replaced W, and Sleep linked B over X (X stays in recall).
    await _supersede(db_session, ctx, a, x, w)
    await _supersede(db_session, ctx, a, a2, w)
    await _supersede(
        db_session,
        ctx,
        a,
        b,
        x,
        origin=EDGE_ORIGIN_SEMANTIC,
        edge_metadata={"source": EDGE_SOURCE_SLEEP_SUPERSEDE_APPLY, "report_id": str(uuid4())},
    )
    await db_session.commit()

    rows = await _recall_rows(db_session, a.user_id, ws, ctx, [x, a2, b])

    assert x in rows and rows[x].superseded_by == b
    assert _marks(rows) == {a2: [b], b: [a2]}


@pytest.mark.asyncio
async def test_include_superseded_rows_stay_unmarked(db_session):
    a, _, ws, ctx, x, a2, b = await _double_heads(db_session)

    rows = await _recall_rows(db_session, a.user_id, ws, ctx, [x, a2, b], include_superseded=True)

    assert list(rows) == [x, a2, b]
    assert _marks(rows) == {a2: [b], b: [a2]}


# --------------------------------------------------------------------------
# No repetition of what the row already names
# --------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_a_head_the_suggestion_names_is_not_repeated(db_session):
    a, _, ws, ctx, _x, a2, b = await _double_heads(db_session)
    await db_session.execute(
        update(Memory)
        .where(Memory.id == a2)
        .values(
            supersede_candidate={
                "memory_id": str(b),
                "similarity": 0.93,
                "detected_at": "2026-12-01T00:00:00Z",
            }
        )
    )
    await db_session.commit()

    rows = await _recall_rows(db_session, a.user_id, ws, ctx, [a2, b])

    assert rows[a2].supersede_candidate.memory_id == b
    assert _marks(rows) == {b: [a2]}


@pytest.mark.asyncio
async def test_the_head_target_superseded_by_names_is_not_repeated(db_session):
    a, _, ws, ctx, x, a2, b = await _double_heads(db_session)
    z = await _mem(db_session, ctx, a, age_minutes=70)
    await _supersede(db_session, ctx, a, b, z)
    await db_session.execute(
        update(Memory)
        .where(Memory.id == a2)
        .values(
            supersede_candidate={
                "memory_id": str(z),
                "similarity": 0.93,
                "detected_at": "2026-12-01T00:00:00Z",
            }
        )
    )
    await db_session.commit()

    rows = await _recall_rows(db_session, a.user_id, ws, ctx, [a2, b, x, z])

    assert rows[a2].supersede_candidate.target_superseded_by == b
    assert _marks(rows) == {b: [a2]}


@pytest.mark.asyncio
async def test_a_contradicting_head_is_not_repeated(db_session):
    a, _, ws, ctx, _x, a2, b = await _double_heads(db_session)
    db_session.add(
        NeuralMemoryEdge(
            user_id=a.user_id,
            src_id=b,
            dst_id=a2,
            edge_type=EDGE_TYPE_CONTRADICTS,
            weight=1.0,
            confidence=1.0,
            workspace_id=ctx.workspace_id,
            context_id=ctx.id,
            origin=EDGE_ORIGIN_DECLARED,
        )
    )
    await db_session.commit()

    rows = await _recall_rows(db_session, a.user_id, ws, ctx, [a2, b])

    assert rows[a2].contradicts == [b] and rows[b].contradicts == [a2]
    assert _marks(rows) == {}


@pytest.mark.asyncio
async def test_a_folded_head_is_not_repeated(db_session):
    a, _, ws, ctx, _x, a2, b = await _double_heads(db_session)
    memories = {
        str(m.id): m
        for m in (await db_session.execute(select(Memory).where(Memory.id.in_([a2, b]))))
        .scalars()
        .all()
    }
    svc = MemoryService(db_session)

    responses = await svc._recall_build_responses(
        RecallRequest(query="q", k=10),
        [{"id": str(b), "score": 0.9}],
        memories,
        shadow_map={},
        contradiction_map={},
        user_id=a.user_id,
        fold_map={b: [a2]},
        superseding={a2, b},
    )

    assert [r.memory_id for r in responses] == [b]
    assert responses[0].folded.memory_ids == [a2]
    assert responses[0].also_current is None


@pytest.mark.asyncio
async def test_current_siblings_drops_known_ids_before_the_cap(db_session):
    a, _, ws, ctx, _x, a2, b = await _double_heads(db_session)
    row = (await db_session.execute(select(Memory).where(Memory.id == b))).scalar_one()

    assert await current_siblings(db_session, {b: row}, filters=None, user_id=a.user_id) == {
        b: [a2]
    }
    assert (
        await current_siblings(
            db_session, {b: row}, filters=None, user_id=a.user_id, known={b: {a2}}
        )
        == {}
    )
    assert await current_siblings(db_session, {}, filters=None, user_id=a.user_id) == {}


# --------------------------------------------------------------------------
# Which version to keep (#3228)
# --------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_each_named_version_carries_its_date(db_session):
    # observed_at as stored when the memory has one, else created_at (UTC, Z).
    a, _, ws, ctx, _x, a2, b = await _double_heads(db_session)
    await db_session.execute(
        update(Memory).where(Memory.id == b).values(details={"observed_at": "2026-12-16"})
    )
    await db_session.commit()
    created_a2 = (
        await db_session.execute(select(Memory.created_at).where(Memory.id == a2))
    ).scalar_one()

    rows = await _recall_rows(db_session, a.user_id, ws, ctx, [a2, b])

    assert rows[a2].also_current.dates == ["2026-12-16"]
    assert rows[b].also_current.dates == [to_utc_iso(created_a2)]
    # The row's own date, read the same way, so a minimal row (no created_at)
    # can still be compared with the others.
    assert rows[a2].also_current.own_date == to_utc_iso(created_a2)
    assert rows[b].also_current.own_date == "2026-12-16"
    assert rows[b].model_dump(mode="json")["also_current"] == {
        "memory_ids": [str(a2)],
        "dates": [to_utc_iso(created_a2)],
        "own_date": "2026-12-16",
        "hint": ALSO_CURRENT_HINT,
    }


@pytest.mark.asyncio
async def test_deleting_a_wrong_edge_brings_both_versions_and_the_mark_back(db_session):
    # The issue's failure: the edge points from the stale version to the one
    # that holds now, so recall shows only the stale one, unmarked.
    a, _, ws, ctx, x, a2, b = await _double_heads(db_session)
    await _declare(db_session, a, ws, ctx, a2, b, edge_type=EDGE_TYPE_SUPERSEDES)
    await db_session.commit()

    rows = await _recall_rows(db_session, a.user_id, ws, ctx, [a2, b, x])
    assert list(rows) == [a2]
    assert _marks(rows) == {}

    # delete_edge's repository call: both are current and marked again, so the
    # client can link them the right way round.
    deleted = await NeuralEdgeRepository(db_session).delete_edge(
        user_id=a.user_id, src_id=a2, dst_id=b, workspace_id=str(ws.id), context_id=str(ctx.id)
    )
    await db_session.commit()
    assert deleted

    rows = await _recall_rows(db_session, a.user_id, ws, ctx, [a2, b, x])
    assert list(rows) == [a2, b]
    assert _marks(rows) == {a2: [b], b: [a2]}


# --------------------------------------------------------------------------
# Cost: statements per recall, and failure
# --------------------------------------------------------------------------


@contextmanager
def _sibling_statements(db) -> Iterator[list[str]]:
    """The SQL ``current_siblings`` sends, and how often it is called."""
    import services.supersede_successor as successor

    executed: list[str] = []
    window = {"open": False, "calls": 0}
    original = successor.current_siblings

    async def counted(*args: Any, **kwargs: Any):
        window["open"] = True
        window["calls"] += 1
        try:
            return await original(*args, **kwargs)
        finally:
            window["open"] = False

    def listener(_conn, _cursor, statement, _params, _context, _executemany):
        if window["open"]:
            executed.append(statement)

    engine = db.bind.sync_engine
    event.listen(engine, "before_cursor_execute", listener)
    try:
        with patch.object(successor, "current_siblings", counted):
            yield executed
    finally:
        event.remove(engine, "before_cursor_execute", listener)


@contextmanager
def _edge_reads(db) -> Iterator[list[str]]:
    executed: list[str] = []

    def listener(_conn, _cursor, statement, _params, _context, _executemany):
        if "neural_memory_edges" in statement:
            executed.append(statement)

    engine = db.bind.sync_engine
    event.listen(engine, "before_cursor_execute", listener)
    try:
        yield executed
    finally:
        event.remove(engine, "before_cursor_execute", listener)


@pytest.mark.asyncio
async def test_no_superseder_on_the_page_costs_nothing(db_session):
    a, _, ws, ctx, _ = await _seed(db_session, private=False, link=False)
    plain = [await _mem(db_session, ctx, a, age_minutes=10 + i) for i in range(5)]
    x = await _mem(db_session, ctx, a, age_minutes=60)
    b = await _mem(db_session, ctx, a, age_minutes=40)
    await _supersede(db_session, ctx, a, b, x)
    await db_session.commit()

    with _sibling_statements(db_session) as executed, _edge_reads(db_session) as edges:
        rows = await _recall_rows(db_session, a.user_id, ws, ctx, plain)
    assert _marks(rows) == {}
    assert executed == []
    # The shadowing read and the one contradicts/supersedes read, as before.
    assert len(edges) == 2, edges


@pytest.mark.asyncio
@pytest.mark.parametrize("pairs", [1, 25])
async def test_superseders_on_the_page_cost_one_statement(db_session, pairs):
    a, _, ws, ctx, _ = await _seed(db_session, private=False, link=False)
    pool: list[UUID] = []
    for i in range(pairs):
        x = await _mem(db_session, ctx, a, age_minutes=600 + i)
        first = await _mem(db_session, ctx, a, age_minutes=300 + i)
        second = await _mem(db_session, ctx, a, age_minutes=100 + i)
        await _supersede(db_session, ctx, a, first, x)
        await _supersede(db_session, ctx, a, second, x)
        pool += [first, second]
    await db_session.commit()

    with _sibling_statements(db_session) as executed:
        rows = await _recall_rows(db_session, a.user_id, ws, ctx, pool, k=len(pool))
    assert len(_marks(rows)) == 2 * pairs
    reads = [s for s in executed if "SAVEPOINT" not in s]
    assert len(reads) == 1, executed


@pytest.mark.asyncio
async def test_a_failed_lookup_leaves_the_recall_intact(db_session):
    import services.supersede_successor as successor

    a, _, ws, ctx, x, a2, b = await _double_heads(db_session)

    async def broken(db, *args: Any, **kwargs: Any):
        await db.execute(text("SELECT 1/0"))

    with patch.object(successor, "current_siblings", broken):
        rows = await _recall_rows(db_session, a.user_id, ws, ctx, [a2, b, x])

    assert list(rows) == [a2, b]
    assert _marks(rows) == {}
    # The session is still usable.
    await db_session.execute(select(func.count()).select_from(Memory))
    await db_session.commit()


@pytest.mark.asyncio
async def test_a_share_style_read_without_acceptance_is_unmarked(db_session):
    a, _, ws, ctx, x, a2, b = await _double_heads(db_session)
    svc = MemoryService(db_session)
    svc.search_service.hybrid_search = AsyncMock(  # type: ignore[method-assign]
        return_value=[{"id": str(m), "score": 0.9} for m in (a2, b)]
    )
    response = await svc.recall(
        RecallRequest(query="breakfast", k=10),
        user_id=a.user_id,
        current_context_id=ctx.id,
        current_workspace_id=ws.id,
        supersede_acceptance=False,
    )

    assert [r.also_current for r in response.results] == [None, None]
