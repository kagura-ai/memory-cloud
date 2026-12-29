"""Observations attached to a memory, on the lane's reads (#3345).

* ``list_metrics``, ``list_observations`` and ``recall_series`` read an attached
  observation only while the caller can read its memory now: trash, context
  delete, the private-owner rule and an agent binding hide the row and its
  count; a restore brings back what retention left.
* The tag filter reads the memory's current tags, before paging and
  aggregation; standalone observations never match it, units stay apart and a
  memory that matches several tags counts its rows once.
* A purge of the memory takes its observations; Sleep neither merges such a
  memory nor moves its observations.
* Standalone observations read as before.
"""

from __future__ import annotations

from collections.abc import AsyncIterator, Iterator
from datetime import datetime, timedelta
from typing import Any
from unittest.mock import AsyncMock, MagicMock, patch
from uuid import UUID, uuid4

import pytest
import pytest_asyncio
from sqlalchemy import delete, select, text, update
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from auth.agent_scope import AgentScope
from models.agent import Agent
from models.auth import Context
from models.measurement import Measurement
from models.memory import Memory
from models.schemas import ForgetRequest
from services.measurement_service import (
    _AGG_SQL,
    VALID_PERIODS,
    MeasurementReadScope,
    MeasurementService,
    build_measurement_filter,
)
from services.memory_service import MemoryService
from tests.integration._surfaces import Surfaces
from tests.integration._turn_world import TurnWorld
from utils.datetime import utcnow

pytestmark = pytest.mark.asyncio(loop_scope="session")

T0 = datetime(2026, 3, 10, 8, 0, 0)
SHARED = MeasurementReadScope(owner_user_id=None, binding=None)


@pytest_asyncio.fixture(loop_scope="session")
async def world(async_engine) -> AsyncIterator[TurnWorld]:
    w = TurnWorld(async_sessionmaker(async_engine, class_=AsyncSession, expire_on_commit=False))
    try:
        yield w
    finally:
        await w.cleanup()


@pytest.fixture(autouse=True)
def _no_vectors() -> Iterator[None]:
    with (
        patch("services.memory_service.spawn_embedding_task", MagicMock()),
        patch("db.qdrant.delete_points_from_qdrant", AsyncMock()),
        patch("db.qdrant.delete_chunk_points", AsyncMock()),
        patch("db.qdrant.delete_context_points", AsyncMock(), create=True),
        patch("db.qdrant.update_memory_payload_in_qdrant", AsyncMock()),
    ):
        yield


@pytest.fixture
def surfaces(world: TurnWorld) -> Iterator[Surfaces]:
    with Surfaces(world.maker).patched() as both:
        yield both


async def _setup(world: TurnWorld, **context: Any) -> tuple[str, UUID, UUID]:
    owner = await world.user("vis")
    ws = await world.workspace(owner)
    return owner, ws, await world.context(ws, owner, **{"is_private": False, **context})


async def _observe(
    world: TurnWorld, ctx: UUID, memory_id: UUID | None, *rows: dict[str, Any]
) -> list[UUID]:
    """Observations of ``memory_id`` (None: standalone); defaults: 1.0 kg at ``T0``."""
    made = [
        Measurement(
            **{
                "id": uuid4(),
                "context_id": ctx,
                "memory_id": memory_id,
                "metric": "weight",
                "unit": "kg",
                "value": 1.0,
                "measured_at": T0,
                **row,
            }
        )
        for row in rows or ({},)
    ]
    async with world.maker() as db:
        db.add_all(made)
        await db.commit()
    return [m.id for m in made]


async def _read(
    world: TurnWorld, ctx: UUID, access: MeasurementReadScope = SHARED, **filters: Any
) -> tuple[list[float], int, float]:
    """What each read of the lane shows: the values of the list, the summary's
    total count, and (without filters) the sum over the series."""
    flt = build_measurement_filter(**filters)
    async with world.maker() as db:
        service = MeasurementService(db)
        listed = await service.list_observations(ctx, flt, access)
        summary = await service.list_metrics(ctx, flt, access)
        series = await service.recall_series(
            ctx, "weight", access, agg="sum", start=T0, end=T0 + timedelta(days=30)
        )
    assert sum(m["count"] for m in summary.items) == len(listed.items)
    return (
        sorted(i["value"] for i in listed.items),
        sum(m["count"] for m in summary.items),
        sum(b["value"] for b in series),
    )


async def _left(world: TurnWorld, ctx: UUID) -> int:
    async with world.maker() as db:
        return len((await db.scalars(select(Measurement.id).filter_by(context_id=ctx))).all())


# ----------------------------------------------------------------- the filters


