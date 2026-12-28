"""``remember`` with observations on Postgres (#3345): the write.

* One transaction: memory, ``created`` revision, observations and receipt are
  all there or none is, and a refused or failed write gives its daily unit back.
* One write per key: a retry, also a concurrent one, returns the first write's
  ids and stores, charges and embeds nothing; another payload under the key is
  refused; the key is the caller's and the context's.
* A retry is authorized like a first request; it is answered before the
  duplicate check and the quotas.
* The receipt goes with its memory, its context and its person.
* MCP and REST answer the same write alike.

Rows are committed through sessions of their own, so two requests contend as
they do in a deployment; the day counters live in the private Redis.
"""

from __future__ import annotations

import asyncio
import json
from collections.abc import AsyncIterator, Iterator
from datetime import datetime, timedelta
from typing import Any
from unittest.mock import AsyncMock, patch
from uuid import UUID, uuid4

import pytest
import pytest_asyncio
from sqlalchemy import delete, event, func, select, text, update
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from models.auth import Context, WorkspaceMember
from models.measurement import Measurement
from models.memory import Memory, MemoryRevision, NeuralMemoryEdge
from models.memory_write_receipt import MemoryWriteReceipt
from models.schemas import RememberRequest, RememberResponse
from services.measurement_service import MeasurementService
from services.memory_service import DuplicateCandidateError, MemoryService
from services.quota_service import QuotaService
from tests.integration._surfaces import Surfaces
from tests.integration._turn_world import TurnWorld, backend_pid, wait_blocked
from utils.exceptions import (
    IdempotencyKeyReusedError,
    LockBusyError,
    NotFoundException,
    QuotaExceededError,
)

pytestmark = pytest.mark.asyncio(loop_scope="session")

