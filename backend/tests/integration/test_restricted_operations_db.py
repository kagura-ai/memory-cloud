"""The operations of the fixed tool set on PostgreSQL (#3417).

Every call goes through ``execute_tool_call`` with the credential of an
additional host profile, confined to one workspace, over the real services and
rows. Replaced: the embedding pipeline, the vector search (the candidates in a
given order) and the daily call limit (Redis).
"""

from __future__ import annotations

import asyncio
import json
from collections.abc import AsyncIterator, Iterator
from contextlib import contextmanager
from datetime import datetime, timedelta
from typing import Any
from unittest.mock import ANY, AsyncMock, patch
from uuid import UUID, uuid4

import pytest
import pytest_asyncio
from sqlalchemy import delete, event, select, text
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

import mcp_server.tools as tools_mod
from config.constants import MAX_CONTENT_SIZE
from mcp_server.tools import execute_tool_call
from mcp_server.tools._capacity_gate import invalidate_capacity_candidate_cache
from mcp_server.tools.restricted._handlers import derived_summary
from mcp_server.tools.restricted._models import AppendRequest
from models.auth import UsageStats
from models.measurement import Measurement
from models.memory import NeuralMemoryEdge
from models.memory_write_receipt import MemoryWriteReceipt
from models.schemas import RememberRequest
from services.guardrail_digest import select_last_used_context
from services.memory_service import MemoryService
from services.search_service import SearchService
from tests.integration._turn_world import TurnWorld, backend_pid, wait_blocked
from tests.integration.test_append_memory_db import over_capacity
from tests.integration.test_remember_observations_db import _stored
from tests.mcp_server.test_restricted_tool_set import assert_own_words, restricted

pytestmark = pytest.mark.asyncio(loop_scope="session")

CLIENT = "client-of-an-example-app"
NOT_FOUND = "Not found."


@pytest_asyncio.fixture(loop_scope="session")
async def world(async_engine, monkeypatch) -> AsyncIterator[TurnWorld]:
    maker = async_sessionmaker(async_engine, class_=AsyncSession, expire_on_commit=False)
    monkeypatch.setattr("db.base.async_session_factory", maker)
    w = TurnWorld(maker)
    try:
        yield w
    finally:
        async with maker() as db:
            await db.execute(delete(UsageStats).where(UsageStats.user_id.in_(w.users)))
            await db.commit()
        await w.cleanup()


@pytest.fixture(autouse=True)
def candidates() -> Iterator[list[UUID]]:
    """What the vector search finds, in order; the other outside services are off."""
    found: list[UUID] = []

    async def search(*_args: Any, **_kwargs: Any) -> list[dict[str, Any]]:
        return [{"id": str(m), "score": 0.9 - n / 100} for n, m in enumerate(found)]

    invalidate_capacity_candidate_cache()
    with (
        patch.object(SearchService, "hybrid_search", new=AsyncMock(side_effect=search)),
        patch("services.memory_service.process_pending_embedding", new=AsyncMock()),
        patch.object(tools_mod, "_check_rate_limit", new=AsyncMock(return_value=(True, 1, 1000))),
    ):
        yield found


async def _setup(world: TurnWorld, **context: Any) -> tuple[str, UUID, UUID]:
    owner = await world.user("fixed")
    ws = await world.workspace(owner)
    return owner, ws, await world.context(ws, owner, **context)


async def _call(
    user: str,
    ws: UUID,
    name: str,
    *,
    client: str = CLIENT,
    default: UUID | None = None,
    **args: Any,
) -> dict[str, Any]:
    with restricted(workspace=ws, default=default, client=client):
        result = await execute_tool_call(name, args, user, None)
    answer = json.loads(result[0].text)
    assert (answer["status"] == "error") is (getattr(result, "is_error", False) is True)
    # The stored texts of these tests are neutral, so the whole answer is ours.
    assert_own_words(result[0].text)
    return answer


