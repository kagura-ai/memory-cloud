"""Account erasure and the sign-in rows (#3164).

The account's own sign-in rows are covered by the audit step every row of
the account goes through (``user_id`` pseudonymized, IP address and user
agent cleared). A failed attempt whose identifier named no account is stored
as ``anonymous`` with a keyed hash of what was typed: the erasure clears the
request metadata of those whose hash is one of the subject's addresses or its
login id, and of no other.

A row of the account that a queued job writes (the writes run off the
request path) is not written once the erasure deleted the account, and waits
for an erasure that holds the account's user row: it never brings the raw
account id, IP address or user agent back after the audit sweep.
"""

from __future__ import annotations

import asyncio
import uuid
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from models.auth import AuditLog, User
from services import sign_in_records as sir
from services.account_erasure_service import AccountErasureService
from services.audit_log_catalog import SIGN_IN_FAILED_ACTION, SIGN_IN_SUCCEEDED_ACTION
from services.erasure_details import erasure_pseudonym
from tests.integration.test_audit_email_holdings_db import (
    World,
    _maker,
    at,
    # A pytest fixture: imported so that pytest finds it, used only as a test
    # argument (which the unused-import check does not see).
    world,  # noqa: F401
)

pytestmark = pytest.mark.asyncio(loop_scope="session")


async def _row(w: World, row_id: int) -> AuditLog:
    async with _maker(w.engine)() as db:
        return (await db.execute(select(AuditLog).where(AuditLog.id == row_id))).scalar_one()


async def test_erasure_clears_the_subjects_sign_in_rows(world: World) -> None:  # noqa: F811
    s = world.sub("s")
    x = world.email("x")
    login_id = f"login-{uuid.uuid4().hex[:6]}"
    await world.user(s, x, at(0))
    async with _maker(world.engine)() as db:
        user = (await db.execute(select(User).where(User.user_id == s))).scalar_one()
        user.login_id = login_id
        await db.commit()

    own = await world.row(
        s,
        sir.SELF_SERVICE_EMAIL,
        "sign_in:password",
        at(1),
        action=SIGN_IN_SUCCEEDED_ACTION,
        user_metadata={"method": "password"},
    )
    typed_address = await world.row(
        sir.ANONYMOUS_ACTOR,
        sir.SELF_SERVICE_EMAIL,
        "sign_in:password",
        at(2),
        action=SIGN_IN_FAILED_ACTION,
        new_value_hash=sir.identifier_hash(x.upper()),
        user_metadata={"method": "password", "reason": "invalid_credentials", "count": 2},
    )
    typed_login = await world.row(
        sir.ANONYMOUS_ACTOR,
        sir.SELF_SERVICE_EMAIL,
        "sign_in:password",
        at(3),
        action=SIGN_IN_FAILED_ACTION,
        new_value_hash=sir.identifier_hash(login_id),
        user_metadata={"method": "password", "reason": "invalid_credentials", "count": 1},
    )
    someone_else = await world.row(
        sir.ANONYMOUS_ACTOR,
        sir.SELF_SERVICE_EMAIL,
        "sign_in:password",
        at(4),
        action=SIGN_IN_FAILED_ACTION,
        new_value_hash=sir.identifier_hash(world.email("other")),
        user_metadata={"method": "password", "reason": "invalid_credentials", "count": 1},
    )

    counts = await world.live_erasure(s)

    assert counts["audit_sign_in_attempts_cleared"] == 2
    mine = await _row(world, own)
    assert mine.user_id == erasure_pseudonym(s)
    assert (mine.ip_address, mine.user_agent) == (None, None)
    for row_id in (typed_address, typed_login):
        row = await _row(world, row_id)
        assert (row.ip_address, row.user_agent) == (None, None)
        # The row stays: its action, time and hash are kept.
        assert row.action == SIGN_IN_FAILED_ACTION and row.new_value_hash
    other = await _row(world, someone_else)
    assert (other.ip_address, other.user_agent) == ("192.0.2.9", "agent")

    # Idempotent: nothing left to clear.
    async with _maker(world.engine)() as db:
        from services.erasure_details import clear_anonymous_sign_in_metadata

        assert await clear_anonymous_sign_in_metadata(db, [x, login_id]) == 0


