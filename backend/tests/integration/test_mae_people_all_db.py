"""The read-lane rows and the ``all`` level, against Postgres (#3165, PR 2).

At ``MEMORY_ACCESS_EVENTS_PEOPLE=all`` (patched through ``people_level``) the
real handlers and services write, for session, OAuth and plain-key principals,
one success row per read of each lane that wrote only denies before: MCP
``list`` / ``changes_since`` / ``recall_upcoming`` / ``recall_nearby`` /
``explore`` / session ``bootstrap``, the REST list (with and without a
context), the REST graph and the REST explore. Nothing at ``denies``. Agents
write the same rows only with ``MEMORY_ACCESS_EVENTS_AGENT_READ_LANES`` (D10).
A cross-context recall writes one row per searched context. No row holds the
query, the REST list's ``q`` or anything copied from the account or a memory.

Reuses the world of ``test_mae_people_denies_db`` (its write-deadline lift
and per-test principal reset included). Run on a private database only
(``REQUIRE_TEST_DATABASE=1 TEST_DATABASE_URL=...``).
"""

from __future__ import annotations

import json
from collections.abc import Awaitable, Callable
from contextlib import ExitStack
from typing import Any
from unittest.mock import AsyncMock, MagicMock, patch
from uuid import UUID, uuid4

import pytest
import pytest_asyncio

from auth.agent_scope import AgentScope, set_agent_scope
from models.auth import Context
from models.memory import Memory
from models.memory_access_event import MAE_METADATA_KEYS, MemoryAccessEvent
from models.schemas import ExploreRequest
from services.memory_access_event_writer import reset_request_deny_claim
from tests.integration import test_mae_people_denies_db as denies
from tests.integration.test_mae_people_denies_db import (
    MARK_ADDRESS,
    MARK_NAME,
    MARK_SECRET,
    MARK_TEXT,
    WRITER,
    World,
    _as,
    _memory,
    _rows,
    _session,
)

pytestmark = pytest.mark.asyncio(loop_scope="session")

# The denies module's world and row mark, and its autouse fixtures (the write
# deadline lifted for row counting; a fresh principal, scope and claim per test).
world = denies.world
mark = denies.mark
_no_write_deadline = denies._no_write_deadline
_fresh_request = denies._fresh_request

PEOPLE = [
    ("session", {"session_ref": "a" * 32}),
    ("oauth", {"client_id": "client-mae-all"}),
    ("api_key", {"credential_id": "akey_maeall", "key_prefix": "kagura_ma"}),
]


def _levels(stack: ExitStack, *, level: str = "all", lanes: bool = False) -> None:
    stack.enter_context(patch(f"{WRITER}.people_level", return_value=level))
    stack.enter_context(patch(f"{WRITER}.agent_read_lanes_on", return_value=lanes))


def _agent(w: World) -> None:
    _as("api_key", credential_id="akey_agentl", key_prefix="kagura_al")
    set_agent_scope(AgentScope(agent_id=w.agent, enforcement_mode="enforce", workspace_id=w.ws))


async def _mcp(tool: str, args: dict[str, Any], user: str, ws: UUID) -> dict[str, Any]:
    from mcp_server.tools import execute_tool_call

    result = await execute_tool_call(tool, args, user, ws)
    return json.loads(result[0].text)


def _rest_list_kwargs(**overrides: Any) -> dict[str, Any]:
    """Every query parameter of ``GET /memory/list`` as a direct call needs them."""
    kwargs: dict[str, Any] = {
        "scope": None,
        "type": None,
        "context_id": None,
        "q": None,
        "tags": None,
        "tags_match": "any",
        "trigger_from": None,
        "trigger_until": None,
        "lat_min": None,
        "lat_max": None,
        "lon_min": None,
        "lon_max": None,
        "order_by": "created_at",
        "limit": 50,
        "offset": 0,
        "never_delivered": False,
        "include_turns": False,
    }
    kwargs.update(overrides)
    return kwargs


# One read per lane: (name, operation, lane metadata, call(world, user) -> count returned).
Lane = tuple[str, str, str | None, Callable[[World, str], Awaitable[int]]]


async def _mcp_list(w: World, user: str) -> int:
    body = await _mcp("list", {"context_id": str(w.ctx_a)}, user, w.ws)
    assert body["status"] == "success", body
    return body["count"]


