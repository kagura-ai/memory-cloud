"""#3206: an admin force-erase's own audit row and the erasure of its initiator.

``admin_force_erase`` locks the initiating admin while it files the request
(#3198); the run writes its ``account_erasure`` row (``user_metadata.
initiated_by``) in a later transaction. That transaction key-share-locks the
initiator's ``users`` row first (``hold_recorded_account``). Against
Postgres:

- an initiator erased between the filing and the write: the row carries the
  initiator's erasure pseudonym, and the target's erasure completes;
- an initiator alive: the raw id stays (audit evidence);
- an initiator's erasure that meets the write waits for its commit and then
  rewrites ``initiated_by`` (``AUDIT_SUBJECT_METADATA_KEYS``);
- two admins erasing each other both complete, each row naming the other
  by pseudonym;
- an id that never had a ``users`` row, and an ``operator:`` principal, are
  written as they are.

Run on a private database only (``REQUIRE_TEST_DATABASE=1 TEST_DATABASE_URL=...``).
"""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator, Iterator
from dataclasses import dataclass
from typing import Any
from unittest.mock import AsyncMock, MagicMock, patch
from uuid import uuid4

import pytest
import pytest_asyncio
from sqlalchemy import Text, cast, delete, func, or_, select, text
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from models.auth import AuditLog, User
from models.erasure import (
    REASON_USER_REQUEST_VIA_SUPPORT,
    STATUS_COMPLETE,
    STATUS_IN_PROGRESS,
    ErasureRequest,
)
from services.account_erasure_service import AccountErasureService
from services.erasure_details import ERASURE_AUDIT_ACTION, erasure_pseudonym
from utils.datetime import utcnow

pytestmark = [pytest.mark.asyncio(loop_scope="session"), pytest.mark.timeout(120)]


@dataclass
class World:
    maker: async_sessionmaker[AsyncSession]
    a: str  # an admin
    b: str  # another admin
    c: str  # a third admin, so neither of the others is the last one
    u: str  # a member

    @property
    def ids(self) -> list[str]:
        return [self.a, self.b, self.c, self.u]


@pytest.fixture
def _stores_stubbed() -> Iterator[None]:
    """The vector store, Redis and the session store, as in
    ``test_erasure_lock_order_db._external_stores_stubbed``."""
    with (
        patch(
            "services.account_erasure_service.delete_user_points",
            new=AsyncMock(return_value={"kagura_memories": 0}),
        ),
        patch(
            "services.account_erasure_service.clear_co_activations",
            new=AsyncMock(return_value=0),
        ),
        patch(
            "services.account_erasure_service.clear_user_rate_limits",
            new=AsyncMock(return_value=0),
        ),
        patch(
            "services.account_erasure_service.get_redis_client",
            new=MagicMock(return_value=MagicMock(setex=AsyncMock(), delete=AsyncMock())),
        ),
        patch("services.account_erasure_service.get_session_manager", new=lambda: None),
        patch(
            "services.security_notification_service.purge_user_notification_state",
            AsyncMock(return_value=0),
        ),
        patch("services.erasure_details.update_memory_payload_in_qdrant", AsyncMock()),
    ):
        yield


@pytest_asyncio.fixture(loop_scope="session")
async def world(async_engine, _stores_stubbed) -> AsyncIterator[World]:
    maker = async_sessionmaker(async_engine, class_=AsyncSession, expire_on_commit=False)
    tag = uuid4().hex[:8]
    a, b, c, u = (f"google-oauth2|init-{name}-{tag}" for name in ("a", "b", "c", "u"))
    async with maker() as s:
        for user_id, role in ((a, "admin"), (b, "admin"), (c, "admin"), (u, "user")):
            s.add(User(user_id=user_id, email=f"{user_id.split('|')[1]}@example.com", role=role))
        await s.commit()

    w = World(maker, a, b, c, u)
    yield w

    every = [*w.ids, *(erasure_pseudonym(x) for x in w.ids)]
    async with maker() as s:
        await s.execute(delete(AuditLog).where(AuditLog.user_id.in_(every)))
        await s.execute(delete(ErasureRequest).where(ErasureRequest.user_id.in_(every)))
        await s.execute(delete(User).where(User.user_id.in_(w.ids)))
        await s.commit()


