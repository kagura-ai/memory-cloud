"""``merge_contexts`` carries the source's observations into the target (#3345).

* An attached observation goes under the copy of its memory, a standalone one
  stays standalone; every value column is kept, the row ids are new.
* What the merge leaves behind (a memory in the trash) keeps its observations.
* Without ``delete_source`` the source reads as before; a second merge copies
  the observations again, as it does the memories.
* Idempotency receipts are not carried.
"""

from __future__ import annotations

from collections.abc import AsyncIterator, Iterator
from datetime import datetime, timedelta
from decimal import Decimal
from typing import Any
from unittest.mock import AsyncMock, MagicMock, patch
from uuid import UUID, uuid4

import pytest
import pytest_asyncio
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from models.measurement import Measurement
from models.memory import Memory
from models.memory_write_receipt import MemoryWriteReceipt
from services.context_service import ContextService
from services.measurement_service import (
    MeasurementReadScope,
    MeasurementService,
    build_measurement_filter,
)
from tests.integration._surfaces import Surfaces
from tests.integration._turn_world import TurnWorld
from utils.datetime import utcnow
from utils.exceptions import ValidationError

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
        patch("db.qdrant.copy_context_points", AsyncMock(return_value=set())),
        patch("db.qdrant.delete_context_points_everywhere", AsyncMock(return_value={})),
    ):
        yield


async def _setup(world: TurnWorld) -> tuple[str, UUID, UUID, UUID]:
    """Owner, workspace, source and target."""
    owner = await world.user("mrg")
    ws = await world.workspace(owner)
    source = await world.context(ws, owner, is_private=False)
    return owner, ws, source, await world.context(ws, owner, is_private=False)


async def _observe(world: TurnWorld, ctx: UUID, memory: UUID | None, **row: Any) -> UUID:
    values: dict[str, Any] = {
        "id": uuid4(),
        "context_id": ctx,
        "memory_id": memory,
        "metric": "weight",
        "unit": "kg",
        "value": 1,
        "measured_at": T0,
        **row,
    }
    async with world.maker() as db:
        db.add(Measurement(**values))
        await db.commit()
    return values["id"]


async def _merge(world: TurnWorld, owner: str, source: UUID, target: UUID, **kw: Any) -> dict:
    async with world.maker() as db:
        return await ContextService(db).merge_contexts(owner, source, target, **kw)


async def _listed(world: TurnWorld, ctx: UUID, **filters: Any) -> list[tuple[float, str | None]]:
    """``(value, memory_id)`` of what the list shows, by value."""
    async with world.maker() as db:
        page = await MeasurementService(db).list_observations(
            ctx, build_measurement_filter(**filters), SHARED
        )
    return sorted((i["value"], i["memory_id"]) for i in page.items)


async def _rows(world: TurnWorld, ctx: UUID) -> list[Measurement]:
    async with world.maker() as db:
        stmt = select(Measurement).filter_by(context_id=ctx).order_by(Measurement.value)
        return list((await db.scalars(stmt)).all())


async def _memories(world: TurnWorld, ctx: UUID) -> dict[str, str]:
    """Summary to id of the context's live memories."""
    async with world.maker() as db:
        rows = await db.execute(
            select(Memory.summary, Memory.id).where(
                Memory.context_id == ctx, Memory.deleted_at.is_(None)
            )
        )
        return {summary: str(memory_id) for summary, memory_id in rows}


@pytest.mark.parametrize("delete_source", [False, True])
async def test_observations_reach_the_target(world: TurnWorld, delete_source: bool) -> None:
    owner, _ws, source, target = await _setup(world)
    # One copied with its vector, one queued for embedding: both keep theirs.
    ref = "msrc_" + "A" * 22
    run = await world.memory(
        source, summary="run", tags=["run"], source_ref=ref, embedding_status="success"
    )
    gym = await world.memory(source, summary="gym", tags=["gym"], embedding_status="failed")
    await _observe(world, source, run, value=1)
    await _observe(world, source, run, value=2, unit="lb")
    await _observe(world, source, gym, value=4)
    await _observe(world, source, None, value=8)
    await _observe(world, target, None, value=16)
    before = await _listed(world, source)

    result = await _merge(world, owner, source, target, delete_source=delete_source)
    assert (result["merged"], result["merged_observations"]) == (2, 4)

    copies = await _memories(world, target)
    assert set(copies) == {"run", "gym"}
    assert str(run) not in copies.values()
    assert await _listed(world, target) == [
        (1, copies["run"]),
        (2, copies["run"]),
        (4, copies["gym"]),
        (8, None),
        (16, None),
    ]
    assert [v for v, _ in await _listed(world, target, tags=["run"])] == [1, 2]
    assert [v for v, _ in await _listed(world, target, source_ref=ref)] == [1, 2]
    assert [v for v, _ in await _listed(world, target, source_ref="unknown")] == [4]
    async with world.maker() as db:
        series = await MeasurementService(db).recall_series(
            target, "weight", SHARED, agg="sum", start=T0, end=T0 + timedelta(days=1)
        )
    assert [b["value"] for b in series] == [31]

    # Copied, not moved. A deleted source keeps its rows for a restore.
    assert len(await _rows(world, source)) == 4
    after = await _listed(world, source)
    if delete_source:
        assert after == [(8, None)]  # its memories are in the trash with it
    else:
        assert after == before


