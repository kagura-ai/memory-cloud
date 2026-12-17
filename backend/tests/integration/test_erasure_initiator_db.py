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

#3214: the admin's erasure also rewrites ``erasure_requests.initiated_by`` on
the requests they started for other subjects, in any status, after the
audit rows: one statement locks its own request row and those rows in id
order. Against Postgres: a completed request, a run still before its audit
row (``_finalize`` keeps the pseudonym), a due request run by the same sweep
batch, a filing that commits first (rewritten) or second (refused), two
admins erasing each other, the rows that stay (an ``operator:`` principal,
another admin) and a stale run's rollback.

#3222: the same statement pseudonymizes the subject's own earlier requests
that ended without an erasure (cancelled, or failed before the Postgres
step): ids, IP and user agent gone, an admin initiator kept, status, times
and the retry block kept, the salt stamped. A request that failed after its
Postgres step, and an open one, are left to their own writers.

Run on a private database only (``REQUIRE_TEST_DATABASE=1 TEST_DATABASE_URL=...``).
"""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator, Iterator
from dataclasses import dataclass
from datetime import timedelta
from typing import Any
from unittest.mock import AsyncMock, MagicMock, patch
from uuid import uuid4

import pytest
import pytest_asyncio
from sqlalchemy import Text, cast, delete, func, or_, select, text
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from api.routes.admin_erasure_requests import list_erasure_requests
from models.auth import AuditLog, User
from models.erasure import (
    FAILURE_REASON_REMOVED,
    NOTE_PSEUDONYM_SALT_KEY,
    REASON_SELF_SERVICE,
    REASON_USER_REQUEST_VIA_SUPPORT,
    STATUS_CANCELLED,
    STATUS_COMPLETE,
    STATUS_COOLING_OFF,
    STATUS_FAILED,
    STATUS_IN_PROGRESS,
    STATUS_PENDING,
    ErasureRequest,
    failure_kind_of,
)
from services.account_erasure_service import AccountErasureService, _StaleErasureRun
from services.erasure_details import (
    ERASURE_AUDIT_ACTION,
    erasure_pseudonym,
    pseudonym_salt_fingerprint,
)
from utils.datetime import utcnow
from utils.exceptions import ActingAdminGoneError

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


async def _request_initiators(w: World, subject: str) -> list[str]:
    """``initiated_by`` of the subject's request rows, oldest first."""
    async with w.maker() as s:
        return list(
            (
                await s.execute(
                    select(ErasureRequest.initiated_by)
                    .where(ErasureRequest.user_id.in_([subject, erasure_pseudonym(subject)]))
                    .order_by(ErasureRequest.requested_at, ErasureRequest.id)
                )
            ).scalars()
        )


async def _initiators_count(w: World, subject: str) -> Any:
    """The count the subject's erasure recorded in its ``postgres`` summary."""
    async with w.maker() as s:
        summary = await s.scalar(
            select(ErasureRequest.deleted_data_summary).where(
                ErasureRequest.user_id == erasure_pseudonym(subject),
                ErasureRequest.status == STATUS_COMPLETE,
            )
        )
    return summary["postgres"].get("erasure_request_initiators_pseudonymized")


async def _earlier_count(w: World, subject: str) -> Any:
    """#3222: the subject's own closed requests its erasure pseudonymized."""
    async with w.maker() as s:
        summary = await s.scalar(
            select(ErasureRequest.deleted_data_summary).where(
                ErasureRequest.user_id == erasure_pseudonym(subject),
                ErasureRequest.status == STATUS_COMPLETE,
            )
        )
    return summary["postgres"].get("earlier_erasure_requests_pseudonymized")


async def _request(w: World, request_id: Any) -> ErasureRequest:
    async with w.maker() as s:
        return (
            await s.execute(select(ErasureRequest).where(ErasureRequest.id == request_id))
        ).scalar_one()


def _row(user_id: str, initiated_by: str, status: str, **values: Any) -> ErasureRequest:
    self_service = values.pop("is_self_service", False)
    return ErasureRequest(
        user_id=user_id,
        user_email_hash="2" * 64,
        initiated_by=initiated_by,
        is_self_service=self_service,
        reason_code=REASON_SELF_SERVICE if self_service else REASON_USER_REQUEST_VIA_SUPPORT,
        status=status,
        requested_at=values.pop("requested_at", utcnow()),
        **values,
    )


