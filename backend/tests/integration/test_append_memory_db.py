"""``MemoryService.append_memory`` on Postgres (#3416).

* One transaction, with or without observations: memory, revision, observations
  and receipt are all there or none is, and a failed write gives its daily unit
  back.
* One write per ``(context, account, caller scope, key)``: a retry, also a
  concurrent one, returns the first write's ids and stores, charges and embeds
  nothing; another payload is refused. Two clients of one account, and
  ``remember``, do not meet under one key.
* A retry is authorized like a first request; it is answered before the capacity
  and plan checks and the quotas, which a first write has to pass.
* The receipt goes with its memory, its context and its person, whatever the scope.

Rows are committed through sessions of their own, as in
tests/integration/test_remember_observations_db.py.
"""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator, Iterator
from contextlib import asynccontextmanager
from typing import Any
from unittest.mock import AsyncMock, PropertyMock, patch
from uuid import UUID, uuid4

import pytest
import pytest_asyncio
import structlog
from sqlalchemy import delete, func, select, update
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from models.auth import (
    ENTITLEMENT_SOURCE_EXTERNAL_BILLING,
    Context,
    Workspace,
    WorkspaceMember,
)
from models.measurement import Measurement
from models.memory import Memory
from models.memory_write_receipt import MemoryWriteReceipt
from models.schemas import RememberRequest, RememberResponse
from services.measurement_service import MeasurementService
from services.memory_service import MemoryService
from services.quota_service import QuotaService
from tests.integration._turn_world import TurnWorld, backend_pid, wait_blocked
from tests.integration.test_account_erasure_integration import (  # noqa: F401
    patched_external_stores,
)
from tests.integration.test_combined_write_pins_db import _statements
from tests.integration.test_remember_observations_db import NOTHING, _charged, _setup, _stored
from utils.exceptions import (
    CapacityLockedError,
    FeatureNotAvailableError,
    IdempotencyKeyReusedError,
    NotFoundException,
    QuotaExceededError,
)

pytestmark = pytest.mark.asyncio(loop_scope="session")

SCOPE_A = "oc:" + "a" * 32
SCOPE_B = "oc:" + "b" * 32
OBS: list[dict[str, Any]] = [
    {"metric": "weight", "value": 70.5, "unit": "kg", "measured_at": "2026-03-10T08:00:00Z"},
    {"metric": "sets", "value": 5},
]


@pytest_asyncio.fixture(loop_scope="session")
async def world(async_engine) -> AsyncIterator[TurnWorld]:
    w = TurnWorld(async_sessionmaker(async_engine, class_=AsyncSession, expire_on_commit=False))
    try:
        yield w
    finally:
        await w.cleanup()


@pytest.fixture(autouse=True)
def embedded() -> Iterator[AsyncMock]:
    """The embedding pipeline, replaced; what it was started for."""
    with patch("services.memory_service.process_pending_embedding", new=AsyncMock()) as task:
        yield task


def _request(key: str = "k-1", **over: Any) -> RememberRequest:
    values: dict[str, Any] = {
        "summary": "Weigh-in and lifting on Tuesday morning.",
        "content": "c",
        "type": "note",
        "tags": ["training"],
        "idempotency_key": key,
    }
    values.update(over)
    return RememberRequest(**values)


async def _append(
    world: TurnWorld,
    user: str,
    ctx: UUID,
    request: RememberRequest,
    *,
    scope: str = SCOPE_A,
) -> RememberResponse:
    async with world.maker() as db:
        return await MemoryService(db).append_memory(
            request, user, caller_scope=scope, current_context_id=ctx
        )


def _rows(writes: int, observations: int = 0) -> dict[str, int]:
    return {
        "memories": writes,
        "revisions": writes,
        "observations": observations,
        "receipts": writes,
    }


# ------------------------------------------------------------- one transaction


