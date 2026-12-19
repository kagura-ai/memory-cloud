"""#3245: the caps of the user facts lane, on Postgres.

The recall (REST shape, ``stamp_delivery=True``) and the MCP reply built from
the same recall (``stamp_delivery=False`` then ``_recall_reply`` at the
default ``max_chars``), the search-config repository (write, clear, reset,
CHECK), the export, ``lane_size`` and ``get_context_info``. Stubbed as in
tests/integration/test_3014_user_facts_lane_db.py: the embedding task, the
Redis quota and ``SearchService.hybrid_search``.

Not executed in the local unit run — needs the DB container.

These tests commit, so each deletes what it wrote (the #3014 harness's
autouse fixture).
"""

from __future__ import annotations

import json
from collections.abc import AsyncIterator
from unittest.mock import AsyncMock, patch
from uuid import UUID

import pytest
from sqlalchemy import select, update
from sqlalchemy.exc import IntegrityError

from models.config import ContextSearchConfig
from models.memory import (
    EDGE_ORIGIN_DECLARED,
    EDGE_TYPE_SUPERSEDES,
    SOURCE_TYPE_CONNECTOR,
    Memory,
    NeuralMemoryEdge,
)
from models.schemas import ContextSearchConfigUpdate
from repositories.config_repository import ContextSearchConfigRepository
from services.memory_counts import lane_size
from services.resource_indexer import resource_point_id
from services.supersede_verify import embedded_text_digest
from services.user_facts_lane import USER_FACTS_POOL_MARGIN, USER_FACTS_ROWS, row_in_lane
from tests.integration.test_3014_user_facts_lane_db import (
    _delete_committed_rows,  # noqa: F401 — autouse fixture
    _remember,
    _run,
    _scope,
    _Search,
    quiet_write,  # noqa: F401 — fixture
)

# No embedding task, no Redis quota (the #3014 harness's fixture).
pytestmark = pytest.mark.usefixtures("quiet_write")

_BASE = {
    "semantic_weight": 0.6,
    "bm25_weight": 0.4,
    "fetch_factor": 3,
    "use_rerank": False,
    "reranker_provider": "voyage",
    "reranker_model": "rerank-2",
}


async def _caps(db, context_id: UUID, rows: int | None, chars: int | None = None) -> None:
    await db.execute(
        update(ContextSearchConfig)
        .where(ContextSearchConfig.context_id == context_id)
        .values(user_facts_lane_rows=rows, user_facts_lane_chars=chars)
    )
    await db.commit()


async def _six_facts(db, owner, ws, ctx, body: str = "Stairs hurt.") -> list[UUID]:
    return [
        await _remember(db, owner, ws, ctx, f"The user fact number {i}", f"{body} {i}")
        for i in range(6)
    ]


async def _delivered(db, ids: list[UUID]) -> set[UUID]:
    db.expire_all()
    rows = await db.execute(
        select(Memory.id).where(Memory.id.in_(ids), Memory.first_delivered_at.is_not(None))
    )
    return set(rows.scalars())


# ----------------------------------------------------------------- recall


@pytest.mark.asyncio
async def test_without_caps_the_lane_is_as_released(db_session):
    owner, ws, ctx = await _scope(db_session)
    facts = await _six_facts(db_session, owner, ws, ctx)
    search = _Search(main=[], lane=facts)

    response = await _run(db_session, owner, ws, ctx, search, k=5, full=1)

    assert [r.memory_id for r in response.user_facts] == facts[:USER_FACTS_ROWS]
    assert search.lane_calls[0]["k"] == USER_FACTS_ROWS + USER_FACTS_POOL_MARGIN


@pytest.mark.asyncio
async def test_a_row_cap_of_five_returns_five_lane_rows_on_rest(db_session):
    owner, ws, ctx = await _scope(db_session)
    facts = await _six_facts(db_session, owner, ws, ctx)
    await _caps(db_session, ctx.id, 5)
    search = _Search(main=[], lane=facts)

    response = await _run(db_session, owner, ws, ctx, search, k=5, full=1)

    assert [r.memory_id for r in response.user_facts] == facts[:5]
    assert all(r.content is not None for r in response.user_facts)
    assert search.lane_calls[0]["k"] == 5 + USER_FACTS_POOL_MARGIN
    # The REST shape stamps what it ships.
    assert await _delivered(db_session, facts) == set(facts[:5])


