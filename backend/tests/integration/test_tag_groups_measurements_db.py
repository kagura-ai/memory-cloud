"""``tag_groups`` on the measurement lists, on Postgres: OR inside a group, AND between groups.

The condition is read from the current tags of the one memory an observation was
stored with, so the rows, the counts, the latest value and the pages of both
lists follow it, over REST and MCP alike. A standalone observation never matches.

Not executed in the local unit run: needs the DB container.
"""

from __future__ import annotations

import json
from collections.abc import AsyncIterator, Iterator
from datetime import timedelta
from typing import Any
from uuid import UUID, uuid4

import pytest
import pytest_asyncio
from sqlalchemy import update
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from auth.agent_scope import AgentScope
from models.agent import Agent
from models.memory import Memory
from tests._tag_group_cases import CASES, EQUIVALENT, ROWS
from tests.integration._surfaces import Surfaces
from tests.integration._turn_world import TurnWorld
from tests.integration.test_measurement_parent_visibility_db import T0, _observe, _setup
from utils.datetime import utcnow

pytestmark = pytest.mark.asyncio(loop_scope="session")

LIST, METRICS = "list_measurements", "list_measurement_metrics"
PATHS = {LIST: "", METRICS: "/metrics"}
A_B = [["A"], ["B"]]
COMPLEX = [["A", "B"], ["C", "D"]]
CONFLICT = "tag_groups cannot be combined with tags, tags_match or tags_normalize"


@pytest_asyncio.fixture(loop_scope="session")
async def world(async_engine) -> AsyncIterator[TurnWorld]:
    w = TurnWorld(async_sessionmaker(async_engine, class_=AsyncSession, expire_on_commit=False))
    try:
        yield w
    finally:
        await w.cleanup()


@pytest.fixture
def surfaces(world: TurnWorld) -> Iterator[Surfaces]:
    with Surfaces(world.maker).patched() as both:
        yield both


async def _tagged(world: TurnWorld, ctx: UUID, tags: list[str] | None, **fields: Any) -> UUID:
    memory = await world.memory(ctx, tags=tags or [], **fields)
    if tags is None:
        await world.execute(update(Memory).where(Memory.id == memory).values(tags=None))
    return memory


def _query(args: dict[str, Any]) -> dict[str, Any]:
    """The same arguments as a query string: the groups as one JSON value."""
    groups = args.get("tag_groups")
    return args if groups is None else {**args, "tag_groups": json.dumps(groups)}


class Reader:
    """One caller of both lists; every read is made on both surfaces and compared."""

    def __init__(self, surfaces: Surfaces, client: Any, user: str, ws: UUID, ctx: UUID) -> None:
        self._surfaces, self._client = surfaces, client
        self._who = (user, ws, ctx)

    async def rest(self, tool: str, params: Any) -> Any:
        return await self._client.get(
            f"/api/v1/contexts/{self._who[2]}/measurements{PATHS[tool]}", params=params
        )

    async def mcp(self, tool: str, **args: Any) -> dict[str, Any]:
        return await self._surfaces.mcp(tool, *self._who, **args)

    async def page(self, tool: str, **args: Any) -> dict[str, Any]:
        mcp = await self.mcp(tool, **args)
        assert mcp.pop("status", None) == "success", mcp
        r = await self.rest(tool, _query(args))
        assert (r.status_code, r.json()) == (200, mcp)
        return mcp

    async def values(self, **args: Any) -> list[float]:
        """The values of the list; the summary must count the same rows."""
        rows = (await self.page(LIST, limit=100, **args))["measurements"]
        pairs = (await self.page(METRICS, limit=100, **args))["metrics"]
        assert sum(p["count"] for p in pairs) == len(rows)
        return sorted(row["value"] for row in rows)

    async def refused(self, message: str, *, rest: Any = None, **args: Any) -> None:
        """Both surfaces refuse ``args`` with ``message`` (``rest``: other query parameters)."""
        for tool in PATHS:
            mcp = await self.mcp(tool, **args)
            assert (mcp["status"], mcp["error"]) == ("error", "validation_error"), mcp
            r = await self.rest(tool, _query(args) if rest is None else rest)
            assert (r.status_code, r.json()["error"]) == (422, "VAL-001"), r.text
            assert mcp["message"] == r.json()["message"] == message


# --------------------------------------------------------------- the selection


