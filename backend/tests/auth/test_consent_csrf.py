"""The consent form's CSRF token is a keyed hash of the browser session (#2199).

Stateless: the token is recomputed from the session id on every POST, so
every tab of one session shares it and a new sign-in (new session id)
invalidates an open consent page. The validator is type-strict and fails
closed, so a test double or a missing value never reaches the HMAC.

The second half is about the token of an additional host profile (#3413): it
carries the time the page was opened and is bound to all the page showed.
"""

from __future__ import annotations

from dataclasses import fields, replace
from datetime import datetime, timedelta
from unittest.mock import MagicMock

import pytest

from auth.consent_csrf import (
    CONSENT_PAGE_MAX_AGE_SECONDS,
    ConsentState,
    consent_csrf_token,
    consent_csrf_valid,
    consent_page_time,
    consent_state_opened_at,
    consent_state_token,
    request_parameters_digest,
)
from config.settings import get_settings


def test_same_session_gives_the_same_token() -> None:
    assert consent_csrf_token("sid-a") == consent_csrf_token("sid-a")


def test_sessions_get_different_tokens() -> None:
    assert consent_csrf_token("sid-a") != consent_csrf_token("sid-b")


def test_the_token_is_the_recorded_one(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(get_settings(), "audit_hmac_key", "a-key-of-the-tests")
    assert (
        consent_csrf_token("sid-a")
        == "8095d764338e536f9b35cca7818bef2f087c31b21427ef3b72d65df74410d2c1"
    )


def test_token_is_keyed(monkeypatch: pytest.MonkeyPatch) -> None:
    before = consent_csrf_token("sid-a")
    monkeypatch.setattr(get_settings(), "audit_hmac_key", "another-key")
    assert consent_csrf_token("sid-a") != before


def test_token_is_not_the_session_id() -> None:
    token = consent_csrf_token("sid-a")
    assert "sid-a" not in token
    assert len(token) == 64


def test_matching_token_is_valid() -> None:
    assert consent_csrf_valid("sid-a", consent_csrf_token("sid-a")) is True


@pytest.mark.parametrize(
    "presented",
    [None, "", "wrong", "0" * 64, "0" * 63, consent_csrf_token("sid-b"), MagicMock(), 123],
)
def test_other_presented_values_are_invalid(presented: object) -> None:
    assert consent_csrf_valid("sid-a", presented) is False


@pytest.mark.parametrize("session_id", [None, "", MagicMock(), 7])
def test_no_usable_session_id_is_invalid(session_id: object) -> None:
    assert consent_csrf_valid(session_id, consent_csrf_token("sid-a")) is False


# --- the token of an additional host profile --------------------------------------------

#: 1_800_000_000 seconds after the epoch, and a fraction the token does not keep.
NOW = datetime(2027, 1, 15, 8, 0, 0, 987_654)
OPENED = 1_800_000_000
STATE = ConsentState(
    session_id="sid-a",
    user_id="u-1",
    host_profile="second",
    client_id="client-a",
    client_state="c" * 64,
    parameters="d" * 64,
)


@pytest.fixture
def clock(monkeypatch: pytest.MonkeyPatch) -> MagicMock:
    now = MagicMock(return_value=NOW)
    monkeypatch.setattr("auth.consent_csrf.utcnow", now)
    return now


@pytest.mark.usefixtures("clock")
def test_the_token_gives_the_time_the_page_was_opened() -> None:
    assert consent_page_time() == OPENED
    token = consent_state_token(STATE, opened_at=OPENED)
    assert token.startswith(f"p1.{OPENED}.")
    assert consent_state_opened_at(STATE, token) == OPENED
    for private in ("sid-a", "u-1", "client-a", STATE.client_state, STATE.parameters):
        assert private not in token


@pytest.mark.usefixtures("clock")
def test_the_state_token_is_keyed(monkeypatch: pytest.MonkeyPatch) -> None:
    token = consent_state_token(STATE, opened_at=OPENED)
    monkeypatch.setattr(get_settings(), "audit_hmac_key", "another-key")
    assert consent_state_opened_at(STATE, token) == "mismatch"


@pytest.mark.usefixtures("clock")
@pytest.mark.parametrize("name", [field.name for field in fields(ConsentState)])
def test_each_part_of_the_state_is_bound(name: str) -> None:
    token = consent_state_token(STATE, opened_at=OPENED)
    assert consent_state_opened_at(replace(STATE, **{name: "other"}), token) == "mismatch"


@pytest.mark.usefixtures("clock")
def test_a_value_moved_to_the_next_part_is_another_state() -> None:
    token = consent_state_token(replace(STATE, user_id="ab", host_profile="c"), opened_at=OPENED)
    moved = replace(STATE, user_id="a", host_profile="bc")
    assert consent_state_opened_at(moved, token) == "mismatch"


@pytest.mark.usefixtures("clock")
@pytest.mark.parametrize("name", [field.name for field in fields(ConsentState)])
@pytest.mark.parametrize("value", ["", None, MagicMock()], ids=["empty", "none", "double"])
def test_a_state_with_a_part_missing_accepts_nothing(name: str, value: object) -> None:
    token = consent_state_token(replace(STATE, **{name: ""}), opened_at=OPENED)
    expected = "no_session_id" if name == "session_id" else "mismatch"
    assert consent_state_opened_at(replace(STATE, **{name: value}), token) == expected


@pytest.mark.usefixtures("clock")
def test_an_edited_time_is_a_mismatch() -> None:
    _, _, digest = consent_state_token(STATE, opened_at=OPENED).split(".")
    for opened_at in (OPENED - 1, OPENED + 1, OPENED - 2 * CONSENT_PAGE_MAX_AGE_SECONDS):
        assert consent_state_opened_at(STATE, f"p1.{opened_at}.{digest}") == "mismatch"


@pytest.mark.parametrize(
    ("age", "accepted"),
    [
        (0, True),
        (CONSENT_PAGE_MAX_AGE_SECONDS, True),
        (CONSENT_PAGE_MAX_AGE_SECONDS + 1, False),
        (-1, False),
    ],
)
def test_the_age_of_a_page(clock: MagicMock, age: int, accepted: bool) -> None:
    token = consent_state_token(STATE, opened_at=OPENED)
    clock.return_value = NOW + timedelta(seconds=age)
    assert consent_state_opened_at(STATE, token) == (OPENED if accepted else "expired")


@pytest.mark.usefixtures("clock")
@pytest.mark.parametrize("presented", [None, ""])
def test_no_state_token_is_missing(presented: object) -> None:
    assert consent_state_opened_at(STATE, presented) == "missing"


@pytest.mark.usefixtures("clock")
def test_another_form_is_a_mismatch() -> None:
    token = consent_state_token(STATE, opened_at=OPENED)
    digest = token.rsplit(".", 1)[1]
    for presented in (
        MagicMock(),
        7,
        token.encode(),
        "wrong",
        token + "\n",
        token + "0",
        token.upper(),
        f"p1.0{OPENED}.{digest}",
        f"p1.-{OPENED}.{digest}",
        f"p1.\uff11{str(OPENED)[1:]}.{digest}",
        f"p1.{'9' * 13}.{digest}",
        f"p2.{OPENED}.{digest}",
        f"p1.{OPENED}.{'0' * 64}",
        f"p1.{OPENED}.",
    ):
        assert consent_state_opened_at(STATE, presented) == "mismatch", repr(presented)


@pytest.mark.usefixtures("clock")
def test_neither_form_passes_as_the_other() -> None:
    assert consent_state_opened_at(STATE, consent_csrf_token("sid-a")) == "mismatch"
    token = consent_state_token(STATE, opened_at=OPENED)
    assert consent_csrf_valid("sid-a", token) is False
    assert consent_csrf_valid("sid-a", token.rsplit(".", 1)[1]) is False


def test_the_digest_of_the_request_parameters() -> None:
    pairs = [("client_id", "a"), ("state", "x&y=\n\u00e9"), ("scope", "")]
    digest = request_parameters_digest(pairs)
    assert digest == request_parameters_digest(reversed(pairs))
    assert digest == request_parameters_digest(dict(pairs).items())
    for other in (
        pairs[:-1],
        [*pairs, ("unknown", "1")],
        [*pairs, pairs[0]],
        [("client_id", "b"), *pairs[1:]],
        [("client_ida", ""), *pairs[1:]],
        [],
    ):
        assert request_parameters_digest(other) != digest