@pytest.mark.asyncio
async def test_a_row_cap_of_five_returns_five_lane_rows_on_mcp(db_session):
    from mcp_server.tools.memory import _recall_reply, _record_reply_delivery
    from services.memory_service import MemoryService
    from utils.response_budget import DEFAULT_MAX_CHARS

    owner, ws, ctx = await _scope(db_session)
    facts = await _six_facts(db_session, owner, ws, ctx)
    await _caps(db_session, ctx.id, 5)
    search = _Search(main=[], lane=facts)

    response = await _run(db_session, owner, ws, ctx, search, k=5, full=1, stamp_delivery=False)
    reply = _recall_reply(response, ctx, "compact", DEFAULT_MAX_CHARS)

    assert [item["memory_id"] for item in reply["user_facts"]] == [str(m) for m in facts[:5]]
    assert await _delivered(db_session, facts) == set()
    await _record_reply_delivery(MemoryService(db_session), reply)
    await db_session.commit()
    assert await _delivered(db_session, facts) == set(facts[:5])


@pytest.mark.asyncio
async def test_the_character_cap_on_rest(db_session):
    owner, ws, ctx = await _scope(db_session)
    # 24 characters of summary, 1,000 of content each.
    facts = [
        await _remember(db_session, owner, ws, ctx, f"The user fact number {i:03d}", "x" * 1_000)
        for i in range(6)
    ]
    await _caps(db_session, ctx.id, 5, 1_200)
    search = _Search(main=[], lane=facts)

    response = await _run(db_session, owner, ws, ctx, search, k=5, full=1)

    lane = response.user_facts
    assert sum(len(r.summary) + len(r.content or "") for r in lane) <= 1_200
    # The first row ships its content; the next ones give theirs up before
    # any of them is dropped.
    assert [r.memory_id for r in lane] == facts[:5]
    assert [r.content is not None for r in lane] == [True, False, False, False, False]
    assert await _delivered(db_session, facts) == {facts[0]}


# ------------------------------------------------------------- repository


async def _stored(db, context_id: UUID) -> tuple[int | None, int | None]:
    db.expire_all()
    row = (
        await db.execute(
            select(
                ContextSearchConfig.user_facts_lane_rows,
                ContextSearchConfig.user_facts_lane_chars,
            ).where(ContextSearchConfig.context_id == context_id)
        )
    ).one()
    return row[0], row[1]


@pytest.mark.asyncio
async def test_write_clear_and_reset(db_session):
    _owner, _ws, ctx = await _scope(db_session)
    ctx_id = ctx.id  # _stored expires the session's objects
    repo = ContextSearchConfigRepository(db_session)
    assert await _stored(db_session, ctx_id) == (None, None)

    await repo.update(
        ctx_id,
        ContextSearchConfigUpdate(**_BASE, user_facts_lane_rows=10, user_facts_lane_chars=4000),
    )
    assert await _stored(db_session, ctx_id) == (10, 4000)

    # An update that omits them leaves them alone.
    await repo.update(ctx_id, ContextSearchConfigUpdate(**{**_BASE, "fetch_factor": 4}))
    assert await _stored(db_session, ctx_id) == (10, 4000)

    # A reset keeps them.
    await repo.reset_to_default(ctx_id)
    assert await _stored(db_session, ctx_id) == (10, 4000)

    # An explicit null clears one.
    await repo.update(ctx_id, ContextSearchConfigUpdate(**_BASE, user_facts_lane_chars=None))
    assert await _stored(db_session, ctx_id) == (10, None)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "values",
    [
        {"user_facts_lane_rows": 0},
        {"user_facts_lane_rows": 21},
        {"user_facts_lane_chars": 499},
        {"user_facts_lane_chars": 20001},
    ],
)
async def test_the_checks_refuse_out_of_range_values(db_session, values):
    _owner, _ws, ctx = await _scope(db_session)
    with pytest.raises(IntegrityError):
        await db_session.execute(
            update(ContextSearchConfig)
            .where(ContextSearchConfig.context_id == ctx.id)
            .values(**values)
        )
    await db_session.rollback()


