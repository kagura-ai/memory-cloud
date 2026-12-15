"""#3168: e-mail addresses at audit metadata keys follow the erasure.

``workspace_invitation_created`` rows written before v0.203.0 hold the
invitee's address, as typed, at ``target``; ``promoted_by``, ``demoted_by``
and ``assigned_by`` hold the acting admin's address (the row's
``user_email``); a dual-control force transfer holds its initiator's at
``initiated_by_email``. The live erasure
(``AccountErasureService._pseudonymize_audit_logs``) and the re-run
(``cli.reprocess_erasures``) rewrite them to the address's pseudonym while
the subject held the address, the invitee key also before (an invitation is
normally written before the invitee signs up). The rows are written at
fixed times (``World`` of ``test_audit_email_holdings_db``).
"""

from __future__ import annotations

import uuid
from collections.abc import AsyncIterator
from typing import Any
from unittest.mock import patch

import pytest
import pytest_asyncio
from sqlalchemy import Text, cast, delete, func, select, update
from sqlalchemy.ext.asyncio import AsyncEngine

from cli import reprocess_erasures as cli
from models.auth import AuditLog, User
from models.erasure import ErasureRequest
from services.erasure_details import erasure_pseudonym
from tests.integration.test_audit_email_holdings_db import (
    _SALT,
    World,
    _lines,
    _p,
    _run,
    at,
)

pytestmark = pytest.mark.asyncio(loop_scope="session")

INVITE = "workspace_invitation_created"
FORCE = "workspace_ownership_force_transfer"
ADMIN_EMAIL = "admin@example.com"


@pytest_asyncio.fixture(loop_scope="session")
async def world(async_engine: AsyncEngine) -> AsyncIterator[World]:
    """``test_audit_email_holdings_db``'s world: its rows removed afterwards."""
    w = World(async_engine, uuid.uuid4().hex[:8])
    try:
        with patch("services.account_erasure_service._audit_salt", return_value=_SALT):
            yield w
    finally:
        with patch("services.account_erasure_service._audit_salt", return_value=_SALT):
            pseudonyms = [erasure_pseudonym(s) for s in w.subs]
        async with async_engine.connect() as conn:
            await conn.execute(
                delete(AuditLog).where(
                    AuditLog.id.in_(w.rows)
                    | AuditLog.user_id.in_(pseudonyms)
                    | AuditLog.user_id.in_(w.subs)
                )
            )
            await conn.execute(delete(ErasureRequest).where(ErasureRequest.id.in_(w.requests)))
            await conn.execute(delete(User).where(User.user_id.in_(w.users)))
            await conn.commit()


def _invite(target: str) -> dict[str, Any]:
    """An API-key principal's invitation row before v0.203.0 (#1164)."""
    return {
        "workspace_id": "ws-3168",
        "target": target,
        "via": "api_key",
        "key_prefix": "kgr_3168",
        "role": "member",
    }


def _force(initiator: str, email: str, approver: str) -> dict[str, Any]:
    """``WorkspaceOwnershipService.approve_force_transfer``'s row."""
    return {
        "break_glass": True,
        "previous_owner_id": "owner-3168",
        "new_owner_id": "new-owner-3168",
        "dual_control": True,
        "force_transfer_request_id": "req-3168",
        "initiated_by_user_id": initiator,
        "initiated_by_email": email,
        "approved_by_user_id": approver,
    }


async def _rows(world: World, *ids: int) -> list[AuditLog]:
    async with world.engine.connect() as conn:
        found = {
            row.id: row
            for row in (await conn.execute(select(AuditLog.__table__).where(AuditLog.id.in_(ids))))
        }
    return [found[i] for i in ids]


async def _carriers(world: World, address: str) -> list[int]:
    """The rows of the test whose columns or JSON text contain ``address``,
    in any casing (the issue's acceptance check)."""
    needle = f"%{address.lower()}%"
    columns = (
        AuditLog.user_id,
        AuditLog.user_email,
        AuditLog.resource,
        AuditLog.ip_address,
        AuditLog.user_agent,
        AuditLog.old_value_hash,
        AuditLog.new_value_hash,
        cast(AuditLog.user_metadata, Text),
    )
    async with world.engine.connect() as conn:
        return list(
            (
                await conn.execute(
                    select(AuditLog.id).where(
                        AuditLog.id.in_(world.rows),
                        func.lower(func.concat_ws("|", *columns)).like(needle),
                    )
                )
            ).scalars()
        )