async def test_rows_name_their_memory(world: TurnWorld) -> None:
    _owner, _ws, ctx = await _setup(world)
    memory = await world.memory(ctx)
    (attached,) = await _observe(world, ctx, memory)
    (alone,) = await _observe(world, ctx, None)
    async with world.maker() as db:
        page = await MeasurementService(db).list_observations(
            ctx, build_measurement_filter(), SHARED
        )
    assert {i["id"]: i["memory_id"] for i in page.items} == {
        str(attached): str(memory),
        str(alone): None,
    }


async def test_any_and_all_match_the_current_tags(world: TurnWorld) -> None:
    _owner, _ws, ctx = await _setup(world)
    both = await world.memory(ctx, tags=["a", "b", "c"])
    one = await world.memory(ctx, tags=["a"])
    untagged = await world.memory(ctx, tags=[])
    no_tags = await world.memory(ctx)
    await world.execute(update(Memory).where(Memory.id == no_tags).values(tags=None))
    for memory, value in ((both, 1), (one, 2), (untagged, 4), (no_tags, 8), (None, 16)):
        await _observe(world, ctx, memory, {"value": value})

    async def _values(**filters: Any) -> list[float]:
        return (await _read(world, ctx, **filters))[0]

    assert await _values() == [1, 2, 4, 8, 16]
    assert await _values(tags=["a", "b"]) == [1, 2]  # `both` matches twice, counted once
    assert await _values(tags=["a", "b"], tags_match="all") == [1]
    assert await _values(tags=["A"]) == []  # exact spelling
    assert await _values(tags=["c", "zz"]) == [1]

    # Edited tags apply to the next read; nothing is copied onto the rows.
    await world.execute(update(Memory).where(Memory.id == one).values(tags=["b"]))
    await world.execute(update(Memory).where(Memory.id == both).values(tags=["z"]))
    assert await _values(tags=["a"]) == []
    assert await _values(tags=["b"]) == [2]


async def test_units_stay_apart_and_the_latest_value_follows_the_filter(world: TurnWorld) -> None:
    _owner, _ws, ctx = await _setup(world)
    mine = await world.memory(ctx, tags=["mine", "gym"])
    other = await world.memory(ctx, tags=["other"])
    later = T0 + timedelta(hours=1)
    await _observe(
        world,
        ctx,
        mine,
        {"value": 70},
        {"value": 71, "measured_at": later},
        {"value": 155, "unit": "lb"},
        {"value": 3, "unit": None},
    )
    await _observe(world, ctx, other, {"value": 99, "measured_at": later + timedelta(hours=1)})
    await _observe(world, ctx, None, {"value": 98, "measured_at": later + timedelta(hours=2)})
    async with world.maker() as db:
        page = await MeasurementService(db).list_metrics(
            ctx, build_measurement_filter(tags=["mine", "gym"]), SHARED
        )
    assert [(m["unit"], m["count"], m["latest_value"]) for m in page.items] == [
        (None, 1, 3.0),
        ("kg", 2, 71.0),
        ("lb", 1, 155.0),
    ]
    assert page.items[1]["latest_measured_at"] == later


@pytest.mark.parametrize("limit", [1, 2, 3])
async def test_paging_under_a_tag_filter_has_no_gap(world: TurnWorld, limit: int) -> None:
    """Rows the filter drops lie between the rows it keeps, at equal times."""
    _owner, _ws, ctx = await _setup(world)
    kept_memory = await world.memory(ctx, tags=["a", "b"])
    dropped = await world.memory(ctx, tags=["c"])
    kept = await _observe(world, ctx, kept_memory, *({"value": i} for i in range(5)))
    await _observe(world, ctx, dropped, *({"value": 50 + i} for i in range(5)))
    await _observe(world, ctx, None, *({"value": 90 + i} for i in range(5)))
    flt = build_measurement_filter(tags=["b", "a"])
    ids: list[str] = []
    cursor = None
    async with world.maker() as db:
        while True:
            page = await MeasurementService(db).list_observations(
                ctx, flt, SHARED, limit=limit, cursor=cursor
            )
            ids += [i["id"] for i in page.items]
            cursor = page.next_cursor
            if cursor is None:
                break
    assert ids == [str(i) for i in sorted(kept, reverse=True)]