async def _mcp_changes(w: World, user: str) -> int:
    body = await _mcp(
        "changes_since", {"context_id": str(w.ctx_a), "since": "2000-01-01T00:00:00Z"}, user, w.ws
    )
    assert body["status"] == "success", body
    return body["count"]


async def _mcp_upcoming(w: World, user: str) -> int:
    body = await _mcp("recall_upcoming", {"context_id": str(w.ctx_a)}, user, w.ws)
    assert body["status"] == "success", body
    return len(body["results"])


async def _mcp_nearby(w: World, user: str) -> int:
    body = await _mcp(
        "recall_nearby", {"context_id": str(w.ctx_a), "lat": 35.0, "lon": 139.0}, user, w.ws
    )
    assert body["status"] == "success", body
    return len(body["results"])


async def _mcp_explore(w: World, user: str) -> int:
    body = await _mcp(
        "explore", {"context_id": str(w.ctx_a), "memory_id": str(w.m_shared)}, user, w.ws
    )
    assert body["status"] == "success", body
    return len(body["exploration"]["related_memories"])


async def _rest_explore(w: World, user: str) -> int:
    from services.memory_service import MemoryService

    async with _session(w) as s:
        result = await MemoryService(s).explore(ExploreRequest(memory_id=w.m_shared), user)
    return len(result.related_memories)


async def _rest_list(w: World, user: str) -> int:
    from api.routes.memory import list_memories

    async with _session(w) as s:
        page = await list_memories(
            user={"user_id": user}, db=s, **_rest_list_kwargs(context_id=w.ctx_a)
        )
    return len(page.memories)


async def _rest_list_all(w: World, user: str) -> int:
    from api.routes.memory import list_memories

    async with _session(w) as s:
        page = await list_memories(user={"user_id": user}, db=s, **_rest_list_kwargs())
    return len(page.memories)


async def _rest_graph(w: World, user: str) -> int:
    from api.routes.graph import get_graph_data

    async with _session(w) as s:
        data = await get_graph_data(
            user={"user_id": user},
            db=s,
            context_id=w.ctx_a,
            limit_nodes=100,
            min_weight=0.0,
            memory_types=None,
        )
    return len(data.nodes)


async def _mcp_bootstrap(w: World, user: str) -> int:
    body = await _mcp("bootstrap", {"context_id": str(w.ctx_a)}, user, w.ws)
    assert body["status"] == "success", body
    components = body["components"]
    return sum(
        len(components[name][key])
        for name, key in (("pinned", "memories"), ("upcoming", "results"), ("changes", "changes"))
    )


LANES: list[Lane] = [
    ("mcp_list", "list", None, _mcp_list),
    ("mcp_changes_since", "changes_since", None, _mcp_changes),
    ("mcp_recall_upcoming", "recall_upcoming", None, _mcp_upcoming),
    ("mcp_recall_nearby", "recall_nearby", None, _mcp_nearby),
    ("mcp_explore", "explore", None, _mcp_explore),
    ("rest_explore", "explore", None, _rest_explore),
    ("rest_list", "list", "memory_list", _rest_list),
    ("rest_list_all", "list", "memory_list_all", _rest_list_all),
    ("rest_graph", "list", "graph", _rest_graph),
    ("mcp_bootstrap", "bootstrap", "session_bootstrap", _mcp_bootstrap),
]
LANE_IDS = [lane[0] for lane in LANES]


def _lane_rows(rows: list[MemoryAccessEvent], operation: str) -> list[MemoryAccessEvent]:
    return [r for r in rows if r.operation == operation]


def _assert_lane_row(
    w: World, row: MemoryAccessEvent, lane: Lane, count: int, *, user: str
) -> None:
    name, operation, lane_meta, _ = lane
    assert (row.operation, row.outcome) == (operation, "success")
    assert row.user_id == user
    assert row.workspace_id == w.ws
    if name == "rest_list_all" and count == 0:
        assert row.result_count is None
    else:
        assert row.result_count == count
    assert row.query_hash is None
    assert row.policy_decision is None
    metadata = row.event_metadata or {}
    assert metadata.get("lane") == lane_meta
    assert set(metadata) <= set(MAE_METADATA_KEYS), set(metadata) - set(MAE_METADATA_KEYS)
    if name == "rest_list_all" and count == 0:
        # An empty page has no context to place it in: the caller's scope,
        # no count (see test_rest_list_all_writes_one_row_per_context).
        assert row.context_id is None
        assert row.context_private is None
    else:
        assert row.context_id == w.ctx_a
        assert row.context_private is False
    if operation == "explore":
        assert row.memory_id == w.m_shared
    else:
        assert row.memory_id is None
    if name.startswith("mcp_") and name not in ("mcp_explore",):
        assert row.latency_ms is not None and row.latency_ms >= 0


