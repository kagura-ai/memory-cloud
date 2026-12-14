"""Account erasure after an ``audit_logs`` purge (#3166).

The purge deletes rows older than ``AUDIT_LOG_RETENTION_DAYS``. The erasure
reads old rows to rebuild which addresses a subject held and when (#2359):
the e-mail sync rows (kept by the purge), the plaintext of former addresses,
and, for a re-run, the subject's first audit row as the start of a tenure.
Addresses at audit metadata keys (#3168) are found and recovered from the
rows that hold them; a purged row has nothing left to rewrite. These tests purge first and then erase, and check that no row the purge left
still names an address of the subject: the purge may remove old mentions, it
must not leave younger ones raw.

Rows are written at fixed times (``T0`` of ``test_audit_email_holdings_db``);
the purge runs at ``at(300)`` with 90 days, so its cut-off is ``at(210)``.
"""

# ruff: noqa: F811 — the ``world`` fixture is shared with test_audit_email_holdings_db

from __future__ import annotations

import uuid
from datetime import UTC

import pytest
from sqlalchemy import delete, select

from models.auth import AuditLog, User
from models.erasure import ErasureRequest
from tasks.audit_log_tasks import purge_audit_logs
from tests.integration.test_audit_address_metadata_db import (
    FORCE,
    INVITE,
    _carriers,
    _erased_since_v0134,
    _force,
    _invite,
    _rows,
)
from tests.integration.test_audit_email_holdings_db import (
    World,
    _maker,
    _p,
    _run,
    at,
    world,  # noqa: F401 — a pytest fixture, used by name (the tests' ``world`` argument)
)
from utils.hashing import sha256_hex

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


async def _interrupted_before_the_audit_step(
    world: World, sub: str, email: str, *, unrepaired: bool
) -> uuid.UUID:
    """What an erasure interrupted after its Postgres commit and before its
    audit-log step left (v0.124.x or before, #2287): the user row gone, the
    account's own rows still carrying its id. Its request is finalized (it
    stores the pseudonym) or, before v0.124.0, failed and not repaired yet
    (it stores the account id)."""
    async with _maker(world.engine)() as db:
        await db.execute(delete(User).where(User.user_id == sub))
        request = ErasureRequest(
            id=uuid.uuid4(),
            user_id=sub if unrepaired else _p(sub),
            user_email_hash=sha256_hex(email),
            initiated_by="admin-x",
            is_self_service=False,
            reason_code="other",
            status="failed" if unrepaired else "complete",
            failure_reason="redis: ConnectionError" if unrepaired else None,
            completed_at=None if unrepaired else at(280).replace(tzinfo=UTC),
            started_at=at(280).replace(tzinfo=UTC),
            deleted_data_summary={"postgres": {"memories_scrubbed": 0}},
        )
        db.add(request)
        await db.commit()
    world.requests.append(request.id)
    return request.id


@pytest.mark.parametrize("unrepaired", [False, True], ids=["finalized", "unrepaired"])
async def test_rerun_after_a_purge_finds_the_start_of_an_interrupted_erasure(
    world: World, capsys: pytest.CaptureFixture[str], unrepaired: bool
) -> None:
    """Review of #3180: S's erasure stopped before its audit-log step, so S's
    own rows still carry S's account id, not the pseudonym. The purge keeps
    them (the id is an erased account's, from the erasure requests): the
    re-run starts S's tenure at the first of them, pseudonymizes them and the
    younger mention of S's address."""
    s, admin = world.sub("s"), world.sub("admin")
    y = world.email("y")
    await world.user(s, y, at(0))
    own = await world.row(s, y, "workspace:w", at(5), action="member_add")
    about = await world.row(admin, "admin@example.com", f"user:{y}", at(250))
    request = await _interrupted_before_the_audit_step(world, s, y, unrepaired=unrepaired)

    await _purge(world)
    assert own in await _surviving(world)

    assert await _run(world.engine, ["--request", str(request), "--apply", "--yes"]) == 0
    out = capsys.readouterr().out
    assert "not recovered" not in out

    survivors = await _surviving(world)
    assert survivors[own][0] == _p(s)
    assert survivors[about][1:] == ("admin@example.com", f"user:{_p(y)}")
    assert not any(_names(values, y, s) for values in survivors.values())


async def _metadata_world(world: World) -> tuple[str, str, int, int, int]:
    """S held x from day 0. An invitation typed as ``X`` (day 1) and a
    force transfer S initiated (day 8) are older than the cut-off; a second
    invitation (day 240) and force transfer (day 250) are younger. Only the
    address keys name x on the admin rows."""
    s, inviter, approver = world.sub("s"), world.sub("inviter"), world.sub("approver")
    x = world.email("x")
    await world.user(s, x, at(0))
    await world.row(
        inviter,
        "admin@example.com",
        "workspace:w",
        at(1),
        action=INVITE,
        user_metadata=_invite(x.upper()),
    )
    own = await world.row(s, x, "workspace:w", at(5), action="member_add")
    await world.row(
        approver,
        "approver@example.com",
        "workspace:w",
        at(8),
        action=FORCE,
        user_metadata=_force(s, x, approver),
    )
    invited = await world.row(
        inviter,
        "admin@example.com",
        "workspace:w",
        at(240),
        action=INVITE,
        user_metadata=_invite(x.upper()),
    )
    forced = await world.row(
        approver,
        "approver@example.com",
        "workspace:w",
        at(250),
        action=FORCE,
        user_metadata=_force(s, x, approver),
    )
    return s, x, own, invited, forced


async def test_live_erasure_after_a_purge_rewrites_the_younger_metadata_addresses(
    world: World,
) -> None:
    """The purge removed the old invitation, force transfer and S's own row
    (S is not erased yet); the erasure rewrites the younger admin rows and
    counts nothing as kept."""
    s, x, _own, invited, forced = await _metadata_world(world)

    await _purge(world)
    assert set(await _surviving(world)) == {invited, forced}

    counts = await world.live_erasure(s)

    assert counts["audit_mentions_pseudonymized"] == 2
    assert counts["audit_mentions_kept"] == 0
    invited_row, forced_row = await _rows(world, invited, forced)
    assert invited_row.user_metadata["target"] == _p(x)
    assert forced_row.user_metadata["initiated_by_email"] == _p(x)
    assert await _carriers(world, x) == []


async def test_rerun_after_a_purge_recovers_an_address_from_a_younger_metadata_row(
    world: World, capsys: pytest.CaptureFixture[str]
) -> None:
    """An erasure since v0.134.0 and before #3168 left x only at the address
    keys. The purge removed the old rows that held it; the re-run recovers
    the plaintext from the younger rows (the request's sha256) and rewrites
    them: a purge removes a plaintext only with the rows it would rewrite."""
    s, x, own, invited, forced = await _metadata_world(world)
    await _erased_since_v0134(world, s, x)
    request = await world.request(s, x, at(280))

    await _purge(world)
    assert set(await _surviving(world)) == {own, invited, forced}

    assert await _run(world.engine, ["--request", str(request), "--apply", "--yes"]) == 0
    out = capsys.readouterr().out
    assert "not recovered" not in out and "kept" not in out

    invited_row, forced_row = await _rows(world, invited, forced)
    assert invited_row.user_metadata["target"] == _p(x)
    assert forced_row.user_metadata["initiated_by_email"] == _p(x)
    assert await _carriers(world, x) == []
