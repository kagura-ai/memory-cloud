"""``ensure_user`` and the read before it, on a host profile (#3389), mocked DB.

A new account on an additional profile gets its access row, and its
acceptance of the profile's terms, in the commit that creates it. An automatic
link is made only for an account that may use the profile, decided under the
row lock. The default profile runs what it ran before. The PostgreSQL
behaviour is in ``tests/integration/test_profile_sign_in_db.py``.
"""

from __future__ import annotations

from dataclasses import replace
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock, patch

import pytest
from sqlalchemy.dialects import postgresql
from sqlalchemy.exc import IntegrityError

from auth.admission import AdmissionRecord
from auth.roles import Role, RoleManager, SignInTarget
from models.auth import User
from models.terms import TermsAcceptance
from tests.auth._host_profiles import SECOND, use_access, use_profiles
from tests.auth.test_role_manager_auto_link import _email_account, _patch_db, _result
from utils.exceptions import HostProfileAccessRefusedError, HostProfileAccessUnavailableError

SUB = "google-sub-1"
#: The profile, where a new account may be created.
OPEN = replace(SECOND, self_signup=True)
VERSION = "2026-09"


class RecordedDB:
    """A session whose calls are logged; ``execute`` answers from ``results``."""

    def __init__(self, *results: Any) -> None:
        self.log: list[Any] = []
        self.statements: list[str] = []
        self.added: list[Any] = []
        self._results = list(results)
        self.fail_commits = 0

    async def execute(self, statement: Any, *_args: Any, **_kwargs: Any) -> Any:
        sql = str(statement.compile(dialect=postgresql.dialect()))
        self.statements.append(sql)
        self.log.append("locking read" if "FOR UPDATE" in sql else "execute")
        return self._results.pop(0) if self._results else _result()

    async def scalar(self, statement: Any) -> Any:
        sql = str(statement.compile(dialect=postgresql.dialect()))
        self.statements.append(sql)
        return self._results.pop(0)

    def add(self, row: Any) -> None:
        self.added.append(row)
        self.log.append(type(row).__name__)

    async def flush(self) -> None:
        self.log.append("flush")

    async def commit(self) -> None:
        if self.fail_commits:
            self.fail_commits -= 1
            self.log.append("failed commit")
            raise IntegrityError("INSERT", {}, Exception("duplicate user_id"))
        self.log.append("commit")

    async def rollback(self) -> None:
        self.log.append("rollback")

    def of(self, model: type) -> list[Any]:
        return [row for row in self.added if isinstance(row, model)]


def _new_account(*after: Any) -> RecordedDB:
    """No link row, no first account, the address lock, nobody holds the address."""
    return RecordedDB(_result(one=None), _result(), _result(), _result(holders=[]), *after)


@pytest.fixture
def access_rows(monkeypatch) -> AsyncMock:
    """The writer of access rows; logs into the session it is given."""

    async def write(db: RecordedDB, *_args: Any, **_kwargs: Any) -> bool:
        db.log.append("access row")
        return True

    writer = AsyncMock(side_effect=write)
    monkeypatch.setattr("auth.host_profile_access.add_account_host_profile", writer)
    return writer


async def _ensure(db: Any, **keywords: Any) -> Role:
    with (
        _patch_db(db),
        patch("services.security_notification_service.spawn_security_notification"),
    ):
        return await RoleManager(use_postgres=True).ensure_user(
            **{
                "email": "person@gmail.com",
                "user_id": SUB,
                "name": "Name",
                "auth_provider": "google",
                "email_verified": True,
                "email_authoritative": True,
                **keywords,
            }
        )


# --- a new account ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_the_default_profile_stages_nothing(monkeypatch, access_rows) -> None:
    use_profiles(monkeypatch, replace(SECOND, terms_version=VERSION))
    runs = []
    for keywords in ({}, {"host_profile": "default", "accepted_terms": VERSION}):
        db = _new_account()
        assert await _ensure(db, **keywords) == Role.USER
        runs.append((db.log, db.statements))

    assert runs[0] == runs[1]
    assert runs[0][0][-3:] == ["User", "UserOAuthProvider", "commit"]
    assert "flush" not in runs[0][0]
    access_rows.assert_not_awaited()


@pytest.mark.asyncio
async def test_a_new_account_on_a_profile_gets_its_access_row_before_the_commit(
    monkeypatch, access_rows
) -> None:
    use_profiles(monkeypatch, OPEN)
    db = _new_account()

    assert await _ensure(db, host_profile="second") == Role.USER

    assert db.log[-5:] == ["User", "UserOAuthProvider", "flush", "access row", "commit"]
    access_rows.assert_awaited_once_with(db, SUB, "second", via="signup")
    # The profile asks for no terms.
    assert db.of(TermsAcceptance) == []


@pytest.mark.asyncio
@pytest.mark.parametrize(("via", "source"), [(None, "login"), ("beta_invite", "join")])
async def test_the_terms_row_needs_the_accepted_version(
    monkeypatch, access_rows, via, source
) -> None:
    use_profiles(monkeypatch, replace(OPEN, terms_version=VERSION))
    columns = {
        "admitted_via": via or "unknown",
        "admitted_beta_invite_id": None,
        "admitted_invite_issuer": None,
        "admitted_by_user_id": None,
    }
    monkeypatch.setattr("auth.roles.admission_columns", AsyncMock(return_value=columns))
    admission = AdmissionRecord(via=via) if via else None
    db = _new_account()

    await _ensure(db, host_profile="second", accepted_terms=VERSION, admission=admission)

    (terms,) = db.of(TermsAcceptance)
    assert (terms.user_id, terms.version, terms.source, terms.host_profile) == (
        SUB,
        VERSION,
        source,
        "second",
    )
    assert db.log.index("access row") < db.log.index("TermsAcceptance") < db.log.index("commit")