async def test_a_cursor_belongs_to_its_tag_filter(world: TurnWorld) -> None:
    _owner, _ws, ctx = await _setup(world)
    memory = await world.memory(ctx, tags=["a", "b"])
    await _observe(world, ctx, memory, {}, {"unit": "lb"})
    async with world.maker() as db:
        service = MeasurementService(db)
        for read in (service.list_observations, service.list_metrics):
            page = await read(ctx, build_measurement_filter(tags=["a", "b"]), SHARED, limit=1)
            again = build_measurement_filter(tags=["b", "a", "b"], tags_match="any")
            assert (await read(ctx, again, SHARED, limit=1, cursor=page.next_cursor)).items
            for other in ({}, {"tags": ["a"]}, {"tags": ["a", "b"], "tags_match": "all"}):
                with pytest.raises(ValueError, match="cursor must be the next_cursor"):
                    await read(
                        ctx, build_measurement_filter(**other), SHARED, cursor=page.next_cursor
                    )


# ---------------------------------------------------------------- the lifecycle


@pytest.mark.parametrize("how", ["forget", "forget_bulk"])
async def test_the_trash_hides_and_a_restore_returns(world: TurnWorld, how: str) -> None:
    owner, _ws, ctx = await _setup(world)
    memory = await world.memory(ctx, tags=["a"])
    now = utcnow()
    await _observe(world, ctx, memory, {"value": 1}, {"value": 2, "measured_at": now})
    await _observe(world, ctx, None, {"value": 16})
    assert await _read(world, ctx) == ([1, 2, 16], 3, 17)

    async with world.maker() as db:
        if how == "forget":
            await MemoryService(db).forget(ForgetRequest(memory_id=memory), owner)
        else:
            await MemoryService(db).forget_bulk(owner, context_id=ctx, dry_run=False)
    assert await _read(world, ctx) == ([16], 1, 16)
    assert (await _read(world, ctx, tags=["a"]))[0] == []
    assert await _left(world, ctx) == 3  # hidden, not deleted

    # Retention runs by age whatever the memory's state is.
    from services.sleep.measurement_retention import MeasurementRetentionPhase

    async with world.maker() as db:
        await MeasurementRetentionPhase(db).execute(
            MagicMock(sleep_measurement_retention_days=30), owner, None, str(ctx), MagicMock()
        )
        await db.commit()
    async with world.maker() as db:
        await MemoryService(db).restore_forgotten(memory, owner)
    # The restore brings back what is left: the standalone row went by age too.
    assert (await _read(world, ctx))[0] == [2]
    assert (await _read(world, ctx, tags=["a"]))[0] == [2]


async def test_the_tombstone_sweep_takes_the_observations(world: TurnWorld) -> None:
    from tasks import neural_tasks

    _owner, _ws, ctx = await _setup(world)
    memory = await world.memory(ctx, deleted_at=utcnow() - timedelta(days=400))
    live = await world.memory(ctx)
    await _observe(world, ctx, memory, {"value": 1}, {"value": 2})
    await _observe(world, ctx, live, {"value": 4})
    await _observe(world, ctx, None, {"value": 16})

    async def _db() -> AsyncIterator[AsyncSession]:
        async with world.maker() as db:
            yield db

    with patch.object(neural_tasks, "get_db", _db):
        await neural_tasks.cleanup_deleted_memories_task()
    assert await _left(world, ctx) == 2
    assert (await _read(world, ctx))[0] == [4, 16]


async def test_a_context_delete_and_restore_round_trips(world: TurnWorld) -> None:
    from services.context_restore import restore_deleted_context
    from services.context_service import ContextService

    owner, _ws, ctx = await _setup(world)
    memory = await world.memory(ctx)
    await _observe(world, ctx, memory, {"value": 1})
    async with world.maker() as db:
        await ContextService(db).delete_context(owner, ctx)
    assert (await _read(world, ctx))[0] == []
    async with world.maker() as db:
        await restore_deleted_context(db, ctx, dry_run=False)
    assert (await _read(world, ctx))[0] == [1]


async def test_a_superseded_or_promoted_memory_stays_visible(world: TurnWorld) -> None:
    from repositories.neural_edge import NeuralEdgeRepository

    owner, ws, ctx = await _setup(world)
    old, new = await world.memory(ctx), await world.memory(ctx)
    await _observe(world, ctx, old, {"value": 1})
    async with world.maker() as db:
        await NeuralEdgeRepository(db).create_edge_if_absent(
            user_id=owner,
            src_id=new,
            dst_id=old,
            edge_type="supersedes",
            weight=1.0,
            confidence=1.0,
            workspace_id=str(ws),
            context_id=str(ctx),
            origin="declared",
        )
        await db.commit()
    await world.execute(update(Memory).where(Memory.id == old).values(scope="persistent"))
    assert (await _read(world, ctx))[0] == [1]