def _force_erase(w: World, target: str, initiator: str) -> Any:
    async def erase() -> Any:
        async with w.maker() as db:
            return await AccountErasureService(db).admin_force_erase(
                target_user_id=target,
                initiator_user_id=initiator,
                reason_code=REASON_USER_REQUEST_VIA_SUPPORT,
                reason_detail="integration test",
            )

    return erase()


async def _initiated_by(w: World, subject: str) -> Any:
    async with w.maker() as s:
        rows = (
            await s.execute(
                select(AuditLog.user_metadata).where(
                    AuditLog.action == ERASURE_AUDIT_ACTION,
                    AuditLog.user_id == erasure_pseudonym(subject),
                )
            )
        ).scalars()
        return [row["initiated_by"] for row in rows]


async def _audit_rows_naming(w: World, raw: str) -> int:
    async with w.maker() as s:
        audit_text = func.concat_ws(
            "|", AuditLog.user_id, AuditLog.user_email, cast(AuditLog.user_metadata, Text)
        )
        return await s.scalar(
            select(func.count()).select_from(AuditLog).where(func.strpos(audit_text, raw) > 0)
        )


async def _status(w: World, subject: str) -> str | None:
    async with w.maker() as s:
        return await s.scalar(
            select(ErasureRequest.status).where(
                ErasureRequest.user_id.in_([subject, erasure_pseudonym(subject)])
            )
        )


async def _pid(db: AsyncSession) -> int:
    return await db.scalar(text("SELECT pg_backend_pid()"))


async def _blocked_by(w: World, holder: int, timeout: float = 15) -> int:
    """The backend waiting on a lock ``holder`` holds."""

    async def poll() -> int:
        while True:
            async with w.maker() as observer:
                waiter = await observer.scalar(
                    text(
                        "SELECT pid FROM pg_stat_activity "
                        "WHERE :pid = ANY(pg_blocking_pids(pid)) LIMIT 1"
                    ),
                    {"pid": holder},
                )
            if waiter is not None:
                return waiter
            await asyncio.sleep(0.02)

    return await asyncio.wait_for(poll(), timeout)


def _pause_before_audit_row(
    monkeypatch: pytest.MonkeyPatch, subject: str, reached: asyncio.Event, release: asyncio.Event
) -> None:
    """The run erasing ``subject`` stops after its Postgres commit, before the
    transaction of its audit row (step 5, Redis)."""
    real = AccountErasureService._clear_redis

    async def paused(self: AccountErasureService, user_id: str) -> dict[str, int]:
        if user_id == subject:
            reached.set()
            await release.wait()
        return await real(self, user_id)

    monkeypatch.setattr(AccountErasureService, "_clear_redis", paused)


