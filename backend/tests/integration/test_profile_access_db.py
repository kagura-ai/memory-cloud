"""The session grant and the access decision on real PostgreSQL (#3388).

- with no host profile configured a decision runs no statement, also when it
  is given the caller's session;
- with one listed, enabled or not, it reads the account's rows once, in a
  SAVEPOINT on the caller's session, and sees what the caller has pending;
- a failed read is the retry answer and leaves the caller's transaction usable;
- a deployment that lists a profile adds one read to the session write of the
  password family, and no Redis command.

No test lets the reader open the application's session: ``db`` is passed or
``_access_db`` is replaced.
"""

from __future__ import annotations

import json
from collections.abc import AsyncIterator, Awaitable, Callable
from contextlib import asynccontextmanager
from typing import Any
from uuid import uuid4

import pytest
import pytest_asyncio
from sqlalchemy import delete, text
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from api.routes import auth as auth_routes
from auth import host_profile_access as access
from auth.host_profile_access import add_account_host_profile
from auth.session_grant import (
    SessionGrant,
    decide_session_grant,
    profile_access,
    request_profile_access,
    require_profile_access,
)
from models.account_host_profile import StartedVia
from models.auth import User
from tests.api.test_session_mfa_gate import RENEWAL_TTL
from tests.auth._host_profiles import LISTED, SECOND, recording_store, use_profiles
from tests.integration._slot_world import StatementRecorder
from utils.exceptions import HostProfileAccessRefusedError, HostProfileAccessUnavailableError

pytestmark = [pytest.mark.asyncio(loop_scope="session"), pytest.mark.timeout(60)]

Maker = async_sessionmaker[AsyncSession]
NewUser = Callable[[], Awaitable[str]]


@pytest.fixture
def maker(async_engine) -> Maker:
    return async_sessionmaker(async_engine, class_=AsyncSession, expire_on_commit=False)


@pytest_asyncio.fixture(loop_scope="session")
async def new_user(maker: Maker) -> AsyncIterator[NewUser]:
    """Makes committed accounts; deletes them afterwards (their rows cascade)."""
    created: list[str] = []

    async def _new() -> str:
        user_id = f"u_{uuid4().hex[:10]}"
        async with maker() as db:
            db.add(User(user_id=user_id, email=f"{user_id}@example.org", role="user"))
            await db.commit()
        created.append(user_id)
        return user_id

    yield _new
    async with maker() as db:
        await db.execute(delete(User).where(User.user_id.in_(created)))
        await db.commit()


async def _add(maker: Maker, user_id: str, profile_id: str, via: StartedVia) -> bool:
    async with maker() as db:
        written = await add_account_host_profile(db, user_id, profile_id, via=via)
        await db.commit()
    return written


def _assert_one_read_in_a_savepoint(recorder: StatementRecorder) -> None:
    kinds = [s.split(" sa_savepoint")[0] for s in recorder.statements]
    assert len(kinds) == 3, recorder.statements
    assert kinds[0] == "SAVEPOINT"
    assert kinds[1].startswith("SELECT")
    assert "account_host_profiles" in kinds[1]
    assert kinds[2] == "RELEASE SAVEPOINT"


async def test_no_profile_configured_no_statement(
    monkeypatch, async_engine, maker: Maker, new_user: NewUser
) -> None:
    use_profiles(monkeypatch)
    user_id = await new_user()
    async with maker() as db:
        with StatementRecorder(async_engine) as recorder:
            assert await profile_access(user_id, host_profile="default", db=db) == "allow"
            await require_profile_access(user_id, host_profile="default", db=db)
            grant = await decide_session_grant(user_id, host_profile="default", db=db)
            await require_profile_access(None, host_profile="default", db=db)
            identity = {"user_id": user_id}
            assert await request_profile_access(identity, host_profile="default") == "allow"
    assert grant == SessionGrant(user_id, "default")
    assert recorder.statements == []


async def test_a_grant_reads_once_in_a_savepoint(
    monkeypatch, async_engine, maker: Maker, new_user: NewUser
) -> None:
    use_profiles(monkeypatch, SECOND)
    user_id = await new_user()
    async with maker() as db:
        with StatementRecorder(async_engine) as recorder:
            grant = await decide_session_grant(user_id, host_profile="default", db=db)
    assert grant == SessionGrant(user_id, "default")
    _assert_one_read_in_a_savepoint(recorder)