async def _initiated_by_of(w: World, request_id: Any) -> tuple[str, str]:
    async with w.maker() as s:
        row = (
            await s.execute(
                select(ErasureRequest.user_id, ErasureRequest.initiated_by).where(
                    ErasureRequest.id == request_id
                )
            )
        ).one()
    return row.user_id, row.initiated_by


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
    # #3214: A's erasure rewrote the request row of U's run in progress, and
    # U's ``_finalize`` (its request object still holds A's id) kept it
    assert await _request_initiators(world, world.u) == [erasure_pseudonym(world.a)]
    assert await _initiators_count(world, world.a) == 1


async def test_a_live_initiator_keeps_the_raw_id(world: World) -> None:
    await _force_erase(world, world.u, world.a)

    assert await _initiated_by(world, world.u) == [world.a]
    assert await _request_initiators(world, world.u) == [world.a]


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
    assert await _request_initiators(world, world.u) == [erasure_pseudonym(world.a)]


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
    await _assert_mutual_requests(world)


async def _assert_mutual_requests(w: World) -> None:
    """#3214: each request row names the other admin by pseudonym, and
    neither run was a deadlock victim rescheduled on the way."""
    assert await _request_initiators(w, w.b) == [erasure_pseudonym(w.a)]
    assert await _request_initiators(w, w.a) == [erasure_pseudonym(w.b)]
    async with w.maker() as s:
        summaries = (
            await s.execute(
                select(ErasureRequest.deleted_data_summary).where(
                    ErasureRequest.user_id.in_([erasure_pseudonym(w.a), erasure_pseudonym(w.b)])
                )
            )
        ).scalars()
        assert [summary.get("retry") for summary in summaries] == [None, None]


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


# ---------------------------------------------------------------------------
# #3214: erasure_requests.initiated_by after the initiator's erasure
# ---------------------------------------------------------------------------


async def test_an_initiators_erasure_pseudonymizes_the_requests_they_started(
    world: World,
) -> None:
    """U's erasure completes, then A's: U's request row names A by
    pseudonym, A's summary counts it, and the admin list shows no raw id."""
    await _force_erase(world, world.u, world.a)
    await _force_erase(world, world.a, world.b)

    assert await _request_initiators(world, world.u) == [erasure_pseudonym(world.a)]
    assert await _initiators_count(world, world.a) == 1
    async with world.maker() as s:
        page = await list_erasure_requests(
            admin={"user_id": world.c},
            status=None,
            user_id=erasure_pseudonym(world.u),
            is_self_service=None,
            limit=50,
            offset=0,
            db=s,
        )
    assert [item.initiated_by for item in page.items] == [erasure_pseudonym(world.a)]
    assert world.a not in page.model_dump_json()


async def test_a_due_request_whose_initiator_the_same_sweep_erases_completes_with_the_pseudonym(
    world: World,
) -> None:
    """A's and U's requests are due in one sweep batch, A's first. A's run
    rewrites U's row; U's run reads its request from the batch's identity
    map (still A's id) and completes with the pseudonym everywhere."""
    now = utcnow()
    async with world.maker() as s:
        s.add_all(
            [
                _row(
                    world.a,
                    world.b,
                    STATUS_COOLING_OFF,
                    requested_at=now - timedelta(days=8),
                    scheduled_for=now - timedelta(minutes=2),
                ),
                _row(
                    world.u,
                    world.a,
                    STATUS_COOLING_OFF,
                    requested_at=now - timedelta(days=8),
                    scheduled_for=now - timedelta(minutes=1),
                ),
            ]
        )
        await s.commit()

    async with world.maker() as db:
        assert await AccountErasureService(db).sweep_pending_erasures() >= 2

    assert await _status(world, world.a) == STATUS_COMPLETE
    assert await _status(world, world.u) == STATUS_COMPLETE
    assert await _request_initiators(world, world.u) == [erasure_pseudonym(world.a)]
    assert await _initiated_by(world, world.u) == [erasure_pseudonym(world.a)]
    assert await _audit_rows_naming(world, world.a) == 0


