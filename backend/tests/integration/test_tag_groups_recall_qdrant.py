"""``tag_groups`` in search, and the same set on every path, on Postgres and Qdrant.

One condition must select the same memories wherever it is given: REST list,
MCP ``list``, the fixed set's ``list_memories``, recall over REST and MCP in
every search mode, the fixed set's ``search_memories`` and the measurement
lists. Sets are compared; the order of a search is its own matter.

The rows are committed, the points are the ones the writer builds, and the
filter is applied by a real Qdrant. Only the embedding call is replaced.

Skipped when ``QDRANT_URL`` is unreachable. Writes to a throwaway
``kagura_memories_it_*`` collection.
"""

from __future__ import annotations

import json
from collections.abc import AsyncIterator, Awaitable, Callable, Iterator
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock, MagicMock, patch
from uuid import UUID

import pytest
import pytest_asyncio
from sqlalchemy import update
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from api.routes.share_keys import share_recall
from db.qdrant import add_memory_to_qdrant
from mcp_server.tools import execute_tool_call
from models.memory import Memory
from models.schemas import RecallRequest, RecallResponse
from services.memory_service import MemoryService, build_memory_point
from services.recall_related_index import expand_recall
from tests._tag_group_cases import CASES, EQUIVALENT, ROWS
from tests.integration._surfaces import Surfaces
from tests.integration._turn_world import TurnWorld
from tests.integration.test_2027_supersede_hint_row_filters_db import (  # noqa: F401
    _recall,
    _scope,
    _suggest,
    _write,
    quiet_write,
)
from tests.integration.test_identity_link_recall_qdrant import _DIM, collection  # noqa: F401
from tests.integration.test_measurement_parent_visibility_db import _observe
from tests.mcp_server.test_restricted_tool_set import restricted
from tests.services.sleep.test_related_index import evidence
from utils.datetime import utcnow
from utils.exceptions import OpenAIError, ValidationError
from utils.tag_groups import CONFLICT_MESSAGE

pytestmark = pytest.mark.asyncio(loop_scope="session")

COMPLEX = [["A", "B"], ["C", "D"]]
MODES = ("hybrid", "semantic", "keyword")
NEAR = [1.0] + [0.0] * (_DIM - 1)
FAR = [0.1, 1.0] + [0.0] * (_DIM - 2)

Path = Callable[[dict[str, Any]], Awaitable[list[str]]]


@pytest_asyncio.fixture(loop_scope="session")
async def world(async_engine, monkeypatch) -> AsyncIterator[TurnWorld]:
    maker = async_sessionmaker(async_engine, class_=AsyncSession, expire_on_commit=False)
    monkeypatch.setattr("db.base.async_session_factory", maker)
    w = TurnWorld(maker)
    try:
        yield w
    finally:
        await w.cleanup()


@pytest.fixture
def surfaces(world: TurnWorld) -> Iterator[Surfaces]:
    with Surfaces(world.maker).patched() as both:
        yield both


@pytest.fixture
def embed(collection: str) -> Iterator[AsyncMock]:  # noqa: F811
    """The query's vector; everything after the embedding call is real."""
    service = MagicMock(provider="openai", model="text-embedding-3-small")
    service.embed_with_usage = AsyncMock(return_value=(NEAR, 0))
    service.resolve_paid_by = AsyncMock(return_value="platform")
    with patch(
        "services.search_service.resolve_routing_from_config", return_value=(collection, service)
    ):
        yield service.embed_with_usage


async def _setup(world: TurnWorld, *, private: bool = False) -> tuple[str, UUID, UUID]:
    owner = await world.user("tgr")
    ws = await world.workspace(owner)
    return owner, ws, await world.context(ws, owner, is_private=private)


async def _indexed(
    world: TurnWorld,
    collection: str,  # noqa: F811
    ctx: UUID,
    tags: list[str] | None,
    *,
    vector: list[float] = NEAR,
    **fields: Any,
) -> UUID:
    """A committed memory with the point its writer would store."""
    fields.setdefault("summary", "probe of the shared data")
    memory_id = await world.memory(ctx, tags=tags or [], **fields)
    if tags is None:
        await world.execute(update(Memory).where(Memory.id == memory_id).values(tags=None))
    async with world.maker() as db:
        memory = await db.get(Memory, memory_id)
        assert memory is not None
        payload, indices, values = build_memory_point(memory, None)
        await add_memory_to_qdrant(
            user_id=memory.user_id,
            memory_id=memory.id,
            vector=vector,
            payload=payload,
            workspace_id=str(memory.workspace_id),
            context_id=str(memory.context_id),
            sparse_indices=indices,
            sparse_values=values,
            collection_name=collection,
        )
    return memory_id