async def test_the_shared_cases_on_both_lists_and_surfaces(
    world: TurnWorld, surfaces: Surfaces
) -> None:
    owner, ws, ctx = await _setup(world)
    labels = list(ROWS)
    for value, tags in enumerate(ROWS.values()):
        await _observe(world, ctx, await _tagged(world, ctx, tags), {"value": value})
    await _observe(world, ctx, None, {"value": 99})

    async with surfaces.rest(owner, ws) as client:
        read = Reader(surfaces, client, owner, ws, ctx)
        for case, (groups, expected) in CASES.items():
            values = await read.values(tag_groups=groups)
            assert sorted(labels[int(v)] for v in values) == sorted(expected), case
        for case, (tags, match) in EQUIVALENT.items():
            old, new = {"tags": tags, "tags_match": match}, {"tag_groups": CASES[case][0]}
            for tool in PATHS:
                assert await read.page(tool, **old) == await read.page(tool, **new), case
        # Left out, null on MCP included, it is no filter.
        assert await read.values() == [*range(len(ROWS)), 99]
        assert (await read.mcp(LIST, tag_groups=None))["count"] == len(ROWS) + 1


async def test_two_memories_never_satisfy_the_groups_together(
    world: TurnWorld, surfaces: Surfaces
) -> None:
    owner, ws, ctx = await _setup(world)
    for tags in (["A"], ["B"]):
        await _observe(world, ctx, await world.memory(ctx, tags=tags))

    async with surfaces.rest(owner, ws) as client:
        read = Reader(surfaces, client, owner, ws, ctx)
        assert await read.values(tag_groups=A_B) == []
        assert await read.values(tag_groups=[["A", "B"]]) == [1, 1]


async def test_the_counts_and_the_latest_value_are_of_the_matching_rows(
    world: TurnWorld, surfaces: Surfaces
) -> None:
    owner, ws, ctx = await _setup(world)
    every = await world.memory(ctx, tags=["A", "B", "C", "D"])
    other = await world.memory(ctx, tags=["A", "B"])

    def at(hours: int) -> dict[str, Any]:
        return {"measured_at": T0 + timedelta(hours=hours)}

    await _observe(
        world,
        ctx,
        every,
        {"value": 70},
        {"value": 71, **at(1)},
        {"value": 155, "unit": "lb"},
    )
    await _observe(world, ctx, other, {"value": 98, **at(2)}, {"metric": "other", "value": 5})
    await _observe(world, ctx, None, {"value": 99, **at(3)})

    async with surfaces.rest(owner, ws) as client:
        read = Reader(surfaces, client, owner, ws, ctx)
        # All four tags of one memory match, twice each: its rows still count once.
        for groups in (COMPLEX, [*COMPLEX, *COMPLEX], [["A", "B", "C", "D"], ["C", "D"]]):
            body = await read.page(METRICS, tag_groups=groups)
            assert body["metrics"] == [
                {
                    "metric": "weight",
                    "unit": unit,
                    "count": count,
                    "latest_value": value,
                    "latest_measured_at": measured,
                }
                for unit, count, value, measured in (
                    ("kg", 2, 71.0, "2026-03-10T09:00:00Z"),
                    ("lb", 1, 155.0, "2026-03-10T08:00:00Z"),
                )
            ]
            assert (body["count"], body["has_more"]) == (2, False)
        unfiltered = (await read.page(METRICS))["metrics"]
        assert [(m["count"], m["latest_value"]) for m in unfiltered] == [(1, 5), (4, 99), (1, 155)]


async def test_the_tags_are_the_current_ones(world: TurnWorld, surfaces: Surfaces) -> None:
    owner, ws, ctx = await _setup(world)
    memory = await world.memory(ctx, tags=["A"])
    await _observe(world, ctx, memory)

    async with surfaces.rest(owner, ws) as client:
        read = Reader(surfaces, client, owner, ws, ctx)
        for tags, seen in ((["A", "B"], [1]), (["B"], []), (["B", "A", "x"], [1]), ([], [])):
            await world.execute(update(Memory).where(Memory.id == memory).values(tags=tags))
            assert await read.values(tag_groups=A_B) == seen, tags


