"""``auth.host_profile_access`` against real PostgreSQL (#3385).

- the writer's one statement writes the row, with the implicit default row
  when the account had none; an existing row is never changed; parallel starts
  leave one implicit row; nothing is committed by it;
- the table refuses what the model names, and its rows go with the account;
- the reader answers from the rows in a SAVEPOINT, and a failed read leaves
  the caller's transaction usable; the caller's own failing flush is raised.

No test lets the reader open the application's session: ``db`` is passed or
``_access_db`` is replaced.
"""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator, Awaitable, Callable
from contextlib import asynccontextmanager
from typing import Any
from uuid import UUID, uuid4

import pytest
import pytest_asyncio
from sqlalchemy import delete, select, text
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from auth import host_profile_access as access
from auth.host_profile_access import add_account_host_profile, host_profile_access
from models.account_host_profile import AccountHostProfile, StartedVia
from models.auth import User
from tests.auth._host_profiles import SECOND, THIRD, use_profiles
from tests.integration._slot_world import StatementRecorder

pytestmark = [pytest.mark.asyncio(loop_scope="session"), pytest.mark.timeout(60)]

Maker = async_sessionmaker[AsyncSession]
NewUser = Callable[[], Awaitable[str]]


@pytest.fixture(autouse=True)
def _profiles(monkeypatch) -> None:
    use_profiles(monkeypatch, SECOND, THIRD)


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


async def _rows(maker: Maker, user_id: str) -> set[tuple[str, str, str]]:
    async with maker() as db:
        rows = await db.scalars(
            select(AccountHostProfile).where(AccountHostProfile.user_id == user_id)
        )
        return {(row.host_profile, row.state, row.started_via) for row in rows}


async def _insert(maker: Maker, user_id: str, profile_id: str, state: str, via: str) -> None:
    async with maker() as db:
        db.add(
            AccountHostProfile(
                user_id=user_id, host_profile=profile_id, state=state, started_via=via
            )
        )
        await db.commit()


def _on_the_table(recorder: StatementRecorder) -> list[str]:
    return [s for s in recorder.statements if "account_host_profiles" in s]


# ---------------------------------------------------------------- the writer


async def test_a_signup_writes_one_row(maker: Maker, new_user: NewUser) -> None:
    user_id = await new_user()
    assert await _add(maker, user_id, "second", "signup") is True
    assert await _rows(maker, user_id) == {("second", "active", "signup")}
    async with maker() as db:
        row = (
            await db.scalars(
                select(AccountHostProfile).where(AccountHostProfile.user_id == user_id)
            )
        ).one()
    assert row.started_at.tzinfo is not None
    assert row.ended_at is None


async def test_a_start_without_rows_writes_both_rows_in_one_statement(
    async_engine, maker: Maker, new_user: NewUser
) -> None:
    user_id = await new_user()
    with StatementRecorder(async_engine) as recorder:
        assert await _add(maker, user_id, "second", "start") is True
    (statement,) = _on_the_table(recorder)
    assert statement.startswith("INSERT INTO account_host_profiles")
    assert await _rows(maker, user_id) == {
        ("default", "active", "implicit"),
        ("second", "active", "start"),
    }


async def test_a_start_with_rows_writes_one_row(maker: Maker, new_user: NewUser) -> None:
    """An account created on an additional profile gets no default profile."""
    user_id = await new_user()
    await _add(maker, user_id, "second", "signup")
    assert await _add(maker, user_id, "third", "start") is True
    assert await _rows(maker, user_id) == {
        ("second", "active", "signup"),
        ("third", "active", "start"),
    }


async def test_an_operator_adds_the_default_profile(maker: Maker, new_user: NewUser) -> None:
    user_id = await new_user()
    await _add(maker, user_id, "second", "signup")
    assert await _add(maker, user_id, "default", "operator") is True
    assert await _rows(maker, user_id) == {
        ("second", "active", "signup"),
        ("default", "active", "operator"),
    }