@pytest.mark.asyncio
async def test_the_export_carries_the_caps(db_session):
    from models.schemas import ExportedSearchConfig
    from services.context_service import ContextService

    owner, _ws, ctx = await _scope(db_session)
    out = await ContextService(db_session).export_context(owner, ctx.id, key_workspace_id=None)
    assert out.search_config is not None
    assert (out.search_config.user_facts_lane_rows, out.search_config.user_facts_lane_chars) == (
        None,
        None,
    )
    await _caps(db_session, ctx.id, 7, 3000)
    out = await ContextService(db_session).export_context(owner, ctx.id, key_workspace_id=None)
    again = ExportedSearchConfig.model_validate(json.loads(out.search_config.model_dump_json()))
    assert (again.user_facts_lane_rows, again.user_facts_lane_chars) == (7, 3000)


# -------------------------------------------------------------- lane_size


@pytest.mark.asyncio
async def test_lane_size_counts_the_fact_arm(db_session):
    owner, ws, ctx = await _scope(db_session)
    await _remember(db_session, owner, ws, ctx, "Knee injury", "y" * 2_000)
    back = await _remember(db_session, owner, ws, ctx, "Back pain today", "short")
    gone = await _remember(db_session, owner, ws, ctx, "Old fact deleted", "old")
    older = await _remember(db_session, owner, ws, ctx, "Older state", "older")
    await _remember(db_session, owner, ws, ctx, "A note, not a fact", "not a fact", "note")
    await db_session.execute(
        update(Memory).where(Memory.id == gone).values(deleted_at=Memory.created_at)
    )
    # A declared supersedes edge from a live newer row hides the older one.
    db_session.add(
        NeuralMemoryEdge(
            workspace_id=ws.id,
            context_id=ctx.id,
            user_id=owner,
            src_id=back,
            dst_id=older,
            edge_type=EDGE_TYPE_SUPERSEDES,
            origin=EDGE_ORIGIN_DECLARED,
            weight=1.0,
        )
    )
    await db_session.commit()

    size = await lane_size(db_session, ctx.id)
    assert (size.fact_rows, size.marked_rows, size.rows) == (2, None, 2)
    # Content counts at most 1,500 characters per row (the knee row's 2,000).
    assert size.chars == len("Knee injury") + 1_500 + len("Back pain today") + len("short")

    # Limited to the given authors (a private context's reader).
    assert (await lane_size(db_session, ctx.id, fact_authors=["someone-else"])).rows == 0
    assert (await lane_size(db_session, ctx.id, fact_authors=[owner])).rows == 2


@pytest.mark.asyncio
async def test_lane_size_counts_the_marked_arm_only_when_asked(db_session):
    owner, ws, ctx = await _scope(db_session)
    await _remember(db_session, owner, ws, ctx, "A plain fact row", "f")
    marked = await _remember(db_session, owner, ws, ctx, "Marked note", "m", "note")
    stale = await _remember(db_session, owner, ws, ctx, "Stale mark", "s", "note")
    await db_session.execute(
        update(Memory)
        .where(Memory.id == marked)
        .values(user_fact=True, user_fact_digest="d" * 32, embedded_text_digest="d" * 32)
    )
    await db_session.execute(
        update(Memory)
        .where(Memory.id == stale)
        .values(user_fact=True, user_fact_digest="a" * 32, embedded_text_digest="b" * 32)
    )
    await db_session.commit()

    plain = await lane_size(db_session, ctx.id)
    assert (plain.fact_rows, plain.marked_rows, plain.rows) == (1, None, 1)
    both = await lane_size(db_session, ctx.id, mark_authors=[owner])
    assert (both.fact_rows, both.marked_rows, both.rows) == (1, 1, 2)
    other = await lane_size(db_session, ctx.id, mark_authors=["someone-else"])
    assert (other.marked_rows, other.rows) == (0, 1)


