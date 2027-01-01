"""Plan limits of a workspace of a host profile, on PostgreSQL (#3394).

At a memory limit (total or per day) or the context limit of its plan only
the addition is refused, field by field as on a standard workspace of the same
plan; reading keeps working. The over-capacity lock is tied to the entitlement
source, which stays ``admin_grant`` here, and an addition counts on the
workspace the row lands in. The Redis day counter is an in-memory one. The
profile row is written directly; no code path creates one.
"""

from __future__ import annotations

import json
from collections.abc import AsyncIterator
from contextlib import ExitStack
from datetime import timedelta
from typing import Any
from unittest.mock import AsyncMock, patch
from uuid import UUID, uuid4

import pytest
import pytest_asyncio
from sqlalchemy import delete, func, select, update
from sqlalchemy.ext.asyncio import AsyncSession

from api.routes.memory import remember
from config.plan_tiers import get_plan_tier
from models.auth import Context, Workspace
from models.memory import Memory
from models.operation_history import OperationHistory
from models.schemas import RecallRequest, RememberRequest
from services import quota_service
from services.capacity_lock import capacity_lock_state
from services.capacity_purge import purge_expired_workspaces, stamp_capacity_locks
from services.memory_service import MemoryService
from services.quota_service import QuotaService
from services.workspace_side import request_side
from tests.integration._kind_checks import KindWorld, kind_world  # noqa: F401
from tests.integration._slot_world import SlotWorld
from tests.integration.test_3022_never_delivered_db import _client, _principal
from utils.datetime import utcnow
from utils.exceptions import QuotaExceededError

pytestmark = pytest.mark.asyncio(loop_scope="session")

PER_DAY = get_plan_tier("free").memories_per_day
KINDS = ("standard", "profile")


class DayCounter:
    """The Redis day counter, in memory (``get_cache`` / ``incrby_counter``)."""

    def __init__(self) -> None:
        self.values: dict[str, int] = {}

    @staticmethod
    def key(workspace_id: UUID) -> str:
        return f"quota:workspace:{workspace_id}:memories:{utcnow().date().isoformat()}"

    async def get_cache(self, key: str) -> str | None:
        value = self.values.get(key)
        return None if value is None else str(value)

    async def incrby_counter(self, key: str, amount: int, ttl: int | None = None) -> int:
        self.values[key] = self.values.get(key, 0) + amount
        return self.values[key]


@pytest.fixture(autouse=True)
def counter(monkeypatch) -> DayCounter:
    fake = DayCounter()
    monkeypatch.setattr(quota_service, "get_cache", fake.get_cache)
    monkeypatch.setattr(quota_service, "incrby_counter", fake.incrby_counter)
    # No embedding task behind an accepted write.
    monkeypatch.setattr("services.memory_service.process_pending_embedding", AsyncMock())
    return fake


@pytest.fixture
def at_the_limit(monkeypatch) -> None:
    """Every workspace's effective memory limit is 1: one live row refuses the next."""

    async def one(self, workspace_id):
        return {"memory_limit": 1}

    monkeypatch.setattr(quota_service.EffectiveQuotaService, "get_effective_quotas", one)


@pytest_asyncio.fixture(loop_scope="session")
async def world(kind_world: KindWorld, slot_world: SlotWorld) -> AsyncIterator[KindWorld]:  # noqa: F811
    """``kind_world``; the memories and their history are deleted before it."""
    yield kind_world
    async with kind_world.maker() as db:
        for model in (OperationHistory, Memory):
            await db.execute(delete(model).where(model.workspace_id.in_(slot_world.workspaces)))
        await db.commit()


def _of(world: KindWorld, kind: str) -> tuple[UUID, UUID]:
    """``(workspace id, context id)``."""
    return getattr(world, kind), getattr(world, f"{kind}_context")


async def _seed(world: KindWorld, wid: UUID, cid: UUID, count: int = 1) -> list[UUID]:
    ids = [uuid4() for _ in range(count)]
    async with world.maker() as db:
        db.add_all(
            Memory(
                id=memory_id,
                user_id=world.owner,
                workspace_id=wid,
                context_id=cid,
                summary="the stored memory",
                content="stored content",
                type="note",
                importance=0.5,
                confidence=1.0,
                client="pytest",
                source="manual",
                source_type="manual",
                embedding_status="success",
                created_at=utcnow(),
            )
            for memory_id in ids
        )
        await db.commit()
    return ids


async def _remember(world: KindWorld, cid: UUID, *, current: UUID):
    """REST remember into ``cid`` by the owner, whose current workspace is ``current``."""
    async with world.maker() as db:
        return await remember(
            RememberRequest(
                summary="one memory more",
                content="c",
                type="note",
                context={"context_id": str(cid)},
            ),
            {"user_id": world.owner, "current_workspace_id": current},
            MemoryService(db),
        )