OBS: list[dict[str, Any]] = [
    {"metric": "weight", "value": 70.5, "unit": "kg", "measured_at": "2026-03-10T08:00:00Z"},
    {"metric": "weight", "value": 155.4, "unit": "lb"},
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
def embedded() -> Any:
    """The embedding pipeline, replaced; what it was started for."""
    with patch("services.memory_service.process_pending_embedding", new=AsyncMock()) as task:
        yield task


async def _setup(world: TurnWorld, **context: Any) -> tuple[str, UUID, UUID]:
    owner = await world.user("obs")
    ws = await world.workspace(owner)
    return owner, ws, await world.context(ws, owner, **context)


def _request(key: str = "k-1", **over: Any) -> RememberRequest:
    values: dict[str, Any] = {
        "summary": "Weigh-in and lifting on Tuesday morning.",
        "content": "c",
        "type": "note",
        "tags": ["training"],
        "observations": OBS,
        "idempotency_key": key,
    }
    values.update(over)
    return RememberRequest(**values)


async def _remember(
    world: TurnWorld, user: str, ctx: UUID, request: RememberRequest, **kw: Any
) -> RememberResponse:
    async with world.maker() as db:
        return await MemoryService(db).remember(request, user, current_context_id=ctx, **kw)


async def _stored(world: TurnWorld, ctx: UUID) -> dict[str, int]:
    """How many rows of each kind the context holds."""
    async with world.maker() as db:
        return {
            name: int(
                await db.scalar(
                    select(func.count()).select_from(model).where(model.context_id == ctx)
                )
            )
            for name, model in (
                ("memories", Memory),
                ("revisions", MemoryRevision),
                ("observations", Measurement),
                ("receipts", MemoryWriteReceipt),
            )
        }


NOTHING = {"memories": 0, "revisions": 0, "observations": 0, "receipts": 0}
ONE = {"memories": 1, "revisions": 1, "observations": 3, "receipts": 1}


async def _charged(world: TurnWorld, ws: UUID) -> int:
    async with world.maker() as db:
        return await QuotaService(db).count_memories_created_today(ws)


# ------------------------------------------------------------- one transaction


async def test_a_memory_and_its_observations_are_stored_together(
    world: TurnWorld, embedded: AsyncMock
) -> None:
    owner, ws, ctx = await _setup(world)
    response = await _remember(world, owner, ctx, _request())
    assert not response.replayed and len(response.measurement_ids) == 3
    assert await _stored(world, ctx) == ONE
    assert await _charged(world, ws) == 1  # the observations cost nothing
    async with world.maker() as db:
        memory = await db.get(Memory, response.memory_id)
        rows = [await db.get(Measurement, mid) for mid in response.measurement_ids]
    assert memory is not None
    assert [(r.metric, float(r.value), r.unit, r.details) for r in rows if r] == [
        ("weight", 70.5, "kg", None),
        ("weight", 155.4, "lb", None),
        ("sets", 5.0, None, None),
    ]
    for row in rows:
        assert row is not None
        assert (row.memory_id, row.context_id) == (memory.id, ctx)
    # Without a time an observation is made when the memory is; the second
    # such one a microsecond later, so the two read back in the order sent.
    assert [r.measured_at for r in rows if r] == [
        datetime(2026, 3, 10, 8),
        memory.created_at,
        memory.created_at + timedelta(microseconds=1),
    ]
    await asyncio.sleep(0)
    embedded.assert_awaited_once_with(response.memory_id)


@pytest.mark.parametrize("broken", ["observations", "receipt", "commit"])
async def test_a_failure_leaves_nothing_and_gives_the_day_unit_back(
    world: TurnWorld, broken: str, embedded: AsyncMock
) -> None:
    owner, ws, ctx = await _setup(world)
    boom = AsyncMock(side_effect=RuntimeError("boom"))
    if broken == "observations":
        fault: Any = patch.object(MeasurementService, "add_observations", boom)
    elif broken == "receipt":  # an update the database refuses, after both inserts
        fault = patch.object(MeasurementService, "add_observations", AsyncMock(return_value=["x"]))
    else:
        fault = patch.object(MemoryService, "_commit_shielded", boom)
    with fault, pytest.raises(Exception):  # noqa: B017, PT011 - whichever layer raises
        await _remember(world, owner, ctx, _request())
    assert await _stored(world, ctx) == NOTHING
    assert await _charged(world, ws) == 0
    embedded.assert_not_awaited()
    # The key is free: the same request is a first write now.
    assert not (await _remember(world, owner, ctx, _request())).replayed
    assert await _stored(world, ctx) == ONE
    assert await _charged(world, ws) == 1


async def test_nothing_between_the_claim_and_the_commit_commits(world: TurnWorld) -> None:
    """A receipt committed on its own has no memory and would block its key."""
    owner, _ws, ctx = await _setup(world)
    commits: list[bool] = []
    async with world.maker() as db:
        event.listen(db.sync_session, "before_commit", lambda _s: commits.append(True))
        service = MemoryService(db)
        real = service._commit_shielded

        async def _last() -> bool:
            assert commits == []
            return await real()

        with (
            patch.object(service, "_commit_shielded", _last),
            patch.object(service, "_find_duplicate_candidate", AsyncMock(return_value=None)),
        ):
            await service.remember(
                _request(details={"observed_at": "2026-03-10"}),
                owner,
                current_context_id=ctx,
                tags_normalize=True,
                dedupe="check",
            )
    assert commits
    async with world.maker() as db:
        assert (await db.scalars(select(MemoryWriteReceipt.memory_id))).all().count(None) == 0


async def test_a_receipt_without_a_memory_is_an_error_not_a_replay(world: TurnWorld) -> None:
    owner, _ws, ctx = await _setup(world)
    await _remember(world, owner, ctx, _request())
    await world.execute(
        update(MemoryWriteReceipt)
        .where(MemoryWriteReceipt.context_id == ctx)
        .values(memory_id=None)
    )
    with pytest.raises(RuntimeError, match="without a memory"):
        await _remember(world, owner, ctx, _request())
    await world.execute(delete(MemoryWriteReceipt).where(MemoryWriteReceipt.context_id == ctx))


async def test_a_cancellation_after_the_commit_is_answered_by_the_retry(
    world: TurnWorld, embedded: AsyncMock
) -> None:
    owner, ws, ctx = await _setup(world)
    real = MemoryService._commit_shielded

    async def _cut(self: MemoryService) -> bool:
        await real(self)
        return True  # a cancellation arrived while the commit ran

    with patch.object(MemoryService, "_commit_shielded", _cut):
        with pytest.raises(asyncio.CancelledError):
            await _remember(world, owner, ctx, _request())
    await asyncio.sleep(0)
    assert embedded.await_count == 1  # stored, so it must become searchable
    retry = await _remember(world, owner, ctx, _request())
    assert retry.replayed and len(retry.measurement_ids) == 3
    assert await _stored(world, ctx) == ONE
    assert await _charged(world, ws) == 1


async def test_a_failure_after_the_commit_still_answers_the_ids(world: TurnWorld) -> None:
    owner, ws, ctx = await _setup(world)
    with patch.object(MemoryService, "_finish_remember", AsyncMock(side_effect=OSError("lint"))):
        response = await _remember(world, owner, ctx, _request())
    assert len(response.measurement_ids) == 3 and not response.replayed
    assert await _stored(world, ctx) == ONE and await _charged(world, ws) == 1


# ----------------------------------------------------------------------- retry


async def test_an_identical_retry_returns_the_same_ids(
    world: TurnWorld, embedded: AsyncMock
) -> None:
    owner, ws, ctx = await _setup(world)
    first = await _remember(world, owner, ctx, _request())
    await asyncio.sleep(0)
    embedded.reset_mock()
    for _ in range(2):
        again = await _remember(world, owner, ctx, _request())
        assert again.replayed
        assert again.memory_id == first.memory_id
        assert again.measurement_ids == first.measurement_ids
        assert again.persistence == first.persistence
    await asyncio.sleep(0)
    embedded.assert_not_awaited()
    assert await _stored(world, ctx) == ONE
    assert await _charged(world, ws) == 1


async def test_a_concurrent_retry_waits_and_returns_the_same_ids(world: TurnWorld) -> None:
    owner, ws, ctx = await _setup(world)
    real = MemoryService._commit_shielded
    held, release = asyncio.Event(), asyncio.Event()

    async def _hold(self: MemoryService) -> bool:
        held.set()
        await release.wait()
        return await real(self)

    with patch.object(MemoryService, "_commit_shielded", _hold):
        winner = asyncio.create_task(_remember(world, owner, ctx, _request()))
        await held.wait()
        async with world.maker() as db:
            pid = await backend_pid(db)
            loser = asyncio.create_task(
                MemoryService(db).remember(_request(), owner, current_context_id=ctx)
            )
            await wait_blocked(world.maker, pid)
            release.set()
            first, second = await asyncio.gather(winner, loser)
    assert (first.replayed, second.replayed) == (False, True)
    assert second.memory_id == first.memory_id
    assert second.measurement_ids == first.measurement_ids
    assert await _stored(world, ctx) == ONE
    assert await _charged(world, ws) == 1


async def test_a_blocked_retry_takes_over_when_the_first_write_fails(world: TurnWorld) -> None:
    owner, ws, ctx = await _setup(world)
    held, release = asyncio.Event(), asyncio.Event()
    real = MemoryService._commit_shielded
    calls = 0

    async def _first_fails(self: MemoryService) -> bool:
        nonlocal calls
        calls += 1
        if calls > 1:
            return await real(self)
        held.set()
        await release.wait()
        raise RuntimeError("the connection went away")

    with patch.object(MemoryService, "_commit_shielded", _first_fails):
        winner = asyncio.create_task(_remember(world, owner, ctx, _request()))
        await held.wait()
        async with world.maker() as db:
            pid = await backend_pid(db)
            loser = asyncio.create_task(
                MemoryService(db).remember(_request(), owner, current_context_id=ctx)
            )
            await wait_blocked(world.maker, pid)
            release.set()
            failed, response = await asyncio.gather(winner, loser, return_exceptions=True)
    assert isinstance(failed, RuntimeError)
    assert isinstance(response, RememberResponse) and not response.replayed
    assert await _stored(world, ctx) == ONE
    assert await _charged(world, ws) == 1


async def test_another_payload_under_the_key_writes_nothing(world: TurnWorld) -> None:
    owner, ws, ctx = await _setup(world)
    await _remember(world, owner, ctx, _request())
    for changed in (_request(content="other"), _request(observations=OBS[:2])):
        with pytest.raises(IdempotencyKeyReusedError) as exc:
            await _remember(world, owner, ctx, changed)
        assert exc.value.status_code == 409
        assert exc.value.details["reason"] == "idempotency_key_reused"
    assert await _stored(world, ctx) == ONE
    assert await _charged(world, ws) == 1


async def test_the_key_belongs_to_the_caller_and_the_context(world: TurnWorld) -> None:
    owner, ws, ctx = await _setup(world, is_private=False)
    other_ctx = await world.context(ws, owner)
    member = await world.user("obs-m")
    await world.member(ws, member)
    await world.execute(
        update(WorkspaceMember)
        .where(WorkspaceMember.user_id == member)
        .values(allowed_context_ids=[ctx])
    )
    results = [
        await _remember(world, owner, ctx, _request()),
        await _remember(world, owner, other_ctx, _request()),
        await _remember(world, member, ctx, _request(content="theirs")),
        await _remember(world, owner, ctx, _request("k-2")),
    ]
    assert not any(r.replayed for r in results)
    assert len({r.memory_id for r in results}) == 4


async def test_a_retry_replays_before_the_duplicate_check_and_the_quotas(world: TurnWorld) -> None:
    """The duplicate check would find the first attempt's own row."""
    owner, _ws, ctx = await _setup(world)
    candidate = {"memory_id": str(uuid4()), "supersedable": True}
    with patch.object(
        MemoryService, "_find_duplicate_candidate", AsyncMock(side_effect=[None, candidate])
    ) as check:
        first = await _remember(world, owner, ctx, _request(), dedupe="check")
        with patch.object(
            QuotaService, "_reserve_daily", AsyncMock(side_effect=QuotaExceededError("full"))
        ):
            again = await _remember(world, owner, ctx, _request(), dedupe="check")
        assert again.replayed and again.memory_id == first.memory_id
        assert check.await_count == 1
        # A new key meets the candidate: a decision, nothing stored or charged.
        with pytest.raises(DuplicateCandidateError):
            await _remember(world, owner, ctx, _request("k-2"), dedupe="check")
    assert await _stored(world, ctx) == ONE


async def test_a_retry_after_the_memory_went_to_the_trash(world: TurnWorld) -> None:
    owner, _ws, ctx = await _setup(world)
    first = await _remember(world, owner, ctx, _request())
    await world.execute(
        update(Memory).where(Memory.id == first.memory_id).values(deleted_at=func.now())
    )
    again = await _remember(world, owner, ctx, _request())
    assert again.replayed and again.memory_id == first.memory_id
    assert await _stored(world, ctx) == ONE


async def test_a_replay_does_not_create_links(world: TurnWorld) -> None:
    owner, _ws, ctx = await _setup(world)
    old = await world.memory(ctx)
    request = _request(supersedes=str(old))
    first = await _remember(world, owner, ctx, request)

    async def _edges() -> int:
        async with world.maker() as db:
            return int(
                await db.scalar(
                    select(func.count())
                    .select_from(NeuralMemoryEdge)
                    .where(NeuralMemoryEdge.src_id == first.memory_id)
                )
            )

    assert await _edges() == 1
    await world.execute(delete(NeuralMemoryEdge).where(NeuralMemoryEdge.src_id == first.memory_id))
    assert (await _remember(world, owner, ctx, _request(supersedes=str(old)))).replayed
    assert await _edges() == 0


async def test_a_receipt_that_keeps_vanishing_asks_for_a_retry(world: TurnWorld) -> None:
    async with world.maker() as db:
        service = MemoryService(db)
        with patch.object(db, "scalar", AsyncMock(return_value=None)) as scalar:
            with pytest.raises(LockBusyError):
                await service._claim_write_receipt(uuid4(), "u", "k", "h")
        assert scalar.await_count == 4


# -------------------------------------------------------- access and the limits


async def test_a_refused_write_stores_no_observation_and_charges_nothing(world: TurnWorld) -> None:
    owner, ws, ctx = await _setup(world)
    refused = QuotaExceededError("full", quota_type="memories")
    with patch.object(QuotaService, "check_memory_quota", AsyncMock(side_effect=refused)):
        with pytest.raises(QuotaExceededError):
            await _remember(world, owner, ctx, _request())
    assert await _stored(world, ctx) == NOTHING
    assert await _charged(world, ws) == 0  # the reservation was given back

    from models.auth import Workspace

    # A day with one unit left: the second write finds the counter at its limit.
    with patch.object(Workspace, "effective_memories_per_day", 1):
        await _remember(world, owner, await world.context(ws, owner), _request())
        with pytest.raises(QuotaExceededError):
            await _remember(world, owner, ctx, _request())
    assert await _stored(world, ctx) == NOTHING
    assert await _charged(world, ws) == 1


async def test_a_private_context_is_not_writable_for_another_member(world: TurnWorld) -> None:
    """The retry too: the access check comes before the receipt is looked at."""
    owner, ws, ctx = await _setup(world)
    member = await world.user("obs-m")
    await world.member(ws, member)
    await _remember(world, owner, ctx, _request())
    await world.execute(
        update(MemoryWriteReceipt)
        .where(MemoryWriteReceipt.context_id == ctx)
        .values(user_id=member)
    )
    with pytest.raises((NotFoundException, ValueError)):
        await _remember(world, member, ctx, _request())
    assert await _stored(world, ctx) == ONE


async def test_an_agent_that_lost_its_write_binding_gets_no_replay(world: TurnWorld) -> None:
    owner, _ws, ctx = await _setup(world)
    await _remember(world, owner, ctx, _request())
    denied = AsyncMock(return_value=False)
    with (
        patch("services.memory_service.agent_binding_permits", denied, create=True),
        patch("services.agent_binding_service.agent_binding_permits", denied),
        pytest.raises((NotFoundException, ValueError)),
    ):
        await _remember(world, owner, ctx, _request())


async def test_the_private_target_is_checked_under_lock(world: TurnWorld) -> None:
    owner, ws, ctx = await _setup(world)
    checks: list[bool] = []
    real = MemoryService._check_private_target

    async def _spy(self: MemoryService, *args: Any, lock: bool = False) -> None:
        checks.append(lock)
        await real(self, *args, lock=lock)

    with patch.object(MemoryService, "_check_private_target", _spy):
        response = await _remember(
            world,
            owner,
            ctx,
            _request(private_workspace_id=str(ws)),
            current_workspace_id=ws,
            private_workspace_id=ws,
        )
    assert response.measurement_ids
    assert checks[0] is False and checks[-1] is True


# ------------------------------------------------- what takes the receipt away


async def test_the_receipt_goes_with_its_memory_and_frees_the_key(world: TurnWorld) -> None:
    owner, _ws, ctx = await _setup(world)
    first = await _remember(world, owner, ctx, _request())
    await world.execute(delete(Memory).where(Memory.id == first.memory_id))
    assert await _stored(world, ctx) == NOTHING
    again = await _remember(world, owner, ctx, _request())
    assert not again.replayed and again.memory_id != first.memory_id


async def test_the_receipt_goes_with_its_context(world: TurnWorld) -> None:
    owner, _ws, ctx = await _setup(world)
    await _remember(world, owner, ctx, _request())
    await world.execute(delete(Context).where(Context.id == ctx))
    assert await _stored(world, ctx) == NOTHING


async def test_user_deletion_removes_the_persons_receipts(world: TurnWorld) -> None:
    """Also one in a context, and of a memory, that stay."""
    from services.user_deletion_service import delete_user_rows

    owner, ws, ctx = await _setup(world, is_private=False)
    member = await world.user("obs-m")
    await world.member(ws, member)
    await world.execute(
        update(WorkspaceMember)
        .where(WorkspaceMember.user_id == member)
        .values(allowed_context_ids=[ctx])
    )
    kept = await _remember(world, owner, ctx, _request())
    theirs = await _remember(world, member, ctx, _request(content="theirs"))
    await world.execute(update(Memory).where(Memory.id == theirs.memory_id).values(user_id=owner))
    async with world.maker() as db:
        await delete_user_rows(db, member)
        await db.commit()
    async with world.maker() as db:
        left = (
            await db.scalars(
                select(MemoryWriteReceipt.memory_id).where(MemoryWriteReceipt.context_id == ctx)
            )
        ).all()
    assert left == [kept.memory_id]


# ------------------------------------------------------------ the two surfaces


@pytest.fixture
def surfaces(world: TurnWorld) -> Iterator[Surfaces]:
    with Surfaces(world.maker).patched() as both:
        yield both


ARGS: dict[str, Any] = {
    "summary": "Weigh-in and lifting on Tuesday morning.",
    "content": "c",
    "type": "note",
    "tags": ["training"],
    "observations": OBS,
    "idempotency_key": "surface-1",
}


async def test_an_mcp_write_is_replayed_over_rest(world: TurnWorld, surfaces: Surfaces) -> None:
    owner, ws, ctx = await _setup(world)
    first = await surfaces.mcp("remember", owner, ws, ctx, **ARGS)
    assert first["status"] == "success" and first["replayed"] is False
    assert len(first["measurement_ids"]) == 3
    # A client that sends the array as a JSON string is the same request.
    again = await surfaces.mcp(
        "remember", owner, ws, ctx, **{**ARGS, "observations": json.dumps(OBS)}
    )
    assert again["replayed"] is True and again["context_id"] == str(ctx)
    async with surfaces.rest(owner, ws) as client:
        body = {**ARGS, "context": {"context_id": str(ctx)}}
        r = await client.post("/api/v1/memory/remember", json=body)
        assert r.status_code == 200, r.text
        changed = await client.post("/api/v1/memory/remember", json={**body, "content": "d"})
    for reply in (again, r.json()):
        assert reply["memory_id"] == first["memory_id"]
        assert reply["measurement_ids"] == first["measurement_ids"]
        assert reply["replayed"] is True
    assert changed.status_code == 409
    assert changed.json()["error"] == "RES-002"
    assert changed.json()["details"]["reason"] == "idempotency_key_reused"
    refused = await surfaces.mcp("remember", owner, ws, ctx, **{**ARGS, "content": "d"})
    assert refused["error"] == "idempotency_key_reused"
    assert await _stored(world, ctx) == ONE


@pytest.mark.parametrize(
    ("over", "message"),
    [
        ({"idempotency_key": None}, "idempotency_key is required with observations"),
        ({"observations": None}, "only accepted together with observations"),
        ({"observations": []}, "at least 1 item"),
        ({"observations": [{"metric": "m", "value": True}]}, "'value' must be a number"),
        ({"observations": [{"metric": "", "value": 1}]}, "observations[0]: 'metric' must be a non"),
        ({"observations": [{"metric": "m", "value": 1, "details": {}}]}, "observations"),
        ({"type": "conversation"}, "not accepted with type 'conversation'"),
    ],
)
async def test_an_invalid_combined_write_is_refused_alike(
    world: TurnWorld, surfaces: Surfaces, over: dict[str, Any], message: str
) -> None:
    owner, ws, ctx = await _setup(world)
    args = {k: v for k, v in {**ARGS, **over}.items() if v is not None}
    refused = await surfaces.mcp("remember", owner, ws, ctx, **args)
    assert refused["error"] in ("validation_error", "invalid_argument")  # the latter: the shape
    assert message in refused["message"]
    async with surfaces.rest(owner, ws) as client:
        r = await client.post(
            "/api/v1/memory/remember", json={**args, "context": {"context_id": str(ctx)}}
        )
    assert r.status_code == 422
    assert message in r.text
    assert await _stored(world, ctx) == NOTHING
    assert await _charged(world, ws) == 0


async def test_an_mcp_duplicate_candidate_stores_nothing(
    world: TurnWorld, surfaces: Surfaces
) -> None:
    """The service rolls back before the handler reads the context for its reply."""
    owner, ws, ctx = await _setup(world)
    candidate = {"memory_id": str(uuid4()), "summary": "s", "supersedable": True}
    with patch.object(
        MemoryService, "_find_duplicate_candidate", AsyncMock(return_value=candidate)
    ):
        reply = await surfaces.mcp("remember", owner, ws, ctx, **ARGS, dedupe="check")
    assert reply["status"] == "duplicate_candidate" and reply["context_id"] == str(ctx)
    assert await _stored(world, ctx) == NOTHING
    assert await _charged(world, ws) == 0


async def test_a_batch_item_may_not_carry_observations(
    world: TurnWorld, surfaces: Surfaces
) -> None:
    owner, ws, ctx = await _setup(world)
    plain = {k: ARGS[k] for k in ("summary", "content", "type")}
    reply = await surfaces.mcp(
        "remember_batch", owner, ws, ctx, items=[plain, {**plain, "observations": OBS}]
    )
    assert [r["status"] for r in reply["results"]] == ["success", "error"]
    assert reply["results"][1]["error"] == "invalid_argument"
    assert "'observations' (single remember only)" in reply["results"][1]["message"]
    assert await _stored(world, ctx) == {**NOTHING, "memories": 1, "revisions": 1}


async def test_a_plain_write_answers_as_before(world: TurnWorld, surfaces: Surfaces) -> None:
    owner, ws, ctx = await _setup(world)
    plain = {k: ARGS[k] for k in ("summary", "content", "type", "tags")}
    reply = await surfaces.mcp("remember", owner, ws, ctx, **plain)
    assert reply["status"] == "success"
    assert not {"measurement_ids", "replayed"} & set(reply)
    async with surfaces.rest(owner, ws) as client:
        r = await client.post(
            "/api/v1/memory/remember", json={**plain, "context": {"context_id": str(ctx)}}
        )
    assert r.status_code == 200
    assert r.json()["measurement_ids"] == [] and r.json()["replayed"] is False
    assert await _stored(world, ctx) == {**NOTHING, "memories": 2, "revisions": 2}
    async with world.maker() as db:
        assert (
            await db.scalar(
                text("SELECT count(*) FROM measurements WHERE context_id = :c"), {"c": ctx}
            )
        ) == 0