@pytest.mark.parametrize("count", [0, 50])
async def test_a_memory_is_stored_with_its_observations(
    world: TurnWorld, async_engine: Any, embedded: AsyncMock, count: int
) -> None:
    owner, ws, ctx = await _setup(world)
    items = [{"metric": "m", "value": n} for n in range(count)] or None
    real = MeasurementService.add_observations
    with (
        _statements(async_engine) as statements,
        patch.object(
            MeasurementService, "add_observations", autospec=True, side_effect=real
        ) as add,
    ):
        response = await _append(world, owner, ctx, _request(observations=items))
    assert response.replayed is False and len(response.measurement_ids) == count
    assert add.await_count == (1 if count else 0)
    assert any("measurements" in statement for statement in statements) is bool(count)
    assert statements[-1] == "COMMIT"
    assert await _stored(world, ctx) == _rows(1, count)
    assert await _charged(world, ws) == 1
    async with world.maker() as db:
        rows = [await db.get(Measurement, mid) for mid in response.measurement_ids]
        receipt = (
            await db.scalars(select(MemoryWriteReceipt).where(MemoryWriteReceipt.context_id == ctx))
        ).one()
    assert [(row.memory_id, float(row.value)) for row in rows if row] == [
        (response.memory_id, float(n)) for n in range(count)
    ]
    assert (receipt.caller_scope, receipt.idempotency_key) == (SCOPE_A, "k-1")
    assert receipt.memory_id == response.memory_id
    assert list(receipt.measurement_ids) == response.measurement_ids
    await asyncio.sleep(0)
    embedded.assert_awaited_once_with(response.memory_id)


@pytest.mark.parametrize(
    ("broken", "items"),
    [
        ("observations", OBS),
        ("receipt", OBS),
        ("receipt", None),
        ("commit", OBS),
        ("commit", None),
    ],
)
async def test_a_failure_after_the_claim_leaves_nothing_and_frees_the_key(
    world: TurnWorld, embedded: AsyncMock, broken: str, items: list[dict[str, Any]] | None
) -> None:
    owner, ws, ctx = await _setup(world)
    boom = AsyncMock(side_effect=RuntimeError("boom"))
    if broken == "observations":
        fault: Any = patch.object(MeasurementService, "add_observations", boom)
    elif broken == "receipt":

        def _no_update(entity: Any) -> Any:
            assert entity is MemoryWriteReceipt
            raise RuntimeError("boom")

        fault = patch("services.memory_service.update", _no_update)
    else:
        fault = patch.object(MemoryService, "_commit_shielded", boom)
    with fault, pytest.raises(RuntimeError, match="boom"):
        await _append(world, owner, ctx, _request(observations=items))
    assert await _stored(world, ctx) == NOTHING
    assert await _charged(world, ws) == 0
    embedded.assert_not_awaited()
    assert not (await _append(world, owner, ctx, _request(observations=items))).replayed
    assert await _stored(world, ctx) == _rows(1, len(items or []))
    assert await _charged(world, ws) == 1


async def test_the_tags_are_normalized_and_no_duplicate_is_suggested(world: TurnWorld) -> None:
    owner, _ws, ctx = await _setup(world)
    await world.memory(ctx, tags=["training"])
    with patch.object(MemoryService, "_find_duplicate_candidate", AsyncMock()) as check:
        response = await _append(world, owner, ctx, _request(tags=["Training"]))
    check.assert_not_awaited()
    async with world.maker() as db:
        memory = await db.get(Memory, response.memory_id)
    assert memory is not None
    assert memory.tags == ["training"]
    assert memory.supersede_candidate is not None  # the mark that no suggestion is made later
    assert memory.supersede_candidate["dismissed"]["memory_id"] == "*"


# ----------------------------------------------------------------------- retry


@pytest.mark.parametrize("items", [None, OBS], ids=["none", "two"])
async def test_an_identical_retry_returns_the_same_ids(
    world: TurnWorld, embedded: AsyncMock, items: list[dict[str, Any]] | None
) -> None:
    owner, ws, ctx = await _setup(world)
    first = await _append(world, owner, ctx, _request(observations=items))
    await asyncio.sleep(0)
    embedded.reset_mock()

    async def _again() -> None:
        again = await _append(world, owner, ctx, _request(observations=items))
        assert again.replayed
        assert again.memory_id == first.memory_id
        assert again.measurement_ids == first.measurement_ids

    await _again()
    with patch.object(
        QuotaService, "_reserve_daily", AsyncMock(side_effect=QuotaExceededError("full"))
    ):
        await _again()
    await world.execute(
        update(Memory).where(Memory.id == first.memory_id).values(deleted_at=func.now())
    )
    await _again()  # in the trash, and still the write of this key
    await asyncio.sleep(0)
    embedded.assert_not_awaited()
    assert await _stored(world, ctx) == _rows(1, len(items or []))
    assert await _charged(world, ws) == 1


