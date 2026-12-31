"""What a combined write sends to PostgreSQL and Redis, pinned (#3416).

The shapes of its statements from BEGIN to COMMIT (or ROLLBACK), the commands of
the day counter, and the receipt columns its statements name. The literals were
recorded before the receipts got a caller scope; ``RECEIPT_COLUMNS`` is the only
one that names them.
"""

from __future__ import annotations

import re
from collections.abc import AsyncIterator, Iterator
from contextlib import contextmanager
from typing import Any
from unittest.mock import AsyncMock, patch
from uuid import UUID

import pytest
import pytest_asyncio
from redis.asyncio import Redis
from sqlalchemy import event
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from models.schemas import RememberRequest
from services.measurement_service import MeasurementService
from services.memory_service import MemoryService
from tests.integration._sign_in_pins import shapes
from tests.integration._turn_world import TurnWorld
from utils.exceptions import IdempotencyKeyReusedError

pytestmark = pytest.mark.asyncio(loop_scope="session")

# The author, the access and the capacity, before the receipt is claimed.
CHECKS = [
    "BEGIN",
    "SELECT users FOR KEY SHARE",
    "SELECT contexts",
    "SELECT workspace_members",
    "SELECT workspace_members",
    "SELECT workspaces",
    "SELECT pg_try_advisory_xact_lock_shared",
    "SELECT sync_managed_targets",
    "SELECT workspaces",
    "SELECT contexts",
]
FIRST_WRITE = [
    *CHECKS,
    "INSERT memory_write_receipts",
    "SELECT workspaces",
    "SELECT users FOR KEY SHARE",
    "SELECT workspaces FOR UPDATE",
    "SELECT memories",
    "SELECT workspaces",
    "SELECT memories",
    "INSERT memories",
    "SELECT memories",
    "INSERT workspace_operation_history",
    "INSERT measurements",
    "INSERT measurements",
    "INSERT memory_revisions",
    "UPDATE memory_write_receipts",
    "COMMIT",
]
RETRY = [
    *CHECKS,
    "INSERT memory_write_receipts",
    "SELECT memory_write_receipts",
    "SELECT memories",
    "ROLLBACK",
]
REFUSED = [
    *CHECKS,
    "INSERT memory_write_receipts",
    "SELECT memory_write_receipts",
    "ROLLBACK",
]
# A new counter gets its expiry; one that exists is only asked for it.
COUNTED = [("INCRBY", 1), ("TTL",), ("EXPIRE", 86400)]
GIVEN_BACK = [("INCRBY", -1), ("TTL",)]

RECEIPT_COLUMNS = {
    "INSERT": ["context_id", "user_id", "caller_scope", "idempotency_key", "request_hash"],
    "SELECT": ["context_id", "user_id", "caller_scope", "idempotency_key"],
    "UPDATE": ["context_id", "user_id", "caller_scope", "idempotency_key"],
}


@pytest_asyncio.fixture(loop_scope="session")
async def world(async_engine) -> AsyncIterator[TurnWorld]:
    w = TurnWorld(async_sessionmaker(async_engine, class_=AsyncSession, expire_on_commit=False))
    try:
        yield w
    finally:
        await w.cleanup()


@pytest.fixture(autouse=True)
def embedded() -> Iterator[AsyncMock]:
    with patch("services.memory_service.process_pending_embedding", new=AsyncMock()) as task:
        yield task


def _request(**over: Any) -> RememberRequest:
    values: dict[str, Any] = {
        "summary": "Weigh-in and lifting on Tuesday morning.",
        "content": "c",
        "type": "note",
        "tags": ["training"],
        "observations": [{"metric": "weight", "value": 70.5}, {"metric": "sets", "value": 5}],
        "idempotency_key": "k-1",
    }
    return RememberRequest(**{**values, **over})


@contextmanager
def _statements(engine: Any) -> Iterator[list[str]]:
    """The statements of the first transaction, with BEGIN and its end."""
    seen: list[str] = []

    def _add(statement: str) -> None:
        if not seen or seen[-1] not in ("COMMIT", "ROLLBACK"):
            seen.append(" ".join(statement.split()))

    listeners = {
        "begin": lambda _conn: _add("BEGIN"),
        "commit": lambda _conn: _add("COMMIT"),
        "rollback": lambda _conn: _add("ROLLBACK"),
        "before_cursor_execute": lambda _c, _cur, statement, _p, _ctx, _many: _add(statement),
    }
    for name, listener in listeners.items():
        event.listen(engine.sync_engine, name, listener)
    try:
        yield seen
    finally:
        for name, listener in listeners.items():
            event.remove(engine.sync_engine, name, listener)


@contextmanager
def _day_counter(ws: UUID) -> Iterator[list[tuple[Any, ...]]]:
    """The Redis commands on the day counter of ``ws``, without its key."""
    seen: list[tuple[Any, ...]] = []
    real = Redis.execute_command

    async def _record(self: Redis, *args: Any, **options: Any) -> Any:
        if len(args) > 1 and str(ws) in str(args[1]) and "memories" in str(args[1]):
            seen.append((args[0], *args[2:]))
        return await real(self, *args, **options)

    with patch.object(Redis, "execute_command", _record):
        yield seen


async def _remember(world: TurnWorld, user: str, ctx: UUID, request: RememberRequest) -> Any:
    async with world.maker() as db:
        return await MemoryService(db).remember(request, user, current_context_id=ctx)


def _receipt_columns(statements: list[str]) -> dict[str, list[str]]:
    """The columns the receipt INSERT lists, and those in the WHERE of the others."""
    found: dict[str, list[str]] = {}
    for statement in statements:
        if "memory_write_receipts" not in statement:
            continue
        verb = statement.split(" ", 1)[0]
        if verb == "INSERT":
            listed = re.search(r"\(([^)]*)\)", statement)
            assert listed is not None
            found[verb] = listed.group(1).split(", ")
        else:
            where = statement.split(" WHERE ", 1)[1]
            found[verb] = re.findall(r"memory_write_receipts\.(\w+) =", where)
    return found


async def test_the_statements_and_the_day_counter_of_a_combined_write(
    world: TurnWorld, async_engine: Any
) -> None:
    owner = await world.user("pins")
    ws = await world.workspace(owner)
    ctx = await world.context(ws, owner)

    with _statements(async_engine) as first, _day_counter(ws) as counted:
        assert not (await _remember(world, owner, ctx, _request())).replayed
    with _statements(async_engine) as retry, _day_counter(ws) as retry_counted:
        assert (await _remember(world, owner, ctx, _request())).replayed
    with _statements(async_engine) as refused, _day_counter(ws) as refused_counted:
        with pytest.raises(IdempotencyKeyReusedError):
            await _remember(world, owner, ctx, _request(content="d"))

    assert shapes(first) == FIRST_WRITE
    assert shapes(retry) == RETRY
    assert shapes(refused) == REFUSED
    assert counted == COUNTED
    assert (retry_counted, refused_counted) == ([], [])
    assert _receipt_columns(first + retry) == RECEIPT_COLUMNS


async def test_a_failed_write_gives_its_unit_back(world: TurnWorld) -> None:
    owner = await world.user("pins")
    ws = await world.workspace(owner)
    ctx = await world.context(ws, owner)
    boom = AsyncMock(side_effect=RuntimeError("boom"))
    with (
        patch.object(MeasurementService, "add_observations", boom),
        _day_counter(ws) as counted,
        pytest.raises(RuntimeError, match="boom"),
    ):
        await _remember(world, owner, ctx, _request())
    assert counted == COUNTED + GIVEN_BACK