@pytest.mark.asyncio
async def test_lane_size_counts_only_marked_rows_the_lane_returns(db_session):
    """A valid mark on a row the mark never judges is not counted.

    A metadata edit that keeps the text keeps the digest, so a marked row later
    retyped ``time``, made a guardrail, a connector row or an indexer row still
    carries a valid mark; the lane's row check (``row_in_lane``) drops it, and
    ``lane_size`` must agree with that check row by row.
    """
    owner, ws, ctx = await _scope(db_session)
    await _remember(db_session, owner, ws, ctx, "A plain fact row", "f")
    kept = await _remember(db_session, owner, ws, ctx, "Marked note kept", "k", "note")
    retyped = await _remember(db_session, owner, ws, ctx, "Marked then time", "t", "note")
    upper = await _remember(db_session, owner, ws, ctx, "Marked then Time", "u", "note")
    guard = await _remember(db_session, owner, ws, ctx, "Marked then guardrail", "g", "note")
    feed = await _remember(db_session, owner, ws, ctx, "Marked connector row", "c", "note")
    indexed = await _remember(db_session, owner, ws, ctx, "Marked indexer row", "r", "note")
    marked = [kept, retyped, upper, guard, feed, indexed]
    for memory_id in marked:
        row = await db_session.get(Memory, memory_id)
        digest = embedded_text_digest(row.summary or "", row.content or "")
        row.user_fact = True
        row.user_fact_digest = digest
        row.embedded_text_digest = digest
    window = {"trigger": {"from": "2026-01-01T00:00:00", "until": "2026-01-02T00:00:00"}}
    await db_session.execute(
        update(Memory).where(Memory.id == retyped).values(type="time", details=window)
    )
    await db_session.execute(update(Memory).where(Memory.id == upper).values(type=" Time"))
    await db_session.execute(
        update(Memory)
        .where(Memory.id == guard)
        .values(details={"tool_trigger": {"tool": "Bash", "pattern": "rm"}})
    )
    await db_session.execute(
        update(Memory).where(Memory.id == feed).values(source_type=SOURCE_TYPE_CONNECTOR)
    )
    await db_session.execute(
        update(Memory)
        .where(Memory.id == indexed)
        .values(
            details={"resource_id": "handbook", "doc_id": "doc-1", "version": 1},
            summary_embedding_id=resource_point_id("handbook", "doc-1", 1),
        )
    )
    await db_session.commit()
    context_id = ctx.id
    db_session.expire_all()

    size = await lane_size(db_session, context_id, mark_authors=[owner])
    assert (size.fact_rows, size.marked_rows, size.rows) == (1, 1, 2)
    assert size.chars == len("A plain fact row") + 1 + len("Marked note kept") + 1

    rows = (await db_session.execute(select(Memory).where(Memory.id.in_(marked)))).scalars()
    in_lane = {row.id for row in rows if row_in_lane(row, mark_authors=[owner])}
    assert in_lane == {kept}


# -------------------------------------------------------- get_context_info


def _get_db(db):
    async def get_db() -> AsyncIterator:
        yield db

    return get_db


async def _context_info(db, owner: str, ws, ctx) -> dict:
    from mcp_server.tools.context import handle_get_context_info

    with (
        patch("db.base.get_db", new=_get_db(db)),
        patch("mcp_server.tools.context._log_tool_usage", new=AsyncMock()),
    ):
        (block,) = await handle_get_context_info({"context_id": str(ctx.id)}, owner, ws.id)
    return json.loads(block.text)


@pytest.mark.asyncio
async def test_get_context_info_reports_the_lane_only_with_a_cap(db_session):
    owner, ws, ctx = await _scope(db_session)
    for i in range(3):
        await _remember(db_session, owner, ws, ctx, f"Fact number {i}", "body")

    before = await _context_info(db_session, owner, ws, ctx)
    assert before["status"] == "success"
    assert "user_facts_lane" not in before["stats"]
    assert "user_facts_lane_rows" not in before["context"]["search_config"]

    await _caps(db_session, ctx.id, 2, 500)
    after = await _context_info(db_session, owner, ws, ctx)
    assert list(after) == list(before)
    assert after["stats"]["user_facts_lane"] == {
        "rows": 3,
        "chars": 3 * (len("Fact number 0") + len("body")),
        "fact_rows": 3,
        "max_rows": 2,
        "max_chars": 500,
        "over_cap": True,
    }
    search_config = after["context"]["search_config"]
    assert (search_config["user_facts_lane_rows"], search_config["user_facts_lane_chars"]) == (
        2,
        500,
    )
