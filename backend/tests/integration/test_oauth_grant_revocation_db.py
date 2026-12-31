"""The end of one OAuth grant on PostgreSQL (#3410).

The first part pins the default profile: a refresh token that was already
rotated and is presented again, and a revocation of a refresh token, touch no
other row of the grant. It is not edited to follow a change. The second part
is about an additional profile, where both end the grant: the statements, the
rows they reach, and what happens beside a refresh, a held lock and an error.

Run on a private database only (``REQUIRE_TEST_DATABASE=1 TEST_DATABASE_URL=...``).
"""

from __future__ import annotations

import uuid
from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor
from typing import Any
from urllib.parse import parse_qs, urlparse

import pytest
from sqlalchemy import delete, select, text
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from api.routes import oauth as oauth_routes
from auth import oauth2_server
from auth.oauth2_server import GrantNotEnded, end_grant
from models.account_host_profile import AccountHostProfile
from models.auth import OAuth2Token, User
from services.oauth_grant_revocation import (
    grant_end_statements,
    revoke_grant,
    revoke_grant_sync,
)
from tests.auth._host_profiles import LISTED, SECOND, THIRD, use_profiles
from tests.auth._oauth_server_layer import (
    USER_ID,
    Grant,
    OAuthRows,
    Seeded,
    client_id_of,
    own_resource,
)
from tests.integration._oauth_profile_pins import EXPECTED
from tests.integration.test_oauth_google_connected_apps_db import _wait_for_lock_waiters
from tests.integration.test_oauth_unknown_row_pins_db import (  # noqa: F401 - a fixture
    SyncStatements,
    pg_rows,
)

INVALID_GRANT = (400, {"error": "invalid_grant"})
#: A refresh token that is found and is not active, up to the row locks.
_FOUND_INACTIVE = [
    "SELECT oauth_clients",
    "SELECT oauth_tokens",
    "SELECT users FOR KEY SHARE",
    "SELECT oauth_tokens FOR UPDATE",
]


@pytest.fixture
def oauth(pg_rows: OAuthRows, monkeypatch: pytest.MonkeyPatch) -> OAuthRows:  # noqa: F811
    """``pg_rows``, used by the routes too."""
    monkeypatch.setattr(oauth_routes, "get_sync_session", pg_rows.factory)
    return pg_rows


def _connect(oauth: OAuthRows, profile: str, refreshes: int = 2) -> list[str]:
    """Approve, exchange and refresh; the refresh tokens in the order of issue."""
    location = oauth.approve(profile).location
    answer = oauth.exchange(profile, parse_qs(urlparse(location).query)["code"][0])
    issued = [answer.body["refresh_token"]]
    for _ in range(refreshes):
        answer = oauth.refresh(profile, issued[-1])
        assert answer.status_code == 200, answer.body
        issued.append(answer.body["refresh_token"])
    return issued


def _grant_events(oauth: OAuthRows) -> list[str]:
    """The events of the grant code, without the lines each token request logs."""
    return [event for event in oauth.log.events() if event.startswith("oauth_")]


def _token_rows(oauth: OAuthRows) -> list[Any]:
    """Every token row, column by column, in the order of issue."""
    return [oauth.columns(Seeded(OAuth2Token, row.id, "")) for row in oauth.all(OAuth2Token)]


# --- the default profile --------------------------------------------------------------

_STATES = pytest.mark.parametrize(
    "profiles", [(), (LISTED,), (SECOND,)], ids=["empty", "listed", "second"]
)


@_STATES
def test_the_default_profile_refuses_a_rotated_token_and_changes_nothing(
    oauth: OAuthRows, monkeypatch: pytest.MonkeyPatch, profiles: Any
) -> None:
    use_profiles(monkeypatch, *profiles)
    issued = _connect(oauth, "default")
    before = _token_rows(oauth)
    assert len(before) == 3

    with SyncStatements(oauth.engine) as ran:
        answer = oauth.refresh("default", issued[0])

    assert (answer.status_code, answer.body) == INVALID_GRANT
    assert ran.shapes == _FOUND_INACTIVE
    assert _grant_events(oauth) == ["oauth_refresh_token_invalid"]
    (line,) = oauth.log.named("oauth_refresh_token_invalid")
    assert set(line) == {"token_id", "client_id", "revoked", "rotated", "seconds_since_rotation"}
    assert (line["revoked"], line["rotated"]) == (False, True)
    assert _token_rows(oauth) == before
    assert oauth.refresh("default", issued[2]).status_code == 200