async def test_an_initiator_erased_before_the_audit_row_is_written_as_its_pseudonym(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    reached, release = asyncio.Event(), asyncio.Event()
    _pause_before_audit_row(monkeypatch, world.u, reached, release)
    run = asyncio.create_task(_force_erase(world, world.u, world.a))
    try:
        await asyncio.wait_for(reached.wait(), 30)
        # A's own erasure commits meanwhile
        await _force_erase(world, world.a, world.b)
    finally:
        release.set()
    await run

    assert await _status(world, world.u) == STATUS_COMPLETE
    assert await _initiated_by(world, world.u) == [erasure_pseudonym(world.a)]
    assert await _audit_rows_naming(world, world.a) == 0


async def test_a_live_initiator_keeps_the_raw_id(world: World) -> None:
    await _force_erase(world, world.u, world.a)

    assert await _initiated_by(world, world.u) == [world.a]


async def test_an_initiators_erasure_waits_for_the_audit_row_and_rewrites_it(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The audit row's transaction holds A's ``users`` row and is paused
    before its commit; A's erasure waits for that commit, then rewrites the
    row's ``initiated_by``."""
    real = AccountErasureService._write_audit_log
    holder: dict[str, int] = {}
    at_commit, release = asyncio.Event(), asyncio.Event()

    async def paused(self: AccountErasureService, request: Any, target: Any, summary: Any) -> None:
        if target.user_id != world.u:
            return await real(self, request, target, summary)
        commit = self.db.commit

        async def held_commit() -> None:
            holder["pid"] = await _pid(self.db)
            at_commit.set()
            await release.wait()
            await commit()

        monkeypatch.setattr(self.db, "commit", held_commit)
        try:
            await real(self, request, target, summary)
        finally:
            monkeypatch.setattr(self.db, "commit", commit)

    monkeypatch.setattr(AccountErasureService, "_write_audit_log", paused)
    run = asyncio.create_task(_force_erase(world, world.u, world.a))
    erasing: asyncio.Task[Any] | None = None
    try:
        await asyncio.wait_for(at_commit.wait(), 30)
        erasing = asyncio.create_task(_force_erase(world, world.a, world.b))
        await _blocked_by(world, holder["pid"])
        assert not erasing.done(), "A's erasure went past the audit row's lock"
    finally:
        release.set()
    await run
    assert erasing is not None
    await erasing

    assert await _status(world, world.u) == STATUS_COMPLETE
    assert await _status(world, world.a) == STATUS_COMPLETE
    assert await _initiated_by(world, world.u) == [erasure_pseudonym(world.a)]
    assert await _audit_rows_naming(world, world.a) == 0


async def test_two_admins_erasing_each_other_both_complete(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A erases B and B erases A: both requests filed, then both runs at
    once. Neither is a deadlock victim, and each audit row names the other
    admin by pseudonym, whichever final write came first."""
    real = AccountErasureService._execute
    filed = 0
    both_filed = asyncio.Event()

    async def after_both_filed(self: AccountErasureService, request: Any, target: Any) -> None:
        nonlocal filed
        filed += 1
        if filed == 2:
            both_filed.set()
        await asyncio.wait_for(both_filed.wait(), 30)
        return await real(self, request, target)

    monkeypatch.setattr(AccountErasureService, "_execute", after_both_filed)
    results = await asyncio.gather(
        _force_erase(world, world.b, world.a),
        _force_erase(world, world.a, world.b),
        return_exceptions=True,
    )

    assert [r for r in results if isinstance(r, BaseException)] == []
    assert await _status(world, world.a) == STATUS_COMPLETE
    assert await _status(world, world.b) == STATUS_COMPLETE
    assert await _initiated_by(world, world.b) == [erasure_pseudonym(world.a)]
    assert await _initiated_by(world, world.a) == [erasure_pseudonym(world.b)]
    assert await _audit_rows_naming(world, world.a) == 0
    assert await _audit_rows_naming(world, world.b) == 0


@pytest.mark.parametrize(
    ("initiator", "erased"),
    [
        ("never-an-account-3206", False),
        ("never-an-account-3206", True),
        ("operator:ops@example.com", False),
    ],
)
async def test_an_initiator_with_no_user_row(world: World, initiator: str, erased: bool) -> None:
    """No ``users`` row: the pseudonym only when a request records the id's
    erasure, else the value as filed (never an account, an operator)."""
    pseudonym = erasure_pseudonym(initiator)
    async with world.maker() as s:
        if erased:
            s.add(
                ErasureRequest(
                    user_id=pseudonym,
                    user_email_hash="0" * 64,
                    initiated_by=pseudonym,
                    is_self_service=True,
                    reason_code="self_service",
                    status=STATUS_COMPLETE,
                    requested_at=utcnow(),
                    completed_at=utcnow(),
                    deleted_data_summary={"postgres": {}},
                )
            )
        request = ErasureRequest(
            user_id=world.u,
            user_email_hash="1" * 64,
            initiated_by=initiator,
            is_self_service=False,
            reason_code=REASON_USER_REQUEST_VIA_SUPPORT,
            status=STATUS_IN_PROGRESS,
            requested_at=utcnow(),
        )
        s.add(request)
        await s.commit()
        target = await s.scalar(select(User).where(User.user_id == world.u))
    try:
        async with world.maker() as db:
            await AccountErasureService(db)._write_audit_log(request, target, {})
        assert await _initiated_by(world, world.u) == [pseudonym if erased else initiator]
    finally:
        async with world.maker() as s:
            await s.execute(
                delete(ErasureRequest).where(
                    or_(ErasureRequest.id == request.id, ErasureRequest.user_id == pseudonym)
                )
            )
            await s.commit()