async def test_it_joins_every_other_filter(world: TurnWorld, surfaces: Surfaces) -> None:
    owner, ws, ctx = await _setup(world)
    known = "msrc_" + "A" * 22
    wanted = await world.memory(ctx, tags=["A", "C"], source_ref=known)
    other_tags = await world.memory(ctx, tags=["A", "B"], source_ref=known)
    other_source = await world.memory(ctx, tags=["A", "C"])
    later = T0 + timedelta(hours=1)
    row = {"value": 1, "measured_at": later}
    await _observe(
        world,
        ctx,
        wanted,
        row,
        {**row, "metric": "other"},
        {**row, "unit": "lb"},
        {**row, "measured_at": T0},
        {**row, "measured_at": later + timedelta(hours=1)},
    )
    await _observe(world, ctx, other_tags, row)
    await _observe(world, ctx, other_source, row)
    given = {
        "metric": "weight",
        "unit": "kg",
        "start": later.isoformat(),
        "end": (later + timedelta(minutes=1)).isoformat(),
        "tag_groups": COMPLEX,
        "source_ref": known,
    }

    async with surfaces.rest(owner, ws) as client:
        read = Reader(surfaces, client, owner, ws, ctx)
        (only,) = (await read.page(LIST, **given))["measurements"]
        assert only["memory_id"] == str(wanted)
        # Each condition is needed: without any one of them another row appears.
        for name in given:
            fewer = {k: v for k, v in given.items() if k != name}
            assert (await read.page(LIST, **fewer))["count"] == 2, name
        both = {"tag_groups": COMPLEX, "source_ref": known}
        assert [m["count"] for m in (await read.page(METRICS, **both))["metrics"]] == [1, 3, 1]
        # REST only: one memory, and the summary's window.
        params = _query({"tag_groups": COMPLEX, "memory_id": str(other_tags)})
        assert (await read.rest(LIST, params)).json()["count"] == 0
        params["memory_id"] = str(wanted)
        assert (await read.rest(LIST, params)).json()["count"] == 5
        params = _query({k: given[k] for k in ("start", "end", "tag_groups")})
        window = (await read.rest(METRICS, params)).json()["metrics"]
        assert [(m["metric"], m["unit"], m["count"]) for m in window] == [
            ("other", "kg", 1),
            ("weight", "kg", 2),
            ("weight", "lb", 1),
        ]


# ------------------------------------------------------------------- the pages


@pytest.mark.parametrize("limit", [1, 2, 3, 100])
async def test_the_pages_hold_every_match_once(
    world: TurnWorld, surfaces: Surfaces, limit: int
) -> None:
    """Rows the condition drops lie between the rows it keeps, most at one time."""
    owner, ws, ctx = await _setup(world)
    memories = [
        await world.memory(ctx, tags=tags)
        for tags in (["A", "C"], ["A", "B"], ["A", "B", "C", "D"], ["C", "D"], ["B", "D"])
    ]
    wanted = []
    for i in range(15):
        at = T0 + timedelta(hours=i == 7)
        (row,) = await _observe(
            world, ctx, memories[i % 5], {"metric": f"m{i:02}", "measured_at": at}
        )
        if i % 5 in (0, 2, 4):
            wanted.append((at, row, f"m{i:02}"))
    await _observe(world, ctx, None, {"metric": "m00"})

    async def walk(read: Reader, tool: str, key: str) -> list[Any]:
        rows: list[Any] = []
        cursor: dict[str, str] = {}
        while True:
            page = await read.page(tool, tag_groups=COMPLEX, limit=limit, **cursor)
            items = page["measurements" if tool == LIST else "metrics"]
            assert page["count"] == len(items) <= limit
            rows += [item[key] for item in items]
            assert page["has_more"] == (len(rows) < 9) == (page["next_cursor"] is not None)
            if not page["has_more"]:
                return rows
            cursor = {"cursor": page["next_cursor"]}

    async with surfaces.rest(owner, ws) as client:
        read = Reader(surfaces, client, owner, ws, ctx)
        assert await walk(read, LIST, "id") == [
            str(row) for _at, row, _m in sorted(wanted, reverse=True)
        ]
        assert await walk(read, METRICS, "metric") == sorted(m for _at, _row, m in wanted)