class Caller:
    """One user in one context; each method returns the memory ids it was shown."""

    def __init__(self, surfaces: Surfaces, client: Any, user: str, ws: UUID, ctx: UUID) -> None:
        self._surfaces, self.client = surfaces, client
        self.user, self.ws, self.ctx = user, ws, ctx

    async def mcp(self, tool: str, **args: Any) -> dict[str, Any]:
        return await self._surfaces.mcp(tool, self.user, self.ws, self.ctx, **args)

    async def fixed(self, tool: str, **args: Any) -> dict[str, Any]:
        with restricted(workspace=self.ws, default=self.ctx):
            result = await execute_tool_call(
                tool, {"context_id": str(self.ctx), **args}, self.user, None
            )
        return json.loads(result[0].text)

    async def post_recall(self, filters: dict[str, Any], **body: Any) -> Any:
        return await self.client.post(
            "/api/v1/memory/recall",
            json={
                "query": "probe",
                "k": 50,
                "filters": {"context_id": str(self.ctx), **filters},
                **body,
            },
        )

    async def rest_recall(self, filters: dict[str, Any], **body: Any) -> list[str]:
        r = await self.post_recall(filters, **body)
        assert r.status_code == 200, r.text
        return [row["memory_id"] for row in r.json()["results"]]

    async def mcp_recall(self, filters: dict[str, Any], **args: Any) -> list[str]:
        body = await self.mcp(
            "recall", **{"query": "probe", "k": 50, "full": 0, "filters": filters, **args}
        )
        assert body["status"] == "success", body
        return [row["memory_id"] for row in body["results"]]

    async def rest_list(self, filters: dict[str, Any]) -> list[str]:
        params = dict(filters)
        if "tag_groups" in params:
            params["tag_groups"] = json.dumps(params["tag_groups"])
        r = await self.client.get(
            "/api/v1/memory/list", params={"context_id": str(self.ctx), "limit": 100, **params}
        )
        assert r.status_code == 200, r.text
        assert r.json()["total"] == len(r.json()["memories"])
        return [row["id"] for row in r.json()["memories"]]

    async def pages(self, filters: dict[str, Any], *, fixed: bool, limit: int) -> list[str]:
        """Every page of a list tool; ``total`` and ``has_more`` agree on each."""
        seen: list[str] = []
        cursor: dict[str, str] = {}
        while True:
            body = (
                await self.fixed("list_memories", limit=limit, **filters, **cursor)
                if fixed
                else await self.mcp("list", limit=limit, filters=filters, **cursor)
            )
            assert body["status"] == "success", body
            seen += [row["memory_id"] for row in body["memories"]]
            assert body["has_more"] == (len(seen) < body["total"])
            if not body["has_more"]:
                assert body["total"] == len(seen)
                return seen
            cursor = {"cursor": body["next_cursor"]}

    async def fixed_search(self, filters: dict[str, Any]) -> list[str]:
        body = await self.fixed("search_memories", query="probe", k=50, **filters)
        assert body["status"] == "success", body
        return [row["memory_id"] for row in body["results"]]

    async def measured(self, filters: dict[str, Any]) -> list[str]:
        """The memories of the matching observations (one each in these tests)."""
        rows = (await self.mcp("list_measurements", limit=100, **filters))["measurements"]
        metrics = (await self.mcp("list_measurement_metrics", **filters))["metrics"]
        assert sum(m["count"] for m in metrics) == len(rows)
        return [row["memory_id"] for row in rows]

    def searches(self) -> dict[str, Path]:
        paths: dict[str, Path] = {"fixed search": self.fixed_search}
        for mode in MODES:
            paths[f"REST recall, {mode}"] = lambda f, m=mode: self.rest_recall(f, search_mode=m)
            paths[f"MCP recall, {mode}"] = lambda f, m=mode: self.mcp_recall(f, search_mode=m)
        return paths

    def paths(self) -> dict[str, Path]:
        return {
            "REST list": self.rest_list,
            "MCP list": lambda f: self.pages(f, fixed=False, limit=100),
            "fixed list": lambda f: self.pages(f, fixed=True, limit=100),
            "measurements": self.measured,
            **self.searches(),
        }