# ---------------------------------------------------------------------------
# People: one row per read at ``all``, none at ``denies``
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("lane", LANES, ids=LANE_IDS)
@pytest.mark.parametrize("principal", PEOPLE, ids=[p[0] for p in PEOPLE])
async def test_person_lane_writes_one_row_at_all(world: World, mark: int, lane: Lane, principal):
    _, operation, _, call = lane
    kind, kw = principal
    _as(kind, **kw)
    with ExitStack() as stack:
        _levels(stack, level="all")
        count = await call(world, world.member)
    rows = _lane_rows(await _rows(world, mark), operation)
    assert len(rows) == 1, [(r.operation, r.event_metadata) for r in rows]
    _assert_lane_row(world, rows[0], lane, count, user=world.member)
    assert rows[0].principal_type == kind


@pytest.mark.parametrize("lane", LANES, ids=LANE_IDS)
async def test_person_lane_writes_nothing_at_denies(world: World, mark: int, lane: Lane):
    _, _, _, call = lane
    _as("session", session_ref="d" * 32)
    with ExitStack() as stack:
        _levels(stack, level="denies")
        await call(world, world.member)
    assert await _rows(world, mark) == []


# ---------------------------------------------------------------------------
# Agents: only with the agent read-lane setting (D10)
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("lane", LANES, ids=LANE_IDS)
@pytest.mark.parametrize("lanes_on", [False, True], ids=["lanes_off", "lanes_on"])
async def test_agent_lane_row_follows_the_lane_setting(
    world: World, mark: int, lane: Lane, lanes_on: bool
):
    _, operation, _, call = lane
    _agent(world)
    with ExitStack() as stack:
        # The people level does not matter for an agent-bound key.
        _levels(stack, level="off", lanes=lanes_on)
        count = await call(world, world.owner)
    rows = _lane_rows(await _rows(world, mark), operation)
    if not lanes_on:
        assert rows == []
        return
    assert len(rows) == 1, [(r.operation, r.event_metadata) for r in rows]
    _assert_lane_row(world, rows[0], lane, count, user=world.owner)
    assert rows[0].agent_id == world.agent
    assert rows[0].credential_id == "akey_agentl"


# ---------------------------------------------------------------------------
# Bootstrap, REST list q, refused lanes
# ---------------------------------------------------------------------------


async def test_bootstrap_writes_one_row_with_counts_and_its_load_pinned(
    world: World, mark: int
) -> None:
    _as("session", session_ref="b" * 32)
    with ExitStack() as stack:
        _levels(stack)
        body = await _mcp("bootstrap", {"context_id": str(world.ctx_a)}, world.member, world.ws)
    rows = await _rows(world, mark)
    assert sorted(r.operation for r in rows) == ["bootstrap", "load_pinned"]
    (row,) = _lane_rows(rows, "bootstrap")
    components = body["components"]
    assert row.event_metadata == {
        "lane": "session_bootstrap",
        "pinned_count": len(components["pinned"]["memories"]),
        "upcoming_count": len(components["upcoming"]["results"]),
        "changes_count": len(components["changes"]["changes"]),
    }
    assert row.event_metadata["changes_count"] >= 1  # the shared memories of A


async def test_bootstrap_without_a_component_has_no_count_for_it(world: World, mark: int) -> None:
    _as("session", session_ref="b" * 32)
    with ExitStack() as stack:
        _levels(stack)
        await _mcp(
            "bootstrap",
            {"context_id": str(world.ctx_a), "include": ["changes"]},
            world.member,
            world.ws,
        )
    rows = await _rows(world, mark)
    assert [r.operation for r in rows] == ["bootstrap"]
    assert set(rows[0].event_metadata) == {"lane", "changes_count"}


