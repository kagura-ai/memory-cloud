"""Account erasure after an ``audit_logs`` purge (#3166).

The purge deletes rows older than ``AUDIT_LOG_RETENTION_DAYS``. The erasure
reads old rows to rebuild which addresses a subject held and when (#2359):
the e-mail sync rows (kept by the purge), the plaintext of former addresses,
and, for a re-run, the subject's first audit row as the start of a tenure.
These tests purge first and then erase, and check that no row the purge left
still names an address of the subject: the purge may remove old mentions, it
must not leave younger ones raw.

Rows are written at fixed times (``T0`` of ``test_audit_email_holdings_db``);
the purge runs at ``at(300)`` with 90 days, so its cut-off is ``at(210)``.
"""

# ruff: noqa: F811 — the ``world`` fixture is shared with test_audit_email_holdings_db

from __future__ import annotations

from datetime import UTC

import pytest
from sqlalchemy import select

from models.auth import AuditLog
from tasks.audit_log_tasks import purge_audit_logs
from tests.integration.test_audit_email_holdings_db import (  # noqa: F401
    World,
    _maker,
    _p,
    _run,
    at,
    world,
)

pytestmark = pytest.mark.asyncio(loop_scope="session")

PURGE_AT = at(300).replace(tzinfo=UTC)


async def _purge(world: World) -> None:
    async with _maker(world.engine)() as db:
        await purge_audit_logs(db, PURGE_AT, days=90)


async def _surviving(world: World) -> dict[int, tuple[str, str, str]]:
    """The test's rows the purge left: ``id → (user_id, user_email, resource)``."""
    async with _maker(world.engine)() as db:
        rows = (
            await db.execute(
                select(AuditLog.id, AuditLog.user_id, AuditLog.user_email, AuditLog.resource).where(
                    AuditLog.id.in_(world.rows)
                )
            )
        ).all()
    return {row.id: (row.user_id, row.user_email, row.resource) for row in rows}


def _names(values: tuple[str, str, str], *addresses: str) -> bool:
    return any(address in value for value in values for address in addresses)


async def test_live_erasure_after_a_purge_leaves_no_address_on_a_surviving_row(
    world: World,
) -> None:
    """S held x, synced to y at day 180 (older than the cut-off: the sync row
    is kept). Every row naming x is older than the cut-off and purged; the
    rows naming y after the change survive and are rewritten."""
    s, admin = world.sub("s"), world.sub("admin")
    x, y = world.email("x"), world.email("y")
    await world.user(s, y, at(0))
    await world.row(s, x, "workspace:w", at(5), action="member_add")
    await world.row(admin, "admin@example.com", f"user:{x}", at(10))
    sync = await world.sync(s, x, y, at(180))
    await world.row(admin, "admin@example.com", f"user:{y}", at(200))
    about_y = await world.row(admin, "admin@example.com", f"user:{y}", at(250))
    own_y = await world.row(s, y, "workspace:w", at(260), action="member_add")

    await _purge(world)
    survivors = await _surviving(world)
    assert set(survivors) == {sync, about_y, own_y}

    await world.live_erasure(s)

    survivors = await _surviving(world)
    assert survivors[about_y][1:] == ("admin@example.com", f"user:{_p(y)}")
    assert survivors[own_y][1] == _p(y)
    assert not any(_names(values, x, y, s) for values in survivors.values())


async def test_rerun_after_a_purge_finds_the_tenure_start(
    world: World, capsys: pytest.CaptureFixture[str]
) -> None:
    """An erasure from before #2287 left an admin's mention of S's address
    raw. S's own rows are all older than the cut-off. The re-run starts S's
    tenure at S's first audit row: the purge must keep it (S's rows carry
    the erasure pseudonym), or the younger mention stays raw and the address
    is counted as not recovered."""
    s, admin = world.sub("s"), world.sub("admin")
    y = world.email("y")
    await world.user(s, y, at(0))
    own = await world.row(s, y, "workspace:w", at(5), action="member_add")
    about = await world.row(admin, "admin@example.com", f"user:{y}", at(250))
    await world.erased_before_the_fix(s)
    request = await world.request(s, y, at(280))

    await _purge(world)
    assert own in await _surviving(world)

    assert await _run(world.engine, ["--request", str(request), "--apply", "--yes"]) == 0
    out = capsys.readouterr().out
    assert "not recovered" not in out

    survivors = await _surviving(world)
    assert survivors[about][1:] == ("admin@example.com", f"user:{_p(y)}")
    assert not any(_names(values, y, s) for values in survivors.values())