async def test_a_cursor_belongs_to_its_groups(world: TurnWorld, surfaces: Surfaces) -> None:
    owner, ws, ctx = await _setup(world)
    memory = await world.memory(ctx, tags=["A", "B", "C"])
    await _observe(world, ctx, memory, {}, {"unit": "lb"})
    groups = [["A", "B"], ["C"]]

    async with surfaces.rest(owner, ws) as client:
        read = Reader(surfaces, client, owner, ws, ctx)
        for tool in PATHS:
            stale = f"cursor must be the next_cursor of a previous {tool} response"
            cursor = (await read.page(tool, tag_groups=groups, limit=1))["next_cursor"]
            flat = (await read.page(tool, tags=["A"], limit=1))["next_cursor"]
            plain = (await read.page(tool, limit=1))["next_cursor"]
            # The same condition, written in another order, continues.
            for same in (groups, [["C"], ["B", "A", "B"]]):
                assert (await read.page(tool, tag_groups=same, cursor=cursor))["count"] == 1
            for args in (
                {"cursor": cursor},
                {"cursor": cursor, "tags": ["A"]},
                {"cursor": cursor, "tag_groups": [["A", "B"]]},
                {"cursor": cursor, "tag_groups": [["A"], ["B", "C"]]},
                {"cursor": flat, "tag_groups": [["A"]]},
                {"cursor": plain, "tag_groups": groups},
            ):
                mcp = await read.mcp(tool, **args)
                r = await read.rest(tool, _query(args))
                assert (mcp["error"], r.status_code) == ("validation_error", 422), args
                assert mcp["message"] == r.json()["message"]
                assert mcp["message"].startswith(stale)


# ------------------------------------------------------------------ the access


async def test_rows_outside_the_callers_rights_are_not_counted(
    world: TurnWorld, surfaces: Surfaces
) -> None:
    from services.agent_binding_service import AgentBindingService

    owner, ws, shared = await _setup(world)
    private = await world.context(ws, owner, is_private=True)
    elsewhere = await world.context(ws, owner, is_private=False)
    stranger = await world.user("tg-x")
    tags = ["A", "B"]
    for ctx, memory, value in (
        (shared, await world.memory(shared, tags=tags, type="fact"), 1),
        (shared, await world.memory(shared, tags=tags, type="secret"), 2),
        (shared, await world.memory(shared, tags=tags, deleted_at=utcnow()), 4),
        (shared, await world.memory(elsewhere, tags=tags), 8),
        (private, await world.memory(private, tags=tags), 16),
        (private, await world.memory(private, tags=tags, user_id=stranger), 32),
    ):
        await _observe(world, ctx, memory, {"value": value})
    async with world.maker() as db:
        agent = Agent(workspace_id=ws, name=f"tg-{uuid4().hex[:8]}", owner_user_id=owner)
        db.add(agent)
        await db.flush()
        await AgentBindingService(db).create_binding(
            agent=agent,
            context_id=shared,
            created_by=owner,
            can_read=True,
            write_policy="direct",
            is_default=True,
            allowed_memory_types=["fact"],
        )
        await db.commit()
    bound = AgentScope(agent_id=agent.id, enforcement_mode="enforce")

    async with surfaces.rest(owner, ws) as client:
        for ctx, expected in ((shared, [1, 2]), (private, [16])):
            read = Reader(surfaces, client, owner, ws, ctx)
            assert await read.values(tag_groups=A_B) == expected
        read = Reader(surfaces, client, owner, ws, shared)
        listed = await read.mcp(LIST, tag_groups=A_B, agent=bound)
        assert [m["value"] for m in listed["measurements"]] == [1]
        (pair,) = (await read.mcp(METRICS, tag_groups=A_B, agent=bound))["metrics"]
        assert (pair["count"], pair["latest_value"]) == (1, 1)


async def test_an_unreadable_context_is_not_found_whatever_the_value(
    world: TurnWorld, surfaces: Surfaces
) -> None:
    _owner, ws, ctx = await _setup(world, is_private=True)
    stranger = await world.user("tg-x")

    async with surfaces.rest(stranger, ws) as client:
        read = Reader(surfaces, client, stranger, ws, ctx)
        for tool in PATHS:
            bodies = [
                await read.rest(tool, params)
                for params in ({}, {"tag_groups": "["}, {"tag_groups": '[["A"]]', "tags": "A"})
            ]
            assert [r.status_code for r in bodies] == [404] * 3
            assert bodies[0].json() == bodies[1].json() == bodies[2].json()
            reply = await read.mcp(tool, tag_groups=A_B)
            assert reply["error"] == "context_not_found"


# ---------------------------------------------------------------- the refusals