async def test_a_repeat_writes_nothing_and_says_so(maker: Maker, new_user: NewUser) -> None:
    user_id = await new_user()
    assert await _add(maker, user_id, "second", "start") is True
    before = await _rows(maker, user_id)
    assert await _add(maker, user_id, "second", "start") is False
    assert await _add(maker, user_id, "second", "operator") is False
    assert await _rows(maker, user_id) == before


async def test_an_ended_row_stays_ended(maker: Maker, new_user: NewUser) -> None:
    user_id = await new_user()
    await _insert(maker, user_id, "second", "ended", "signup")
    assert await _add(maker, user_id, "second", "start") is False
    assert await _rows(maker, user_id) == {("second", "ended", "signup")}


_BLOCKED_BY = text(
    "SELECT count(*) FROM pg_stat_activity WHERE datname = current_database()"
    " AND wait_event_type = 'Lock' AND :holder = ANY (pg_blocking_pids(pid))"
)


async def _ids(db: AsyncSession, user_id: str) -> dict[str, UUID]:
    rows = await db.execute(
        select(AccountHostProfile.host_profile, AccountHostProfile.id).where(
            AccountHostProfile.user_id == user_id
        )
    )
    return {row.host_profile: row.id for row in rows}


@pytest.mark.parametrize(
    ("second_start", "written", "added"),
    [("third", True, {("third", "active", "start")}), ("second", False, set())],
)
async def test_a_start_waits_for_an_uncommitted_one(
    maker: Maker, new_user: NewUser, second_start: str, written: bool, added: set
) -> None:
    """The second statement does not see the first one's rows: it waits on the
    unique constraint and then writes nothing for the rows that conflict."""
    user_id = await new_user()
    async with maker() as first, maker() as watch:
        assert await add_account_host_profile(first, user_id, "second", via="start") is True
        first_ids = await _ids(first, user_id)
        holder = await first.scalar(text("SELECT pg_backend_pid()"))
        second = asyncio.create_task(_add(maker, user_id, second_start, "start"))
        try:
            async with asyncio.timeout(20):
                while not second.done() and not await watch.scalar(_BLOCKED_BY, {"holder": holder}):
                    await watch.rollback()
                    await asyncio.sleep(0.02)
            assert not second.done(), "the second start did not wait for the first one"
        finally:
            await first.commit()
            result = await asyncio.wait_for(second, 20)
    assert result is written
    assert await _rows(maker, user_id) == {
        ("default", "active", "implicit"),
        ("second", "active", "start"),
        *added,
    }
    async with maker() as db:
        # The rows of the first one, not written again.
        assert first_ids.items() <= (await _ids(db, user_id)).items()
    assert set(first_ids) == {"default", "second"}


async def test_parallel_starts_at_the_same_moment(maker: Maker, new_user: NewUser) -> None:
    for _ in range(5):
        user_id = await new_user()
        written = await asyncio.gather(
            _add(maker, user_id, "second", "start"), _add(maker, user_id, "third", "start")
        )
        assert written == [True, True]
        rows = await _rows(maker, user_id)
        assert len(rows) == 3
        assert ("default", "active", "implicit") in rows


async def test_the_writer_does_not_commit(maker: Maker, new_user: NewUser) -> None:
    user_id = await new_user()
    async with maker() as db:
        assert await add_account_host_profile(db, user_id, "second", via="start") is True
        assert await _rows(maker, user_id) == set()
        await db.rollback()
    assert await _rows(maker, user_id) == set()


# ---------------------------------------------------------------- the table


async def test_rows_go_with_the_account(maker: Maker, new_user: NewUser) -> None:
    user_id = await new_user()
    await _add(maker, user_id, "second", "start")
    async with maker() as db:
        await db.execute(text("DELETE FROM users WHERE user_id = :u"), {"u": user_id})
        await db.commit()
    assert await _rows(maker, user_id) == set()


