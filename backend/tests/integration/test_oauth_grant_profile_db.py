"""Codes and tokens of a host profile on PostgreSQL (#3407).

The statements and the row locks of a refused and of an accepted request. The
server is asked directly; the access rows are real ones.

Run on a private database only (``REQUIRE_TEST_DATABASE=1 TEST_DATABASE_URL=...``).
"""

from __future__ import annotations

import uuid
from concurrent.futures import ThreadPoolExecutor
from typing import Any
from urllib.parse import parse_qs, urlparse

import pytest
from sqlalchemy import delete, select, text
from sqlalchemy.exc import OperationalError
from structlog.testing import capture_logs

from auth import host_profile_access
from config.settings import get_settings
from models.account_host_profile import AccountHostProfile
from models.auth import OAuth2AuthorizationCode, OAuth2DeviceCode, OAuth2Token, User
from tests.api.test_oauth_unknown_row_pins import UNKNOWN_GRANT_ANSWERS
from tests.auth._host_profiles import LISTED, SECOND, use_profiles
from tests.auth._oauth_server_layer import (
    USER_ID,
    OAuthRows,
    Seeded,
    client_id_of,
    own_resource,
)
from tests.integration.test_oauth_google_connected_apps_db import _wait_for_lock_waiters
from tests.integration.test_oauth_unknown_row_pins_db import (  # noqa: F401 - a fixture
    FOUND_SHAPES,
    UNKNOWN_SHAPES,
    SyncStatements,
    pg_rows,
)
from utils.datetime import utcnow

_LOCK_NOT_AVAILABLE = "55P03"
_ACCESS_READ = ["SAVEPOINT", "SELECT account_host_profiles", "RELEASE SAVEPOINT"]


def _token(oauth: OAuthRows, profile: str, role: str = "web", **columns: Any) -> Seeded:
    """A live token of ``profile``, of the client ``role`` of that profile."""
    seed = {
        "client": client_id_of(role, profile),
        "profile": None if profile == "default" else profile,
        "resource": own_resource(profile),
        "grant_id": uuid.uuid4(),
    }
    return oauth.token(**{**seed, **columns})


def _is_locked(oauth: OAuthRows, model: Any, **key: Any) -> bool:
    """Whether another transaction holds the row, asked on a connection of its own."""
    ((column, value),) = key.items()
    row = select(getattr(model, column)).where(getattr(model, column) == value)
    with oauth.factory() as db:
        try:
            assert db.execute(row.with_for_update(nowait=True)).one()
        except OperationalError as error:
            assert getattr(error.orig, "pgcode", None) == _LOCK_NOT_AVAILABLE
            return True
    return False


class _BeforeCommit:
    """The statements of a request and the locks it holds before it commits."""

    def __init__(self, oauth: OAuthRows, seeded: Seeded, *, owner: bool = False) -> None:
        self._oauth, self._seeded, self._owner = oauth, seeded, owner
        self.shapes: list[str] = []
        self.locked: list[bool] = []

    def __enter__(self) -> _BeforeCommit:
        self._ran = SyncStatements(self._oauth.engine)
        self._ran.__enter__()
        self._oauth.before_commit = self._look
        return self

    def __exit__(self, *exc: Any) -> None:
        self._oauth.before_commit = None
        self._ran.__exit__(*exc)

    def _look(self) -> None:
        self.shapes = self._ran.shapes
        self.locked = [_is_locked(self._oauth, self._seeded.model, id=self._seeded.id)]
        if self._owner:
            self.locked.append(_is_locked(self._oauth, User, user_id=USER_ID))


# --- a row of another profile ---------------------------------------------------------


