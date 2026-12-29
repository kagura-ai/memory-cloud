"""Accepting an invitation and the account's access rows, on real rows (#3390).

- An account without rows accepts, for one read in a SAVEPOINT on the
  request's own transaction, before the invitation is looked up.
- An account that may not use the default profile is refused: the invitation
  is not read, stays pending, and no membership is written.
- A deployment that lists a profile (none can be enabled) gets the same
  answers for the same three additional statements.
- A failed read is 503, and the caller's transaction stays usable.

The decision is the real one; it reads on the session the service was given.
"""

from __future__ import annotations

import pytest
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from auth import host_profile_access as access
from auth.host_profile_access import add_account_host_profile
from models.account_host_profile import AccountHostProfile, StartedVia
from services.invitation_service import InvitationService
from tests.auth._host_profiles import LISTED, SECOND, use_profiles
from tests.integration._slot_world import StatementRecorder
from tests.integration.test_invitation_accept_pins_db import (
    ACCEPT_STATEMENTS,
    InvitationWorld,
    _accept,
    maker,  # noqa: F401
    world,  # noqa: F401
)
from utils.exceptions import HostProfileAccessRefusedError, HostProfileAccessUnavailableError

pytestmark = [pytest.mark.asyncio(loop_scope="session"), pytest.mark.timeout(60)]

Maker = async_sessionmaker[AsyncSession]


@pytest.fixture(autouse=True)
def _a_second_profile(monkeypatch) -> None:
    use_profiles(monkeypatch, SECOND)


async def _add(sessions: Maker, user_id: str, profile: str, via: StartedVia) -> None:
    async with sessions() as db:
        assert await add_account_host_profile(db, user_id, profile, via=via)
        await db.commit()


def _shape(statement: str) -> str:
    """The statement's first word; the access table is named when it reads it."""
    word = statement.split(" ", 1)[0]
    return f"{word} account_host_profiles" if "account_host_profiles" in statement else word


def _assert_the_access_read_comes_first(recorded: StatementRecorder) -> None:
    listing = "\n".join(recorded.statements)
    assert [_shape(s) for s in recorded.statements[:3]] == [
        "SAVEPOINT",
        "SELECT account_host_profiles",
        "RELEASE",
    ], listing
    assert "FROM workspace_invitations" in recorded.statements[3], listing
    assert len(recorded.statements) == ACCEPT_STATEMENTS + 3, listing
    assert not any("account_host_profiles" in s for s in recorded.statements[3:]), listing


async def _refused(async_engine, sessions: Maker, made: InvitationWorld, user_id: str) -> None:
    """The account's acceptance is refused before anything about the invitation."""
    email = f"{user_id}@example.org"
    token, _ = await made.invite(email)
    with StatementRecorder(async_engine) as recorded:
        with pytest.raises(HostProfileAccessRefusedError):
            await _accept(sessions, token, user_id, email)
    assert not any("workspace_invitations" in s for s in recorded.statements), recorded.statements
    assert await made.outcome(token, user_id) == (False, False)


async def test_an_account_without_rows_accepts(async_engine, maker, world) -> None:  # noqa: F811
    user_id, email = await world.account()
    token, workspace_id = await world.invite(email)
    with StatementRecorder(async_engine) as recorded:
        assert await _accept(maker, token, user_id, email) == workspace_id
    _assert_the_access_read_comes_first(recorded)
    assert await world.outcome(token, user_id) == (True, True)


async def test_a_listed_profile_that_is_not_enabled_still_asks(
    monkeypatch,
    async_engine,
    maker,  # noqa: F811
    world,  # noqa: F811
) -> None:
    use_profiles(monkeypatch, LISTED)
    user_id, email = await world.account()
    token, workspace_id = await world.invite(email)
    with StatementRecorder(async_engine) as recorded:
        assert await _accept(maker, token, user_id, email) == workspace_id
    _assert_the_access_read_comes_first(recorded)
    assert await world.outcome(token, user_id) == (True, True)


async def test_an_account_created_on_another_profile_is_refused(
    async_engine,
    maker,  # noqa: F811
    world,  # noqa: F811
) -> None:
    user_id, _ = await world.account()
    await _add(maker, user_id, "second", "signup")
    await _refused(async_engine, maker, world, user_id)


async def test_an_ended_default_row_is_refused(async_engine, maker, world) -> None:  # noqa: F811
    user_id, _ = await world.account()
    async with maker() as db:
        db.add(
            AccountHostProfile(
                user_id=user_id,
                host_profile="default",
                state="ended",
                started_via="operator",
                ended_at=func.now(),
            )
        )
        await db.commit()
    await _refused(async_engine, maker, world, user_id)


async def test_an_account_that_also_has_the_default_row_accepts(maker, world) -> None:  # noqa: F811
    user_id, email = await world.account()
    await _add(maker, user_id, "second", "start")
    async with maker() as db:
        rows = await db.execute(
            select(AccountHostProfile.host_profile, AccountHostProfile.started_via).where(
                AccountHostProfile.user_id == user_id
            )
        )
        assert {tuple(row) for row in rows} == {("default", "implicit"), ("second", "start")}
    token, workspace_id = await world.invite(email)
    assert await _accept(maker, token, user_id, email) == workspace_id
    assert await world.outcome(token, user_id) == (True, True)


async def test_a_failed_read_is_503_and_the_session_stays_usable(
    monkeypatch,
    maker,  # noqa: F811
    world,  # noqa: F811
) -> None:
    user_id, email = await world.account()
    token, _ = await world.invite(email)

    async def _fails(db: AsyncSession, _user_id: str) -> dict[str, str]:
        await db.execute(select(func.no_such_function()))
        raise AssertionError("not reached")

    monkeypatch.setattr(access, "_account_rows", _fails)
    async with maker() as db:
        with pytest.raises(HostProfileAccessUnavailableError):
            await InvitationService(db).accept_invitation(
                token=token, user_id=user_id, user_email=email
            )
        assert await db.scalar(select(1)) == 1
        await db.commit()
    assert await world.outcome(token, user_id) == (False, False)
