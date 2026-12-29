"""``measurement_count`` on reference, recall and list (#3372), on Postgres.

Memories are written through ``MemoryService.remember()`` and read through the
MCP handlers; only the vector search, the embedding task and the quota are
stubbed (``test_3014_user_facts_lane_db``). The number equals the rows the
measurement lane lists for the same memory and caller.

Not executed in the local unit run — needs the DB container.
"""

from __future__ import annotations

import json
from collections.abc import Iterator
from contextlib import contextmanager
from datetime import datetime
from unittest.mock import AsyncMock, MagicMock, patch
from uuid import UUID, uuid4

import pytest
from sqlalchemy import delete, event, func, select, text, update

from models.auth import Context
from models.measurement import Measurement
from models.memory import Memory
from models.schemas import ForgetRequest, RememberRequest
from services.measurement_service import (
    MeasurementReadScope,
    MeasurementService,
    build_measurement_filter,
    count_measurements_by_memory,
)
from services.memory_service import MemoryService
from tests.integration.test_3014_user_facts_lane_db import (  # noqa: F401
    _context,
    _delete_committed_rows,
    _patched,
    _remember,
    _scope,
    _Search,
    quiet_write,
)
from tests.integration.test_3288_memory_origin_db import (
    _handler_env,
    _member,
    _recall,
    _reference,
)
from utils.recall_projection import RECALL_VERBOSITIES

pytestmark = pytest.mark.asyncio

T0 = datetime(2026, 3, 10, 8, 0, 0)
KEY = "measurement_count"


async def _observe(db, ctx_id: UUID, memory_id: UUID | None, count: int = 1) -> None:
    db.add_all(
        Measurement(
            context_id=ctx_id, memory_id=memory_id, metric="weight", value=float(i), measured_at=T0
        )
        for i in range(count)
    )
    await db.commit()


async def _list(db, caller, ws, ctx, **args) -> dict:
    from mcp_server.tools.listing import handle_list

    get_db, _usage = _handler_env(db)
    with get_db, patch("mcp_server.tools.listing._log_tool_usage", AsyncMock()):
        (block,) = await handle_list({"context_id": str(ctx.id), **args}, caller, ws.id)
    reply = json.loads(block.text)
    assert reply["status"] == "success", reply
    return reply


def _by_id(rows: list[dict]) -> dict[str, int | None]:
    """Memory id to its count; None where the key is absent (it is never null)."""
    assert all(row.get(KEY, 1) for row in rows), rows
    return {row["memory_id"]: row.get(KEY) for row in rows}


async def _counts(db, caller, ws, ctx, memory_id: UUID) -> list[int | None]:
    """What reference, list and recall say about one memory, in that order."""
    listed = await _list(db, caller, ws, ctx)
    recalled = await _recall(db, caller, ws, ctx, [memory_id])
    return [
        (await _reference(db, caller, ws, ctx, memory_id)).get(KEY),
        _by_id(listed["memories"])[str(memory_id)],
        _by_id(recalled["results"])[str(memory_id)],
    ]


@contextmanager
def _measurement_statements(db) -> Iterator[list[str]]:
    executed: list[str] = []

    def listener(_conn, _cursor, statement, _params, _context, _executemany):
        if "measurements" in statement:
            executed.append(statement)

    engine = db.bind.sync_engine
    event.listen(engine, "before_cursor_execute", listener)
    try:
        yield executed
    finally:
        event.remove(engine, "before_cursor_execute", listener)


# ------------------------------------------------------------------ the number


async def test_a_memory_written_with_two_observations_says_two(db_session, quiet_write):  # noqa: F811
    owner, ws, ctx = await _scope(db_session, lane=False)
    written = await MemoryService(db_session).remember(
        RememberRequest(
            summary="Morning check",
            content="Weight and pulse.",
            type="note",
            observations=[
                {"metric": "weight", "value": 70.5, "unit": "kg"},
                {"metric": "pulse", "value": 61},
            ],
            idempotency_key="k",
        ),
        user_id=owner,
        client="pytest",
        current_context_id=ctx.id,
        current_workspace_id=ws.id,
    )
    two = written.memory_id
    one = await _remember(db_session, owner, ws, ctx, "A page with one number", "A.", "note")
    await _observe(db_session, ctx.id, one)
    none = await _remember(db_session, owner, ws, ctx, "A page without numbers", "B.", "note")
    # A standalone observation belongs to no memory.
    await _observe(db_session, ctx.id, None)

    expected = {str(two): 2, str(one): 1, str(none): None}
    assert _by_id((await _list(db_session, owner, ws, ctx))["memories"]) == expected
    assert (
        _by_id([await _reference(db_session, owner, ws, ctx, m) for m in (two, one, none)])
        == expected
    )
    for verbosity in RECALL_VERBOSITIES:
        reply = await _recall(db_session, owner, ws, ctx, [two, one, none], verbosity=verbosity)
        assert _by_id(reply["results"]) == expected