# ---------------------------------------------------------------------------
# the live erasure
# ---------------------------------------------------------------------------


async def test_the_live_erasure_leaves_the_address_in_no_audit_row(world: World) -> None:
    """(a) an invitation before sign-up, typed in another casing, (b) the
    force-transfer initiator, (c) promote / demote / role_assign by the
    subject, and (f) afterwards no column and no JSON text of any row
    contains the address. Everything else on the rows stays."""
    s, inviter, approver, member = (
        world.sub("s"),
        world.sub("inviter"),
        world.sub("approver"),
        world.sub("member"),
    )
    x = world.email("x")
    typed = x.upper()
    await world.user(s, x, at(5))
    invited = await world.row(
        inviter,
        ADMIN_EMAIL,
        "workspace:ws-3168",
        at(1),
        action=INVITE,
        user_metadata=_invite(typed),
    )
    own = await world.row(s, x, "workspace:w", at(6), action="member_add")
    forced = await world.row(
        approver,
        "approver@example.com",
        "workspace:ws-3168",
        at(8),
        action=FORCE,
        user_metadata=_force(s, x, approver),
    )
    promote = await world.row(
        member,
        x,
        f"user:{world.email('member')}",
        at(9),
        action="system_admin_promote",
        user_metadata={"promoted_by": x, "is_initial_admin": False},
    )
    demote = await world.row(
        member,
        x,
        f"user:{world.email('member')}",
        at(10),
        action="system_admin_demote",
        user_metadata={"demoted_by": x, "was_initial_admin": False},
    )
    assign = await world.row(
        member,
        x,
        f"user:{world.email('member')}",
        at(11),
        action="role_assign",
        user_metadata={"assigned_by": x},
    )

    counts = await world.live_erasure(s)

    # the own row, then 5 mentions: 3 by user_email (and their key), 2 by key alone
    assert counts == {
        "audit_logs_pseudonymized": 1,
        "audit_mentions_pseudonymized": 5,
        "audit_mentions_kept": 0,
        "audit_addresses_not_recovered": 0,
        "audit_sign_in_attempts_cleared": 0,
    }
    invited_row, forced_row, promote_row, demote_row, assign_row = await _rows(
        world, invited, forced, promote, demote, assign
    )
    # (a) the canonical address's pseudonym, not the typed casing's
    assert invited_row.user_metadata == {**_invite(typed), "target": _p(x)}
    assert (invited_row.user_id, invited_row.user_email) == (inviter, ADMIN_EMAIL)
    assert (invited_row.ip_address, invited_row.user_agent) == ("192.0.2.9", "agent")
    # (b) the initiator's id and address; the approver's columns stay
    assert forced_row.user_metadata == {
        **_force(s, x, approver),
        "initiated_by_user_id": _p(s),
        "initiated_by_email": _p(x),
    }
    assert (forced_row.user_id, forced_row.user_email) == (approver, "approver@example.com")
    assert (forced_row.ip_address, forced_row.user_agent) == ("192.0.2.9", "agent")
    # (c) one pseudonym in user_email and in the key; the subject acted there
    for row, key in ((promote_row, "promoted_by"), (demote_row, "demoted_by")):
        assert row.user_email == row.user_metadata[key] == _p(x)
        assert row.ip_address is None and row.user_agent is None
    assert assign_row.user_email == assign_row.user_metadata["assigned_by"] == _p(x)
    # (f) the issue's acceptance check
    assert await _carriers(world, x) == []
    assert (await _rows(world, own))[0].user_email == _p(x)

    # a second pass finds nothing and changes nothing
    async with world.engine.connect() as conn:
        before = (
            await conn.execute(select(AuditLog.__table__).where(AuditLog.id.in_(world.rows)))
        ).all()
    again = await world.live_erasure(s)
    assert (again["audit_logs_pseudonymized"], again["audit_mentions_pseudonymized"]) == (0, 0)
    async with world.engine.connect() as conn:
        after = (
            await conn.execute(select(AuditLog.__table__).where(AuditLog.id.in_(world.rows)))
        ).all()
    assert before == after


