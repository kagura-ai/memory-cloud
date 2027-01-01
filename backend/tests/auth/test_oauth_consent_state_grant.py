"""An approval and an exchange beside a change of what the consent rested on (#3413).

The authorization server alone, on SQLite: an additional host profile stores no
code for a page that is no longer valid and exchanges no code that is older than
the present state of its client. The default profile does neither comparison.
"""

from __future__ import annotations

from datetime import datetime, timedelta
from typing import Any
from urllib.parse import parse_qs, urlsplit

import pytest

from auth import oauth2_server
from auth.oauth2_server import _OAuthUser
from models.auth import OAuth2AuthorizationCode, OAuth2Client, OAuth2Token
from tests.auth._host_profiles import SECOND, THIRD, use_profiles
from tests.auth._oauth_server_layer import (  # noqa: F401 - ``rows`` is a fixture
    CALLBACK,
    UNKNOWN_VALUE,
    USER_ID,
    OAuthRows,
    Seeded,
    client_id_of,
    own_resource,
    rows,
)
from utils.datetime import utcnow

WEB = client_id_of("web", "second")
#: How far a stamp or a change lies from the time it is compared with.
SAME, AFTER = timedelta(0), timedelta(seconds=5)


@pytest.fixture(autouse=True)
def _profiles(monkeypatch: pytest.MonkeyPatch) -> None:
    use_profiles(monkeypatch, SECOND, THIRD)


@pytest.fixture
def opened() -> datetime:
    """When the page was opened, as a token carries it."""
    return utcnow().replace(microsecond=0) - timedelta(minutes=5)


def _sent(answer: Any) -> dict[str, list[str]]:
    address = urlsplit(answer.location)
    assert f"{address.scheme}://{address.netloc}{address.path}" == CALLBACK
    return parse_qs(address.query)


def _refused(oauth: OAuthRows, answer: Any, reason: str) -> None:
    assert _sent(answer) == {
        "error": ["access_denied"],
        "error_description": ["The consent page is no longer valid."],
        "state": ["client-state"],
    }
    assert oauth.counts()[OAuth2AuthorizationCode.__tablename__] == 0
    assert oauth.log.named("authorization_code_refused") == [
        {"client_id": WEB, "user_id": USER_ID, "reason": reason}
    ]


def _set(oauth: OAuthRows, seeded: Seeded, **columns: Any) -> None:
    with oauth.factory() as db:
        row = db.get_one(seeded.model, seeded.id)
        for name, value in columns.items():
            setattr(row, name, value)
        db.commit()


def _client_changed_at(oauth: OAuthRows, client_id: str, updated_at: datetime | None) -> None:
    with oauth.factory() as db:
        db.query(OAuth2Client).filter_by(client_id=client_id).one().updated_at = updated_at
        db.commit()


def _connection(oauth: OAuthRows, stamp: datetime, **columns: Any) -> Seeded:
    """A token of the account for the client that was revoked at ``stamp``."""
    seeded = oauth.token(client=WEB, profile="second", revoked_at=stamp)
    _set(oauth, seeded, **{"revoked": True, **columns})
    return seeded


# --- the approval ---------------------------------------------------------------------------


def test_a_page_that_is_still_valid(rows: OAuthRows, opened: datetime) -> None:  # noqa: F811
    answer = rows.approve("second", consent=(opened, rows.client_state(WEB)))
    assert set(_sent(answer)) == {"code", "state"}


@pytest.mark.parametrize("missing", [(True, False), (False, True), (True, True)])
def test_an_approval_without_the_state_of_a_page(
    rows: OAuthRows,  # noqa: F811
    opened: datetime,
    missing: tuple[bool, bool],
) -> None:
    consent = (None if missing[0] else opened, None if missing[1] else rows.client_state(WEB))
    _refused(rows, rows.approve("second", consent=consent), "no_consent_state")


def test_a_user_object_starts_without_the_state_of_a_page() -> None:
    user = _OAuthUser(user_id=USER_ID)
    assert (user.consent_opened_at, user.consent_client_state) == (None, None)


def test_a_client_that_changed_after_the_answer_was_accepted(
    rows: OAuthRows,  # noqa: F811
    opened: datetime,
) -> None:
    shown = rows.client_state(WEB)
    with rows.factory() as db:
        db.query(OAuth2Client).filter_by(client_id=WEB).one().client_name = "Another name"
        db.commit()
    _refused(rows, rows.approve("second", consent=(opened, shown)), "client_changed")