async def test_an_earlier_version_says_it_too(db_session, quiet_write):  # noqa: F811
    from models.schemas import UpdateMemoryRequest

    owner, ws, ctx = await _scope(db_session, lane=False)
    row = await _remember(db_session, owner, ws, ctx, "First wording", "A.", "note")
    await _observe(db_session, ctx.id, row, 2)
    with patch("services.memory_service.update_memory_payload_in_qdrant", new=AsyncMock()):
        await MemoryService(db_session).update_memory(
            UpdateMemoryRequest(memory_id=row, importance=0.9), owner
        )

    earlier = await _reference(db_session, owner, ws, ctx, row, version=1)
    assert earlier["historical"] is True
    assert earlier[KEY] == 2


async def test_the_user_facts_rows_say_it_too(db_session, quiet_write):  # noqa: F811
    owner, ws, ctx = await _scope(db_session)
    main = await _remember(db_session, owner, ws, ctx, "Shopping list", "Rice.", "note")
    knee = await _remember(db_session, owner, ws, ctx, "The user injured a knee", "Stairs.")
    back = await _remember(db_session, owner, ws, ctx, "The user has a bad back", "Lifting.")
    await _observe(db_session, ctx.id, main)
    await _observe(db_session, ctx.id, knee, 3)

    with _measurement_statements(db_session) as executed:
        reply = await _recall(db_session, owner, ws, ctx, [main], [knee, back])

    assert _by_id(reply["results"]) == {str(main): 1}
    assert _by_id(reply["user_facts"]) == {str(knee): 3, str(back): None}
    assert len(executed) == 1  # both lanes in one read


async def test_deleted_measurements_leave_the_next_read(db_session, quiet_write):  # noqa: F811
    owner, ws, ctx = await _scope(db_session, lane=False)
    row = await _remember(db_session, owner, ws, ctx, "A page with two numbers", "A.", "note")
    await _observe(db_session, ctx.id, row, 2)
    assert await _counts(db_session, owner, ws, ctx, row) == [2, 2, 2]

    for left in (1, None):
        first = select(func.min(Measurement.value)).where(Measurement.memory_id == row)
        await db_session.execute(
            delete(Measurement).where(
                Measurement.memory_id == row, Measurement.value == first.scalar_subquery()
            )
        )
        await db_session.commit()
        assert await _counts(db_session, owner, ws, ctx, row) == [left, left, left]


async def test_a_forgotten_memory_takes_its_count_and_a_restore_returns_it(
    db_session,
    quiet_write,  # noqa: F811
):
    from mcp_server.tools.memory import handle_reference

    owner, ws, ctx = await _scope(db_session, lane=False)
    row = await _remember(db_session, owner, ws, ctx, "A page with two numbers", "A.", "note")
    await _observe(db_session, ctx.id, row, 2)
    with (
        patch("services.memory_service.spawn_embedding_task", MagicMock()),
        patch("db.qdrant.delete_points_from_qdrant", AsyncMock()),
        patch("db.qdrant.delete_chunk_points", AsyncMock()),
    ):
        await MemoryService(db_session).forget(ForgetRequest(memory_id=row), owner)

        assert (await _list(db_session, owner, ws, ctx))["memories"] == []
        assert (await _recall(db_session, owner, ws, ctx, [row]))["results"] == []
        get_db, usage = _handler_env(db_session)
        with get_db, usage:
            (block,) = await handle_reference(
                {"memory_id": str(row), "context_id": str(ctx.id)}, owner, ws.id
            )
        assert json.loads(block.text)["error"] == "memory_not_found"
        assert KEY not in block.text
        # The lookup itself counts nothing for a memory in the trash.
        assert await count_measurements_by_memory(db_session, [row]) == {}

        await MemoryService(db_session).restore_forgotten(row, owner)
    assert await _counts(db_session, owner, ws, ctx, row) == [2, 2, 2]


# --------------------------------------------------------------- the statements