def test_a_refresh_token_of_another_profile_takes_no_row_lock(
    pg_rows: OAuthRows,  # noqa: F811
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    use_profiles(monkeypatch, SECOND)
    client = client_id_of("web")
    other = _token(pg_rows, "second", client=client)
    before = pg_rows.columns(other)

    with _BeforeCommit(pg_rows, other, owner=True) as seen:
        answer = pg_rows.refresh("default", other.value)

    assert (answer.status_code, answer.body) == UNKNOWN_GRANT_ANSWERS["refresh"]
    assert seen.shapes == UNKNOWN_SHAPES["refresh"]
    assert seen.locked == [False, False]
    assert pg_rows.columns(other) == before

    # The contrast: a revoked token of the server's own profile is found, and
    # it and its owner are locked until the request ends.
    revoked = _token(pg_rows, "default", revoked_at=utcnow())
    with _BeforeCommit(pg_rows, revoked, owner=True) as seen:
        answer = pg_rows.refresh("default", revoked.value)
    assert (answer.status_code, answer.body) == UNKNOWN_GRANT_ANSWERS["refresh"]
    assert seen.locked == [True, True]


def test_a_code_and_a_device_code_of_another_profile_take_no_row_lock(
    pg_rows: OAuthRows,  # noqa: F811
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    use_profiles(monkeypatch, SECOND)
    code = pg_rows.code(profile="second", resource=own_resource("second"), grant_id=uuid.uuid4())
    device = pg_rows.device(profile="second", approved=True, grant_id=uuid.uuid4())
    before = pg_rows.columns(code), pg_rows.columns(device)

    with _BeforeCommit(pg_rows, code) as seen:
        answer = pg_rows.exchange("default", code.value)
    assert (answer.status_code, answer.body) == UNKNOWN_GRANT_ANSWERS["code"]
    assert (seen.shapes, seen.locked) == (UNKNOWN_SHAPES["code"], [False])

    with _BeforeCommit(pg_rows, device) as seen:
        answer = pg_rows.poll(device.value)
    assert (answer.status_code, answer.body) == UNKNOWN_GRANT_ANSWERS["device_code"]
    assert (seen.shapes, seen.locked) == (UNKNOWN_SHAPES["device_code"], [False])

    assert (pg_rows.columns(code), pg_rows.columns(device)) == before

    # The contrast: a pending code of the server's own profile is held.
    pending = pg_rows.device()
    with _BeforeCommit(pg_rows, pending) as seen:
        assert pg_rows.poll(pending.value).body["error"] == "authorization_pending"
    assert seen.locked == [True]


# --- the access decision at a refresh -------------------------------------------------


def _refresh_shapes(oauth: OAuthRows, profile: str, role: str) -> list[str]:
    seeded = _token(oauth, profile, role)
    with SyncStatements(oauth.engine) as ran:
        answer = oauth.refresh(profile, seeded.value, client_id_of(role, profile))
    assert answer.status_code == 200, answer.body
    return ran.shapes


@pytest.mark.parametrize(("role", "pin"), [("web", "refresh"), ("kept", "refresh_kept")])
def test_the_statements_of_a_refresh_on_an_additional_profile(
    pg_rows: OAuthRows,  # noqa: F811
    monkeypatch: pytest.MonkeyPatch,
    role: str,
    pin: str,
) -> None:
    use_profiles(monkeypatch, SECOND)
    found = FOUND_SHAPES[pin]
    after_the_token = found.index("SELECT oauth_tokens FOR UPDATE") + 1

    assert _refresh_shapes(pg_rows, "second", role) == [
        *found[:after_the_token],
        *_ACCESS_READ,
        *found[after_the_token:],
    ]

    monkeypatch.setattr(get_settings(), "oauth_refresh_profile_access_check", False)
    assert _refresh_shapes(pg_rows, "second", role) == found


@pytest.mark.parametrize("profiles", [(), (LISTED,), (SECOND,)], ids=["empty", "listed", "second"])
def test_the_default_profile_reads_no_access_row(
    pg_rows: OAuthRows,  # noqa: F811
    monkeypatch: pytest.MonkeyPatch,
    profiles: Any,
) -> None:
    use_profiles(monkeypatch, *profiles)
    assert get_settings().oauth_refresh_profile_access_check is True
    shapes = _refresh_shapes(pg_rows, "default", "web")
    assert shapes == FOUND_SHAPES["refresh"]
    assert not any("account_host_profiles" in shape for shape in shapes)


@pytest.mark.parametrize("profiles", [(), (LISTED,), (SECOND,)], ids=["empty", "listed", "second"])
def test_an_exchange_on_the_default_profile_reads_no_access_row(
    pg_rows: OAuthRows,  # noqa: F811
    monkeypatch: pytest.MonkeyPatch,
    profiles: Any,
) -> None:
    use_profiles(monkeypatch, *profiles)
    code = pg_rows.code()
    with SyncStatements(pg_rows.engine) as ran:
        answer = pg_rows.exchange("default", code.value)
    assert answer.status_code == 200, answer.body
    assert ran.shapes == FOUND_SHAPES["code"]


@pytest.mark.parametrize("role", ["web", "kept"])
def test_a_refused_refresh_leaves_the_rows_and_the_locks(
    pg_rows: OAuthRows,  # noqa: F811
    monkeypatch: pytest.MonkeyPatch,
    role: str,
) -> None:
    use_profiles(monkeypatch, SECOND)
    with pg_rows.factory() as db:
        db.execute(delete(AccountHostProfile).where(AccountHostProfile.user_id == USER_ID))
        db.commit()
    seeded = _token(pg_rows, "second", role)
    before, counts = pg_rows.columns(seeded), pg_rows.counts()

    with SyncStatements(pg_rows.engine) as ran:
        answer = pg_rows.refresh("second", seeded.value, client_id_of(role, "second"))

    assert (answer.status_code, answer.body) == UNKNOWN_GRANT_ANSWERS["refresh"]
    assert ran.shapes == [
        "SELECT oauth_clients",
        "SELECT oauth_tokens",
        "SELECT users FOR KEY SHARE",
        "SELECT oauth_tokens FOR UPDATE",
        *_ACCESS_READ,
    ]
    assert pg_rows.columns(seeded) == before
    assert pg_rows.counts() == counts
    assert _is_locked(pg_rows, OAuth2Token, id=seeded.id) is False


def test_an_unreadable_access_table_leaves_the_transaction_usable(
    pg_rows: OAuthRows,  # noqa: F811
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    use_profiles(monkeypatch, SECOND)
    monkeypatch.setattr(
        host_profile_access, "_rows_statement", lambda _user_id: text("SELECT 1 FROM no_such_table")
    )
    seeded = _token(pg_rows, "second")
    before, counts = pg_rows.columns(seeded), pg_rows.counts()
    still_held: list[bool] = []
    pg_rows.before_commit = lambda: still_held.append(
        _is_locked(pg_rows, OAuth2Token, id=seeded.id)
    )

    with capture_logs() as logs:
        answer = pg_rows.refresh("second", seeded.value)

    assert (answer.status_code, answer.body) == (400, {"error": "temporarily_unavailable"})
    assert [line["event"] for line in logs] == ["host_profile_access_read_failed"]
    # The failed read ended its SAVEPOINT only: the request still held the row.
    assert still_held == [True]
    assert pg_rows.columns(seeded) == before
    assert pg_rows.counts() == counts


# --- the access decision at an exchange -----------------------------------------------


def _code(oauth: OAuthRows) -> Seeded:
    """A code of ``second``, for its client ``web``."""
    return oauth.code(
        client=client_id_of("web", "second"),
        profile="second",
        resource=own_resource("second"),
        grant_id=uuid.uuid4(),
    )


@pytest.mark.parametrize("refresh_check", [True, False], ids=["refresh-asks", "refresh-asks-not"])
def test_the_statements_of_an_exchange_on_an_additional_profile(
    pg_rows: OAuthRows,  # noqa: F811
    monkeypatch: pytest.MonkeyPatch,
    refresh_check: bool,
) -> None:
    use_profiles(monkeypatch, SECOND)
    monkeypatch.setattr(get_settings(), "oauth_refresh_profile_access_check", refresh_check)
    found = FOUND_SHAPES["code"]
    after_the_code = found.index("SELECT oauth_authorization_codes FOR UPDATE") + 1
    seeded = _code(pg_rows)

    with SyncStatements(pg_rows.engine) as ran:
        answer = pg_rows.exchange("second", seeded.value)

    assert answer.status_code == 200, answer.body
    assert ran.shapes == [*found[:after_the_code], *_ACCESS_READ, *found[after_the_code:]]


def test_a_refused_exchange_leaves_the_rows_and_the_locks(
    pg_rows: OAuthRows,  # noqa: F811
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    use_profiles(monkeypatch, SECOND)
    with pg_rows.factory() as db:
        db.execute(delete(AccountHostProfile).where(AccountHostProfile.user_id == USER_ID))
        db.commit()
    seeded = _code(pg_rows)
    before, counts = pg_rows.columns(seeded), pg_rows.counts()

    with SyncStatements(pg_rows.engine) as ran:
        answer = pg_rows.exchange("second", seeded.value)

    assert (answer.status_code, answer.body) == (400, {"error": "invalid_grant"})
    assert ran.shapes == [
        "SELECT oauth_clients",
        "SELECT oauth_authorization_codes FOR UPDATE",
        *_ACCESS_READ,
    ]
    assert before is not None and pg_rows.columns(seeded) == before
    assert pg_rows.counts() == counts
    assert _is_locked(pg_rows, OAuth2AuthorizationCode, id=seeded.id) is False


def test_an_exchange_with_an_unreadable_access_table_can_be_sent_again(
    pg_rows: OAuthRows,  # noqa: F811
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    use_profiles(monkeypatch, SECOND)
    seeded = _code(pg_rows)
    before, counts = pg_rows.columns(seeded), pg_rows.counts()

    with monkeypatch.context() as patched, capture_logs() as logs:
        patched.setattr(
            host_profile_access,
            "_rows_statement",
            lambda _user_id: text("SELECT 1 FROM no_such_table"),
        )
        with _BeforeCommit(pg_rows, seeded) as seen:
            answer = pg_rows.exchange("second", seeded.value)

    assert (answer.status_code, answer.body) == (400, {"error": "temporarily_unavailable"})
    assert [line["event"] for line in logs] == ["host_profile_access_read_failed"]
    # The failed read ended its SAVEPOINT only: the request still held the row.
    assert seen.locked == [True]
    assert before is not None and pg_rows.columns(seeded) == before
    assert pg_rows.counts() == counts

    assert pg_rows.exchange("second", seeded.value).status_code == 200


def test_two_exchanges_of_one_code_on_an_additional_profile(
    pg_rows: OAuthRows,  # noqa: F811
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    use_profiles(monkeypatch, SECOND)
    seeded = _code(pg_rows)

    with pg_rows.factory() as holder, ThreadPoolExecutor(max_workers=2) as executor:
        holder.query(OAuth2AuthorizationCode).filter_by(id=seeded.id).with_for_update().one()
        futures = [executor.submit(pg_rows.exchange, "second", seeded.value) for _ in range(2)]
        _wait_for_lock_waiters(pg_rows, 2)
        holder.commit()
        answers = [future.result(timeout=30) for future in futures]

    issued, refused = sorted(answers, key=lambda answer: answer.status_code)
    assert issued.status_code == 200 and issued.body["access_token"]
    assert (refused.status_code, refused.body) == UNKNOWN_GRANT_ANSWERS["code"]
    assert len(pg_rows.all(OAuth2Token)) == 1


# --- the grant id ---------------------------------------------------------------------


@pytest.mark.parametrize("profile", ["default", "second"])
def test_the_grant_id_is_a_uuid_through_a_refresh(
    pg_rows: OAuthRows,  # noqa: F811
    monkeypatch: pytest.MonkeyPatch,
    profile: str,
) -> None:
    use_profiles(monkeypatch, SECOND)
    location = pg_rows.approve(profile).location
    (code,) = pg_rows.all(OAuth2AuthorizationCode)
    answer = pg_rows.exchange(profile, parse_qs(urlparse(location).query)["code"][0])
    for _ in range(2):
        answer = pg_rows.refresh(profile, answer.body["refresh_token"])
    assert answer.status_code == 200

    stored = None if profile == "default" else profile
    tokens = pg_rows.all(OAuth2Token)
    assert isinstance(code.grant_id, uuid.UUID)
    assert [(row.host_profile, row.grant_id) for row in (code, *tokens)] == [
        (stored, code.grant_id)
    ] * 4

    without = _token(pg_rows, profile, grant_id=None)
    assert pg_rows.refresh(profile, without.value).status_code == 200
    assert [row.grant_id for row in pg_rows.all(OAuth2Token)[-2:]] == [None, None]
    assert pg_rows.all(OAuth2DeviceCode) == []


def test_two_refreshes_with_one_token_on_an_additional_profile(
    pg_rows: OAuthRows,  # noqa: F811
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The second one presents a token that the first one rotated: the grant ends (#3410)."""
    use_profiles(monkeypatch, SECOND)
    seeded = _token(pg_rows, "second")

    with pg_rows.factory() as holder, ThreadPoolExecutor(max_workers=2) as executor:
        holder.query(OAuth2Token).filter_by(id=seeded.id).with_for_update().one()
        futures = [executor.submit(pg_rows.refresh, "second", seeded.value) for _ in range(2)]
        _wait_for_lock_waiters(pg_rows, 2)
        holder.commit()
        answers = [future.result(timeout=30) for future in futures]

    issued, refused = sorted(answers, key=lambda answer: answer.status_code)
    assert issued.status_code == 200 and issued.body["access_token"]
    assert (refused.status_code, refused.body) == UNKNOWN_GRANT_ANSWERS["refresh"]
    old, new = pg_rows.all(OAuth2Token)
    assert (old.is_refresh_token_active(), new.is_refresh_token_active()) == (False, False)