@_STATES
def test_the_default_profile_revokes_the_row_of_a_refresh_token(
    oauth: OAuthRows, monkeypatch: pytest.MonkeyPatch, profiles: Any
) -> None:
    use_profiles(monkeypatch, *profiles)
    issued = _connect(oauth, "default")
    before = _token_rows(oauth)

    with SyncStatements(oauth.engine) as ran:
        answer = oauth.revoke("default", issued[2])

    assert (answer.status_code, answer.json()) == (200, {"status": "ok"})
    assert ran.shapes == EXPECTED["revoke_refresh"].statements
    assert _grant_events(oauth) == ["oauth_token_revoked"]
    after = _token_rows(oauth)
    assert after[:2] == before[:2]
    changed = {key for key, value in after[2].items() if value != before[2][key]}
    assert changed == {"access_token_revoked_at", "refresh_token_revoked_at"}
    assert after[2]["revoked"] is False
    refused = oauth.refresh("default", issued[2])
    assert (refused.status_code, refused.body) == INVALID_GRANT


@_STATES
def test_the_default_profile_revokes_nothing_more_with_a_rotated_token(
    oauth: OAuthRows, monkeypatch: pytest.MonkeyPatch, profiles: Any
) -> None:
    use_profiles(monkeypatch, *profiles)
    issued = _connect(oauth, "default")
    before = _token_rows(oauth)

    answer = oauth.revoke("default", issued[0])

    assert (answer.status_code, answer.json()) == (200, {"status": "ok"})
    assert _token_rows(oauth) == before
    assert oauth.refresh("default", issued[2]).status_code == 200


# --- an additional profile: the statements and the rows they reach --------------------

UNAVAILABLE = (400, {"error": "temporarily_unavailable"})
_END = [
    "SELECT users FOR UPDATE",
    "DELETE oauth_authorization_codes",
    "UPDATE oauth_tokens",
]
STAMPS = {"access_token_revoked_at", "refresh_token_revoked_at"}


def _key(grant: Grant) -> dict[str, Any]:
    return {"host_profile": "second", "grant_id": grant.grant_id}


def _compiled(engine: Any, grant: Grant) -> list[str]:
    return [
        " ".join(str(statement.compile(dialect=engine.dialect)).split())
        for statement in grant_end_statements(USER_ID, **_key(grant))
    ]


def _assert_ended(before: list[Any], after: list[Any]) -> None:
    """The usable row was revoked; the rotated ones keep what they held."""
    assert after[:-1] == before[:-1]
    changed = {key for key, value in after[-1].items() if value != before[-1][key]}
    assert changed == {*STAMPS, "revoked"}


def _usable(oauth: OAuthRows) -> list[int]:
    return [
        row.id
        for row in oauth.all(OAuth2Token)
        if row.access_token_revoked_at is None or row.refresh_token_revoked_at is None
    ]


@pytest.fixture
def second(monkeypatch: pytest.MonkeyPatch) -> None:
    use_profiles(monkeypatch, SECOND, THIRD)


class _Neighbours:
    """Rows that share a part of the key of ``grant``: none of them is ended with it."""

    def __init__(self, oauth: OAuthRows, grant: Grant) -> None:
        web = client_id_of("web", "second")
        columns: dict[str, Any] = {"client": web, "resource": own_resource("second")}
        self._oauth = oauth
        self._rows = [
            *oauth.grant("second").tokens,
            oauth.token(**columns, profile="third", grant_id=grant.grant_id),
            oauth.token(**columns, profile=None, grant_id=grant.grant_id),
            oauth.code(**columns, profile="second", grant_id=uuid.uuid4()),
            oauth.code(**columns, profile="third", grant_id=grant.grant_id),
            oauth.code(**columns, profile=None, grant_id=grant.grant_id),
            self._of_another_account(oauth, columns, grant),
        ]
        self._before = self._read()

    @staticmethod
    def _of_another_account(oauth: OAuthRows, columns: dict[str, Any], grant: Grant) -> Seeded:
        token = oauth.token(**columns, profile="second", grant_id=grant.grant_id)
        with oauth.factory() as db:
            db.get_one(OAuth2Token, token.id).user_id = "another-account"
            db.commit()
        return token

    def _read(self) -> list[Any]:
        return [self._oauth.columns(row) for row in self._rows]

    def assert_unchanged(self) -> None:
        assert None not in self._before
        assert self._read() == self._before