async def test_one_statement_whatever_the_page_size(db_session, quiet_write):  # noqa: F811
    owner, ws, ctx = await _scope(db_session, lane=False)
    with _measurement_statements(db_session) as executed:
        assert (await _list(db_session, owner, ws, ctx))["memories"] == []
        assert (await _recall(db_session, owner, ws, ctx, []))["results"] == []
    assert executed == []

    rows = [
        await _remember(db_session, owner, ws, ctx, f"Reading number {i}", f"Text {i}.", "note")
        for i in range(25)
    ]
    for i, row in enumerate(rows):
        await _observe(db_session, ctx.id, row, 1 + i % 3)
    expected = {str(row): 1 + i % 3 for i, row in enumerate(rows)}

    for size in (1, 25):
        with _measurement_statements(db_session) as executed:
            reply = await _recall(
                db_session, owner, ws, ctx, rows[:size], k=25, verbosity="minimal", full=0
            )
        assert _by_id(reply["results"]) == {str(row): expected[str(row)] for row in rows[:size]}
        assert len(executed) == 1, executed

    for limit, shown in ((1, 1), (50, 25)):
        with _measurement_statements(db_session) as executed:
            listed = _by_id((await _list(db_session, owner, ws, ctx, limit=limit))["memories"])
        assert len(listed) == shown and listed.items() <= expected.items()
        assert len(executed) == 1, executed

    with _measurement_statements(db_session) as executed:
        await _reference(db_session, owner, ws, ctx, rows[0])
    assert len(executed) == 1, executed


async def test_a_cross_context_recall_costs_one_statement_too(db_session, quiet_write):  # noqa: F811
    from mcp_server.tools.memory import handle_recall

    owner, ws, ctx = await _scope(db_session, lane=False)
    other = await _context(db_session, owner, ws)
    here = await _remember(db_session, owner, ws, ctx, "The first context", "A.", "note")
    there = await _remember(db_session, owner, ws, other, "The second context", "B.", "note")
    await _observe(db_session, ctx.id, here, 1)
    await _observe(db_session, other.id, there, 2)

    get_db, usage = _handler_env(db_session)
    with (
        _patched(_Search(main=[here, there], lane=[])),
        get_db,
        usage,
        _measurement_statements(db_session) as executed,
    ):
        (block,) = await handle_recall(
            {"query": "anything", "context_ids": [str(ctx.id), str(other.id)], "k": 10},
            owner,
            ws.id,
        )

    assert _by_id(json.loads(block.text)["results"]) == {str(here): 1, str(there): 2}
    assert len(executed) == 1, executed


# ------------------------------------------------------------- what is readable


@pytest.mark.parametrize("private", [False, True])
async def test_it_equals_what_the_lane_lists_for_the_caller(db_session, quiet_write, private):  # noqa: F811
    owner, ws, ctx = await _scope(db_session, lane=False)
    member = await _member(db_session, ws, ctx)
    writers = [owner] if private else [owner, member]
    rows = [
        await _remember(db_session, author, ws, ctx, f"Row {i} of {author}", "A.", "note")
        for author in writers
        for i in range(3)
    ]
    for i, row in enumerate(rows):
        await _observe(db_session, ctx.id, row, i % 3)
    await _observe(db_session, ctx.id, None, 2)
    # Rows that name the memory from another context are not this context's.
    elsewhere = await _context(db_session, owner, ws)
    await _observe(db_session, elsewhere.id, rows[0], 4)
    await _observe(db_session, elsewhere.id, rows[1], 4)
    if private:
        await db_session.execute(
            update(Context).where(Context.id == ctx.id).values(is_private=True)
        )
        await db_session.commit()

    for caller in writers:
        page = await MeasurementService(db_session).list_observations(
            ctx.id,
            build_measurement_filter(),
            MeasurementReadScope(owner_user_id=caller if private else None, binding=None),
        )
        shown = [item["memory_id"] for item in page.items]
        for row in rows:
            expected = shown.count(str(row)) or None
            assert await _counts(db_session, caller, ws, ctx, row) == [expected] * 3


async def test_a_failed_lookup_leaves_the_reads_intact(db_session, quiet_write):  # noqa: F811
    owner, ws, ctx = await _scope(db_session, lane=False)
    row = await _remember(db_session, owner, ws, ctx, "A page with two numbers", "A.", "note")
    await _observe(db_session, ctx.id, row, 2)

    with patch(
        "services.measurement_service._count_statement", return_value=text("SELECT 1/0")
    ) as broken:
        assert await _counts(db_session, owner, ws, ctx, row) == [None, None, None]
    assert broken.call_count == 3

    # The session goes on: only the savepoint was rolled back.
    await db_session.execute(update(Memory).where(Memory.id == row).values(importance=0.1))
    await db_session.commit()
    assert await _counts(db_session, owner, ws, ctx, row) == [2, 2, 2]
    assert await count_measurements_by_memory(db_session, [uuid4()]) == {}