async def test_a_row_inside_another_holding_is_left_raw_and_counted_once(world: World) -> None:
    """(d) Q held x until it synced away, after S signed up with x (an
    estimate overlapping S's holding): a promote row naming x by
    ``user_email`` and ``promoted_by`` in the overlap is left raw and counted
    once; an invitation to x in the overlap is left raw and counted too."""
    s, q, member, inviter = (
        world.sub("s"),
        world.sub("q"),
        world.sub("member"),
        world.sub("inviter"),
    )
    x = world.email("x")
    await world.user(q, world.email("q2"), at(0))
    await world.user(s, x, at(5))
    await world.sync(q, x, world.email("q2"), at(7))
    promote = await world.row(
        member,
        x,
        f"user:{world.email('member')}",
        at(6),
        action="system_admin_promote",
        user_metadata={"promoted_by": x, "is_initial_admin": False},
    )
    invited = await world.row(
        inviter, ADMIN_EMAIL, "workspace:w", at(6.5), action=INVITE, user_metadata=_invite(x)
    )
    # before S signed up, while Q held x: no span (Q's holding is open then)
    early = await world.row(
        inviter, ADMIN_EMAIL, "workspace:w", at(3), action=INVITE, user_metadata=_invite(x)
    )

    counts = await world.live_erasure(s)

    assert counts["audit_mentions_kept"] == 2
    assert counts["audit_mentions_pseudonymized"] == 0
    promote_row, invited_row, early_row = await _rows(world, promote, invited, early)
    assert promote_row.user_email == promote_row.user_metadata["promoted_by"] == x
    assert invited_row.user_metadata["target"] == x
    assert early_row.user_metadata["target"] == x


async def test_rows_that_name_someone_else_are_left_raw(world: World) -> None:
    """(d) An invitation to S's former address after S changed it, one older
    than an earlier holder's holding, an ``operator:<address>`` initiator and
    a new-style invitation id stay as they are; an invitation between the
    earlier holder and S's sign-up is S's. (e) A member row's ``target`` =
    S's account id still becomes the sub's pseudonym."""
    s, k, inviter, approver = (
        world.sub("s"),
        world.sub("k"),
        world.sub("inviter"),
        world.sub("approver"),
    )
    x, y = world.email("x"), world.email("y")
    # K held x by sync rows, well before S
    await world.user(k, world.email("k2"), at(-10))
    await world.sync(k, world.email("k1"), x, at(-3))
    await world.sync(k, x, world.email("k2"), at(-2))
    await world.user(s, y, at(0))
    await world.row(s, x, "workspace:w", at(1), action="member_add")
    await world.sync(s, x, y, at(10))

    def invite(day: float, target: str) -> Any:
        return world.row(
            inviter,
            ADMIN_EMAIL,
            "workspace:w",
            at(day),
            action=INVITE,
            user_metadata=_invite(target),
        )

    older = await invite(-4, x)  # before K's holding ended: K's or earlier
    between = await invite(-1, x)  # after K, before S: S's
    after_change = await invite(15, x)  # S holds y by then
    new_style = await invite(5, "inv_3168abcdef")
    operator = await world.row(
        approver,
        "approver@example.com",
        "workspace:w",
        at(4),
        action=FORCE,
        user_metadata=_force(s, f"operator:{x}", approver),
    )
    member = await world.row(
        inviter,
        ADMIN_EMAIL,
        "workspace:w",
        at(6),
        action="workspace_member_removed",
        user_metadata={"workspace_id": "w", "target": s, "via": "session"},
    )

    counts = await world.live_erasure(s)

    assert counts["audit_mentions_kept"] == 0
    rows = await _rows(world, older, between, after_change, new_style, operator, member)
    assert [r.user_metadata["target"] for r in rows[:4]] == [x, _p(x), x, "inv_3168abcdef"]
    assert rows[4].user_metadata["initiated_by_email"] == f"operator:{x}"
    assert rows[4].user_metadata["initiated_by_user_id"] == _p(s)
    assert rows[5].user_metadata["target"] == _p(s)


# ---------------------------------------------------------------------------
# the re-run
# ---------------------------------------------------------------------------