async def _stored(world: KindWorld, wid: UUID) -> dict[str, Any]:
    async with world.maker() as db:
        return {
            "workspace": dict(
                (await db.execute(select(Workspace.__table__).where(Workspace.id == wid)))
                .mappings()
                .one()
            ),
            "memories": await db.scalar(
                select(func.count(Memory.id)).where(
                    Memory.workspace_id == wid, Memory.deleted_at.is_(None)
                )
            ),
            "contexts": await db.scalar(
                select(func.count(Context.id)).where(Context.workspace_id == wid)
            ),
        }


def _refusal(exc: QuotaExceededError) -> tuple[Any, ...]:
    return type(exc), exc.status_code, exc.error_code, exc.message, exc.details


async def _refused(world: KindWorld, kind: str) -> QuotaExceededError:
    """A REST addition is refused, and nothing changes."""
    wid, cid = _of(world, kind)
    before = await _stored(world, wid)
    with pytest.raises(QuotaExceededError) as raised:
        await _remember(world, cid, current=wid)
    assert await _stored(world, wid) == before
    row = before["workspace"]
    assert (row["plan_name"], row["entitlement_source"]) == ("free", "admin_grant")
    assert row["capacity_locked_since"] is None
    return raised.value


# --- the limits -----------------------------------------------------------------------


async def test_at_the_memory_limit_only_the_addition_is_refused(
    world: KindWorld, at_the_limit
) -> None:
    refusals = []
    for kind in KINDS:
        await _seed(world, *_of(world, kind))
        refusals.append(await _refused(world, kind))
    standard, profile = refusals
    assert _refusal(profile) == _refusal(standard)
    assert profile.error_code == "QUOTA-001"
    details = profile.details
    assert (details["quota_type"], details["current"], details["limit"]) == ("memories", 1, 1)
    assert details["current_plan"] == "free"


async def test_reading_works_at_the_memory_limit(
    world: KindWorld, at_the_limit, monkeypatch
) -> None:
    """The requests carry no side: the limit is asked here, not which host reaches
    the workspace (``test_default_side_workspace_db.py``)."""
    monkeypatch.setattr("api.main.request_side", lambda _profile: request_side(None))
    wid, cid = _of(world, "profile")
    (memory_id,) = await _seed(world, wid, cid)
    await _refused(world, "profile")
    async with world.maker() as db, _client(db, _principal(world.owner)) as client:
        listed = await client.get("/api/v1/memory/list", params={"context_id": str(cid)})
        read = await client.post("/api/v1/memory/reference", json={"memory_id": str(memory_id)})
    assert (listed.status_code, listed.json()["total"]) == (200, 1)
    assert [item["id"] for item in listed.json()["memories"]] == [str(memory_id)]
    assert (read.status_code, read.json()["content"]) == (200, "stored content")
    async with world.maker() as db:
        service = MemoryService(db)
        service.search_service.hybrid_search = AsyncMock(
            return_value=[{"id": str(memory_id), "score": 0.9}]
        )
        found = await service.recall(
            RecallRequest(query="stored", k=5),
            user_id=world.owner,
            current_context_id=cid,
            current_workspace_id=wid,
        )
    assert [result.memory_id for result in found.results] == [memory_id]


async def test_the_mcp_tool_names_the_same_memory_limit(world: KindWorld, at_the_limit) -> None:
    from mcp_server.tools.memory import handle_remember

    envelopes = []
    for kind in KINDS:
        wid, cid = _of(world, kind)
        await _seed(world, wid, cid)
        before = await _stored(world, wid)
        async with world.maker() as db:

            async def session(db: AsyncSession = db) -> AsyncIterator[AsyncSession]:
                yield db

            with (
                patch("db.base.get_db", new=session),
                patch("mcp_server.tools.memory._log_tool_usage", new=AsyncMock()),
            ):
                (block,) = await handle_remember(
                    {
                        "context_id": str(cid),
                        "summary": "one memory more",
                        "content": "c",
                        "type": "note",
                    },
                    world.owner,
                    wid,
                )
        envelopes.append(json.loads(block.text))
        assert await _stored(world, wid) == before
    standard, profile = envelopes
    assert profile == standard
    assert (profile["error"], profile["quota_type"]) == ("quota_exceeded", "memories")


async def test_at_the_daily_limit_the_addition_is_refused(
    world: KindWorld, counter: DayCounter
) -> None:
    refusals = []
    for kind in KINDS:
        wid = getattr(world, kind)
        counter.values[counter.key(wid)] = PER_DAY
        refusals.append(await _refused(world, kind))
        assert counter.values[counter.key(wid)] == PER_DAY
    standard, profile = refusals
    assert _refusal(profile) == _refusal(standard)
    assert profile.error_code == "QUOTA-001"
    assert (profile.details["quota_type"], profile.details["limit"]) == ("memories_per_day", 50)