async def test_another_payload_under_the_key_writes_nothing(world: TurnWorld) -> None:
    owner, ws, ctx = await _setup(world)
    await _append(world, owner, ctx, _request(observations=OBS))
    for changed in (
        {"content": "other"},
        {"tags": ["other"]},
        {"observed_at": "2026-03-10"},
        {"observations": OBS[:1]},
        {"observations": None},
    ):
        with pytest.raises(IdempotencyKeyReusedError) as exc:
            await _append(world, owner, ctx, _request(**{"observations": OBS, **changed}))
        assert exc.value.status_code == 409
        assert exc.value.details["reason"] == "idempotency_key_reused"
    assert await _stored(world, ctx) == _rows(1, 2)
    assert await _charged(world, ws) == 1


@pytest.mark.parametrize("first_fails", [False, True])
async def test_of_two_parallel_calls_one_writes(world: TurnWorld, first_fails: bool) -> None:
    owner, ws, ctx = await _setup(world)
    held, release = asyncio.Event(), asyncio.Event()
    real = MemoryService._commit_shielded
    calls = 0

    async def _hold(self: MemoryService) -> bool:
        nonlocal calls
        calls += 1
        if calls == 1:
            held.set()
            await release.wait()
            if first_fails:
                raise RuntimeError("the connection went away")
        return await real(self)

    with patch.object(MemoryService, "_commit_shielded", _hold):
        winner = asyncio.create_task(_append(world, owner, ctx, _request()))
        await asyncio.wait_for(held.wait(), 10)
        async with world.maker() as db:
            pid = await backend_pid(db)
            loser = asyncio.create_task(
                MemoryService(db).append_memory(
                    _request(), owner, caller_scope=SCOPE_A, current_context_id=ctx
                )
            )
            await wait_blocked(world.maker, pid)
            release.set()
            first, second = await asyncio.gather(winner, loser, return_exceptions=True)
    assert isinstance(second, RememberResponse)
    if first_fails:
        assert isinstance(first, RuntimeError)
        assert not second.replayed
    else:
        assert isinstance(first, RememberResponse)
        assert (first.replayed, second.replayed) == (False, True)
        assert second.memory_id == first.memory_id
    assert await _stored(world, ctx) == _rows(1)
    assert await _charged(world, ws) == 1


# ------------------------------------------------------- whose key it is


@pytest.mark.parametrize("content", ["c", "d"], ids=["same", "other"])
async def test_two_scopes_do_not_meet_under_one_key(world: TurnWorld, content: str) -> None:
    owner, ws, ctx = await _setup(world)
    a = await _append(world, owner, ctx, _request(observations=OBS), scope=SCOPE_A)
    b = await _append(world, owner, ctx, _request(observations=OBS, content=content), scope=SCOPE_B)
    assert not a.replayed and not b.replayed and a.memory_id != b.memory_id
    again_a = await _append(world, owner, ctx, _request(observations=OBS), scope=SCOPE_A)
    again_b = await _append(
        world, owner, ctx, _request(observations=OBS, content=content), scope=SCOPE_B
    )
    for first, again in ((a, again_a), (b, again_b)):
        assert again.replayed
        assert again.memory_id == first.memory_id
        assert again.measurement_ids == first.measurement_ids
    assert await _stored(world, ctx) == _rows(2, 4)
    assert await _charged(world, ws) == 2


async def test_a_remember_and_an_append_do_not_meet_under_one_key(world: TurnWorld) -> None:
    owner, _ws, ctx = await _setup(world)

    async def _remember() -> RememberResponse:
        async with world.maker() as db:
            return await MemoryService(db).remember(
                _request(observations=OBS), owner, current_context_id=ctx
            )

    remembered = await _remember()
    appended = await _append(world, owner, ctx, _request(observations=OBS))
    assert not remembered.replayed and not appended.replayed
    assert remembered.memory_id != appended.memory_id
    again = await _remember()
    assert again.replayed and again.memory_id == remembered.memory_id
    again = await _append(world, owner, ctx, _request(observations=OBS))
    assert again.replayed and again.memory_id == appended.memory_id
    assert await _stored(world, ctx) == _rows(2, 4)


async def _with_member(world: TurnWorld, ws: UUID, ctx: UUID) -> str:
    member = await world.user("obs-m")
    await world.member(ws, member)
    await world.execute(
        update(WorkspaceMember)
        .where(WorkspaceMember.user_id == member)
        .values(allowed_context_ids=[ctx])
    )
    return member