async def _erased_since_v0134(world: World, sub: str, email: str) -> None:
    """What an erasure since v0.134.0 and before #3168 left: the user row
    gone, the scalar columns pseudonymized, the address keys raw."""
    p = _p(sub)
    async with world.engine.connect() as conn:
        await conn.execute(delete(User).where(User.user_id == sub))
        await conn.execute(
            update(AuditLog)
            .where(AuditLog.user_id == sub)
            .values(user_id=p, user_email=_p(email), ip_address=None, user_agent=None)
        )
        await conn.commit()
    async with world.engine.connect() as conn:
        rows = (
            await conn.execute(
                select(AuditLog.id, AuditLog.user_metadata).where(
                    AuditLog.id.in_(world.rows), AuditLog.action == FORCE
                )
            )
        ).all()
        for row_id, metadata in rows:
            if metadata.get("initiated_by_user_id") == sub:
                await conn.execute(
                    update(AuditLog)
                    .where(AuditLog.id == row_id)
                    .values(user_metadata={**metadata, "initiated_by_user_id": p})
                )
        await conn.commit()


async def _residue(world: World, name: str) -> tuple[str, str, list[int]]:
    """An account whose address survives only at ``target`` (typed in
    another casing) and ``initiated_by_email``, erased before the fix."""
    s, inviter, approver = world.sub(name), world.sub(f"{name}-inv"), world.sub(f"{name}-appr")
    x = world.email(name)
    await world.user(s, x, at(5))
    invited = await world.row(
        inviter, ADMIN_EMAIL, "workspace:w", at(1), action=INVITE, user_metadata=_invite(x.title())
    )
    await world.row(s, x, "workspace:w", at(6), action="member_add")
    forced = await world.row(
        approver,
        "approver@example.com",
        "workspace:w",
        at(8),
        action=FORCE,
        user_metadata=_force(s, x, approver),
    )
    await _erased_since_v0134(world, s, x)
    return s, x, [invited, forced]


async def _reprocess_rows(world: World, pseudonym: str) -> int:
    async with world.engine.connect() as conn:
        return (
            await conn.execute(
                select(func.count()).where(
                    AuditLog.user_id == pseudonym, AuditLog.action == cli.AUDIT_ACTION
                )
            )
        ).scalar_one()


async def test_the_rerun_rewrites_an_address_left_only_in_metadata(
    world: World, capsys: pytest.CaptureFixture[str]
) -> None:
    """The plaintext is recovered from the metadata values (the request's
    sha256), the plan counts what the apply changes, ``--request`` touches
    only its account, and a second run changes nothing and writes no row."""
    s, x, (invited, forced) = await _residue(world, "s")
    other, ox, other_rows = await _residue(world, "o")
    request = await world.request(s, x, at(30))
    await world.request(other, ox, at(31))

    assert await _run(world.engine, ["--request", str(request)]) == 0
    plan = capsys.readouterr().out
    assert await _run(world.engine, ["--request", str(request), "--apply", "--yes"]) == 0
    out = capsys.readouterr().out
    line = f"audit mentions  {request}  2 row(s)"
    assert _lines(plan, f"would pseudonymize {line}") and _lines(out, f"pseudonymized {line}")
    for text_ in (plan, out):
        assert x not in text_ and x.title() not in text_ and s not in text_
        assert "kept" not in text_ and "not recovered" not in text_

    invited_row, forced_row = await _rows(world, invited, forced)
    assert invited_row.user_metadata["target"] == _p(x)
    assert forced_row.user_metadata["initiated_by_email"] == _p(x)
    assert forced_row.user_email == "approver@example.com"
    assert forced_row.user_metadata["initiated_by_user_id"] == _p(s)
    assert await _carriers(world, x) == []
    # the other account's request was not processed: its rows stay raw
    assert sorted(await _carriers(world, ox)) == sorted(other_rows)

    written = await _reprocess_rows(world, _p(s))
    assert await _run(world.engine, ["--request", str(request), "--apply", "--yes"]) == 0
    assert "would change 0" in capsys.readouterr().out
    assert await _reprocess_rows(world, _p(s)) == written
    assert await _carriers(world, x) == []