async def test_rest_list_q_is_recorded_as_given_only(world: World, mark: int) -> None:
    from api.routes.memory import list_memories

    q = f"note {MARK_TEXT}"
    _as("session", session_ref="q" * 32)
    with ExitStack() as stack:
        _levels(stack)
        async with _session(world) as s:
            page = await list_memories(
                user={"user_id": world.member},
                db=s,
                **_rest_list_kwargs(context_id=world.ctx_a, q=q),
            )
    (row,) = await _rows(world, mark)
    assert row.event_metadata == {"lane": "memory_list", "has_q": True}
    assert row.result_count == len(page.memories) >= 1
    serialized = repr({c.name: getattr(row, c.name) for c in row.__table__.columns})
    assert MARK_TEXT not in serialized and q not in serialized


async def test_rest_list_all_lands_in_the_caller_scope(world: World, mark: int) -> None:
    """No context: the key's workspace, else the account's current one (D5)."""
    from api.routes.memory import list_memories

    _as("api_key", credential_id="akey_scope", scope_workspace_id=world.ws2)
    with ExitStack() as stack:
        _levels(stack)
        async with _session(world) as s:
            await list_memories(
                user={"user_id": world.member, "api_key_workspace_id": world.ws2},
                db=s,
                **_rest_list_kwargs(),
            )
    (row,) = await _rows(world, mark)
    assert row.workspace_id == world.ws2
    assert row.context_id is None
    assert row.result_count is None


async def _memory_places(w: World, ids: list[str]) -> dict[tuple[UUID, UUID | None], int]:
    """How many of ``ids`` each (workspace, context) holds."""
    from sqlalchemy import select

    async with w.factory() as s:
        rows = (
            await s.execute(
                select(Memory.workspace_id, Memory.context_id).where(
                    Memory.id.in_([UUID(i) for i in ids])
                )
            )
        ).all()
    places: dict[tuple[UUID, UUID | None], int] = {}
    for ws, ctx in rows:
        places[(ws, ctx)] = places.get((ws, ctx), 0) + 1
    return places


async def test_rest_list_all_writes_one_row_per_context(world: World, mark: int) -> None:
    """The list across every context: one row per context of the page, in that
    context's workspace, so each falls under its own context's visibility rule.

    O reaches A and its private P in W and C2 in W2, and lists with ``q``. No
    row has a NULL context (which every owner and admin of W would see): the
    P row is private, and the C2 row lands in W2, not in O's current W.
    """
    from api.routes.memory import list_memories
    from services.memory_access_event_reader import visibility_conditions

    _as("session", session_ref="l" * 32)
    with ExitStack() as stack:
        _levels(stack)
        async with _session(world) as s:
            page = await list_memories(
                user={"user_id": world.owner}, db=s, **_rest_list_kwargs(q=MARK_TEXT)
            )
    places = await _memory_places(world, [m.id for m in page.memories])
    assert {ctx for _, ctx in places} == {world.ctx_a, world.ctx_p, world.ctx_w2}
    rows = await _rows(world, mark)
    assert all(r.operation == "list" and r.outcome == "success" for r in rows)
    assert {(r.workspace_id, r.context_id): r.result_count for r in rows} == places
    assert len(rows) == len(places)
    for row in rows:
        assert row.event_metadata == {"lane": "memory_list_all", "has_q": True}
        assert row.context_private is (row.context_id == world.ctx_p)
    assert len({r.trace_id for r in rows}) == 1
    # A reader of W who did not create P sees the A row only.
    async with world.factory() as s:
        from sqlalchemy import select

        seen = (
            await s.execute(
                select(MemoryAccessEvent.context_id).where(
                    MemoryAccessEvent.id.in_([r.id for r in rows]),
                    *visibility_conditions(world.ws, frozenset({world.member})),
                )
            )
        ).scalars()
        assert list(seen) == [world.ctx_a]


async def test_rest_list_all_empty_page_writes_no_count_and_no_q(world: World, mark: int) -> None:
    """An empty page names no context: one caller-scope row, without the count
    and ``has_q``, which would say something about every context reached."""
    from api.routes.memory import list_memories

    _as("session", session_ref="e" * 32)
    with ExitStack() as stack:
        _levels(stack)
        async with _session(world) as s:
            page = await list_memories(
                user={"user_id": world.owner},
                db=s,
                **_rest_list_kwargs(q=f"nothing-matches-{uuid4().hex}"),
            )
    assert page.memories == []
    (row,) = await _rows(world, mark)
    assert (row.operation, row.outcome) == ("list", "success")
    assert row.workspace_id == world.ws  # the account's current workspace
    assert row.context_id is None
    assert row.result_count is None
    assert row.event_metadata == {"lane": "memory_list_all"}