async def _rows(world: TurnWorld, ws: UUID, user: str) -> dict[str, list[Any]]:
    """Every column of the rows a read could change."""
    queries = {
        "memories": "SELECT to_jsonb(t) FROM memories t WHERE workspace_id = :ws ORDER BY id",
        "contexts": "SELECT to_jsonb(t) FROM contexts t WHERE workspace_id = :ws ORDER BY id",
        "edges": "SELECT to_jsonb(t) FROM neural_memory_edges t WHERE workspace_id = :ws "
        "ORDER BY id",
        "graphs": "SELECT to_jsonb(t) FROM graph_memory t WHERE user_id = :user",
        "revisions": "SELECT to_jsonb(t) FROM memory_revisions t WHERE context_id IN "
        "(SELECT id FROM contexts WHERE workspace_id = :ws) ORDER BY 1",
    }
    async with world.maker() as db:
        return {
            name: list(
                await db.scalars(text(query), {"user": user} if name == "graphs" else {"ws": ws})
            )
            for name, query in queries.items()
        }


async def _usage(world: TurnWorld, user: str) -> list[tuple[Any, ...]]:
    async with world.maker() as db:
        rows = await db.execute(
            select(
                UsageStats.endpoint,
                UsageStats.status_code,
                UsageStats.workspace_id,
                UsageStats.context_id,
            )
            .where(UsageStats.user_id == user)
            .order_by(UsageStats.id)
        )
        return [tuple(row) for row in rows]


async def _measure(world: TurnWorld, ctx: UUID, memory: UUID, n: int) -> None:
    async with world.maker() as db:
        for number in range(n):
            db.add(
                Measurement(
                    id=uuid4(),
                    context_id=ctx,
                    memory_id=memory,
                    metric="weight",
                    value=float(number),
                    measured_at=datetime(2026, 1, 1),
                )
            )
        await db.commit()


# ---------------------------------------------------------------------- reads


async def test_search_answers_the_named_fields_only(world: TurnWorld, candidates) -> None:
    owner, ws, ctx = await _setup(world)
    first = await world.memory(
        ctx,
        summary="Blue door key",
        content="The key of the blue door hangs in the hall.",
        tags=["home"],
        details={"observed_at": "2026-03-01"},
        delivery_mode="always",
        scope="persistent",
    )
    second = await world.memory(ctx, summary="Garden gate")
    await _measure(world, ctx, first, 2)
    candidates[:] = [first, second]

    answer = await _call(
        owner, ws, "search_memories", default=ctx, query="key", context_id=str(ctx)
    )
    results = answer.pop("results")
    assert answer.pop("confidence") in ("high", "medium", "low", "none")
    assert answer == {"status": "success", "count": 2}
    assert all(row.pop("created_at").endswith("Z") for row in results)
    assert results == [
        {
            "memory_id": str(first),
            "summary": "Blue door key",
            "tags": ["home"],
            "observed_at": "2026-03-01",
            "pinned": True,
            "measurement_count": 2,
        },
        {"memory_id": str(second), "summary": "Garden gate", "tags": [], "pinned": False},
    ]


async def test_search_passes_k_and_the_tags(world: TurnWorld, candidates) -> None:
    owner, ws, ctx = await _setup(world)
    ids = [await world.memory(ctx, summary=f"note number {n}", tags=["a"]) for n in range(3)]
    candidates[:] = ids
    answer = await _call(owner, ws, "search_memories", default=ctx, query="n", k=2, tags=["a"])
    assert [row["memory_id"] for row in answer["results"]] == [str(m) for m in ids[:2]]
    search = SearchService.hybrid_search
    assert "a" in repr(search.await_args)  # type: ignore[attr-defined]


async def test_a_long_search_reply_is_cut_and_says_so(world: TurnWorld, candidates) -> None:
    owner, ws, ctx = await _setup(world)
    candidates[:] = [
        await world.memory(ctx, summary=f"{n:02d} " + "s" * 490, tags=["t" * 100] * 3)
        for n in range(50)
    ]
    with restricted(workspace=ws, default=ctx):
        result = await execute_tool_call("search_memories", {"query": "s", "k": 50}, owner, None)
    answer = json.loads(result[0].text)
    assert len(result[0].text) <= 20_000
    assert answer["truncated"] is True
    assert 0 < answer["count"] == len(answer["results"]) < 50
    shown = [row["summary"][:2] for row in answer["results"]]
    assert shown == [f"{n:02d}" for n in range(len(shown))]