# ------------------------------------------------------- one condition, every path


async def test_every_path_selects_the_same_memories(
    world: TurnWorld,
    surfaces: Surfaces,
    embed: AsyncMock,
    collection: str,  # noqa: F811
) -> None:
    owner, ws, ctx = await _setup(world)
    labels: dict[str, str] = {}
    for label, tags in ROWS.items():
        memory = await _indexed(world, collection, ctx, tags)
        await _observe(world, ctx, memory, {"value": 1})
        labels[str(memory)] = label

    async with surfaces.rest(owner, ws) as client:
        caller = Caller(surfaces, client, owner, ws, ctx)
        for path, select in caller.paths().items():
            for case, (groups, expected) in CASES.items():
                # Lists, not sets: a memory shown twice would fail.
                found = sorted(labels[m] for m in await select({"tag_groups": groups}))
                assert found == sorted(expected), (path, case)
            assert sorted(labels[m] for m in await select({})) == sorted(ROWS), path
            for case, (tags, match) in EQUIVALENT.items():
                # The fixed set's ``tags`` has no ``tags_match``: any only.
                if path.startswith("fixed") and match == "all":
                    continue
                old: dict[str, Any] = {"tags": tags}
                if not path.startswith("fixed"):
                    old["tags_match"] = match
                assert sorted(await select(old)) == sorted(
                    await select({"tag_groups": CASES[case][0]})
                ), (path, case)

        # The keyword fallback while no query can be embedded.
        embed.side_effect = OpenAIError("down")
        for case, (groups, expected) in CASES.items():
            r = await caller.post_recall({"tag_groups": groups})
            assert r.json()["degraded"] is True
            found = sorted(labels[row["memory_id"]] for row in r.json()["results"])
            assert found == sorted(expected), case
            body = await caller.fixed("search_memories", query="probe", k=50, tag_groups=groups)
            assert body["degraded"] is True
            found = sorted(labels[row["memory_id"]] for row in body["results"])
            assert found == sorted(expected), ("fixed search", case)


async def test_a_share_key_reads_only_memories_inside_the_groups(
    world: TurnWorld,
    embed: AsyncMock,
    collection: str,  # noqa: F811
) -> None:
    owner, ws, ctx = await _setup(world)
    beside = await world.context(ws, owner, is_private=False)
    await _indexed(world, collection, beside, ["A", "B", "C", "D"])
    labels = {
        str(await _indexed(world, collection, ctx, tags)): label for label, tags in ROWS.items()
    }
    principal = {"share_key_context_id": ctx, "user_id": owner, "current_workspace_id": ws}

    async def shared(filters: dict[str, Any]) -> RecallResponse:
        request = RecallRequest(query="probe", k=50, filters=filters)
        async with world.maker() as db:
            return await share_recall(request, principal, MemoryService(db))

    for error in (None, OpenAIError("down")):
        embed.side_effect = error
        for case, (groups, expected) in CASES.items():
            reply = await shared({"tag_groups": groups})
            assert bool(reply.degraded) is (error is not None)
            found = sorted(labels[str(row.memory_id)] for row in reply.results)
            assert found == sorted(expected), (case, error)
        with pytest.raises(ValidationError, match=CONFLICT_MESSAGE):
            await shared({"tag_groups": COMPLEX, "tags": ["A"]})


async def test_two_memories_never_satisfy_the_groups_together(
    world: TurnWorld,
    surfaces: Surfaces,
    embed: AsyncMock,
    collection: str,  # noqa: F811
) -> None:
    owner, ws, ctx = await _setup(world)
    for tags in (["A"], ["B"]):
        memory = await _indexed(world, collection, ctx, tags)
        await _observe(world, ctx, memory, {"value": 1})

    async with surfaces.rest(owner, ws) as client:
        for path, select in Caller(surfaces, client, owner, ws, ctx).paths().items():
            assert await select({"tag_groups": [["A"], ["B"]]}) == [], path
            assert len(await select({"tag_groups": [["A", "B"]]})) == 2, path