async def test_the_key_belongs_to_the_account_and_the_context_too(world: TurnWorld) -> None:
    owner, ws, ctx = await _setup(world, is_private=False)
    other_ctx = await world.context(ws, owner)
    member = await _with_member(world, ws, ctx)
    results = [
        await _append(world, owner, ctx, _request()),
        await _append(world, owner, other_ctx, _request()),
        await _append(world, member, ctx, _request()),
    ]
    assert not any(result.replayed for result in results)
    assert len({result.memory_id for result in results}) == 3


# -------------------------------------------------------- access and capacity


async def test_a_retry_without_access_is_refused(world: TurnWorld, async_engine: Any) -> None:
    owner, ws, ctx = await _setup(world, is_private=False)
    member = await _with_member(world, ws, ctx)
    await _append(world, member, ctx, _request())
    await world.execute(delete(WorkspaceMember).where(WorkspaceMember.user_id == member))
    with (
        _statements(async_engine) as statements,
        pytest.raises((NotFoundException, ValueError)),
    ):
        await _append(world, member, ctx, _request())
    assert statements
    assert not any("memory_write_receipts" in statement for statement in statements)
    assert await _stored(world, ctx) == _rows(1)


@asynccontextmanager
async def over_capacity(world: TurnWorld, ws: UUID) -> AsyncIterator[None]:
    """``ws`` is back on the free plan and one stored memory is over its limit."""
    await _back_to_free(world, ws)
    with patch.object(Workspace, "effective_memory_limit", PropertyMock(return_value=0)):
        yield


async def _back_to_free(world: TurnWorld, ws: UUID) -> None:
    await world.execute(
        update(Workspace)
        .where(Workspace.id == ws)
        .values(plan_name="free", entitlement_source=ENTITLEMENT_SOURCE_EXTERNAL_BILLING)
    )


@pytest.mark.parametrize("items", [None, OBS], ids=["none", "two"])
async def test_over_capacity_a_retry_gets_the_stored_result(
    world: TurnWorld, async_engine: Any, embedded: AsyncMock, items: list[dict[str, Any]] | None
) -> None:
    owner, ws, ctx = await _setup(world)
    first = await _append(world, owner, ctx, _request(observations=items))
    await asyncio.sleep(0)
    embedded.reset_mock()
    async with over_capacity(world, ws):
        with _statements(async_engine) as statements:
            again = await _append(world, owner, ctx, _request(observations=items))
        with pytest.raises(IdempotencyKeyReusedError):
            await _append(world, owner, ctx, _request(observations=items, content="other"))
        for new in ({"key": "k-2"}, {"scope": SCOPE_B}):
            with pytest.raises(CapacityLockedError):
                await _append(
                    world,
                    owner,
                    ctx,
                    _request(new.get("key", "k-1"), observations=items),
                    scope=new.get("scope", SCOPE_A),
                )
    assert again.replayed
    assert again.memory_id == first.memory_id
    assert again.measurement_ids == first.measurement_ids
    assert statements[-1] == "ROLLBACK"
    await asyncio.sleep(0)
    embedded.assert_not_awaited()
    assert await _stored(world, ctx) == _rows(1, len(items or []))
    assert await _charged(world, ws) == 1


async def test_without_a_context_slot_a_retry_gets_the_stored_result(world: TurnWorld) -> None:
    owner, ws, _older = await _setup(world)
    ctx = await world.context(ws, owner)
    first = await _append(world, owner, ctx, _request())
    await _back_to_free(world, ws)  # one context; the older one keeps the slot
    again = await _append(world, owner, ctx, _request())
    assert again.replayed and again.memory_id == first.memory_id
    with pytest.raises(IdempotencyKeyReusedError):
        await _append(world, owner, ctx, _request(content="other"))
    with pytest.raises(FeatureNotAvailableError):
        await _append(world, owner, ctx, _request("k-2"))
    assert await _stored(world, ctx) == _rows(1)
    assert await _charged(world, ws) == 1


async def test_a_key_refused_over_capacity_is_free_afterwards(world: TurnWorld) -> None:
    owner, ws, ctx = await _setup(world)
    await world.memory(ctx)
    async with over_capacity(world, ws):
        with pytest.raises(CapacityLockedError):
            await _append(world, owner, ctx, _request())
    assert (await _stored(world, ctx))["receipts"] == 0
    assert not (await _append(world, owner, ctx, _request(content="other"))).replayed