async def test_the_reads_change_no_row_and_leave_one_usage_row(
    world: TurnWorld, candidates
) -> None:
    owner, ws, ctx = await _setup(world)
    # Old, used often and by two clients: what a counted read would promote.
    values = {
        "scope": "working",
        "created_at": datetime.utcnow() - timedelta(days=30),
        "access_count": 9,
        "accessed_by_clients": ["a", "b"],
        "importance": 0.9,
    }
    one, two = [await world.memory(ctx, tags=["home"], **values) for _ in range(2)]
    async with world.maker() as db:
        db.add(
            NeuralMemoryEdge(
                user_id=owner,
                src_id=one,
                dst_id=two,
                workspace_id=ws,
                context_id=ctx,
                weight=0.5,
            )
        )
        await db.commit()
    candidates[:] = [one, two]
    before = await _rows(world, ws, owner)
    assert len(before["memories"]) == 2 and len(before["edges"]) == 1

    calls: list[tuple[str, dict[str, Any]]] = [
        ("search_memories", {"query": "summary"}),
        ("list_memories", {}),
        ("read_memory", {"memory_id": str(one)}),
        ("list_memory_tags", {}),
    ]
    for name, args in calls:
        assert (await _call(owner, ws, name, default=ctx, **args))["status"] == "success"
    assert await _rows(world, ws, owner) == before
    assert await _usage(world, owner) == [(f"mcp:{name}", 200, ws, None) for name, _args in calls]


async def test_a_long_text_is_read_page_by_page(world: TurnWorld) -> None:
    owner, ws, ctx = await _setup(world)
    content = "".join(f'{n} 行目の"記録"\n' for n in range(6000))
    memory = await world.memory(ctx, content=content, tags=["long"])
    offset, pages = 0, []
    while True:
        with restricted(workspace=ws, default=ctx):
            result = await execute_tool_call(
                "read_memory", {"memory_id": str(memory), "content_offset": offset}, owner, None
            )
        assert len(result[0].text) <= 20_000
        page = json.loads(result[0].text)["memory"]
        assert set(page) - {"content_next_offset"} == {
            "memory_id",
            "summary",
            "content",
            "tags",
            "created_at",
            "updated_at",
            "pinned",
        }
        pages.append(page["content"])
        if "content_next_offset" not in page:
            break
        assert page["content_next_offset"] == offset + len(page["content"])
        offset = page["content_next_offset"]
    assert len(pages) > 2
    assert "".join(pages) == content

    end = await _call(
        owner, ws, "read_memory", default=ctx, memory_id=str(memory), content_offset=len(content)
    )
    assert end["memory"]["content"] == ""
    past = await _call(
        owner,
        ws,
        "read_memory",
        default=ctx,
        memory_id=str(memory),
        content_offset=len(content) + 1,
    )
    assert past == {
        "status": "error",
        "error": "invalid_argument",
        "message": f"content_offset is past the end of content ({len(content)} characters).",
    }


async def test_the_pages_of_the_listing_have_no_gap_and_no_repeat(world: TurnWorld) -> None:
    owner, ws, ctx = await _setup(world)
    start = datetime(2026, 1, 1)
    ids = [
        await world.memory(
            ctx,
            summary=f"note number {n}",
            created_at=start + timedelta(days=n),
            delivery_mode="always" if n in (1, 5) else "on_recall",
            tags=["even" if n % 2 == 0 else "odd"],
        )
        for n in range(7)
    ]
    await world.memory(ctx, turn=True)  # a stored conversation turn is not listed
    newest_first = [str(m) for m in reversed(ids)]

    seen: list[str] = []
    cursor: dict[str, str] = {}
    while True:
        page = await _call(owner, ws, "list_memories", default=ctx, limit=3, **cursor)
        assert (page["total"], page["count"]) == (7, len(page["memories"]))
        seen += [row["memory_id"] for row in page["memories"]]
        if len(seen) == 3:
            # A row of a later page is changed between two pages.
            await world.execute(
                text(
                    "UPDATE memories SET delivery_mode = 'always', updated_at = now() WHERE id = :m"
                ),
                {"m": ids[0]},
            )
        if not page["has_more"]:
            assert page["next_cursor"] is None
            break
        cursor = {"cursor": page["next_cursor"]}
    assert seen == newest_first

    async def shown(**args: Any) -> list[str]:
        page = await _call(owner, ws, "list_memories", default=ctx, **args)
        assert page["total"] == len(page["memories"])
        return [row["memory_id"] for row in page["memories"]]

    pinned = [str(ids[n]) for n in (5, 1, 0)]
    assert await shown(pinned=True) == pinned
    assert await shown(pinned=False) == [m for m in newest_first if m not in pinned]
    assert await shown(tags=["odd"]) == [str(ids[n]) for n in (5, 3, 1)]
    assert await shown(tags=[]) == newest_first