async def test_a_filing_that_commits_first_is_rewritten_by_the_initiators_erasure(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A files U's erasure and holds A's ``users`` row until the commit;
    A's erasure waits for it, then rewrites the filed row (its run is
    stubbed out: the row stays ``in_progress``)."""
    real_find = AccountErasureService._find_active_request
    real_execute = AccountErasureService._execute
    holder: dict[str, int] = {}
    reached, release = asyncio.Event(), asyncio.Event()

    async def paused_find(self: AccountErasureService, user_id: str) -> Any:
        if user_id == world.u:
            holder["pid"] = await _pid(self.db)
            reached.set()
            await release.wait()
        return await real_find(self, user_id)

    async def no_run_for_u(self: AccountErasureService, request: Any, target: Any) -> Any:
        if target.user_id == world.u:
            return None
        return await real_execute(self, request, target)

    monkeypatch.setattr(AccountErasureService, "_find_active_request", paused_find)
    monkeypatch.setattr(AccountErasureService, "_execute", no_run_for_u)
    filing = asyncio.create_task(_force_erase(world, world.u, world.a))
    erasing: asyncio.Task[Any] | None = None
    try:
        await asyncio.wait_for(reached.wait(), 30)
        erasing = asyncio.create_task(_force_erase(world, world.a, world.b))
        await _blocked_by(world, holder["pid"])
        assert not erasing.done()
    finally:
        release.set()
    await filing
    assert erasing is not None
    await erasing

    assert await _status(world, world.a) == STATUS_COMPLETE
    assert await _status(world, world.u) == STATUS_IN_PROGRESS
    assert await _request_initiators(world, world.u) == [erasure_pseudonym(world.a)]


async def test_a_filing_that_waits_for_the_initiators_erasure_is_refused(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A's erasure holds A's ``users`` row in its Postgres step; A's filing
    of U's erasure waits for that commit and is refused: no row is filed."""
    real = AccountErasureService._pseudonymize_audit_logs
    holder: dict[str, int] = {}
    reached, release = asyncio.Event(), asyncio.Event()

    async def paused(self: AccountErasureService, target: Any) -> Any:
        if target.user_id == world.a:
            holder["pid"] = await _pid(self.db)
            reached.set()
            await release.wait()
        return await real(self, target)

    monkeypatch.setattr(AccountErasureService, "_pseudonymize_audit_logs", paused)
    erasing = asyncio.create_task(_force_erase(world, world.a, world.b))
    filing: asyncio.Task[Any] | None = None
    try:
        await asyncio.wait_for(reached.wait(), 30)
        filing = asyncio.create_task(_force_erase(world, world.u, world.a))
        await _blocked_by(world, holder["pid"])
    finally:
        release.set()
    await erasing
    assert filing is not None
    with pytest.raises(ActingAdminGoneError) as refused:
        await filing

    assert refused.value.error_code == "SYSADMIN-005"
    assert await _request_initiators(world, world.u) == []
    assert await _initiators_count(world, world.a) == 0