@pytest.mark.parametrize("route", ["rest_list", "rest_graph"])
async def test_refused_rest_list_and_graph_write_a_deny_row(
    world: World, mark: int, route: str
) -> None:
    """The REST list and graph now thread ``operation="list"`` to the resolver."""
    from api.routes.graph import get_graph_data
    from api.routes.memory import list_memories
    from utils.exceptions import NotFoundException

    _as("session", session_ref="r" * 32)
    with ExitStack() as stack:
        _levels(stack, level="denies")
        reset_request_deny_claim()
        async with _session(world) as s:
            with pytest.raises(NotFoundException):
                if route == "rest_list":
                    await list_memories(
                        user={"user_id": world.member},
                        db=s,
                        **_rest_list_kwargs(context_id=world.ctx_p),
                    )
                else:
                    await get_graph_data(
                        user={"user_id": world.member},
                        db=s,
                        context_id=world.ctx_p,
                        limit_nodes=100,
                        min_weight=0.0,
                        memory_types=None,
                    )
    (row,) = await _rows(world, mark)
    assert (row.operation, row.outcome) == ("list", "denied")
    assert row.event_metadata == {"requested_context_id": str(world.ctx_p), "access": "read"}


# ---------------------------------------------------------------------------
# Cross-context recall: one row per searched context
# ---------------------------------------------------------------------------


@pytest_asyncio.fixture(loop_scope="session")
async def three_contexts(world: World) -> tuple[list[UUID], dict[UUID, list[UUID]]]:
    """Two more shared contexts of W, each with two memories, plus A's."""
    contexts = [world.ctx_a]
    memories: dict[UUID, list[UUID]] = {world.ctx_a: [world.m_shared]}
    async with world.factory() as s:
        for _ in range(2):
            ctx = Context(
                id=uuid4(),
                workspace_id=world.ws,
                name=f"x-{uuid4().hex[:8]}",
                created_by=world.owner,
                is_private=False,
            )
            s.add(ctx)
            await s.flush()
            rows = [_memory(world.ws, ctx.id, world.owner) for _ in range(2)]
            s.add_all(rows)
            contexts.append(ctx.id)
            memories[ctx.id] = [r.id for r in rows]
        await s.flush()
        # The search hit is the summary point; the rows carry their own id.
        for ids in memories.values():
            for mid in ids:
                row = await s.get(Memory, mid)
                assert row is not None
                row.summary_embedding_id = mid
        await s.commit()
    return contexts, memories


@pytest.mark.parametrize("who", ["person", "agent"])
async def test_cross_context_recall_writes_one_row_per_context(
    world: World, mark: int, three_contexts, who: str
) -> None:
    contexts, memories = three_contexts
    hits = [
        {"id": str(mid), "score": 0.9 - 0.01 * i, "payload": {"context_id": str(cid)}}
        for i, (cid, mid) in enumerate((c, m) for c, ids in memories.items() for m in ids)
    ]
    if who == "agent":
        # The agent is bound to A only; bind it to the two others too.
        from services.agent_binding_service import AgentBindingService

        async with world.factory() as s:
            from models.agent import Agent

            agent = await s.get(Agent, world.agent)
            for cid in contexts[1:]:
                await AgentBindingService(s).create_binding(
                    agent=agent,
                    context_id=cid,
                    created_by=world.owner,
                    can_read=True,
                    write_policy="direct",
                    is_default=False,
                )
            await s.commit()
        _agent(world)
    else:
        _as("oauth", client_id="client-cross")
    with ExitStack() as stack:
        _levels(stack, level="all")
        stack.enter_context(
            patch(
                "services.search_service.SearchService.hybrid_search",
                AsyncMock(return_value=hits),
            )
        )
        body = await _mcp(
            "recall",
            {
                "context_ids": [str(c) for c in contexts],
                "query": f"what {MARK_ADDRESS}",
                "k": 10,
            },
            world.owner,
            world.ws,
        )
    assert body["status"] == "success", body
    rows = [r for r in await _rows(world, mark) if r.operation == "recall"]
    assert [r.context_id for r in rows] == contexts
    assert len({r.trace_id for r in rows}) == 1
    assert len({r.query_hash for r in rows}) == 1 and rows[0].query_hash is not None
    returned = {UUID(r["memory_id"]) for r in body["results"]}
    for row in rows:
        mine = set(memories[row.context_id]) & returned
        assert row.result_count == len(mine)
        assert row.event_metadata["cross_context_count"] == 3
        content = row.event_metadata.get("content_memory_ids")
        if content is not None:
            assert {UUID(c) for c in content} <= mine
        assert row.context_private is False
    assert sum(r.result_count for r in rows) == len(body["results"])
    # Every searched context contributed results (the hits span all three).
    assert all(r.result_count >= 1 for r in rows), [r.result_count for r in rows]
    if who == "agent":
        assert {r.agent_id for r in rows} == {world.agent}