async def test_the_database_refuses_what_the_model_names(maker: Maker, new_user: NewUser) -> None:
    user_id = await new_user()
    await _add(maker, user_id, "second", "signup")
    for values, constraint in (
        ((user_id, "third", "paused", "start"), "valid_account_host_profile_state"),
        ((user_id, "third", "active", "gift"), "valid_account_host_profile_started_via"),
        ((user_id, "Second!", "active", "start"), "valid_account_host_profile_id"),
        ((user_id, "second", "active", "start"), "uq_account_host_profiles_user_profile"),
        (("nobody", "second", "active", "start"), "fk_account_host_profiles_user"),
    ):
        with pytest.raises(IntegrityError, match=constraint):
            await _insert(maker, *values)
    assert await _rows(maker, user_id) == {("second", "active", "signup")}


async def test_the_writer_reports_an_account_that_does_not_exist(maker: Maker) -> None:
    with pytest.raises(IntegrityError, match="fk_account_host_profiles_user"):
        await _add(maker, "nobody", "second", "start")


# ---------------------------------------------------------------- the reader


async def test_the_reader_answers_from_the_rows(
    async_engine, maker: Maker, new_user: NewUser
) -> None:
    user_id = await new_user()

    async def _ask(profile_id: str) -> str:
        async with maker() as db:
            with StatementRecorder(async_engine) as recorder:
                outcome = await host_profile_access(user_id, profile_id, db=db)
        kinds = [s.split(" sa_savepoint")[0] for s in recorder.statements]
        assert len(kinds) == 3, recorder.statements
        assert kinds[0] == "SAVEPOINT"
        assert kinds[1].startswith("SELECT")
        assert "account_host_profiles" in kinds[1]
        assert kinds[2] == "RELEASE SAVEPOINT"
        return outcome

    assert await _ask("default") == "allow"
    assert await _ask("second") == "refuse"
    await _add(maker, user_id, "second", "signup")
    assert await _ask("second") == "allow"
    assert await _ask("default") == "refuse"


async def test_a_failed_read_leaves_the_callers_transaction_usable(
    monkeypatch, maker: Maker, new_user: NewUser
) -> None:
    user_id = await new_user()

    async def _failing(db: AsyncSession, _user_id: str) -> dict[str, str]:
        await db.execute(text("SELECT 1 FROM no_such_table"))
        return {}

    async with maker() as db:
        await add_account_host_profile(db, user_id, "second", via="signup")
        monkeypatch.setattr(access, "_account_rows", _failing)
        assert await host_profile_access(user_id, "second", db=db) == "unavailable"
        assert await db.scalar(text("SELECT 1")) == 1
        await db.commit()
    assert await _rows(maker, user_id) == {("second", "active", "signup")}


async def test_the_callers_failing_flush_is_raised_as_its_own(
    maker: Maker, new_user: NewUser
) -> None:
    """Not answered as a failed read, which promises a usable transaction."""
    user_id = await new_user()
    await _add(maker, user_id, "second", "signup")
    async with maker() as db:
        db.add(
            AccountHostProfile(
                user_id=user_id, host_profile="second", state="active", started_via="start"
            )
        )
        with pytest.raises(IntegrityError, match="uq_account_host_profiles_user_profile"):
            await host_profile_access(user_id, "second", db=db)
        await db.rollback()
        assert await host_profile_access(user_id, "second", db=db) == "allow"


async def test_the_reader_with_its_own_session(
    monkeypatch, maker: Maker, new_user: NewUser
) -> None:
    user_id = await new_user()
    await _add(maker, user_id, "second", "signup")
    events: list[str] = []

    def _own() -> Any:
        @asynccontextmanager
        async def _cm():
            events.append("open")
            async with maker() as db:
                yield db
            events.append("closed")

        return _cm()

    monkeypatch.setattr(access, "_access_db", _own)
    assert await host_profile_access(user_id, "second") == "allow"
    assert await host_profile_access(user_id, "default") == "refuse"
    assert events == ["open", "closed"] * 2