async def test_at_the_context_limit_another_context_is_refused(world: KindWorld) -> None:
    refusals = []
    for kind in KINDS:
        wid = getattr(world, kind)
        before = await _stored(world, wid)
        async with world.maker() as db:
            with pytest.raises(QuotaExceededError) as raised:
                await QuotaService(db).check_context_creation_allowed(wid, raise_on_denied=True)
        assert await _stored(world, wid) == before
        assert before["contexts"] == 1
        refusals.append(raised.value)
    standard, profile = refusals
    assert _refusal(profile) == _refusal(standard)
    assert profile.message == (
        "Context limit reached. Your S plan allows 1 context(s) per workspace."
    )


# --- the over-capacity lock -----------------------------------------------------------


async def test_a_workspace_over_capacity_is_neither_locked_nor_purged(
    world: KindWorld, slot_world: SlotWorld
) -> None:
    """The control is a standard workspace whose plan comes from billing."""
    wid, cid = _of(world, "profile")
    control, control_cid = _of(world, "standard")
    await slot_world.set_plan(control, "free", "external_billing")
    for target in ((wid, cid), (control, control_cid)):
        await _seed(world, *target, count=3)
    before = await _stored(world, wid)
    now = utcnow().replace(microsecond=0)
    email = AsyncMock()

    async def stamps() -> dict[UUID, Any]:
        async with world.maker() as db:
            rows = await db.execute(
                select(Workspace.id, Workspace.capacity_locked_since).where(
                    Workspace.id.in_([wid, control])
                )
            )
            return {row.id: row.capacity_locked_since for row in rows}

    with ExitStack() as limits:
        limits.enter_context(
            patch.object(Workspace, "effective_memory_limit", property(lambda self: 2))
        )
        limits.enter_context(
            patch.object(Workspace, "effective_storage_limit_bytes", property(lambda self: 200))
        )
        async with world.maker() as db:
            assert await capacity_lock_state(db, await db.get(Workspace, wid)) is None
            assert await capacity_lock_state(db, await db.get(Workspace, control)) is not None
        async with world.maker() as db:
            await stamp_capacity_locks(db, now=now)
            await db.commit()
        assert await stamps() == {wid: None, control: now}
        async with world.maker() as db:
            await purge_expired_workspaces(db, now=now + timedelta(days=60), email=email)
        assert await _stored(world, wid) == before

        # Even a row that carries a stamp and both notices is not purged.
        async with world.maker() as db:
            await db.execute(
                update(Workspace)
                .where(Workspace.id == wid)
                .values(
                    capacity_locked_since=now - timedelta(days=60),
                    capacity_purge_first_notice_at=now - timedelta(days=60),
                    capacity_purge_final_notice_at=now - timedelta(days=30),
                )
            )
            await db.commit()
        async with world.maker() as db:
            await purge_expired_workspaces(db, now=now, email=email)
    after = await _stored(world, wid)
    assert (after["memories"], after["contexts"]) == (3, 1)
    assert after["workspace"]["capacity_locked_since"] is None
    # The sweep covers the whole table, so rows of other tests may send mail too.
    to_owner = f"{world.owner}@example.com"
    assert [c for c in email.mock_calls if c.kwargs.get("to_email") == to_owner] == []


# --- counted on the workspace the row lands in ----------------------------------------


async def _target(world: KindWorld, slot_world: SlotWorld, kind: str) -> tuple[UUID, UUID]:
    """The profile workspace, or a second standard one of the same owner."""
    if kind == "profile":
        return _of(world, kind)
    wid, cid = await slot_world.workspace(world.owner), uuid4()
    async with world.maker() as db:
        db.add(
            Context(
                id=cid,
                workspace_id=wid,
                name=f"kind-{cid.hex[:8]}",
                created_by=world.owner,
                is_private=True,
            )
        )
        await db.commit()
    return wid, cid


@pytest.mark.parametrize("kind", KINDS)
async def test_an_addition_counts_on_the_day_of_the_target_workspace(
    world: KindWorld, slot_world: SlotWorld, counter: DayCounter, kind: str
) -> None:
    wid, cid = await _target(world, slot_world, kind)
    await _remember(world, cid, current=world.standard)
    assert counter.values == {counter.key(wid): 1}
    assert (await _stored(world, wid))["memories"] == 1
    assert (await _stored(world, world.standard))["memories"] == 0


@pytest.mark.parametrize("kind", KINDS)
async def test_the_memory_limit_is_the_target_workspaces(
    world: KindWorld, slot_world: SlotWorld, at_the_limit, kind: str
) -> None:
    wid, cid = await _target(world, slot_world, kind)
    # The current workspace is at its limit, the target is empty: accepted.
    await _seed(world, world.standard, world.standard_context)
    await _remember(world, cid, current=world.standard)
    assert (await _stored(world, wid))["memories"] == 1
    # The target is at its limit, the current workspace is empty: refused.
    async with world.maker() as db:
        await db.execute(delete(Memory).where(Memory.workspace_id == world.standard))
        await db.commit()
    with pytest.raises(QuotaExceededError):
        await _remember(world, cid, current=world.standard)
    assert (await _stored(world, wid))["memories"] == 1