async def _bind_agent_to(world: World, contexts: list[UUID]) -> None:
    from models.agent import Agent
    from services.agent_binding_service import AgentBindingService

    async with world.factory() as s:
        agent = await s.get(Agent, world.agent)
        for cid in contexts:
            await AgentBindingService(s).create_binding(
                agent=agent,
                context_id=cid,
                created_by=world.owner,
                can_read=True,
                write_policy="direct",
                is_default=False,
            )
        await s.commit()


@pytest.mark.parametrize("exit_", ["no_hits", "empty_cluster"])
@pytest.mark.parametrize("who", ["person", "agent"])
async def test_zero_hit_recall_writes_its_row(
    world: World, mark: int, who: str, exit_: str
) -> None:
    """A recall that finds nothing still writes its success row, result_count 0
    (both empty exits: no search hits, and an empty ``analysis_cluster``)."""
    from services.memory_service import MemoryService

    if who == "agent":
        _agent(world)
        user = world.owner
    else:
        _as("session", session_ref="z" * 32)
        user = world.member
    with ExitStack() as stack:
        _levels(stack, level="all" if who == "person" else "off")
        stack.enter_context(
            patch("services.search_service.SearchService.hybrid_search", AsyncMock(return_value=[]))
        )
        if exit_ == "empty_cluster":
            stack.enter_context(
                patch.object(
                    MemoryService, "_recall_resolve_cluster_filter", AsyncMock(return_value=[])
                )
            )
        body = await _mcp(
            "recall", {"context_id": str(world.ctx_a), "query": f"x {MARK_TEXT}"}, user, world.ws
        )
    assert body["status"] == "success", body
    assert body["results"] == []
    (row,) = [r for r in await _rows(world, mark) if r.operation == "recall"]
    assert (row.outcome, row.result_count) == ("success", 0)
    assert (row.workspace_id, row.context_id) == (world.ws, world.ctx_a)
    assert row.query_hash is not None
    assert row.user_id == user


@pytest.mark.parametrize("who", ["person", "agent"])
async def test_zero_hit_cross_context_recall_writes_one_row_per_context(
    world: World, mark: int, three_contexts, who: str
) -> None:
    contexts, _ = three_contexts
    if who == "agent":
        await _bind_agent_to(world, contexts[1:])
        _agent(world)
    else:
        _as("oauth", client_id="client-cross-empty")
    with ExitStack() as stack:
        _levels(stack, level="all" if who == "person" else "off")
        stack.enter_context(
            patch("services.search_service.SearchService.hybrid_search", AsyncMock(return_value=[]))
        )
        body = await _mcp(
            "recall",
            {"context_ids": [str(c) for c in contexts], "query": "nothing", "k": 10},
            world.owner,
            world.ws,
        )
    assert body["status"] == "success", body
    assert body["results"] == []
    rows = [r for r in await _rows(world, mark) if r.operation == "recall"]
    assert [r.context_id for r in rows] == contexts
    for row in rows:
        assert (row.outcome, row.result_count) == ("success", 0)
        assert row.event_metadata == {"cross_context_count": 3}
    assert len({r.query_hash for r in rows}) == 1 and rows[0].query_hash is not None