async def test_a_page_that_is_too_long_goes_on_with_the_first_row_cut(world: TurnWorld) -> None:
    owner, ws, ctx = await _setup(world)
    for n in range(60):
        await world.memory(
            ctx,
            summary=f"{n:02d} " + "s" * 490,
            created_at=datetime(2026, 1, 1) + timedelta(days=n),
        )
    seen: list[str] = []
    cursor: dict[str, str] = {}
    while True:
        page = await _call(owner, ws, "list_memories", default=ctx, limit=100, **cursor)
        assert "truncated" not in page and "details_omitted" not in page
        seen += [row["summary"][:2] for row in page["memories"]]
        if not page["has_more"]:
            break
        cursor = {"cursor": page["next_cursor"]}
    assert seen == [f"{n:02d}" for n in reversed(range(60))]


async def test_the_fields_of_a_listed_memory(world: TurnWorld) -> None:
    owner, ws, ctx = await _setup(world)
    memory = await world.memory(ctx, details={"observed_at": "2026-03-01", "private": "x"})
    await _measure(world, ctx, memory, 1)
    page = await _call(owner, ws, "list_memories", default=ctx)
    assert set(page) == {"status", "memories", "count", "total", "has_more", "next_cursor"}
    (row,) = page["memories"]
    assert set(row) == {
        "memory_id",
        "summary",
        "tags",
        "created_at",
        "updated_at",
        "observed_at",
        "pinned",
        "measurement_count",
    }
    read = await _call(owner, ws, "read_memory", default=ctx, memory_id=str(memory))
    assert set(read["memory"]) == set(row) | {"content"}
    assert {key: read["memory"][key] for key in row} == row


async def test_the_tags(world: TurnWorld) -> None:
    owner, ws, ctx = await _setup(world)
    assert await _call(owner, ws, "list_memory_tags", default=ctx) == {
        "status": "success",
        "tags": [],
        "total": 0,
        "has_more": False,
    }
    await world.memory(ctx, tags=["home", "garden"])
    await world.memory(ctx, tags=["home"])
    answer = await _call(owner, ws, "list_memory_tags", default=ctx)
    assert answer["tags"] == [{"tag": "home", "count": 2}, {"tag": "garden", "count": 1}]
    assert (answer["total"], answer["has_more"]) == (2, False)
    for n in range(4):
        await world.memory(ctx, tags=[f"t{n}-{i}" for i in range(50)])
    answer = await _call(owner, ws, "list_memory_tags", default=ctx)
    assert (len(answer["tags"]), answer["total"], answer["has_more"]) == (200, 200, True)


# ------------------------------------------------------------------------ pin


@contextmanager
def _statements(engine: Any) -> Iterator[list[str]]:
    """Every statement of every transaction of the call."""
    seen: list[str] = []

    def add(_conn: Any, _cursor: Any, statement: str, *_rest: Any) -> None:
        seen.append(" ".join(statement.split()))

    event.listen(engine.sync_engine, "before_cursor_execute", add)
    try:
        yield seen
    finally:
        event.remove(engine.sync_engine, "before_cursor_execute", add)


async def _row(world: TurnWorld, memory: UUID) -> dict[str, Any]:
    async with world.maker() as db:
        return await db.scalar(
            text("SELECT to_jsonb(m) FROM memories m WHERE id = :m"), {"m": memory}
        )