@pytest.mark.usefixtures("second")
@pytest.mark.parametrize("engine", ["sync", "async"])
@pytest.mark.asyncio(loop_scope="session")
async def test_one_grant_is_ended_by_the_same_statements_on_both_engines(
    oauth: OAuthRows, async_engine: Any, engine: str
) -> None:
    grant = oauth.grant("second")
    code = oauth.code(
        client=client_id_of("web", "second"), profile="second", grant_id=grant.grant_id
    )
    neighbours = _Neighbours(oauth, grant)
    before = oauth.grant_state(grant)

    async def end() -> int:
        if engine == "sync":
            with oauth.factory() as db:
                count = revoke_grant_sync(db, USER_ID, **_key(grant))
                db.commit()
                return count
        async with async_sessionmaker(async_engine, class_=AsyncSession)() as session:
            count = await revoke_grant(session, USER_ID, **_key(grant))
            await session.commit()
            return count

    used = oauth.engine if engine == "sync" else async_engine.sync_engine
    with SyncStatements(used) as ran:
        assert await end() == 1

    assert ran.statements == _compiled(used, grant)
    assert ran.shapes == _END
    after = oauth.grant_state(grant)
    _assert_ended(before, after)
    assert oauth.columns(code) is None
    neighbours.assert_unchanged()

    # Already ended: nothing is counted and nothing is stamped again.
    assert await end() == 0
    assert oauth.grant_state(grant) == after


@pytest.mark.usefixtures("second")
def test_a_reused_refresh_token_ends_the_grant(oauth: OAuthRows) -> None:
    issued = _connect(oauth, "second")
    other = _connect(oauth, "second", refreshes=0)
    before = _token_rows(oauth)

    with SyncStatements(oauth.engine) as ran:
        answer = oauth.refresh("second", issued[0])

    assert (answer.status_code, answer.body) == INVALID_GRANT
    assert ran.shapes == [*_FOUND_INACTIVE, "SET", *_END]
    assert _grant_events(oauth) == ["oauth_refresh_token_invalid", "oauth_grant_reuse_revoked"]
    (line,) = oauth.log.named("oauth_grant_reuse_revoked")
    seconds = line.pop("seconds_since_rotation")
    assert isinstance(seconds, int) and 0 <= seconds < 60
    assert line == {"client_id": client_id_of("web", "second"), "profile": "second", "tokens": 1}
    logged = repr(oauth.log.lines)
    for private in (*issued, USER_ID, str(before[0]["grant_id"])):
        assert private not in logged
    after = _token_rows(oauth)
    _assert_ended(before[:3], after[:3])
    assert after[3] == before[3]

    # Once more: the same answer, nothing left to end.
    again = oauth.refresh("second", issued[0])
    assert (again.status_code, again.body) == INVALID_GRANT
    (line,) = oauth.log.named("oauth_grant_reuse_revoked")
    assert line["tokens"] == 0
    assert _token_rows(oauth) == after

    newest = oauth.refresh("second", issued[2])
    assert (newest.status_code, newest.body) == INVALID_GRANT
    # Ended by a revocation, not rotated: no reuse.
    assert _grant_events(oauth) == ["oauth_refresh_token_invalid"]
    assert oauth.refresh("second", other[0]).status_code == 200


@pytest.mark.usefixtures("second")
@pytest.mark.parametrize("newest", [True, False])
def test_a_revoked_refresh_token_ends_the_grant(oauth: OAuthRows, newest: bool) -> None:
    grant = oauth.grant("second")
    neighbours = _Neighbours(oauth, grant)
    before = oauth.grant_state(grant)

    with SyncStatements(oauth.engine) as ran:
        answer = oauth.revoke("second", (grant.live if newest else grant.rotated[0]).value)

    assert (answer.status_code, answer.json()) == (200, {"status": "ok"})
    assert ran.shapes == ["SELECT oauth_clients", "SELECT oauth_tokens", "SET", *_END]
    assert _grant_events(oauth) == ["oauth_token_revoked"]
    _assert_ended(before, oauth.grant_state(grant))
    neighbours.assert_unchanged()


