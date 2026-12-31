"""The transaction of a confirmed host profile start (#3401), without a database."""

from __future__ import annotations

from dataclasses import replace
from datetime import timedelta
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock, MagicMock

import pytest
from sqlalchemy.dialects import postgresql
from structlog.testing import capture_logs

from auth.roles import account_stamp
from models.auth import AuditLog, User
from models.terms import TermsAcceptance
from services import profile_start
from services.profile_start import StartedAccount, StartTicket, confirm_profile_start
from tests.auth._host_profiles import SECOND, use_access, use_profiles
from utils.datetime import utcnow
from utils.exceptions import (
    HostProfileAccessRefusedError,
    HostProfileAccessUnavailableError,
    ProfileStartTicketError,
)

VERSION = "2026-09"


def _account() -> User:
    return User(
        id=7,
        user_id="u-1",
        email="person@example.test",
        name="Person",
        role="user",
        password_hash="hash",
        mfa_generation="generation-1",
        totp_enabled=False,
        provider_auto_link_blocked_at=None,
    )


def _ticket(stamp: str) -> StartTicket:
    now = utcnow()
    return StartTicket(
        user_id="u-1",
        account_stamp=stamp,
        host_profile="second",
        amr="pwd",
        method="password",
        identity_proven_at=now,
        expires_at=now + timedelta(seconds=600),
    )


@pytest.fixture
def world(monkeypatch) -> Any:
    """A mock session, the decision and the writer, sharing one log."""
    use_profiles(monkeypatch, replace(SECOND, self_start=True, terms_version=VERSION))
    log: list[Any] = []
    user = _account()
    built = SimpleNamespace(log=log, user=user, ticket=_ticket(account_stamp(user)), added=[])

    async def execute(statement: Any) -> Any:
        log.append(str(statement.compile(dialect=postgresql.dialect())))
        built.options = statement.get_execution_options()
        return SimpleNamespace(scalar_one_or_none=lambda: built.user)

    def add(row: Any) -> None:
        log.append(("add", type(row).__name__))
        built.added.append(row)

    async def write(db: Any, user_id: str, host_profile: str, *, via: str) -> bool:
        log.append(("write", user_id, host_profile, via))
        return built.written

    built.written = True
    built.db = MagicMock(
        execute=AsyncMock(side_effect=execute),
        commit=AsyncMock(side_effect=lambda: log.append("commit")),
        rollback=AsyncMock(side_effect=lambda: log.append("rollback")),
        add=MagicMock(side_effect=add),
    )
    built.writer = AsyncMock(side_effect=write)
    monkeypatch.setattr(profile_start, "add_account_host_profile", built.writer)
    built.access = use_access(monkeypatch, {("u-1", "second"): "start"}, log=log)
    return built


async def _confirm(world: Any, accepted_terms: str | None = VERSION) -> StartedAccount:
    return await confirm_profile_start(
        world.db,
        world.ticket,
        host_profile="second",
        accepted_terms=accepted_terms,
        ip_address="203.0.113.7",
        user_agent="pytest",
    )


@pytest.mark.asyncio
async def test_the_order_of_a_confirmation(world) -> None:
    await _confirm(world)

    locked, *rest = world.log
    assert locked.startswith("SELECT ") and "FROM users" in locked
    assert locked.endswith("FOR UPDATE")
    assert world.options["populate_existing"] is True
    assert rest == [
        ("access", "u-1", "second"),
        ("write", "u-1", "second", "start"),
        ("add", "TermsAcceptance"),
        ("add", "AuditLog"),
        "commit",
    ]
    assert world.access.sessions == [world.db]
    assert world.writer.await_args.args[0] is world.db
    world.db.rollback.assert_not_awaited()

    acceptance, audit = world.added
    assert isinstance(acceptance, TermsAcceptance)
    assert (acceptance.user_id, acceptance.version, acceptance.source, acceptance.host_profile) == (
        "u-1",
        VERSION,
        "start",
        "second",
    )
    assert isinstance(audit, AuditLog)
    assert (audit.action, audit.user_id, audit.user_metadata) == (
        "terms.accepted",
        "u-1",
        {"version": VERSION},
    )
    assert (audit.ip_address, audit.user_agent) == ("203.0.113.7", "pytest")


@pytest.mark.asyncio
async def test_no_terms_version_stages_nothing(world) -> None:
    await _confirm(world, accepted_terms=None)

    world.db.add.assert_not_called()
    world.writer.assert_awaited_once()
    world.db.commit.assert_awaited_once()


def _gone(world: Any) -> None:
    world.user = None


def _changed(world: Any) -> None:
    world.user.role = "admin"


def _outcome(outcome: str) -> Any:
    def arrange(world: Any) -> None:
        world.access._outcomes[("u-1", "second")] = [outcome]

    return arrange


def _row_there(world: Any) -> None:
    world.written = False


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("arrange", "error", "reason", "asked", "written"),
    [
        (_gone, ProfileStartTicketError, "account_gone", 0, 0),
        (_changed, ProfileStartTicketError, "account_changed", 0, 0),
        (_outcome("allow"), ProfileStartTicketError, "already_started", 1, 0),
        (_outcome("refuse"), HostProfileAccessRefusedError, "not_allowed", 1, 0),
        (_outcome("unavailable"), HostProfileAccessUnavailableError, None, 1, 0),
        (_row_there, ProfileStartTicketError, "row_exists", 1, 1),
    ],
    ids=["gone", "changed", "allow", "refuse", "unavailable", "row exists"],
)
async def test_each_refusal_writes_nothing(world, arrange, error, reason, asked, written) -> None:
    arrange(world)

    with capture_logs() as lines, pytest.raises(error) as refused:
        await _confirm(world)

    assert type(refused.value) is error
    world.db.rollback.assert_awaited_once()
    world.db.commit.assert_not_awaited()
    world.db.add.assert_not_called()
    assert len(world.access.calls) == asked
    assert world.writer.await_count == written
    assert world.log[-1] == "rollback"
    expected = {
        "event": "profile_start_refused",
        "log_level": "info",
        "reason": reason,
        "account_id": None if reason == "account_gone" else 7,
    }
    assert lines == ([] if reason is None else [expected])


@pytest.mark.asyncio
async def test_what_is_returned_does_not_need_the_session(world) -> None:
    with capture_logs() as lines:
        started = await _confirm(world)

    expected = StartedAccount(
        id=7, user_id="u-1", email="person@example.test", name="Person", role="user"
    )
    assert started == expected
    for name in ("user_id", "email", "name", "role"):
        setattr(world.user, name, "gone")
    assert started == expected
    assert lines == [
        {
            "event": "profile_start_confirmed",
            "log_level": "info",
            "account_id": 7,
            "profile": "second",
            "terms": True,
        }
    ]
