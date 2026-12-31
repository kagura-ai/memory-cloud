"""The end of one OAuth grant on PostgreSQL (#3410).

The first part pins the default profile: a refresh token that was already
rotated and is presented again, and a revocation of a refresh token, touch no
other row of the grant. It is not edited to follow a change.

Run on a private database only (``REQUIRE_TEST_DATABASE=1 TEST_DATABASE_URL=...``).
"""

from __future__ import annotations

from typing import Any
from urllib.parse import parse_qs, urlparse

import pytest

from api.routes import oauth as oauth_routes
from models.auth import OAuth2Token
from tests.auth._host_profiles import LISTED, SECOND, use_profiles
from tests.auth._oauth_server_layer import OAuthRows, Seeded
from tests.integration._oauth_profile_pins import EXPECTED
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