async def test_dedup_leaves_a_memory_with_observations_alone(world: TurnWorld) -> None:
    from services.sleep.dedup_merge import dedup_eligible

    owner, ws, ctx = await _setup(world)
    plain, with_rows = await world.memory(ctx), await world.memory(ctx)
    await _observe(world, ctx, with_rows)
    await _observe(world, ctx, None)
    async with world.maker() as db:
        eligible = (
            await db.scalars(select(Memory.id).where(dedup_eligible(owner, str(ws), str(ctx))))
        ).all()
    assert eligible == [plain]


async def test_an_external_id_replace_does_not_move_the_observations(world: TurnWorld) -> None:
    """The replaced memory is in the trash, the new one is another memory."""
    from models.schemas import UpdateMemoryRequest

    owner, ws, ctx = await _setup(world)

    async def _put(summary: str) -> UUID:
        async with world.maker() as db:
            result = await MemoryService(db).update_memory(
                UpdateMemoryRequest(external_id="doc-1", summary=summary, content="c", type="note"),
                owner,
                current_context_id=ctx,
                current_workspace_id=ws,
            )
        return UUID(str(result.memory_id))

    old = await _put("The first summary of the document.")
    await _observe(world, ctx, old, {"value": 1})
    assert await _put("A newer summary of the document.") != old
    assert (await _read(world, ctx))[0] == []
    async with world.maker() as db:
        assert (
            await db.scalars(select(Measurement.memory_id).filter_by(context_id=ctx))
        ).all() == [old]


# -------------------------------------------------------------------- the access


async def test_a_memory_of_another_context_never_shows_a_row(world: TurnWorld) -> None:
    owner, ws, ctx = await _setup(world)
    elsewhere = await world.memory(await world.context(ws, owner, is_private=False), tags=["a"])
    await _observe(world, ctx, elsewhere, {"value": 1})  # no write path makes such a row
    assert await _read(world, ctx) == ([], 0, 0)
    assert (await _read(world, ctx, tags=["a"]))[0] == []


async def test_in_a_private_context_only_the_owners_memories_count(world: TurnWorld) -> None:
    owner, _ws, ctx = await _setup(world, is_private=True)
    stranger = await world.user("vis-x")
    await _observe(world, ctx, await world.memory(ctx), {"value": 1})
    await _observe(world, ctx, await world.memory(ctx, user_id=stranger), {"value": 2})
    await _observe(world, ctx, None, {"value": 16})
    access = MeasurementReadScope(owner_user_id=owner, binding=None)
    assert await _read(world, ctx, access) == ([1, 16], 2, 17)


async def test_a_binding_that_hides_the_memory_hides_its_rows_and_counts(
    world: TurnWorld, surfaces: Surfaces
) -> None:
    from services.agent_binding_service import AgentBindingService

    owner, ws, ctx = await _setup(world)
    fact, secret = await world.memory(ctx, type="fact"), await world.memory(ctx, type="secret")
    await _observe(world, ctx, fact, {"value": 1})
    await _observe(world, ctx, secret, {"value": 2}, {"metric": "hidden", "value": 3})
    async with world.maker() as db:
        agent = Agent(workspace_id=ws, name=f"vis-{uuid4().hex[:8]}", owner_user_id=owner)
        db.add(agent)
        await db.flush()
        await AgentBindingService(db).create_binding(
            agent=agent,
            context_id=ctx,
            created_by=owner,
            can_read=True,
            write_policy="direct",
            is_default=True,
            allowed_memory_types=["fact"],
        )
        await db.commit()
    scope = AgentScope(agent_id=agent.id, enforcement_mode="enforce")
    window = {"start": T0.isoformat(), "end": (T0 + timedelta(days=1)).isoformat()}
    for bound, values, counts, buckets in (
        (None, [1, 2, 3], {"weight": 2, "hidden": 1}, 2),
        (scope, [1], {"weight": 1}, 1),
    ):
        listed = await surfaces.mcp("list_measurements", owner, ws, ctx, agent=bound)
        assert sorted(m["value"] for m in listed["measurements"]) == values
        summary = await surfaces.mcp("list_measurement_metrics", owner, ws, ctx, agent=bound)
        assert {m["metric"]: m["count"] for m in summary["metrics"]} == counts
        series = await surfaces.mcp(
            "recall_series", owner, ws, ctx, agent=bound, metric="weight", **window
        )
        assert [b["count"] for b in series["series"]] == [buckets]


# ------------------------------------------------------------- the two surfaces