# ---------------------------------------------------------------------------
# ``all``: every person kind, every existing operation too; privacy markers
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("principal", PEOPLE, ids=[p[0] for p in PEOPLE])
async def test_all_records_the_existing_operations_too(world: World, mark: int, principal):
    """D3, the reads: recall, reference, load_pinned and list on MCP and REST.

    The writes are driven for real in ``test_all_records_the_mcp_writes``.
    """
    from services.memory_service import MemoryService

    kind, kw = principal
    _as(kind, **kw)
    with ExitStack() as stack:
        _levels(stack, level="all")
        stack.enter_context(
            patch(
                "services.search_service.SearchService.hybrid_search",
                AsyncMock(
                    return_value=[
                        {
                            "id": str(world.m_shared),
                            "score": 0.9,
                            "payload": {"context_id": str(world.ctx_a)},
                        }
                    ]
                ),
            )
        )
        await _mcp("recall", {"context_id": str(world.ctx_a), "query": "x"}, world.member, world.ws)
        await _mcp(
            "reference",
            {"context_id": str(world.ctx_a), "memory_id": str(world.m_shared)},
            world.member,
            world.ws,
        )
        await _mcp("load_pinned", {"context_id": str(world.ctx_a)}, world.member, world.ws)
        async with _session(world) as s:
            await MemoryService(s).reference(world.m_shared, world.member, record_access=False)
        await _mcp_list(world, world.member)
        await _rest_list(world, world.member)
    ops = [(r.operation, r.outcome, r.principal_type) for r in await _rows(world, mark)]
    for op in ("recall", "reference", "load_pinned", "list"):
        assert (op, "success", kind) in ops, ops
    assert len([o for o in ops if o[0] == "reference"]) == 2
    assert len([o for o in ops if o[0] == "list"]) == 2


@pytest.mark.parametrize("principal", PEOPLE, ids=[p[0] for p in PEOPLE])
async def test_all_records_the_mcp_writes(world: World, mark: int, principal) -> None:
    """D3, the writes: a person's real MCP remember, update_memory, feedback
    and forget each write one success row at ``all`` (none at ``denies``,
    which the denies module covers), in the target's workspace and context,
    with the person's principal type. Embeddings, vectors and quotas are
    stubbed; the handlers, services and the writer run for real."""
    from services.memory_service import MemoryService

    kind, kw = principal
    _as(kind, **kw)
    ctx = str(world.ctx_a)
    quota = MagicMock(
        check_memory_quota=AsyncMock(return_value=(True, None)),
        check_memories_per_day=AsyncMock(return_value=None),
        reserve_memories_per_day=AsyncMock(return_value=None),
        release_memories_per_day=AsyncMock(return_value=None),
    )
    with ExitStack() as stack:
        _levels(stack, level="all")
        for target, value in (
            ("services.memory_service.process_pending_embedding", AsyncMock()),
            (
                "services.embedding_service.EmbeddingService",
                MagicMock(return_value=MagicMock(embed=AsyncMock(return_value=[0.1]))),
            ),
            ("services.quota_service.QuotaService", MagicMock(return_value=quota)),
            ("services.memory_service.add_memory_to_qdrant", AsyncMock()),
            ("services.memory_service.delete_memory_from_qdrant", AsyncMock()),
            ("services.content_chunk_writer.write_content_chunks", AsyncMock()),
            ("db.qdrant.delete_points_from_qdrant", AsyncMock()),
            ("db.qdrant.update_memory_payload_in_qdrant", AsyncMock()),
            ("services.memory_service.update_memory_payload_in_qdrant", AsyncMock()),
        ):
            stack.enter_context(patch(target, new=value))
        stack.enter_context(patch.object(MemoryService, "_delete_memory_point", new=AsyncMock()))
        stack.enter_context(
            patch.object(MemoryService, "_point_to_delete", new=AsyncMock(return_value=None))
        )
        written = await _mcp(
            "remember",
            {
                "context_id": ctx,
                "summary": f"Written at all {kind}",
                "content": "x",
                "type": "note",
                "dedupe": "off",
            },
            world.owner,
            world.ws,
        )
        assert written.get("status") == "success", written
        mid = written["memory_id"]
        for tool, args in (
            ("update_memory", {"context_id": ctx, "memory_id": mid, "importance": 0.7}),
            ("feedback", {"context_id": ctx, "memory_id": mid, "helpful": True}),
            ("forget", {"context_id": ctx, "memory_id": mid}),
        ):
            body = await _mcp(tool, args, world.owner, world.ws)
            assert body.get("status") == "success", (tool, body)
    rows = await _rows(world, mark)
    assert [r.operation for r in rows] == ["remember", "update", "feedback", "forget"], [
        (r.operation, r.outcome) for r in rows
    ]
    for row in rows:
        assert row.outcome == "success"
        assert row.principal_type == kind
        assert row.user_id == world.owner
        assert row.agent_id is None
        assert row.workspace_id == world.ws
        assert row.context_id == world.ctx_a
        assert row.memory_id == UUID(mid)
        assert row.context_private is False