@pytest.mark.usefixtures("second")
def test_a_reuse_does_not_ask_for_access_to_the_profile(oauth: OAuthRows) -> None:
    with oauth.factory() as db:
        db.execute(delete(AccountHostProfile).where(AccountHostProfile.user_id == USER_ID))
        db.commit()
    grant = oauth.grant("second")
    before = oauth.grant_state(grant)

    with SyncStatements(oauth.engine) as ran:
        answer = oauth.refresh("second", grant.rotated[0].value)

    assert (answer.status_code, answer.body) == INVALID_GRANT
    assert not any("account_host_profiles" in statement for statement in ran.statements)
    _assert_ended(before, oauth.grant_state(grant))


@pytest.mark.usefixtures("second")
def test_another_client_presenting_a_rotated_token_ends_nothing(oauth: OAuthRows) -> None:
    grant = oauth.grant("second")
    before = oauth.grant_state(grant)

    with SyncStatements(oauth.engine) as ran:
        answer = oauth.refresh("second", grant.rotated[0].value, client_id_of("kept", "second"))

    assert (answer.status_code, answer.body) == INVALID_GRANT
    assert ran.shapes == _FOUND_INACTIVE
    assert oauth.grant_state(grant) == before


# --- an additional profile: beside a refresh ------------------------------------------


@pytest.mark.usefixtures("second")
@pytest.mark.parametrize("first", ["refresh", "reuse"])
def test_a_reuse_beside_a_refresh_leaves_no_usable_token(oauth: OAuthRows, first: str) -> None:
    """A held row queues both requests in the chosen order.

    The refresh first: it holds the owner's row shared and waits for the row
    of its token; the reuse waits for the owner and then sees the row the
    refresh wrote. The reuse first: it holds the owner's row exclusively and
    waits in its UPDATE; the refresh waits for the owner and then finds its
    token revoked.
    """
    grant = oauth.grant("second")
    requests = {
        "refresh": lambda: oauth.refresh("second", grant.live.value),
        "reuse": lambda: oauth.refresh("second", grant.rotated[0].value),
    }
    order = [first, *(name for name in requests if name != first)]

    with oauth.factory() as holder, ThreadPoolExecutor(max_workers=2) as executor:
        holder.execute(
            select(OAuth2Token.id).where(OAuth2Token.id == grant.live.id).with_for_update()
        )
        futures = {}
        for waiting, name in enumerate(order, start=1):
            futures[name] = executor.submit(requests[name])
            _wait_for_lock_waiters(oauth, waiting)
        holder.commit()
        answers = {name: future.result(timeout=30) for name, future in futures.items()}

    reuse, refresh = answers["reuse"], answers["refresh"]
    assert (reuse.status_code, reuse.body) == INVALID_GRANT
    if first == "refresh":
        assert refresh.status_code == 200 and refresh.body["refresh_token"]
    else:
        assert (refresh.status_code, refresh.body) == INVALID_GRANT
    rows = oauth.all(OAuth2Token)
    assert len(rows) == (4 if first == "refresh" else 3)
    assert {row.grant_id for row in rows} == {grant.grant_id}
    assert _usable(oauth) == []


@pytest.mark.usefixtures("second")
def test_two_reuses_at_once_do_not_wait_for_each_other(oauth: OAuthRows) -> None:
    """Both hold the owner's row shared; each lets go of it before it ends the grant."""
    grant = oauth.grant("second")
    before = oauth.grant_state(grant)
    reused = grant.rotated[0]

    with oauth.factory() as holder, ThreadPoolExecutor(max_workers=2) as executor:
        holder.execute(select(OAuth2Token.id).where(OAuth2Token.id == reused.id).with_for_update())
        futures = [executor.submit(oauth.refresh, "second", reused.value) for _ in range(2)]
        _wait_for_lock_waiters(oauth, 2)
        holder.commit()
        answers = [future.result(timeout=30) for future in futures]

    assert [(answer.status_code, answer.body) for answer in answers] == [INVALID_GRANT] * 2
    _assert_ended(before, oauth.grant_state(grant))