async def test_the_rerun_of_every_request_is_idempotent(
    world: World, capsys: pytest.CaptureFixture[str]
) -> None:
    """``--all``: both accounts' address keys, the plan's count the apply's;
    the second apply changes 0 rows."""
    s, x, _ = await _residue(world, "s")
    other, ox, _ = await _residue(world, "o")
    first = await world.request(s, x, at(30))
    second = await world.request(other, ox, at(31))

    assert await _run(world.engine, ["--all"]) == 0
    plan = capsys.readouterr().out
    assert await _run(world.engine, ["--all", "--apply", "--yes"]) == 0
    out = capsys.readouterr().out
    for request in (first, second):
        line = f"audit mentions  {request}  2 row(s)"
        assert _lines(plan, f"would pseudonymize {line}") and _lines(out, f"pseudonymized {line}")
    assert await _carriers(world, x) == [] and await _carriers(world, ox) == []

    async with world.engine.connect() as conn:
        before = (
            await conn.execute(select(AuditLog.__table__).where(AuditLog.id.in_(world.rows)))
        ).all()
    rows = await _reprocess_rows(world, _p(s)) + await _reprocess_rows(world, _p(other))
    assert await _run(world.engine, ["--all", "--apply", "--yes"]) == 0
    capsys.readouterr()
    async with world.engine.connect() as conn:
        after = (
            await conn.execute(select(AuditLog.__table__).where(AuditLog.id.in_(world.rows)))
        ).all()
    assert before == after
    assert await _reprocess_rows(world, _p(s)) + await _reprocess_rows(world, _p(other)) == rows


# ---------------------------------------------------------------------------
# second review pass: case variants, rows that identify the subject
# ---------------------------------------------------------------------------


async def test_an_invitation_to_a_live_case_variant_stays_with_that_account(
    world: World,
) -> None:
    """``users.email`` is unique only case-sensitively (#1678): L holds x in
    lower case and was invited before signing up, S signed up earlier as X
    (another casing). S's erasure leaves every invitation typed in another
    casing than X raw (it can be L's) and counts it; one typed X before
    anyone held the address is S's; one typed X while both are live stays
    raw too (fail closed)."""
    s, l_sub, inviter = world.sub("s"), world.sub("l"), world.sub("inviter")
    x = world.email("x")
    big = x.upper()
    await world.user(s, big, at(5))
    await world.user(l_sub, x, at(7))

    def invite(day: float, target: str) -> Any:
        return world.row(
            inviter,
            ADMIN_EMAIL,
            "workspace:w",
            at(day),
            action=INVITE,
            user_metadata=_invite(target),
        )

    l_before = await invite(1, x)  # L's, before L (and S) signed up
    s_before = await invite(2, big)  # typed as S's address, before S signed up
    l_after = await invite(8, x)  # both live
    s_after = await invite(9, big)  # both live: ambiguous
    await world.row(s, big, "workspace:w", at(6), action="member_add")

    counts = await world.live_erasure(s)

    rows = await _rows(world, l_before, s_before, l_after, s_after)
    assert [r.user_metadata["target"] for r in rows] == [x, _p(big), x, big]
    assert counts["audit_mentions_pseudonymized"] == 1
    assert counts["audit_mentions_kept"] == 3


async def test_the_rerun_leaves_an_invitation_typed_as_a_live_variant(
    world: World, capsys: pytest.CaptureFixture[str]
) -> None:
    """The re-run: S erased before the fix; its invitation was typed in
    another casing, which a live account L now holds exactly. It stays raw
    and is counted; the force-transfer address is still S's."""
    s, x, (invited, forced) = await _residue(world, "s")
    await world.user(world.sub("l"), x.title(), at(20))
    request = await world.request(s, x, at(30))

    assert await _run(world.engine, ["--request", str(request), "--apply", "--yes"]) == 0
    out = capsys.readouterr().out
    assert _lines(out, f"pseudonymized audit mentions  {request}  1 row(s)")
    assert _lines(out, "1 row(s) kept: another account held")
    invited_row, forced_row = await _rows(world, invited, forced)
    assert invited_row.user_metadata["target"] == x.title()
    assert forced_row.user_metadata["initiated_by_email"] == _p(x)