async def test_a_bad_value_is_refused_and_never_an_unfiltered_list(
    world: TurnWorld, surfaces: Surfaces
) -> None:
    owner, ws, ctx = await _setup(world)
    await _observe(world, ctx, await world.memory(ctx, tags=["A", "x" * 100]))
    not_json = "tag_groups must be a JSON array of arrays of tags"
    not_groups = "tag_groups must be a non-empty array of arrays of tags"

    async with surfaces.rest(owner, ws) as client:
        read = Reader(surfaces, client, owner, ws, ctx)
        for groups, message in (
            ([], not_groups),
            ("A", not_groups),
            ({"A": "B"}, not_groups),
            (["A"], "tag_groups[0] must be a non-empty array of tags"),
            ([["A"], []], "tag_groups[1] must be a non-empty array of tags"),
            ([["A"], None], "tag_groups[1] must be a non-empty array of tags"),
            ([["A"], [" "]], "tag_groups[1][0] must be a string that is not blank"),
            ([["A", 1]], "tag_groups[0][1] must be a string that is not blank"),
            ([[["A"]]], "tag_groups[0][0] must be a string that is not blank"),
            ([["\x00A"]], "tag_groups[0][0] contains characters that cannot be stored"),
            ([["A"]] * 11, "tag_groups holds 11 groups; the limit is 10"),
            ([["A"] * 26, ["A"] * 25], "tag_groups holds 51 tags; the limit is 50"),
            ([["x" * 101]], "tag_groups[0][0] has 101 characters; the limit is 100"),
        ):
            await read.refused(message, tag_groups=groups)
        for tool in PATHS:
            deep = await read.mcp(tool, tag_groups="[" * 200_000)
            assert (deep["error"], deep["message"]) == ("validation_error", not_groups)
            for params, message in (
                ([("tag_groups", "")], not_json),
                ([("tag_groups", '[["A"]')], not_json),
                ([("tag_groups", "null")], not_groups),
                ([("tag_groups", '[["A"]]')] * 2, "tag_groups must be given once"),
                (
                    [("tag_groups", json.dumps([["あ" * 100] * 50]))],
                    "tag_groups is over 16000 characters URL-encoded",
                ),
            ):
                r = await read.rest(tool, params)
                assert (r.status_code, r.json()["message"]) == (422, message)
        # Just under and at the limits it is an ordinary request.
        for groups in (
            [["A"]] * 9,
            [["A"]] * 10,
            [["A"] * 49],
            [["A"] * 25, ["A"] * 25],
            [["A", "x" * 99]],
            [["x" * 100]],
        ):
            assert await read.values(tag_groups=groups) == [1]


async def test_not_beside_the_flat_arguments(world: TurnWorld, surfaces: Surfaces) -> None:
    owner, ws, ctx = await _setup(world)
    await _observe(world, ctx, await world.memory(ctx, tags=["A", "B"]))

    async with surfaces.rest(owner, ws) as client:
        read = Reader(surfaces, client, owner, ws, ctx)
        for flat in ({"tags": ["A"]}, {"tags_match": "any"}, {"tags": ["A"], "tags_match": "all"}):
            await read.refused(CONFLICT, tag_groups=A_B, **flat)
        await read.refused(
            CONFLICT,
            rest={"tag_groups": json.dumps(A_B), "tags": ""},
            tag_groups=A_B,
            tags=[],
        )


async def test_a_client_that_sends_the_array_as_text_and_the_internal_key(
    world: TurnWorld, surfaces: Surfaces
) -> None:
    owner, ws, ctx = await _setup(world)
    await _observe(world, ctx, await world.memory(ctx, tags=["A", "B"]), {"value": 1})
    await _observe(world, ctx, await world.memory(ctx, tags=["A"]), {"value": 2})

    async with surfaces.rest(owner, ws) as client:
        read = Reader(surfaces, client, owner, ws, ctx)
        for tool in PATHS:
            # Every array argument of a tool is decoded from a JSON string.
            decoded = await read.mcp(tool, tag_groups=json.dumps(A_B))
            assert decoded["status"] == "success"
            assert decoded == await read.mcp(tool, tag_groups=A_B) != await read.mcp(tool)
            # The internal key of recall is no argument here.
            assert (await read.mcp(tool, _tag_groups=A_B))["error"] == "invalid_argument"


async def test_the_series_takes_no_tag_condition(world: TurnWorld, surfaces: Surfaces) -> None:
    owner, ws, ctx = await _setup(world)
    await _observe(world, ctx, None)
    args = {"metric": "weight", "tag_groups": A_B}
    refused = await surfaces.mcp("recall_series", owner, ws, ctx, **args)
    assert refused["error"] == "invalid_argument"
    # The REST route ignores it, like every parameter it does not declare (documented).
    params = _query({**args, "start": T0.isoformat(), "end": (T0 + timedelta(1)).isoformat()})
    async with surfaces.rest(owner, ws) as client:
        r = await client.get(f"/api/v1/contexts/{ctx}/measurements/series", params=params)
    assert (r.status_code, [b["count"] for b in r.json()["series"]]) == (200, [1])