async def test_two_admins_erasing_each_other_never_hold_the_request_rows_at_once(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    """B's run holds {R_A, R_B} (one id-ordered statement) and stops there;
    A's run waits on B's run, not the other way round, and both end with the
    other's pseudonym. A's run waits before its own request rows: the
    Postgres steps of two erasures are serialized by the identity-link lock
    (``lock_identity_links``), so the request rows are never the cycle."""
    import services.account_erasure_service as erasure

    real_execute = AccountErasureService._execute
    real_rewrite = erasure.pseudonymize_request_initiator
    filed = 0
    both_filed, reached, release = asyncio.Event(), asyncio.Event(), asyncio.Event()
    holder: dict[str, int] = {}

    async def b_first(self: AccountErasureService, request: Any, target: Any) -> None:
        nonlocal filed
        filed += 1
        if filed == 2:
            both_filed.set()
        await asyncio.wait_for(both_filed.wait(), 30)
        if target.user_id == world.a:
            await asyncio.wait_for(reached.wait(), 30)
        return await real_execute(self, request, target)

    async def held(db: AsyncSession, sub: str, *args: Any, **kwargs: Any) -> int:
        count = await real_rewrite(db, sub, *args, **kwargs)
        if sub == world.b:
            holder["pid"] = await _pid(db)
            reached.set()
            await release.wait()
        return count

    monkeypatch.setattr(AccountErasureService, "_execute", b_first)
    monkeypatch.setattr(erasure, "pseudonymize_request_initiator", held)
    runs = asyncio.gather(
        _force_erase(world, world.b, world.a),
        _force_erase(world, world.a, world.b),
        return_exceptions=True,
    )
    try:
        await asyncio.wait_for(reached.wait(), 30)
        waiter = await _blocked_by(world, holder["pid"])
        async with world.maker() as observer:
            query = await observer.scalar(
                text("SELECT query FROM pg_stat_activity WHERE pid = :pid"), {"pid": waiter}
            )
        assert "pg_advisory_xact_lock" in query, query
    finally:
        release.set()
    results = await runs

    assert [r for r in results if isinstance(r, BaseException)] == []
    assert await _status(world, world.a) == STATUS_COMPLETE
    assert await _status(world, world.b) == STATUS_COMPLETE
    await _assert_mutual_requests(world)


async def test_the_rewrite_leaves_other_principals_and_the_admins_own_rows(
    world: World,
) -> None:
    """Rows A started for another subject change, in any status: an
    ``operator:`` principal and another admin keep their values. #3222: A's
    own earlier self-service request is pseudonymized too, counted apart."""
    rows = {
        "started": _row(world.u, world.a, STATUS_CANCELLED),
        "operator": _row(world.u, "operator:ops@example.com", STATUS_CANCELLED),
        "other_admin": _row(world.u, world.c, STATUS_CANCELLED),
        "own": _row(world.a, world.a, STATUS_CANCELLED, is_self_service=True),
    }
    async with world.maker() as s:
        s.add_all(rows.values())
        await s.commit()

    await _force_erase(world, world.a, world.b)

    assert await _initiated_by_of(world, rows["started"].id) == (
        world.u,
        erasure_pseudonym(world.a),
    )
    assert await _initiated_by_of(world, rows["operator"].id) == (
        world.u,
        "operator:ops@example.com",
    )
    assert await _initiated_by_of(world, rows["other_admin"].id) == (world.u, world.c)
    assert await _initiated_by_of(world, rows["own"].id) == (
        erasure_pseudonym(world.a),
        erasure_pseudonym(world.a),
    )
    assert await _initiators_count(world, world.a) == 1
    assert await _earlier_count(world, world.a) == 1


async def test_a_stale_run_rolls_the_rewrite_back(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The final guard finds the run stale after the rewrite: the whole
    transaction rolls back, U's row keeps A's id and A's account stays."""
    started = _row(world.u, world.a, STATUS_CANCELLED)
    # #3222: A's own cancelled request, rolled back with the rest
    earlier = _row(
        world.a, world.a, STATUS_CANCELLED, is_self_service=True, ip_address="203.0.113.9"
    )
    own = _row(world.a, world.b, STATUS_IN_PROGRESS, started_at=utcnow())
    async with world.maker() as s:
        s.add_all([started, earlier, own])
        await s.commit()
    real = AccountErasureService._guard_erasure_run

    async def stale(
        self: AccountErasureService, target: Any, *, request_id: Any, lock_request: bool = False
    ) -> None:
        await real(self, target, request_id=request_id, lock_request=lock_request)
        if lock_request:
            raise _StaleErasureRun()

    monkeypatch.setattr(AccountErasureService, "_guard_erasure_run", stale)
    async with world.maker() as db:
        target = await db.scalar(select(User).where(User.user_id == world.a))
        with pytest.raises(_StaleErasureRun):
            await AccountErasureService(db)._delete_postgres(target, request_id=own.id)
        await db.rollback()

    assert await _initiated_by_of(world, started.id) == (world.u, world.a)
    kept = await _request(world, earlier.id)
    assert (kept.user_id, kept.initiated_by, kept.ip_address) == (
        world.a,
        world.a,
        "203.0.113.9",
    )
    assert kept.deleted_data_summary is None
    async with world.maker() as s:
        assert await s.scalar(select(User.id).where(User.user_id == world.a)) is not None


# ---------------------------------------------------------------------------
# #3222: the subject's own earlier requests
# ---------------------------------------------------------------------------


async def test_the_subjects_closed_requests_lose_its_ids(world: World) -> None:
    """U cancelled a request of their own, and an admin's request for U
    failed before its Postgres step; U's erasure then completes. Both rows
    lose U's id, IP and user agent (the admin's id stays); status, times,
    reason and the retry block are kept; the salt is stamped; the admin
    list finds them by the pseudonym only."""
    now = utcnow()
    retry = {"attempts": 1, "step": "vector_store", "error_class": "QdrantError"}
    cancelled = _row(
        world.u,
        world.u,
        STATUS_CANCELLED,
        is_self_service=True,
        requested_at=now - timedelta(days=9),
        cancelled_at=now - timedelta(days=8),
        ip_address="203.0.113.7",
        user_agent="agent/1",
    )
    failed = _row(
        world.u,
        world.c,
        STATUS_FAILED,
        requested_at=now - timedelta(days=7),
        started_at=now - timedelta(days=6),
        failure_reason="vector_store_unavailable after 3 attempts",
        deleted_data_summary={"retry": retry},
        ip_address="203.0.113.8",
        user_agent="agent/2",
    )
    async with world.maker() as s:
        s.add_all([cancelled, failed])
        await s.commit()
    pseudonym = erasure_pseudonym(world.u)
    # the times as stored, to compare with after the erasure
    cancelled, failed = [await _request(world, r.id) for r in (cancelled, failed)]

    await _force_erase(world, world.u, world.a)

    row = await _request(world, cancelled.id)
    assert (row.user_id, row.initiated_by, row.ip_address, row.user_agent) == (
        pseudonym,
        pseudonym,
        None,
        None,
    )
    assert (row.status, row.requested_at, row.cancelled_at) == (
        STATUS_CANCELLED,
        cancelled.requested_at,
        cancelled.cancelled_at,
    )
    assert row.deleted_data_summary == {NOTE_PSEUDONYM_SALT_KEY: pseudonym_salt_fingerprint()}
    row = await _request(world, failed.id)
    assert (row.user_id, row.initiated_by, row.ip_address, row.user_agent) == (
        pseudonym,
        world.c,
        None,
        None,
    )
    assert (row.status, row.started_at, row.failure_reason) == (
        STATUS_FAILED,
        failed.started_at,
        "vector_store_unavailable after 3 attempts",
    )
    assert row.deleted_data_summary == {
        "retry": retry,
        NOTE_PSEUDONYM_SALT_KEY: pseudonym_salt_fingerprint(),
    }
    assert await _earlier_count(world, world.u) == 2
    assert await _initiators_count(world, world.u) == 0

    async with world.maker() as s:
        raw = await list_erasure_requests(
            admin={"user_id": world.c},
            status=None,
            user_id=world.u,
            is_self_service=None,
            limit=50,
            offset=0,
            db=s,
        )
        page = await list_erasure_requests(
            admin={"user_id": world.c},
            status=None,
            user_id=pseudonym,
            is_self_service=None,
            limit=50,
            offset=0,
            db=s,
        )
    assert raw.total == 0
    assert {item.request_id for item in page.items} >= {cancelled.id, failed.id}
    by_id = {item.request_id: item for item in page.items}
    assert by_id[failed.id].failure_kind == "vector_store_unavailable"
    assert by_id[failed.id].retry is not None and by_id[failed.id].retry.attempts == 1
    assert by_id[cancelled.id].failure_kind is None
    assert world.u not in page.model_dump_json()


async def test_a_closed_requests_free_text_reason_is_replaced(world: World) -> None:
    """#3222 review: a reason with an exception text can name the account
    (a database error before ``hide_parameters``), so a pseudonymized closed
    row keeps a structured reason only: a free text becomes the neutral
    marker (``other``), a vector-store reason keeps its prefix and attempt
    count, the billing / transfer / lock reasons stay as written."""
    u = world.u
    billing = (
        "billing_contract_active: workspace_ids=w1. Cancel the subscription and wait for "
        "the contract period to end, then create a new erasure request."
    )
    transfer = "workspace_transfer_required: workspace_id=w2 member_count=3. Promote another."
    lock = (
        "lock_conflict after 4 attempts: postgres: LockNotAvailable "
        "(another operation held the account's rows)"
    )
    reasons = {
        "free": f"(sqlalchemy.exc.IntegrityError) boom [parameters: ('{u}', 1)]",
        "vector": f"vector_store_unavailable after 4 attempts: QdrantError for {u}\nmore",
        "billing": billing,
        "transfer": transfer,
        "lock": lock,
    }
    rows = {
        key: _row(u, world.c, STATUS_FAILED, failure_reason=reason)
        for key, reason in reasons.items()
    }
    async with world.maker() as s:
        s.add_all(rows.values())
        await s.commit()

    await _force_erase(world, u, world.a)

    stored = {key: (await _request(world, row.id)).failure_reason for key, row in rows.items()}
    assert stored == {
        "free": FAILURE_REASON_REMOVED,
        "vector": "vector_store_unavailable after 4 attempts",
        "billing": billing,
        "transfer": transfer,
        "lock": lock,
    }
    assert all(u not in reason for reason in stored.values())
    assert failure_kind_of(STATUS_FAILED, stored["free"]) == "other"
    assert failure_kind_of(STATUS_FAILED, stored["vector"]) == "vector_store_unavailable"
    assert await _earlier_count(world, u) == len(rows)


async def test_a_request_that_failed_after_its_postgres_step_is_left(world: World) -> None:
    """A raw ``failed`` row with ``postgres`` in its summary (a failure
    before v0.124.0, ``unrepaired_erasure``) belongs to the re-run's
    ``_repair``: pseudonymizing it here would make ``erased_pseudonyms``
    hash a hash."""
    unrepaired = _row(
        world.u,
        world.a,
        STATUS_FAILED,
        requested_at=utcnow() - timedelta(days=9),
        failure_reason="boom",
        deleted_data_summary={"postgres": {"memories": 0}},
        ip_address="203.0.113.7",
    )
    async with world.maker() as s:
        s.add(unrepaired)
        await s.commit()

    await _force_erase(world, world.u, world.b)

    row = await _request(world, unrepaired.id)
    assert (row.user_id, row.initiated_by, row.ip_address, row.failure_reason) == (
        world.u,
        world.a,
        "203.0.113.7",
        "boom",
    )
    assert row.deleted_data_summary == {"postgres": {"memories": 0}}
    assert await _earlier_count(world, world.u) == 0


async def test_an_open_request_of_the_subject_is_left_to_the_sweep(world: World) -> None:
    """The run's own row was failed by a newer claim before its Postgres
    step, and U filed again (``cooling_off``): the run leaves both rows to
    their own writers (its own row is never a closed row), and the sweep
    closes the open one once U's row is gone, hashing the raw id once."""
    now = utcnow()
    own = _row(
        world.u,
        world.a,
        STATUS_FAILED,
        requested_at=now - timedelta(days=9),
        started_at=now - timedelta(hours=2),
        failure_reason="stale",
    )
    again = _row(
        world.u,
        world.u,
        STATUS_COOLING_OFF,
        is_self_service=True,
        requested_at=now - timedelta(days=8),
        scheduled_for=now - timedelta(minutes=1),
        ip_address="203.0.113.7",
    )
    async with world.maker() as s:
        s.add_all([own, again])
        await s.commit()

    async with world.maker() as db:
        target = await db.scalar(select(User).where(User.user_id == world.u))
        erased = await AccountErasureService(db)._delete_postgres(target, request_id=own.id)
    assert erased.counts["earlier_erasure_requests_pseudonymized"] == 0

    row = await _request(world, own.id)
    assert (row.user_id, row.status) == (world.u, STATUS_FAILED)
    row = await _request(world, again.id)
    assert (row.user_id, row.status, row.ip_address) == (
        world.u,
        STATUS_COOLING_OFF,
        "203.0.113.7",
    )

    async with world.maker() as db:
        await AccountErasureService(db).sweep_pending_erasures()

    row = await _request(world, again.id)
    assert row.status == STATUS_COMPLETE
    assert (row.user_id, row.initiated_by, row.ip_address) == (
        erasure_pseudonym(world.u),
        erasure_pseudonym(world.u),
        None,
    )


# ---------------------------------------------------------------------------
# #3222 review: a filing that raced the erasure, reclaimed by the sweep
# ---------------------------------------------------------------------------


def _stale_pending(user_id: str, **values: Any) -> ErasureRequest:
    """A self-service filing whose confirm token has expired (the sweep
    cancels it)."""
    return _row(
        user_id,
        user_id,
        STATUS_PENDING,
        is_self_service=True,
        requested_at=utcnow() - timedelta(hours=2),
        confirm_token_hash="3" * 64,
        ip_address="203.0.113.7",
        user_agent="agent/1",
        **values,
    )


async def test_a_filing_that_raced_the_erasure_is_pseudonymized_when_reclaimed(
    world: World,
) -> None:
    """U filed a self-service request while their erasure ran (the INSERT
    landed after ``_finalize``): the row is ``pending``, so the erasure left
    it. The sweep that cancels it once its token expires also pseudonymizes
    it; a live member's stale filing is cancelled as before, raw."""
    await _force_erase(world, world.u, world.a)
    raced = _stale_pending(world.u)
    live = _stale_pending(world.b)
    async with world.maker() as s:
        s.add_all([raced, live])
        await s.commit()

    async with world.maker() as db:
        await AccountErasureService(db).sweep_pending_erasures()

    pseudonym = erasure_pseudonym(world.u)
    row = await _request(world, raced.id)
    assert row.status == STATUS_CANCELLED and row.cancelled_at is not None
    assert (row.user_id, row.initiated_by, row.ip_address, row.user_agent) == (
        pseudonym,
        pseudonym,
        None,
        None,
    )
    assert row.deleted_data_summary == {NOTE_PSEUDONYM_SALT_KEY: pseudonym_salt_fingerprint()}
    row = await _request(world, live.id)
    assert row.status == STATUS_CANCELLED
    assert (row.user_id, row.initiated_by, row.ip_address, row.user_agent) == (
        world.b,
        world.b,
        "203.0.113.7",
        "agent/1",
    )
    assert row.deleted_data_summary is None


async def test_a_reclaimed_filing_of_a_reregistered_account_stays_raw(world: World) -> None:
    """U was erased and signed up again with the same id: the new account's
    stale filing is the new account's and is cancelled raw."""
    await _force_erase(world, world.u, world.a)
    async with world.maker() as s:
        s.add(User(user_id=world.u, email="again@example.com", role="user"))
        await s.commit()
    filing = _stale_pending(world.u)
    async with world.maker() as s:
        s.add(filing)
        await s.commit()

    async with world.maker() as db:
        await AccountErasureService(db).sweep_pending_erasures()

    row = await _request(world, filing.id)
    assert row.status == STATUS_CANCELLED
    assert (row.user_id, row.ip_address) == (world.u, "203.0.113.7")
    assert row.deleted_data_summary is None


async def test_a_filing_next_to_an_unrepaired_erasure_is_pseudonymized_when_reclaimed(
    world: World,
) -> None:
    """U's erasure failed after its Postgres step on a version before
    v0.124.0 (``unrepaired_erasure``: raw id, ``postgres``, no marker) and
    a filing of U's was left behind: the raw row is enough to know U was
    erased, before the re-run repairs it."""
    unrepaired = _row(
        world.u,
        world.a,
        STATUS_FAILED,
        requested_at=utcnow() - timedelta(hours=3),
        started_at=utcnow() - timedelta(hours=2),
        failure_reason="boom",
        deleted_data_summary={"postgres": {"memories": 0}},
    )
    raced = _stale_pending(world.u)
    async with world.maker() as s:
        await s.execute(delete(User).where(User.user_id == world.u))
        s.add_all([unrepaired, raced])
        await s.commit()

    async with world.maker() as db:
        await AccountErasureService(db).sweep_pending_erasures()

    row = await _request(world, raced.id)
    assert row.status == STATUS_CANCELLED
    assert (row.user_id, row.initiated_by, row.ip_address) == (
        erasure_pseudonym(world.u),
        erasure_pseudonym(world.u),
        None,
    )
    row = await _request(world, unrepaired.id)
    assert (row.user_id, row.status) == (world.u, STATUS_FAILED)