# --- an additional profile: what cannot be ended --------------------------------------


def _assert_not_ended(oauth: OAuthRows, how: str, value: str, reason: str) -> None:
    """The request is answered as one to repeat, and its log line says why."""
    if how == "reuse":
        answer = oauth.refresh("second", value)
        assert (answer.status_code, answer.body) == UNAVAILABLE
        assert _grant_events(oauth) == [
            "oauth_refresh_token_invalid",
            "oauth_grant_revocation_failed",
        ]
    else:
        response = oauth.revoke("second", value)
        assert response.status_code == 503
        assert response.json()["error"] == "temporarily_unavailable"
        assert response.headers["retry-after"] == "5"
        assert response.headers["cache-control"] == "no-store"
        assert _grant_events(oauth) == ["oauth_grant_revocation_failed"]
    (line,) = oauth.log.named("oauth_grant_revocation_failed")
    assert set(line) == {"profile", "reason", "error_type"}
    assert (line["profile"], line["reason"]) == ("second", reason)


#: The row another transaction holds: the first one the end of a grant locks, and the last.
_HELD: dict[str, Callable[[Grant], Any]] = {
    "owner": lambda _grant: (
        select(User.user_id)
        .where(User.user_id == USER_ID)
        # Beside the read of a refresh, not beside FOR UPDATE.
        .with_for_update(read=True, key_share=True)
    ),
    "token": lambda grant: (
        select(OAuth2Token.id).where(OAuth2Token.id == grant.live.id).with_for_update()
    ),
}


@pytest.mark.usefixtures("second")
@pytest.mark.parametrize("held", _HELD)
@pytest.mark.parametrize("how", ["reuse", "revoke"])
def test_a_lock_timeout_ends_nothing_and_the_request_can_be_repeated(
    oauth: OAuthRows, monkeypatch: pytest.MonkeyPatch, how: str, held: str
) -> None:
    monkeypatch.setattr(
        oauth2_server, "_GRANT_LOCK_TIMEOUT_SQL", text("SET LOCAL lock_timeout = '200ms'")
    )
    grant = oauth.grant("second")
    code = oauth.code(
        client=client_id_of("web", "second"), profile="second", grant_id=grant.grant_id
    )
    value = grant.rotated[0].value
    before = oauth.grant_state(grant)

    with oauth.factory() as holder:
        holder.execute(_HELD[held](grant)).one()
        _assert_not_ended(oauth, how, value, "lock_timeout")
        assert oauth.grant_state(grant) == before
        assert oauth.columns(code) is not None

    answer = oauth.refresh("second", value) if how == "reuse" else oauth.revoke("second", value)
    assert answer.status_code == (400 if how == "reuse" else 200)
    _assert_ended(before, oauth.grant_state(grant))
    assert oauth.columns(code) is None


@pytest.mark.usefixtures("second")
@pytest.mark.parametrize("how", ["reuse", "revoke"])
def test_a_database_error_ends_nothing(
    oauth: OAuthRows, monkeypatch: pytest.MonkeyPatch, how: str
) -> None:
    grant = oauth.grant("second")
    before = oauth.grant_state(grant)
    monkeypatch.setattr(
        oauth2_server,
        "revoke_grant_sync",
        lambda db, *_args, **_key: db.execute(text("SELECT 1 FROM no_such_table")),
    )

    _assert_not_ended(oauth, how, grant.rotated[0].value, "database_error")
    assert oauth.grant_state(grant) == before

    # The transaction was rolled back: the session goes on.
    with oauth.factory() as db:
        with pytest.raises(GrantNotEnded):
            end_grant(db, USER_ID, **_key(grant))
        assert db.scalar(select(OAuth2Token.id).where(OAuth2Token.id == grant.live.id))


@pytest.mark.usefixtures("second")
def test_the_lock_timeout_ends_with_the_transaction(oauth: OAuthRows) -> None:
    grant = oauth.grant("second")
    with oauth.factory() as db:
        default = db.scalar(text("SHOW lock_timeout"))
        db.commit()
        assert end_grant(db, USER_ID, **_key(grant)) == 1
        assert db.scalar(text("SHOW lock_timeout")) == default