@pytest.mark.parametrize("form", ["memory_id", "memory_ids"])
async def test_by_id_forget_records_under_the_memorys_own_context(
    world: World, mark: int, form: str
) -> None:
    """#3236: a by-id forget deletes the memory where it is, so its row is
    the memory's workspace and context, not the context the call named. One
    memory in O's private context P, one in W2; the call names shared A."""
    from services.memory_service import MemoryService

    _as("session", session_ref="b" * 32)
    private = _memory(world.ws, world.ctx_p, world.owner)
    elsewhere = _memory(world.ws2, world.ctx_w2, world.owner)
    async with _session(world) as s:
        s.add_all([private, elsewhere])
        await s.commit()
    with ExitStack() as stack:
        _levels(stack, level="all")
        stack.enter_context(patch("db.qdrant.delete_points_from_qdrant", AsyncMock()))
        stack.enter_context(patch.object(MemoryService, "_delete_memory_point", new=AsyncMock()))
        stack.enter_context(
            patch.object(MemoryService, "_point_to_delete", new=AsyncMock(return_value=None))
        )
        for memory in (private, elsewhere):
            ids = {"memory_id": str(memory.id)}
            if form == "memory_ids":
                ids = {"memory_ids": [str(memory.id)]}
            body = await _mcp(
                "forget", {"context_id": str(world.ctx_a), **ids}, world.owner, world.ws
            )
            assert body.get("status") == "success" and body["memory_ids"] == [str(memory.id)], body
    rows = [r for r in await _rows(world, mark) if r.operation == "forget"]
    assert [(r.memory_id, r.workspace_id, r.context_id, r.context_private) for r in rows] == [
        (private.id, world.ws, world.ctx_p, True),
        (elsewhere.id, world.ws2, world.ctx_w2, False),
    ]
    assert all(r.outcome == "success" and r.user_id == world.owner for r in rows)


@pytest.mark.parametrize("principal", PEOPLE, ids=[p[0] for p in PEOPLE])
@pytest.mark.parametrize("who", ["member", "local"])
async def test_no_marker_in_any_row_at_all(world: World, mark: int, principal, who: str) -> None:
    from api.routes.memory import list_memories

    user = world.member if who == "member" else world.local
    kind, kw = principal
    _as(kind, **kw)
    cookie = "kagura_session=" + MARK_SECRET
    query = f"{MARK_TEXT} {MARK_ADDRESS} {MARK_SECRET}"
    with ExitStack() as stack:
        _levels(stack, level="all")
        stack.enter_context(
            patch(
                "services.search_service.SearchService.hybrid_search",
                AsyncMock(
                    return_value=[
                        {
                            "id": str(world.m_shared),
                            "score": 0.9,
                            "payload": {"context_id": str(world.ctx_a)},
                        }
                    ]
                ),
            )
        )
        await _mcp("recall", {"context_id": str(world.ctx_a), "query": query}, user, world.ws)
        await _mcp("list", {"context_id": str(world.ctx_a)}, user, world.ws)
        await _mcp(
            "changes_since",
            {"context_id": str(world.ctx_a), "since": "2000-01-01T00:00:00Z"},
            user,
            world.ws,
        )
        await _mcp("bootstrap", {"context_id": str(world.ctx_a)}, user, world.ws)
        async with _session(world) as s:
            await list_memories(
                user={"user_id": user},
                db=s,
                **_rest_list_kwargs(context_id=world.ctx_a, q=MARK_TEXT),
            )
    rows = await _rows(world, mark)
    assert {r.operation for r in rows} >= {"recall", "list", "changes_since", "bootstrap"}
    serialized = repr([{c.name: getattr(r, c.name) for c in r.__table__.columns} for r in rows])
    for marker in (MARK_TEXT, MARK_SECRET, MARK_ADDRESS, MARK_NAME, cookie):
        assert marker not in serialized
    if who == "local":
        assert all(r.user_id == world.local for r in rows)