async def test_the_grant_follows_the_committed_rows(
    monkeypatch, maker: Maker, new_user: NewUser
) -> None:
    use_profiles(monkeypatch, SECOND)
    user_id = await new_user()
    await _add(maker, user_id, "second", "signup")
    async with maker() as db:
        grant = await decide_session_grant(user_id, host_profile="second", db=db)
        assert grant == SessionGrant(user_id, "second")
        with pytest.raises(HostProfileAccessRefusedError):
            await decide_session_grant(user_id, host_profile="default", db=db)


async def test_the_grant_sees_a_row_the_caller_has_pending(
    monkeypatch, maker: Maker, new_user: NewUser
) -> None:
    use_profiles(monkeypatch, SECOND)
    user_id = await new_user()
    async with maker() as db, maker() as other:
        await add_account_host_profile(db, user_id, "second", via="signup")
        grant = await decide_session_grant(user_id, host_profile="second", db=db)
        assert grant == SessionGrant(user_id, "second")
        with pytest.raises(HostProfileAccessRefusedError):
            await decide_session_grant(user_id, host_profile="second", db=other)
        await db.rollback()
        with pytest.raises(HostProfileAccessRefusedError):
            await decide_session_grant(user_id, host_profile="second", db=db)


async def test_a_failed_read_is_the_unavailable_answer_and_the_transaction_stays_usable(
    monkeypatch, maker: Maker, new_user: NewUser
) -> None:
    use_profiles(monkeypatch, SECOND)
    user_id = await new_user()

    async def _failing(db: AsyncSession, _user_id: str) -> dict[str, str]:
        await db.execute(text("SELECT 1 FROM no_such_table"))
        return {}

    monkeypatch.setattr(access, "_account_rows", _failing)
    async with maker() as db:
        with pytest.raises(HostProfileAccessUnavailableError):
            await decide_session_grant(user_id, host_profile="default", db=db)
        assert await db.scalar(text("SELECT 1")) == 1


async def test_a_listed_profile_that_is_not_enabled_reads_too(
    monkeypatch, async_engine, maker: Maker, new_user: NewUser
) -> None:
    use_profiles(monkeypatch, LISTED)
    user_id = await new_user()
    async with maker() as db:
        with StatementRecorder(async_engine) as recorder:
            grant = await decide_session_grant(user_id, host_profile="default", db=db)
    assert grant == SessionGrant(user_id, "default")
    _assert_one_read_in_a_savepoint(recorder)


async def test_a_listed_profile_adds_one_read_to_the_password_session_write(
    monkeypatch, async_engine, maker: Maker, new_user: NewUser
) -> None:
    """A deployment that lists a host profile (none can be enabled), the real decision.

    The session is written as on a deployment that lists none. On top of the
    commands pinned in ``tests/auth/test_profile_access_pins.py`` the session
    write of the password family runs one statement and no Redis command.
    """
    use_profiles(monkeypatch, LISTED)
    user_id = await new_user()
    manager, redis = recording_store(monkeypatch, RENEWAL_TTL)
    monkeypatch.setattr(auth_routes, "_session_manager", manager)

    def _own() -> Any:
        @asynccontextmanager
        async def _cm():
            async with maker() as db:
                yield db

        return _cm()

    # The reader's short session of its own, on the test database.
    monkeypatch.setattr(access, "_access_db", _own)

    with StatementRecorder(async_engine) as recorder:
        sid = await auth_routes._create_password_session(
            user_id, f"{user_id}@example.org", "A", "user", amr="pwd", host_profile="default"
        )

    # The additional statements: one, the read of the account's rows.
    assert [
        (statement.split(" ", 1)[0], "account_host_profiles" in statement)
        for statement in recorder.statements
    ] == [("SELECT", True)], recorder.statements
    # The additional Redis commands: none. This is the list of a deployment that lists nothing.
    assert redis.commands == [
        ("setex", f"session:{sid}"),
        ("sadd", f"user_sessions:{user_id}"),
        ("expire", f"user_sessions:{user_id}"),
    ]
    assert json.loads(redis.fake.get(f"session:{sid}"))["active"] == user_id