async def test_the_rerun_rewrites_admin_rows_before_the_first_own_row(
    world: World, capsys: pytest.CaptureFixture[str]
) -> None:
    """An admin erased before the fix whose promote row (its ``user_email``
    already the address's pseudonym) and force transfer (initiated by its
    id) were written before its first own audit row: the re-run tenure
    starts at that row, the rows are in its ``uncertain`` span, but each
    identifies the subject, so its address key follows."""
    s, member, approver = world.sub("s"), world.sub("member"), world.sub("approver")
    x = world.email("x")
    await world.user(s, x, at(0))
    promote = await world.row(
        member,
        _p(x),
        f"user:{world.email('member')}",
        at(2),
        action="system_admin_promote",
        user_metadata={"promoted_by": x, "is_initial_admin": True},
    )
    forced = await world.row(
        approver,
        "approver@example.com",
        "workspace:w",
        at(3),
        action=FORCE,
        user_metadata=_force(s, x, approver),
    )
    await world.row(s, x, "workspace:w", at(6), action="member_add")
    await _erased_since_v0134(world, s, x)
    request = await world.request(s, x, at(30))

    assert await _run(world.engine, ["--request", str(request)]) == 0
    plan = capsys.readouterr().out
    assert await _run(world.engine, ["--request", str(request), "--apply", "--yes"]) == 0
    out = capsys.readouterr().out
    line = f"audit mentions  {request}  2 row(s)"
    assert _lines(plan, f"would pseudonymize {line}") and _lines(out, f"pseudonymized {line}")
    assert "kept" not in plan and "kept" not in out
    promote_row, forced_row = await _rows(world, promote, forced)
    assert promote_row.user_metadata["promoted_by"] == _p(x)
    assert forced_row.user_metadata["initiated_by_email"] == _p(x)
    assert await _carriers(world, x) == []


async def test_a_force_transfer_initiated_before_an_address_change(world: World) -> None:
    """The live erasure: S initiated a force transfer under x, then its
    address synced to y before the approval; the approval row (written in
    y's window) holds x and S's id: x is S's there."""
    s, approver = world.sub("s"), world.sub("approver")
    x, y = world.email("x"), world.email("y")
    await world.user(s, y, at(0))
    await world.row(s, x, "workspace:w", at(1), action="member_add")
    await world.sync(s, x, y, at(4))
    forced = await world.row(
        approver,
        "approver@example.com",
        "workspace:w",
        at(6),
        action=FORCE,
        user_metadata=_force(s, x, approver),
    )

    counts = await world.live_erasure(s)

    (forced_row,) = await _rows(world, forced)
    assert forced_row.user_metadata["initiated_by_email"] == _p(x)
    assert forced_row.user_metadata["initiated_by_user_id"] == _p(s)
    assert counts["audit_mentions_kept"] == 0


# ---------------------------------------------------------------------------
# third review pass: re-registration, a case variant the subject held, re-key
# ---------------------------------------------------------------------------


async def test_the_rerun_leaves_a_force_transfer_of_the_re_registered_account(
    world: World, capsys: pytest.CaptureFixture[str]
) -> None:
    """S erased before the fix, then re-registered under the same sub with
    the same address: the force transfer the new account initiates names
    the raw sub, which is the subject's only up to its erasure. The re-run
    rewrites the old row and leaves the new account's."""
    s, x, (invited, forced) = await _residue(world, "s")
    request = await world.request(s, x, at(30))
    await world.user(s, x, at(35))
    await world.row(s, x, "workspace:w", at(36), action="member_add")
    approver = world.sub("approver")
    later = await world.row(
        approver,
        "approver@example.com",
        "workspace:w",
        at(40),
        action=FORCE,
        user_metadata=_force(s, x, approver),
    )

    assert await _run(world.engine, ["--request", str(request), "--apply", "--yes"]) == 0
    out = capsys.readouterr().out
    assert _lines(out, f"pseudonymized audit mentions  {request}  2 row(s)")
    invited_row, forced_row, later_row = await _rows(world, invited, forced, later)
    assert invited_row.user_metadata["target"] == _p(x)
    assert forced_row.user_metadata["initiated_by_email"] == _p(x)
    assert later_row.user_metadata == _force(s, x, approver)