async def test_the_condition_comes_before_the_candidates_are_cut(
    world: TurnWorld,
    surfaces: Surfaces,
    embed: AsyncMock,
    collection: str,  # noqa: F811
) -> None:
    """Better hits without the tags fill every candidate list a search could cut."""
    owner, ws, ctx = await _setup(world)
    for _ in range(60):
        await _indexed(world, collection, ctx, ["A", "B"], summary="probe probe probe")
    wanted = await _indexed(
        world,
        collection,
        ctx,
        ["A", "C"],
        vector=FAR,
        summary="a long text about other matters that names the probe only once at its end",
    )

    async with surfaces.rest(owner, ws) as client:
        caller = Caller(surfaces, client, owner, ws, ctx)
        for mode in MODES:
            plain = await caller.rest_recall({}, k=1, search_mode=mode)
            assert len(plain) == 1 and plain != [str(wanted)], mode
            for recall in (caller.rest_recall, caller.mcp_recall):
                found = await recall({"tag_groups": COMPLEX}, k=1, search_mode=mode)
                assert found == [str(wanted)], mode
        body = await caller.fixed("search_memories", query="probe", k=1, tag_groups=COMPLEX)
        assert [row["memory_id"] for row in body["results"]] == [str(wanted)]


async def test_the_fixed_tools_stay_in_their_one_context(
    world: TurnWorld,
    surfaces: Surfaces,
    embed: AsyncMock,
    collection: str,  # noqa: F811
) -> None:
    """Matches in another context of the workspace and in another workspace stay unseen (#3435)."""
    owner, ws, ctx = await _setup(world)
    beside = await world.context(ws, owner, is_private=False)
    elsewhere = await world.context(await world.workspace(owner), owner, is_private=False)
    for context in (beside, elsewhere):
        await _indexed(world, collection, context, ["A", "C"])

    groups = {"tag_groups": COMPLEX}
    async with surfaces.rest(owner, ws) as client:
        caller = Caller(surfaces, client, owner, ws, ctx)
        for args in ({}, {"context_id": None}, {"context_id": str(ctx)}):
            search = {"query": "probe", "k": 50, **groups, **args}
            assert (await caller.fixed("search_memories", **search))["results"] == []
            listed = await caller.fixed("list_memories", **groups, **args)
            assert (listed["memories"], listed["total"]) == ([], 0)
        for context in (beside, elsewhere):
            named = {"context_id": str(context), **groups}
            for answer in (
                await caller.fixed("search_memories", query="probe", **named),
                await caller.fixed("list_memories", **named),
            ):
                assert answer["error"] == "context_not_found"
        here = str(await _indexed(world, collection, ctx, ["A", "C"]))
        await _indexed(world, collection, ctx, ["A", "B"])
        assert await caller.fixed_search(groups) == [here]
        assert await caller.pages(groups, fixed=True, limit=1) == [here]


async def test_it_joins_the_other_filters_over_one_or_several_contexts(
    world: TurnWorld,
    surfaces: Surfaces,
    embed: AsyncMock,
    collection: str,  # noqa: F811
) -> None:
    owner, ws, ctx = await _setup(world)
    other = await world.context(ws, owner, is_private=False)
    third = await world.context(ws, owner, is_private=False)
    here = await _indexed(world, collection, ctx, ["A", "C"], type="fact")
    note = await _indexed(world, collection, ctx, ["A", "C"])
    await _indexed(world, collection, ctx, ["A", "B"], type="fact")
    there = await _indexed(world, collection, other, ["B", "D"], type="fact")
    await _indexed(world, collection, other, ["C", "D"], type="fact")
    await _indexed(world, collection, third, ["A", "C"], type="fact")
    groups = {"tag_groups": COMPLEX}

    async with surfaces.rest(owner, ws) as client:
        caller = Caller(surfaces, client, owner, ws, ctx)
        for mode in MODES:
            for recall in (caller.rest_recall, caller.mcp_recall):
                found = await recall({**groups, "type": "fact"}, search_mode=mode)
                assert found == [str(here)], mode
                assert sorted(await recall(groups, search_mode=mode)) == sorted(
                    map(str, (here, note))
                )
            found = await caller.mcp_recall(
                {**groups, "type": "fact"},
                context_ids=[str(ctx), str(other)],
                search_mode=mode,
            )
            assert sorted(found) == sorted(map(str, (here, there))), mode