# --- a queued write and the erasure (review of #3182) --------------------------------------


def _jobs(monkeypatch, w: World, sign_in_sink) -> list:
    """Run the real ``_insert`` against the test's engine; keep the queued jobs."""

    async def get_db():
        async with _maker(w.engine)() as db:
            yield db
            await db.commit()

    monkeypatch.setattr(sir, "get_db", get_db)
    monkeypatch.setattr(sir, "_insert", sign_in_sink.real["_insert"])
    jobs: list = []

    async def keep(job):
        jobs.append(job)

    monkeypatch.setattr(sir, "_schedule", keep)
    return jobs


async def _erase(w: World, sub: str, *, commit: bool = True) -> AsyncSession:
    """The erasure's Postgres step for ``sub``: user row locked, audit sweep, delete."""
    db = _maker(w.engine)()
    user = (
        await db.execute(select(User).where(User.user_id == sub).with_for_update())
    ).scalar_one()
    await AccountErasureService(db, MagicMock())._pseudonymize_audit_logs(user)
    await db.delete(user)
    await db.flush()
    if commit:
        await db.commit()
        await db.close()
    return db


async def _raw_rows(w: World, sub: str) -> list[AuditLog]:
    async with _maker(w.engine)() as db:
        return list((await db.execute(select(AuditLog).where(AuditLog.user_id == sub))).scalars())


async def test_a_write_queued_before_the_erasure_is_not_written_after_it(
    world: World,  # noqa: F811
    sign_in_sink,
    monkeypatch,
) -> None:
    s = world.sub("q")
    await world.user(s, world.email("q"), at(0))
    jobs = _jobs(monkeypatch, world, sign_in_sink)
    request = SimpleNamespace(
        client=SimpleNamespace(host="192.0.2.77"), headers={"user-agent": "ua"}
    )
    await sir.record_success(request, user_id=s, method="password")
    await sir.record_failure(request, method="password", reason="invalid_credentials", user_id=s)
    await sir.record_lockout(request, method="password", user_id=s)
    assert len(jobs) == 3

    await _erase(world, s)
    for job in jobs:
        await job()

    assert await _raw_rows(world, s) == []
    # The failure's claim was given back, not left pointing at no row.
    assert not [v for k, v in sign_in_sink.redis.items() if k.endswith(":row")]


async def test_a_write_waits_for_a_running_erasure_then_is_not_written(
    world: World,  # noqa: F811
    sign_in_sink,
    monkeypatch,
) -> None:
    s = world.sub("w")
    await world.user(s, world.email("w"), at(0))
    jobs = _jobs(monkeypatch, world, sign_in_sink)
    await sir.record_success(None, user_id=s, method="passkey")
    (job,) = jobs

    erasure = await _erase(world, s, commit=False)
    try:
        write = asyncio.create_task(job())
        await asyncio.sleep(0.3)
        # Held by the erasure's lock on the user row.
        assert not write.done()
        await erasure.commit()
    finally:
        await erasure.close()
    await asyncio.wait_for(write, timeout=10)

    assert await _raw_rows(world, s) == []


async def test_a_write_before_the_erasure_is_swept_by_it(
    world: World,  # noqa: F811
    sign_in_sink,
    monkeypatch,
) -> None:
    s = world.sub("b")
    await world.user(s, world.email("b"), at(0))
    jobs = _jobs(monkeypatch, world, sign_in_sink)
    await sir.record_success(None, user_id=s, method="passkey")
    for job in jobs:
        await job()
    (row,) = await _raw_rows(world, s)
    world.rows.append(row.id)

    await _erase(world, s)

    assert await _raw_rows(world, s) == []
    swept = await _row(world, row.id)
    assert swept.user_id == erasure_pseudonym(s)
    assert (swept.ip_address, swept.user_agent) == (None, None)