async def test_tag_filters_agree_on_both_surfaces(world: TurnWorld, surfaces: Surfaces) -> None:
    owner, ws, ctx = await _setup(world)
    await _observe(world, ctx, await world.memory(ctx, tags=["a", "b"]), {"value": 1}, {"value": 2})
    await _observe(world, ctx, await world.memory(ctx, tags=["a"]), {"value": 4})
    await _observe(world, ctx, None, {"value": 16})
    tools = {"list_measurements": "", "list_measurement_metrics": "/metrics"}
    async with surfaces.rest(owner, ws) as client:
        for tool, path in tools.items():
            url = f"/api/v1/contexts/{ctx}/measurements{path}"
            for filters in (
                {},
                {"tags": ["a", "b"]},
                {"tags": ["a", "b"], "tags_match": "all"},
                {"tags": ["none"]},
            ):
                mcp = await surfaces.mcp(tool, owner, ws, ctx, **filters)
                r = await client.get(url, params=filters)
                assert mcp.pop("status") == "success"
                assert (r.status_code, r.json()) == (200, mcp)
            for bad, message in (
                ({"tags_match": "all"}, "tags_match needs a tags filter"),
                ({"tags": ["a"], "tags_match": "none"}, "tags_match must be 'any' or 'all'"),
                ({"tags": [""]}, "tags must be a non-empty list"),
                ({"tags": [f"t{i}" for i in range(51)]}, "the limit is 50"),
            ):
                refused = await surfaces.mcp(tool, owner, ws, ctx, **bad)
                r = await client.get(url, params=bad)
                assert refused["error"] == "validation_error"
                assert r.status_code == 422
                assert message in refused["message"] and message in r.text
            refused = await surfaces.mcp(tool, owner, ws, ctx, tags=[])
            assert refused["error"] == "validation_error"  # not expressible over REST


async def test_a_combined_write_is_found_by_its_tags(world: TurnWorld, surfaces: Surfaces) -> None:
    owner, ws, ctx = await _setup(world)
    written = await surfaces.mcp(
        "remember",
        owner,
        ws,
        ctx,
        summary="Weigh-in after the long run.",
        content="c",
        type="note",
        tags=["run"],
        observations=[{"metric": "weight", "value": "70.5", "unit": "kg"}],
        idempotency_key="k",
    )
    listed = await surfaces.mcp("list_measurements", owner, ws, ctx, tags=["run"])
    (row,) = listed["measurements"]
    assert [row["id"]] == written["measurement_ids"]
    assert row["memory_id"] == written["memory_id"]
    alone = await surfaces.mcp("record_measurement", owner, ws, ctx, metric="weight", value=71)
    assert set(alone) == {"status", "measurement_id", "metric", "measured_at", "value", "unit"}
    assert (await surfaces.mcp("list_measurements", owner, ws, ctx, tags=["run"]))["count"] == 1
    assert (await surfaces.mcp("list_measurements", owner, ws, ctx))["count"] == 2


# --------------------------------------------------------- standalone, as before


async def test_the_series_of_standalone_rows_is_what_the_old_statement_gave(
    world: TurnWorld,
) -> None:
    """Every period and aggregate against the text statement it replaced."""
    _owner, _ws, ctx = await _setup(world)
    await _observe(
        world,
        ctx,
        None,
        *(
            {
                "value": (i * 7919) % 101 / 8,
                "unit": "kg" if i % 3 else None,
                "measured_at": T0 + timedelta(hours=17 * i),
            }
            for i in range(60)
        ),
        {"metric": "other", "value": 1000},
    )
    start, end = T0 + timedelta(days=1), T0 + timedelta(days=38)
    async with world.maker() as db:
        for period in VALID_PERIODS:
            for agg, fragment in _AGG_SQL.items():
                old = (
                    await db.execute(
                        text(
                            f"SELECT date_trunc(:period, measured_at) AS bucket, ({fragment})::float8 AS value,"  # noqa: S608
                            " COUNT(*)::bigint AS n FROM measurements WHERE context_id = :c"
                            " AND metric = 'weight' AND measured_at >= :start AND measured_at < :end"
                            " GROUP BY bucket ORDER BY bucket ASC"
                        ),
                        {"period": period, "c": ctx, "start": start, "end": end},
                    )
                ).all()
                new = await MeasurementService(db).recall_series(
                    ctx, "weight", SHARED, period=period, agg=agg, start=start, end=end
                )
                assert [(b["bucket"], b["value"], b["count"]) for b in new] == [
                    tuple(row) for row in old
                ]
                assert len(new) >= 2


async def test_a_hard_context_delete_still_takes_every_row(world: TurnWorld) -> None:
    _owner, _ws, ctx = await _setup(world)
    await _observe(world, ctx, await world.memory(ctx))
    await _observe(world, ctx, None)
    await world.execute(delete(Context).where(Context.id == ctx))
    assert await _left(world, ctx) == 0