@pytest.mark.asyncio
@pytest.mark.parametrize("accepted", [None, "", "2025-01"])
async def test_an_account_without_the_acceptance_is_not_created(
    monkeypatch, access_rows, accepted
) -> None:
    use_profiles(monkeypatch, replace(OPEN, terms_version=VERSION))
    db = _new_account()

    with pytest.raises(ValueError, match="cannot be created on this host profile"):
        await _ensure(db, host_profile="second", accepted_terms=accepted)

    assert "commit" not in db.log and "flush" not in db.log
    access_rows.assert_not_awaited()


@pytest.mark.asyncio
async def test_an_account_on_a_profile_without_an_entry_is_not_created(
    monkeypatch, access_rows
) -> None:
    use_profiles(monkeypatch, SECOND)
    db = _new_account()

    with pytest.raises(ValueError, match="cannot be created on this host profile"):
        await _ensure(db, host_profile="third")

    assert "commit" not in db.log
    access_rows.assert_not_awaited()


@pytest.mark.asyncio
async def test_an_account_is_not_created_where_sign_up_is_not_offered(
    monkeypatch, access_rows
) -> None:
    """The caller asked before; an account that held the address then is gone now."""
    use_profiles(monkeypatch, SECOND)
    db = _new_account()

    with pytest.raises(HostProfileAccessRefusedError):
        await _ensure(db, host_profile="second")

    assert "commit" not in db.log
    assert db.log[-1] == "rollback"
    access_rows.assert_not_awaited()


@pytest.mark.asyncio
async def test_the_creation_race_arm_adds_no_access_row(monkeypatch, access_rows) -> None:
    use_profiles(monkeypatch, replace(OPEN, terms_version=VERSION))
    existing = _email_account(user_id=SUB, auth_provider="google")
    own_link = SimpleNamespace(user_id=SUB, last_used_at=None)
    db = _new_account(_result(one=existing), _result(one=own_link))
    db.fail_commits = 1

    role = await _ensure(db, host_profile="second", accepted_terms=VERSION)

    assert role == Role.USER
    failed = db.log.index("failed commit")
    assert db.log[failed + 1] == "rollback"
    assert db.log[:failed].count("access row") == 1
    assert db.log[:failed].count("TermsAcceptance") == 1
    after = db.log[failed:]
    assert "access row" not in after and "TermsAcceptance" not in after
    assert own_link.last_used_at is not None
    access_rows.assert_awaited_once()


# --- the automatic link ------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_an_automatic_link_is_decided_under_the_lock_before_the_link(monkeypatch) -> None:
    use_profiles(monkeypatch, SECOND)
    db = RecordedDB(
        _result(one=None), _result(), _result(), _result(holders=[_email_account()]), _result()
    )
    access = use_access(monkeypatch, default="allow", log=db.log)

    assert await _ensure(db, host_profile="second") == Role.USER

    decision = db.log.index(("access", "email:abc", "second"))
    assert db.log.index("locking read") < decision < db.log.index("UserOAuthProvider")
    assert access.sessions == [db]
    assert db.of(User) == []


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("outcome", "error"),
    [
        ("refuse", HostProfileAccessRefusedError),
        ("unavailable", HostProfileAccessUnavailableError),
    ],
)
async def test_a_refused_automatic_link_adds_nothing(monkeypatch, outcome, error) -> None:
    use_profiles(monkeypatch, SECOND)
    account = _email_account()
    before = dict(vars(account))
    db = RecordedDB(_result(one=None), _result(), _result(), _result(holders=[account]), _result())
    access = use_access(monkeypatch, {("email:abc", "default"): outcome})

    with pytest.raises(error):
        await _ensure(db)

    assert access.calls == [("email:abc", "default")]
    assert db.added == [] and "commit" not in db.log
    assert vars(account) == before


@pytest.mark.asyncio
async def test_a_holder_that_cannot_be_linked_is_not_decided(monkeypatch) -> None:
    from utils.exceptions import ConflictError

    use_profiles(monkeypatch, SECOND)
    access = use_access(monkeypatch)
    holder = _email_account(totp_enabled=True)
    db = RecordedDB(_result(one=None), _result(), _result(), _result(holders=[holder]))

    with pytest.raises(ConflictError):
        await _ensure(db, host_profile="second")

    assert access.calls == []


# --- the read before anything is written ---------------------------------------------------------


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("answers", "target"),
    [
        (["u-owner"], SignInTarget("account", "u-owner")),
        # No link row, or one whose account is gone: the join finds neither.
        ([None, None], SignInTarget("new")),
        ([None, "u-holder"], SignInTarget("holder")),
    ],
)
async def test_the_target_of_a_sign_in(answers, target) -> None:
    db = RecordedDB(*answers)
    with _patch_db(db):
        found = await RoleManager().provider_sign_in_target(
            auth_provider="google", user_id=SUB, email=" Person@Gmail.com"
        )

    assert found == target
    assert len(db.statements) == len(answers) <= 2
    assert "JOIN user_oauth_providers" in db.statements[0]
    for sql in db.statements:
        assert sql.startswith("SELECT users.user_id") and "FOR " not in sql
    assert db.added == [] and db.log == []


@pytest.mark.asyncio
async def test_the_target_without_a_database_is_not_decided() -> None:
    target = await RoleManager(use_postgres=False).provider_sign_in_target(
        auth_provider="google", user_id=SUB, email="person@gmail.com"
    )

    assert target == SignInTarget("holder")