async def test_over_capacity_a_retry_of_remember_is_refused(
    world: TurnWorld, async_engine: Any
) -> None:
    owner, ws, ctx = await _setup(world)

    async def _remember() -> RememberResponse:
        async with world.maker() as db:
            return await MemoryService(db).remember(
                _request(observations=OBS), owner, current_context_id=ctx
            )

    await _remember()
    async with over_capacity(world, ws):
        with _statements(async_engine) as statements, pytest.raises(CapacityLockedError):
            await _remember()
    assert statements
    assert not any("memory_write_receipts" in statement for statement in statements)


# ------------------------------------------------- what takes the receipt away


async def test_the_receipts_go_with_the_memory_and_the_context(world: TurnWorld) -> None:
    owner, _ws, ctx = await _setup(world)
    first = await _append(world, owner, ctx, _request(), scope=SCOPE_A)
    await _append(world, owner, ctx, _request(), scope=SCOPE_B)
    await world.execute(delete(Memory).where(Memory.id == first.memory_id))
    assert await _stored(world, ctx) == _rows(1)
    assert not (await _append(world, owner, ctx, _request(), scope=SCOPE_A)).replayed
    await world.execute(delete(Context).where(Context.id == ctx))
    assert await _stored(world, ctx) == NOTHING


async def _seed_receipts(world: TurnWorld, theirs: str, other: str) -> UUID:
    """Two scopes of one person and one of another, where no memory cascade reaches."""
    ctx = uuid4()
    async with world.maker() as db:
        db.add_all(
            MemoryWriteReceipt(
                context_id=ctx,
                user_id=user,
                caller_scope=scope,
                idempotency_key="k",
                request_hash="h",
            )
            for user, scope in ((theirs, SCOPE_A), (theirs, SCOPE_B), (other, SCOPE_A))
        )
        await db.commit()
    return ctx


async def _left(world: TurnWorld, ctx: UUID) -> list[str]:
    async with world.maker() as db:
        rows = await db.scalars(
            select(MemoryWriteReceipt.user_id).where(MemoryWriteReceipt.context_id == ctx)
        )
        return list(rows.all())


async def test_user_deletion_removes_the_receipts_of_every_scope(world: TurnWorld) -> None:
    from services.user_deletion_service import delete_user_rows

    target, other = await world.user("obs"), await world.user("obs")
    ctx = await _seed_receipts(world, target, other)
    try:
        async with world.maker() as db:
            await delete_user_rows(db, target)
            await db.commit()
        assert await _left(world, ctx) == [other]
    finally:
        await world.execute(delete(MemoryWriteReceipt).where(MemoryWriteReceipt.context_id == ctx))


@pytest.mark.usefixtures("patched_external_stores")
async def test_account_erasure_removes_the_receipts_of_every_scope(world: TurnWorld) -> None:
    from models.erasure import REASON_USER_REQUEST_VIA_SUPPORT
    from services.account_erasure_service import AccountErasureService

    target, other = await world.user("obs"), await world.user("obs")
    admin = await world.user("obs")
    await world.workspace(target)
    ctx = await _seed_receipts(world, target, other)
    try:
        async with world.maker() as db:
            request = await AccountErasureService(db).admin_force_erase(
                target_user_id=target,
                initiator_user_id=admin,
                reason_code=REASON_USER_REQUEST_VIA_SUPPORT,
            )
            assert request.status == "complete"
        assert await _left(world, ctx) == [other]
    finally:
        await world.execute(delete(MemoryWriteReceipt).where(MemoryWriteReceipt.context_id == ctx))


# ------------------------------------------------------------------- the log


async def test_no_log_line_holds_the_caller_scope(
    world: TurnWorld, caplog: pytest.LogCaptureFixture
) -> None:
    owner, _ws, ctx = await _setup(world)
    boom = AsyncMock(side_effect=RuntimeError("boom"))
    with caplog.at_level("INFO"), structlog.testing.capture_logs() as logs:
        with (
            patch.object(MemoryService, "_commit_shielded", boom),
            pytest.raises(RuntimeError, match="boom"),
        ):
            await _append(world, owner, ctx, _request())
        await _append(world, owner, ctx, _request())
        await _append(world, owner, ctx, _request())
        with pytest.raises(IdempotencyKeyReusedError):
            await _append(world, owner, ctx, _request(content="d"))
    assert "remember_replayed" in {entry["event"] for entry in logs}
    assert SCOPE_A not in repr(logs)
    assert SCOPE_A not in caplog.text