async def test_pin_and_unpin_write_only_a_change(world: TurnWorld, async_engine) -> None:
    owner, ws, ctx = await _setup(world)
    memory = await world.memory(ctx, updated_at=datetime(2026, 1, 1))
    start = await _row(world, memory)
    assert (start["delivery_mode"], start["scope"]) == ("on_recall", "working")

    async def pin(value: bool) -> tuple[bool, dict[str, Any], list[str]]:
        with _statements(async_engine) as statements:
            answer = await _call(
                owner, ws, "set_memory_pin", default=ctx, memory_id=str(memory), pinned=value
            )
        changed = answer.pop("changed")
        assert answer == {"status": "success", "memory_id": str(memory), "pinned": value}
        return changed, await _row(world, memory), statements

    changed, same, statements = await pin(False)
    assert (changed, same) == (False, start)
    assert not [s for s in statements if s.startswith("UPDATE")]
    assert (
        len([s for s in statements if s.endswith("FOR NO KEY UPDATE") and "FROM memories" in s])
        == 1
    )

    changed, on, statements = await pin(True)
    assert changed is True
    assert (on["delivery_mode"], on["scope"]) == ("always", "persistent")
    assert on["updated_at"] > start["updated_at"]
    assert len([s for s in statements if s.startswith("UPDATE memories")]) == 1
    assert not [s for s in statements if "INSERT INTO memory_revisions" in s]

    changed, again, _ = await pin(True)
    assert (changed, again) == (False, on)

    changed, off, _ = await pin(False)
    assert changed is True
    assert (off["delivery_mode"], off["scope"]) == ("on_recall", "persistent")
    assert await pin(False) == (False, off, ANY)
    for row in (on, off):
        moved = {key for key in row if row[key] != start[key]}
        assert moved <= {"delivery_mode", "scope", "promoted_at", "updated_at"}
    assert await _usage(world, owner) == [("mcp:set_memory_pin", 200, ws, None)] * 5


async def test_an_unpin_leaves_a_memory_with_a_trigger_alone(world: TurnWorld) -> None:
    owner, ws, ctx = await _setup(world)
    memory = await world.memory(ctx, delivery_mode="on_trigger", scope="persistent")
    before = await _row(world, memory)
    answer = await _call(
        owner, ws, "set_memory_pin", default=ctx, memory_id=str(memory), pinned=False
    )
    assert answer["changed"] is False
    assert await _row(world, memory) == before
    answer = await _call(
        owner, ws, "set_memory_pin", default=ctx, memory_id=str(memory), pinned=True
    )
    assert answer["changed"] is True
    assert (await _row(world, memory))["delivery_mode"] == "always"


async def test_of_two_equal_pins_at_once_one_changes_the_row(world: TurnWorld) -> None:
    owner, ws, ctx = await _setup(world)
    memory = await world.memory(ctx)

    async def pin(service_db: AsyncSession) -> bool:
        return await MemoryService(service_db).set_pinned(memory, True, owner, key_workspace_id=ws)

    async with world.maker() as holder, world.maker() as one, world.maker() as two:
        await holder.execute(
            text("SELECT id FROM memories WHERE id = :m FOR UPDATE"), {"m": memory}
        )
        pids = [await backend_pid(db) for db in (one, two)]
        calls = [asyncio.create_task(pin(db)) for db in (one, two)]
        for pid in pids:
            await wait_blocked(world.maker, pid)
        await holder.commit()
        assert sorted(await asyncio.gather(*calls)) == [False, True]
    assert (await _row(world, memory))["delivery_mode"] == "always"


# --------------------------------------------------------------------- append


async def _append(
    world: TurnWorld, user: str, ws: UUID, ctx: UUID, content: str = "Buy milk", **args: Any
) -> dict[str, Any]:
    values = {"content": content, "idempotency_key": "k-1", **args}
    return await _call(user, ws, "append_memory", default=ctx, **values)