async def test_memories_outside_the_callers_rights_do_not_appear(
    world: TurnWorld,
    surfaces: Surfaces,
    embed: AsyncMock,
    collection: str,  # noqa: F811
) -> None:
    owner, ws, ctx = await _setup(world, private=True)
    stranger = await world.user("tgr-x")
    await world.member(ws, stranger, "admin")
    far_owner, _far_ws, far_ctx = await _setup(world)
    tags = ["A", "C"]
    mine = await _indexed(world, collection, ctx, tags)
    await _observe(world, ctx, mine, {"value": 1})
    for where, fields in (
        (ctx, {"user_id": stranger}),
        (ctx, {"deleted_at": utcnow()}),
        (far_ctx, {}),
        (far_ctx, {"user_id": owner}),
    ):
        memory = await _indexed(world, collection, where, tags, **fields)
        await _observe(world, where, memory, {"value": 1})
    groups = {"tag_groups": COMPLEX}

    async with surfaces.rest(owner, ws) as client:
        for path, select in Caller(surfaces, client, owner, ws, ctx).paths().items():
            assert await select(groups) == [str(mine)], path
    embed.reset_mock()
    async with surfaces.rest(stranger, ws) as client:
        denied = Caller(surfaces, client, stranger, ws, ctx)
        # The context is not found, whatever the groups say.
        answers = [
            await denied.post_recall(filters)
            for filters in ({}, groups, {"tag_groups": []}, {**groups, "tags": ["A"]})
        ]
        assert [r.status_code for r in answers] == [404] * 4
        assert len({r.text for r in answers}) == 1
        assert (await denied.mcp("recall", query="probe", filters=groups))["error"] == (
            "context_not_found"
        )
        assert (await denied.mcp("list", filters=groups))["error"] == "context_not_found"
        for tool, args in (("search_memories", {"query": "probe"}), ("list_memories", {})):
            assert (await denied.fixed(tool, **args, **groups))["error"] == "context_not_found"
    embed.assert_not_awaited()


# ------------------------------------------------------------------- the pages


@pytest.mark.parametrize("fixed", [False, True])
async def test_the_pages_of_the_list_tools_hold_every_match_once(
    world: TurnWorld, surfaces: Surfaces, fixed: bool
) -> None:
    owner, ws, ctx = await _setup(world)
    at = utcnow()
    wanted = []
    for i in range(15):
        tags = [["A", "C"], ["A", "B"], ["A", "B", "C", "D"], ["C", "D"], ["B", "D"]][i % 5]
        memory = await world.memory(ctx, tags=tags, created_at=at)
        if i % 5 in (0, 2, 4):
            wanted.append(str(memory))
    caller = Caller(surfaces, None, owner, ws, ctx)
    whole = await caller.pages({"tag_groups": COMPLEX}, fixed=fixed, limit=100)
    assert sorted(whole) == sorted(wanted)
    for limit in (1, 2, 9):
        assert await caller.pages({"tag_groups": COMPLEX}, fixed=fixed, limit=limit) == whole

    # A cursor is an offset: a page of other groups describes the other set.
    other = {"tag_groups": [["A"], ["B"]]}
    args = {"limit": 2, "cursor": "2"}
    page = (
        await caller.fixed("list_memories", **args, **other)
        if fixed
        else await caller.mcp("list", **args, filters=other)
    )
    assert (page["total"], page["count"], page["has_more"]) == (6, 2, True)


# ---------------------------------------------------------------- the refusals