async def test_an_invitation_to_a_spelling_the_subject_held_before(world: World) -> None:
    """S held x in lower case, then synced to X; Q signed up with x later.
    An invitation typed x while Q holds it is Q's or S's (an invitation
    matches ignoring case): left raw and counted once. One typed x while S
    held x is S's: rewritten, and not also counted as kept."""
    s, q, inviter = world.sub("s"), world.sub("q"), world.sub("inviter")
    x = world.email("x")
    big = x.upper()
    await world.user(s, big, at(0))
    await world.row(s, x, "workspace:w", at(1), action="member_add")
    await world.sync(s, x, big, at(5))
    await world.user(q, x, at(8))

    def invite(day: float, target: str) -> Any:
        return world.row(
            inviter,
            ADMIN_EMAIL,
            "workspace:w",
            at(day),
            action=INVITE,
            user_metadata=_invite(target),
        )

    own = await invite(2, x)
    other = await invite(10, x)

    counts = await world.live_erasure(s)

    own_row, other_row = await _rows(world, own, other)
    assert own_row.user_metadata["target"] == _p(x)
    assert other_row.user_metadata["target"] == x
    assert counts["audit_mentions_pseudonymized"] == 1
    assert counts["audit_mentions_kept"] == 1


_NEW_SALT = "salt-3168-rotated"


def _rekeyed(value: str) -> str:
    """``cli.rekey_erasure_pseudonyms``: a stored pseudonym ``p`` becomes
    ``sha256(<current salt> + p)``."""
    from utils.hashing import sha256_hex

    return sha256_hex(value, salt=_NEW_SALT)


async def test_the_rerun_after_a_rekey_rewrites_admin_rows_before_the_first_own_row(
    world: World, capsys: pytest.CaptureFixture[str]
) -> None:
    """``test_the_rerun_rewrites_admin_rows_before_the_first_own_row`` after
    a salt rotation and ``cli.rekey_erasure_pseudonyms``: the promote row's
    ``user_email`` is the re-keyed pseudonym of the address, not the current
    salt's pseudonym of it, and still names the subject."""
    s, member, approver = world.sub("s"), world.sub("member"), world.sub("approver")
    x = world.email("x")
    await world.user(s, x, at(0))
    promote = await world.row(
        member,
        _p(x),
        f"user:{world.email('member')}",
        at(2),
        action="system_admin_promote",
        user_metadata={"promoted_by": x, "is_initial_admin": True},
    )
    forced = await world.row(
        approver,
        "approver@example.com",
        "workspace:w",
        at(3),
        action=FORCE,
        user_metadata=_force(s, x, approver),
    )
    own = await world.row(s, x, "workspace:w", at(6), action="member_add")
    await _erased_since_v0134(world, s, x)
    request = await world.request(s, x, at(30))
    # the re-key: every stored pseudonym of the subject, wherever it is
    old_sub, old_email = _p(s), _p(x)
    new_sub, new_email = _rekeyed(old_sub), _rekeyed(old_email)
    async with world.engine.connect() as conn:
        await conn.execute(
            update(AuditLog).where(AuditLog.id.in_([promote, own])).values(user_email=new_email)
        )
        await conn.execute(
            update(AuditLog).where(AuditLog.user_id == old_sub).values(user_id=new_sub)
        )
        await conn.execute(
            update(AuditLog)
            .where(AuditLog.id == forced)
            .values(user_metadata={**_force(s, x, approver), "initiated_by_user_id": new_sub})
        )
        await conn.execute(
            update(ErasureRequest).where(ErasureRequest.id == request).values(user_id=new_sub)
        )
        await conn.commit()

    try:
        with patch("services.account_erasure_service._audit_salt", return_value=_NEW_SALT):
            assert await _run(world.engine, ["--request", str(request), "--apply", "--yes"]) == 0
            out = capsys.readouterr().out
            current = erasure_pseudonym(x)
        assert _lines(out, f"pseudonymized audit mentions  {request}  2 row(s)")
        assert "kept" not in out
        promote_row, forced_row = await _rows(world, promote, forced)
        assert promote_row.user_metadata["promoted_by"] == current
        assert promote_row.user_email == new_email
        assert forced_row.user_metadata["initiated_by_email"] == current
        assert await _carriers(world, x) == []
    finally:
        async with world.engine.connect() as conn:
            await conn.execute(delete(AuditLog).where(AuditLog.user_id == new_sub))
            await conn.commit()