@pytest.mark.parametrize("observations", [None, [], 1, 50], ids=["absent", "empty", "1", "50"])
async def test_an_append_with_and_without_observations(world: TurnWorld, observations) -> None:
    owner, ws, ctx = await _setup(world)
    args: dict[str, Any] = {"tags": ["home"], "observed_at": "2026-03-01"}
    count = observations if isinstance(observations, int) else 0
    if count:
        args["observations"] = [{"metric": "weight", "value": n} for n in range(count)]
    elif observations is not None:
        args["observations"] = observations
    answer = await _append(world, owner, ws, ctx, **args)
    measured = answer.pop("measurement_ids", None)
    assert (measured is None) is (count == 0)
    assert len(measured or []) == count
    memory = UUID(answer.pop("memory_id"))
    assert answer == {"status": "success", "replayed": False, "observed_at": "2026-03-01"}

    row = await _row(world, memory)
    assert (row["summary"], row["content"]) == ("Buy milk", "Buy milk")
    assert (row["type"], row["delivery_mode"], row["importance"]) == ("note", "on_recall", 0.5)
    assert (row["tags"], row["client"], row["user_id"]) == (["home"], "mcp", owner)
    assert (row["workspace_id"], row["context_id"]) == (str(ws), str(ctx))
    assert (await _stored(world, ctx))["observations"] == count
    assert await _usage(world, owner) == [("mcp:append_memory", 200, ws, None)]


async def test_a_repeat_answers_with_the_first_memory(world: TurnWorld) -> None:
    owner, ws, ctx = await _setup(world)
    args: dict[str, Any] = {"observations": [{"metric": "weight", "value": 70.5}]}
    first = await _append(world, owner, ws, ctx, **args)
    again = await _append(world, owner, ws, ctx, **args)
    assert again == {**first, "replayed": True}
    refused = await _append(world, owner, ws, ctx, content="Buy bread", **args)
    assert refused == {
        "status": "error",
        "error": "idempotency_key_reused",
        "message": (
            "The key was already used with other content. Nothing was written; send a new key."
        ),
    }
    assert await _stored(world, ctx) == {
        "memories": 1,
        "revisions": 1,
        "observations": 1,
        "receipts": 1,
    }


async def test_over_capacity_a_repeat_answers_with_the_first_memory(world: TurnWorld) -> None:
    owner, ws, ctx = await _setup(world)
    args: dict[str, Any] = {"observations": [{"metric": "weight", "value": 70.5}]}
    first = await _append(world, owner, ws, ctx, **args)
    stored = await _stored(world, ctx)
    async with over_capacity(world, ws):
        again = await _append(world, owner, ws, ctx, **args)
        reused = await _append(world, owner, ws, ctx, content="Buy bread", **args)
        new = await _append(world, owner, ws, ctx, idempotency_key="k-2", **args)
    assert again == {**first, "replayed": True}
    assert reused["error"] == "idempotency_key_reused"
    assert (new["error"], new["message"]) == (
        "capacity_locked",
        "The workspace does not accept this call at the moment.",
    )
    assert await _stored(world, ctx) == stored
    assert [row[1] for row in await _usage(world, owner)] == [200, 200, 409, 403]


async def test_two_clients_do_not_meet_under_one_key(world: TurnWorld) -> None:
    owner, ws, ctx = await _setup(world)
    first = await _append(world, owner, ws, ctx)
    second = await _append(world, owner, ws, ctx, client="another-client")
    assert second["replayed"] is False
    assert first["memory_id"] != second["memory_id"]
    async with world.maker() as db:
        scopes = set(
            await db.scalars(
                select(MemoryWriteReceipt.caller_scope).where(MemoryWriteReceipt.context_id == ctx)
            )
        )
    assert len(scopes) == 2
    for scope in scopes:
        assert scope.startswith("oc:") and len(scope) == 35
        assert CLIENT not in scope and "another-client" not in scope


async def test_two_equal_appends_at_once_store_one_memory(world: TurnWorld) -> None:
    owner, ws, ctx = await _setup(world)

    async def one() -> dict[str, Any]:
        return await _append(world, owner, ws, ctx)

    answers = await asyncio.gather(*(asyncio.create_task(one()) for _ in range(3)))
    assert (await _stored(world, ctx))["memories"] == 1
    written = [answer for answer in answers if answer["status"] == "success"]
    assert [answer["replayed"] for answer in written].count(False) == 1
    assert len({answer["memory_id"] for answer in written}) == 1
    for answer in answers:
        if answer["status"] == "error":
            assert answer["message"] == "The service is busy. Send the same call again."