async def test_a_bad_value_is_refused_on_every_path_before_a_search(
    world: TurnWorld,
    surfaces: Surfaces,
    embed: AsyncMock,
    collection: str,  # noqa: F811
) -> None:
    owner, ws, ctx = await _setup(world)
    await _indexed(world, collection, ctx, ["A"])
    not_groups = "tag_groups must be a non-empty array of arrays of tags"
    cases: list[tuple[Any, str]] = [
        ([], not_groups),
        ("A", not_groups),
        ({"A": "B"}, not_groups),
        (["A"], "tag_groups[0] must be a non-empty array of tags"),
        ([["A"], []], "tag_groups[1] must be a non-empty array of tags"),
        ([["A"], [" "]], "tag_groups[1][0] must be a string that is not blank"),
        ([["A", 1]], "tag_groups[0][1] must be a string that is not blank"),
        ([[["A"]]], "tag_groups[0][0] must be a string that is not blank"),
        ([["A"]] * 11, "tag_groups holds 11 groups; the limit is 10"),
        ([["A"] * 25, ["B"] * 26], "tag_groups holds 51 tags; the limit is 50"),
        ([["x" * 101]], "tag_groups[0][0] has 101 characters; the limit is 100"),
        ([["A\x00"]], "tag_groups[0][0] contains characters that cannot be stored"),
    ]
    flat: list[dict[str, Any]] = [
        {"tags": []},
        {"tags": ["A"]},
        {"tags_match": "any"},
        {"tags_normalize": False},
    ]

    async with surfaces.rest(owner, ws) as client:
        caller = Caller(surfaces, client, owner, ws, ctx)

        async def refused(filters: dict[str, Any], message: str) -> None:
            r = await caller.post_recall(filters)
            assert (r.status_code, r.json()["message"]) == (422, message)
            for tool, args in (("recall", {"query": "probe"}), ("list", {})):
                body = await caller.mcp(tool, **args, filters=filters)
                assert (body["error"], body["message"]) == ("validation_error", message), tool

        async def fixed_refused(args: dict[str, Any], message: str) -> None:
            for tool, more in (("search_memories", {"query": "probe"}), ("list_memories", {})):
                body = await caller.fixed(tool, **more, **args)
                assert (body["error"], body["message"]) == ("invalid_argument", message), tool

        for groups, message in cases:
            await refused({"tag_groups": groups}, message)
            await fixed_refused({"tag_groups": groups}, f"tag_groups: {message}")
        await refused({"tag_groups": None}, not_groups)
        for more in flat:
            await refused({"tag_groups": [["A"]], **more}, CONFLICT_MESSAGE)
        for tags in ([], ["A"]):
            await fixed_refused(
                {"tag_groups": [["A"]], "tags": tags},
                "arguments: tag_groups cannot be combined with tags",
            )
        # Beside the filters it would have been ignored.
        r = await caller.post_recall({}, tag_groups=[["A"]])
        assert r.status_code == 422
        assert "use filters.tag_groups" in r.text
        embed.assert_not_awaited()

        # The limits themselves pass everywhere.
        full = [["A"] * 5] * 9 + [["A", "B", "C", "D", "x" * 100]]
        for path, select in caller.paths().items():
            assert len(await select({"tag_groups": full})) == (path != "measurements"), path


# ------------------------------------------------- rows from outside the search


@pytest.mark.parametrize(("tags", "kept"), [(["infra"], False), (["db", "x"], True)])
async def test_a_supersede_suggestion_stays_inside_the_groups(
    db_session,
    quiet_write,  # noqa: F811
    tags,
    kept,
) -> None:
    owner, ws, ctx = await _scope(db_session)
    older = await _write(db_session, owner, ws, ctx, "the older fact", age_days=1, tags=tags)
    newer = await _write(
        db_session, owner, ws, ctx, "the newer fact", age_days=0, tags=["infra", "db"]
    )
    await _suggest(db_session, newer, older)
    for groups, named in (([["infra", "x"], ["db"]], kept), ([["infra", "db"]], True)):
        page = await _recall(db_session, owner, ws, ctx, [newer], {"tag_groups": groups})
        assert list(page) == [newer]
        assert (page[newer].supersede_candidate is not None) is named


async def test_the_related_index_adds_no_memory_outside_the_groups(
    world: TurnWorld, monkeypatch
) -> None:
    monkeypatch.setenv("RECALL_RELATED_INDEX_ENABLED", "true")
    monkeypatch.setenv("RECALL_RELATED_INDEX_TIMEOUT_MS", "500")
    owner, ws, ctx = await _setup(world)
    ids = [await world.memory(ctx, tags=tags) for tags in (["A", "C"], ["B", "D"], ["A", "B"])]
    async with world.maker() as db:
        source, inside, outside = [await db.get(Memory, i) for i in ids]
        links = [
            SimpleNamespace(
                edge_id=n,
                source_id=source.id,
                target_id=target.id,
                context_id=ctx,
                workspace_id=ws,
                evidence={"source": evidence(source), "target": evidence(target)},
            )
            for n, target in enumerate((inside, outside))
        ]

        async def added(filters: dict[str, Any] | None) -> set[str]:
            with patch(
                "services.recall_related_index.candidate_links", AsyncMock(return_value=links)
            ):
                hits, _rows = await expand_recall(
                    MemoryService(db),
                    request=SimpleNamespace(search_mode="hybrid", include_superseded=False),
                    hits=[{"id": str(source.id), "score": 0.8}],
                    memories={str(source.id): source},
                    user_id=owner,
                    context_id=ctx,
                    workspace_id=ws,
                    filters=filters,
                    cluster_memory_ids=None,
                )
            return {hit["id"] for hit in hits}

        assert await added(None) == {str(inside.id), str(outside.id)}
        assert await added({"tag_groups": COMPLEX}) == {str(inside.id)}
