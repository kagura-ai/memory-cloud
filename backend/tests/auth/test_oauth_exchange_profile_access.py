"""A code exchange on an additional host profile asks the access decision (#3418).

``auth.session_grant.host_profile_access_sync`` is replaced by the recording
stand-in ``decision``, except where a test says that the real rows decide.
"""

from __future__ import annotations

import uuid
from datetime import timedelta
from typing import Any

import pytest
from sqlalchemy import update

from models.auth import OAuth2Client
from tests.api.test_oauth_unknown_row_pins import UNKNOWN_GRANT_ANSWERS
from tests.auth._host_profiles import LISTED, SECOND, THIRD, use_profiles
from tests.auth._oauth_server_layer import (
    UNKNOWN_VALUE,
    OAuthRows,
    Seeded,
    client_id_of,
    own_resource,
    rows,  # noqa: F401 - a fixture
)
from tests.auth.test_oauth_refresh_profile_access import (
    _Decision,
    decision,  # noqa: F401 - a fixture
)
from utils.datetime import utcnow

UNKNOWN_CODE = UNKNOWN_GRANT_ANSWERS["code"]


def _code(oauth: OAuthRows, profile: str = "second", **columns: Any) -> Seeded:
    """A code of ``profile``, for the client ``web`` of ``second``."""
    seed = {
        "client": client_id_of("web", "second"),
        "profile": profile,
        "resource": own_resource(profile),
        "grant_id": uuid.uuid4(),
    }
    return oauth.code(**{**seed, **columns})


@pytest.mark.parametrize("profiles", [(), (LISTED,), (SECOND,)], ids=["empty", "listed", "second"])
def test_the_default_profile_never_asks(
    rows: OAuthRows,  # noqa: F811
    monkeypatch: pytest.MonkeyPatch,
    decision: _Decision,  # noqa: F811
    profiles: Any,
) -> None:
    use_profiles(monkeypatch, *profiles)
    decision.outcome = "refuse"
    assert rows.exchange("default", rows.code().value).status_code == 200
    assert decision.asked == []


def _error(error: str, description: str) -> tuple[int, dict[str, str]]:
    return 400, {"error": error, "error_description": description}


#: What is wrong -> the columns of the code, what the request sends, the answer.
OTHER_REFUSALS: dict[str, tuple[dict[str, Any], dict[str, str], tuple[int, Any]]] = {
    "unknown": ({}, {}, UNKNOWN_CODE),
    "expired": ({"expires_in": -60}, {}, UNKNOWN_CODE),
    "of-another-profile": (
        {"profile": "third", "resource": own_resource("third")},
        {},
        UNKNOWN_CODE,
    ),
    "of-another-client": ({}, {"client_id": client_id_of("kept", "second")}, UNKNOWN_CODE),
    "older-than-its-client": ({}, {}, UNKNOWN_CODE),
    "redirect-uri": (
        {},
        {"redirect_uri": "https://client.example.test/another"},
        _error("invalid_grant", "Invalid 'redirect_uri' in request."),
    ),
    "verifier": (
        {},
        {"code_verifier": "another-verifier-of-the-tests-0123456789-0123456789"},
        _error("invalid_grant", "Code challenge failed."),
    ),
    "no-verifier": (
        {},
        {"code_verifier": ""},
        _error("invalid_request", "Missing 'code_verifier'"),
    ),
}


@pytest.mark.parametrize("case", OTHER_REFUSALS)
def test_other_refusals_come_before_the_question(
    rows: OAuthRows,  # noqa: F811
    monkeypatch: pytest.MonkeyPatch,
    decision: _Decision,  # noqa: F811
    case: str,
) -> None:
    use_profiles(monkeypatch, SECOND, THIRD)
    decision.outcome = "unavailable"
    columns, form, expected = OTHER_REFUSALS[case]
    seeded = _code(rows, **columns)
    if case == "older-than-its-client":
        with rows.factory() as db:
            db.execute(
                update(OAuth2Client)
                .where(OAuth2Client.client_id == client_id_of("web", "second"))
                .values(updated_at=utcnow() + timedelta(seconds=5))
            )
            db.commit()
    before, counts = rows.columns(seeded), rows.counts()

    presented = UNKNOWN_VALUE if case == "unknown" else seeded.value
    answer = rows.exchange("second", presented, **form)

    assert (answer.status_code, answer.body) == expected
    assert decision.asked == []
    assert before is not None and rows.columns(seeded) == before
    assert rows.counts() == counts