@pytest.mark.parametrize("since", [SAME, timedelta(microseconds=1), AFTER])
@pytest.mark.parametrize("only", [None, "access_token_revoked_at", "refresh_token_revoked_at"])
def test_a_connection_revoked_since_the_page_was_opened(
    rows: OAuthRows,  # noqa: F811
    opened: datetime,
    since: timedelta,
    only: str | None,
) -> None:
    seeded = _connection(rows, opened + since)
    if only is not None:
        _set(rows, seeded, **{only: opened - timedelta(minutes=10)})
    consent = (opened, rows.client_state(WEB))
    _refused(rows, rows.approve("second", consent=consent), "revoked_since_consent")


def test_other_rows_do_not_refuse(rows: OAuthRows, opened: datetime) -> None:  # noqa: F811
    _connection(rows, opened - timedelta(microseconds=1))
    # Rotated, not revoked.
    _connection(rows, opened + AFTER, revoked=False)
    _connection(rows, opened + AFTER, user_id="another-account")
    _connection(rows, opened + AFTER, client_id=client_id_of("secret", "second"))
    _connection(rows, opened + AFTER, host_profile="third")
    _connection(rows, opened + AFTER, host_profile=None)
    assert rows.counts()[OAuth2Token.__tablename__] == 6
    answer = rows.approve("second", consent=(opened, rows.client_state(WEB)))
    assert "code" in _sent(answer)


def test_the_default_profile_compares_nothing(
    rows: OAuthRows,  # noqa: F811
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    web = client_id_of("web")
    seeded = rows.token(client=web, revoked_at=utcnow() + AFTER)
    _set(rows, seeded, revoked=True)
    for name in ("client_state_digest", "grant_revoked_since_sync"):
        monkeypatch.setattr(oauth2_server, name, lambda *_args, name=name, **_kw: pytest.fail(name))
    assert "code" in _sent(rows.approve("default"))


# --- the exchange ---------------------------------------------------------------------------


def _pending(oauth: OAuthRows, profile: str) -> tuple[Seeded, datetime]:
    code = oauth.code(
        client=client_id_of("web", profile),
        profile=None if profile == "default" else profile,
        resource=own_resource(profile),
    )
    approved = utcnow().replace(microsecond=400_000)
    _set(oauth, code, auth_time=approved)
    return code, approved.replace(microsecond=0)


@pytest.mark.parametrize("since", [None, timedelta(microseconds=-1), timedelta(minutes=-5)])
def test_a_code_newer_than_the_client_is_exchanged(
    rows: OAuthRows,  # noqa: F811
    since: timedelta | None,
) -> None:
    code, approved = _pending(rows, "second")
    _client_changed_at(rows, WEB, None if since is None else approved + since)
    assert rows.exchange("second", code.value).status_code == 200


@pytest.mark.parametrize("since", [SAME, AFTER])
def test_a_code_older_than_the_client_is_refused(
    rows: OAuthRows,  # noqa: F811
    since: timedelta,
) -> None:
    code, approved = _pending(rows, "second")
    _client_changed_at(rows, WEB, approved + since)
    before = rows.columns(code)

    answer = rows.exchange("second", code.value)

    assert rows.log.named("oauth_authorization_code_client_changed") == [{"client_id": WEB}]
    unknown = rows.exchange("second", UNKNOWN_VALUE)
    assert (answer.status_code, answer.body) == (unknown.status_code, unknown.body)
    assert (answer.status_code, answer.body["error"]) == (400, "invalid_grant")
    assert rows.columns(code) == before is not None
    assert rows.counts()[OAuth2Token.__tablename__] == 0


def test_the_default_profile_exchanges_a_code_older_than_the_client(
    rows: OAuthRows,  # noqa: F811
) -> None:
    code, approved = _pending(rows, "default")
    _client_changed_at(rows, client_id_of("web"), approved + AFTER)
    assert rows.exchange("default", code.value).status_code == 200


def test_a_connection_survives_a_change_of_the_client(rows: OAuthRows) -> None:  # noqa: F811
    token = rows.token(client=WEB, profile="second", resource=own_resource("second"))
    _client_changed_at(rows, WEB, utcnow() + AFTER)
    assert rows.refresh("second", token.value).status_code == 200