@pytest.mark.parametrize(
    "content",
    ["x", "x" * 9, "x" * 10, "One sentence of the text. " * 200, " 青い鍵。\n" * 300, "  lead"],
    ids=["1", "9", "10", "5200", "japanese", "blanks"],
)
async def test_the_content_is_stored_as_sent(world: TurnWorld, content: str) -> None:
    owner, ws, ctx = await _setup(world)
    answer = await _append(world, owner, ws, ctx, content=content)
    row = await _row(world, UUID(answer["memory_id"]))
    assert row["content"] == content
    assert row["summary"] == derived_summary(content)
    assert (await _append(world, owner, ws, ctx, content=content))["replayed"] is True


async def test_a_summary_of_the_caller_is_kept(world: TurnWorld) -> None:
    owner, ws, ctx = await _setup(world)
    answer = await _append(world, owner, ws, ctx, summary="Milk")
    assert (await _row(world, UUID(answer["memory_id"])))["summary"] == "Milk"


async def test_the_class_of_the_request_is_not_part_of_the_digest(world: TurnWorld) -> None:
    owner, ws, ctx = await _setup(world)
    values: dict[str, Any] = {
        "summary": "A summary long enough for both",
        "content": "c",
        "type": "note",
        "idempotency_key": "k-1",
    }
    answers = []
    for request in (AppendRequest(**values), RememberRequest(**values)):
        async with world.maker() as db:
            answers.append(
                await MemoryService(db).append_memory(
                    request, owner, caller_scope="oc:x", current_context_id=ctx
                )
            )
    assert [answer.replayed for answer in answers] == [False, True]


async def test_a_text_over_the_limit(world: TurnWorld) -> None:
    owner, ws, ctx = await _setup(world)
    answer = await _append(world, owner, ws, ctx, content="x" * (MAX_CONTENT_SIZE + 1))
    assert answer == {
        "status": "error",
        "error": "payload_too_large",
        "message": "The content is too large.",
    }
    assert await _usage(world, owner) == [("mcp:append_memory", 413, ws, None)]


# --------------------------------------------------------- who reaches what


async def test_another_workspace_of_the_same_user_is_not_found(
    world: TurnWorld, candidates
) -> None:
    owner, ws, ctx = await _setup(world)
    other = await world.workspace(owner)
    foreign_ctx = await world.context(other, owner)
    foreign = await world.memory(foreign_ctx, tags=["home"])
    candidates[:] = [foreign]
    before = await _rows(world, other, owner)
    for context, memory in ((foreign_ctx, foreign), (uuid4(), uuid4())):
        for name, args in (
            ("append_memory", {"content": "c", "idempotency_key": "k", "context_id": context}),
            ("search_memories", {"query": "q", "context_id": context}),
            ("list_memories", {"context_id": context}),
            ("list_memory_tags", {"context_id": context}),
            ("read_memory", {"memory_id": memory}),
            ("set_memory_pin", {"memory_id": memory, "pinned": True}),
        ):
            sent = {k: str(v) if isinstance(v, UUID) else v for k, v in args.items()}
            answer = await _call(owner, ws, name, default=ctx, **sent)
            code = "context_not_found" if "context_id" in args else "not_found"
            assert answer == {"status": "error", "error": code, "message": NOT_FOUND}, name
    assert await _rows(world, other, owner) == before
    assert [row[1:] for row in await _usage(world, owner)] == [(404, ws, None)] * 12