async def test_every_value_column_is_kept(world: TurnWorld) -> None:
    owner, _ws, source, target = await _setup(world)
    memory = await world.memory(source)
    exact = Decimal("70.123456789012345678901234567890")
    recorded = T0 + timedelta(days=3)
    for parent in (memory, None):
        await _observe(
            world,
            source,
            parent,
            metric="体重",
            value=exact,
            unit=None,
            measured_at=T0 - timedelta(days=900),
            details={"device": "scale", "n": [1, None]},
            created_at=recorded,
        )
    await _merge(world, owner, source, target)
    originals, copies = await _rows(world, source), await _rows(world, target)
    assert len(copies) == 2
    kept = [
        c.name
        for c in Measurement.__table__.columns
        if c.name not in {"id", "context_id", "memory_id"}
    ]
    want = {name: getattr(originals[0], name) for name in kept}
    assert (want["value"], want["created_at"]) == (exact, recorded)
    assert all({name: getattr(row, name) for name in kept} == want for row in copies)
    assert not {row.id for row in copies} & {row.id for row in originals}


@pytest.mark.parametrize("delete_source", [False, True])
async def test_a_memory_in_the_trash_keeps_its_observations(
    world: TurnWorld, delete_source: bool
) -> None:
    """The merge copies no trashed memory, so its rows are not copied, nor
    turned into standalone ones."""
    owner, _ws, source, target = await _setup(world)
    trashed = await world.memory(source, deleted_at=utcnow())
    mine = await _observe(world, source, trashed, value=1)
    result = await _merge(world, owner, source, target, delete_source=delete_source)
    assert (result["merged"], result["merged_observations"]) == (0, 0)
    assert await _rows(world, target) == []
    assert [(r.id, r.memory_id) for r in await _rows(world, source)] == [(mine, trashed)]


async def test_a_source_of_standalone_observations_alone(world: TurnWorld) -> None:
    owner, _ws, source, target = await _setup(world)
    await _observe(world, source, None, value=8)
    result = await _merge(world, owner, source, target, delete_source=True)
    assert (result["merged"], result["merged_observations"]) == (0, 1)
    assert await _listed(world, target) == [(8, None)]


async def test_a_second_merge_copies_the_observations_again(world: TurnWorld) -> None:
    """As it does the memories: the merge knows no earlier copy."""
    owner, _ws, source, target = await _setup(world)
    await _observe(world, source, await world.memory(source), value=1)
    await _observe(world, source, None, value=8)
    for _ in range(2):
        assert (await _merge(world, owner, source, target))["merged_observations"] == 2
    rows = await _rows(world, target)
    assert [row.value for row in rows] == [1, 1, 8, 8]
    assert rows[0].memory_id != rows[1].memory_id


async def test_a_failed_merge_carries_nothing(world: TurnWorld) -> None:
    owner, _ws, source, target = await _setup(world)
    await _observe(world, source, await world.memory(source), value=1)
    await _observe(world, source, None, value=8)
    with (
        patch.object(ContextService, "delete_context", AsyncMock(side_effect=ValidationError("x"))),
        pytest.raises(ValidationError),
    ):
        await _merge(world, owner, source, target, delete_source=True)
    assert await _rows(world, target) == []
    assert await _memories(world, target) == {}


async def test_the_idempotency_key_stays_with_the_source(world: TurnWorld) -> None:
    """The same request sent to the target is a new write, not a replay."""
    owner, ws, source, target = await _setup(world)
    write = {
        "summary": "Weigh-in after the long run.",
        "content": "c",
        "type": "note",
        "observations": [{"metric": "weight", "value": 70.5, "unit": "kg"}],
        "idempotency_key": "weigh-in",
    }
    with Surfaces(world.maker).patched() as surfaces:
        await surfaces.mcp("remember", owner, ws, source, **write)
        merged = await _merge(world, owner, source, target)
        assert merged["merged_observations"] == 1
        async with world.maker() as db:
            receipts = select(MemoryWriteReceipt).filter_by(context_id=target)
            assert (await db.scalars(receipts)).all() == []
        again = await surfaces.mcp("remember", owner, ws, target, **write)
        assert again["status"] == "success"
        assert not again.get("replayed")
        listed = await surfaces.mcp("list_measurements", owner, ws, target)
    assert again["memory_id"] in {m["memory_id"] for m in listed["measurements"]}
    assert listed["count"] == 2
