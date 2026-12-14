"""Account erasure and the sign-in rows (#3164).

The account's own sign-in rows are covered by the audit step every row of
the account goes through (``user_id`` pseudonymized, IP address and user
agent cleared). A failed attempt whose identifier named no account is stored
as ``anonymous`` with a keyed hash of what was typed: the erasure clears the
request metadata of those whose hash is one of the subject's addresses or its
login id, and of no other.
"""

from __future__ import annotations

import uuid

import pytest
from sqlalchemy import select

from models.auth import AuditLog
from services import sign_in_records as sir
from services.audit_log_catalog import SIGN_IN_FAILED_ACTION, SIGN_IN_SUCCEEDED_ACTION
from services.erasure_details import erasure_pseudonym
from tests.integration.test_audit_email_holdings_db import (  # noqa: F401  (fixture)
    World,
    _maker,
    at,
    world,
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
        from models.auth import User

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