async def test_another_context_of_the_workspace_is_not_found(world: TurnWorld, candidates) -> None:
    """All six, like ids that do not exist, in the answer and in the usage row (#3435)."""
    owner, ws, ctx = await _setup(world)
    other = ws
    foreign_ctx = await world.context(ws, owner)
    foreign = await world.memory(foreign_ctx, tags=["home"])
    candidates[:] = [foreign]
    before = await _rows(world, other, owner)
    for context, memory in ((foreign_ctx, foreign), (uuid4(), uuid4())):
        for name, args in (
            ("append_memory", {"content": "c", "idempotency_key": "k", "context_id": context}),
            ("search_memories", {"query": "q", "context_id": context}),
            ("list_memories", {"context_id": context}),
            ("list_memory_tags", {"context_id": context}),
            ("read_memory", {"memory_id": memory}),
            ("set_memory_pin", {"memory_id": memory, "pinned": True}),
        ):
            sent = {k: str(v) if isinstance(v, UUID) else v for k, v in args.items()}
            answer = await _call(owner, ws, name, default=ctx, **sent)
            code = "context_not_found" if "context_id" in args else "not_found"
            assert answer == {"status": "error", "error": code, "message": NOT_FOUND}, name
    assert await _rows(world, other, owner) == before
    assert [row[1:] for row in await _usage(world, owner)] == [(404, ws, None)] * 12


async def test_a_refused_context_is_recorded_like_an_unknown_one(world: TurnWorld) -> None:
    """The one access event of a refusal holds the id the caller named and no reason (#3165)."""
    owner, ws, ctx = await _setup(world)
    beside = await world.context(ws, owner)
    recorded = []
    for context in (beside, uuid4()):
        with patch("services.memory_access_event_writer.emit_request_deny") as deny:
            for name, args in (
                ("append_memory", {"content": "c", "idempotency_key": "k"}),
                ("search_memories", {"query": "q"}),
                ("list_memories", {}),
                ("list_memory_tags", {}),
            ):
                await _call(owner, ws, name, default=ctx, context_id=str(context), **args)
        assert {call.kwargs.pop("context_id") for call in deny.await_args_list} == {context}
        recorded.append([(call.args, call.kwargs) for call in deny.await_args_list])
    assert recorded[0] == recorded[1]
    assert [(args[0], kwargs) for args, kwargs in recorded[0]] == [
        ("remember", {"access": "write"}),
        ("recall", {"access": "read"}),
        ("list", {"access": "read"}),
        ("list", {"access": "read"}),
    ]


async def test_a_member_who_may_only_read(world: TurnWorld, candidates) -> None:
    owner, ws, ctx = await _setup(world, is_private=False)
    reader = await world.user("reader")
    await world.member(ws, reader, "viewer")
    memory = await world.memory(ctx)
    candidates[:] = [memory]
    before = await _row(world, memory)

    refused = await _append(world, reader, ws, ctx)
    assert (refused["error"], refused["message"]) == (
        "permission_denied",
        "This is not allowed with this credential.",
    )
    pin = await _call(reader, ws, "set_memory_pin", default=ctx, memory_id=str(memory), pinned=True)
    assert pin["status"] == "error"
    assert pin["message"] in (NOT_FOUND, "This is not allowed with this credential.")
    assert await _row(world, memory) == before
    assert (await _stored(world, ctx))["memories"] == 1
    for name, args in (
        ("search_memories", {"query": "q"}),
        ("list_memories", {}),
        ("list_memory_tags", {}),
        ("read_memory", {"memory_id": str(memory)}),
    ):
        assert (await _call(reader, ws, name, default=ctx, **args))["status"] == "success", name


async def test_the_calls_do_not_pick_the_context_of_other_connections(
    world: TurnWorld, candidates
) -> None:
    owner, ws, ctx = await _setup(world)
    used = await world.context(ws, owner)
    memory = await world.memory(ctx)
    candidates[:] = [memory]
    with_context = {"context_id": str(used)}
    await execute_tool_call("list", with_context, owner, ws)

    async def picked() -> UUID | None:
        async with world.maker() as db:
            return await select_last_used_context(db, user_id=owner, key_workspace_id=None)

    assert await picked() == used
    await _append(world, owner, ws, ctx)
    await _call(owner, ws, "search_memories", default=ctx, query="q")
    await _call(owner, ws, "list_memories", default=ctx)
    await _call(owner, ws, "list_memory_tags", default=ctx)
    await _call(owner, ws, "read_memory", default=ctx, memory_id=str(memory))
    await _call(owner, ws, "set_memory_pin", default=ctx, memory_id=str(memory), pinned=True)
    assert len(await _usage(world, owner)) == 7
    assert await picked() == used
