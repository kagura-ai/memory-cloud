"""A refresh on an additional host profile asks the access decision (#3407).

``auth.session_grant.host_profile_access_sync`` is replaced by a recording
stand-in, except where a test says that the real rows decide.
"""

from __future__ import annotations

import ast
import uuid
from dataclasses import replace
from pathlib import Path
from typing import Any

import pytest
from authlib.oauth2.rfc6749.errors import InvalidGrantError
from sqlalchemy import delete, update

from auth import oauth2_server
from auth.oauth2_server import (
    TemporarilyUnavailableError,
    _refuse_refresh_without_profile_access,
)
from config.settings import get_settings
from models.account_host_profile import AccountHostProfile
from models.auth import OAuth2Token
from tests.api.test_oauth_unknown_row_pins import UNKNOWN_GRANT_ANSWERS
from tests.auth._host_profiles import LISTED, SECOND, THIRD, use_profiles
from tests.auth._oauth_server_layer import (
    USER_ID,
    ModuleLog,
    OAuthRows,
    Seeded,
    client_id_of,
    own_resource,
    rows,  # noqa: F401 - a fixture
)
from utils.datetime import utcnow

REFUSED = "oauth_refresh_profile_access_refused"
_UNAVAILABLE = (400, {"error": "temporarily_unavailable"})


class _Decision:
    """The stand-in for the reader: one outcome, each question recorded."""

    def __init__(self, outcome: str) -> None:
        self.outcome = outcome
        self.asked: list[tuple[str, str]] = []
        self.sessions: list[Any] = []

    def __call__(self, user_id: str, host_profile: str, *, db: Any) -> str:
        self.asked.append((user_id, host_profile))
        self.sessions.append(db)
        return self.outcome


@pytest.fixture
def decision(monkeypatch: pytest.MonkeyPatch) -> _Decision:
    stand_in = _Decision("allow")
    monkeypatch.setattr("auth.session_grant.host_profile_access_sync", stand_in)
    return stand_in


# --- the question ---------------------------------------------------------------------

_CREDENTIAL = OAuth2Token(client_id="a-client", user_id="u-1")


def _ask(host_profile: str, session: Any = None) -> None:
    _refuse_refresh_without_profile_access(session, _CREDENTIAL, host_profile)


@pytest.mark.parametrize("profiles", [(), (LISTED,), (SECOND,)], ids=["empty", "listed", "second"])
def test_the_default_profile_never_asks(
    monkeypatch: pytest.MonkeyPatch, decision: _Decision, profiles: Any
) -> None:
    def _no_settings() -> Any:
        raise AssertionError("no setting expected")

    use_profiles(monkeypatch, *profiles)
    monkeypatch.setattr(oauth2_server, "get_settings", _no_settings)
    decision.outcome = "refuse"
    _ask("default")
    assert decision.asked == []


def test_the_setting_off_asks_nothing(monkeypatch: pytest.MonkeyPatch, decision: _Decision) -> None:
    assert get_settings().oauth_refresh_profile_access_check is True
    monkeypatch.setattr(get_settings(), "oauth_refresh_profile_access_check", False)
    decision.outcome = "refuse"
    _ask("second")
    assert decision.asked == []


def test_allow_goes_on(monkeypatch: pytest.MonkeyPatch, decision: _Decision) -> None:
    log, session = ModuleLog(monkeypatch), object()
    _ask("second", session)
    assert decision.asked == [("u-1", "second")]
    assert decision.sessions == [session]
    assert log.lines == []


@pytest.mark.parametrize(
    ("outcome", "error"),
    [
        ("refuse", InvalidGrantError),
        ("start", InvalidGrantError),
        ("unavailable", TemporarilyUnavailableError),
    ],
)
def test_any_other_outcome_refuses(
    monkeypatch: pytest.MonkeyPatch, decision: _Decision, outcome: str, error: type[Exception]
) -> None:
    log = ModuleLog(monkeypatch)
    decision.outcome = outcome
    with pytest.raises(error):
        _ask("second")
    assert log.lines == [{"event": REFUSED, "outcome": outcome, "client_id": "a-client"}]


# --- a refresh at the server ----------------------------------------------------------


def _token(oauth: OAuthRows, role: str = "web", **columns: Any) -> Seeded:
    seed = {"profile": "second", "resource": own_resource("second"), "grant_id": uuid.uuid4()}
    return oauth.token(client=client_id_of(role, "second"), **{**seed, **columns})


@pytest.mark.parametrize("role", ["web", "kept"])
@pytest.mark.parametrize("outcome", ["refuse", "start", "unavailable"])
def test_a_refused_refresh_changes_nothing(
    rows: OAuthRows,  # noqa: F811
    monkeypatch: pytest.MonkeyPatch,
    decision: _Decision,
    outcome: str,
    role: str,
) -> None:
    use_profiles(monkeypatch, SECOND)
    seeded, client = _token(rows, role), client_id_of(role, "second")
    before, counts = rows.columns(seeded), rows.counts()
    decision.outcome = outcome

    answer = rows.refresh("second", seeded.value, client)

    expected = _UNAVAILABLE if outcome == "unavailable" else UNKNOWN_GRANT_ANSWERS["refresh"]
    assert (answer.status_code, answer.body) == expected
    assert "retry-after" not in {name.lower() for name, _ in answer.headers}
    assert rows.columns(seeded) == before
    assert rows.counts() == counts

    decision.outcome = "allow"
    assert rows.refresh("second", seeded.value, client).status_code == 200
    assert decision.asked == [(USER_ID, "second")] * 2


def test_other_refusals_come_before_the_question(
    rows: OAuthRows,  # noqa: F811
    monkeypatch: pytest.MonkeyPatch,
    decision: _Decision,
) -> None:
    use_profiles(monkeypatch, SECOND, THIRD)
    decision.outcome = "unavailable"
    refused = UNKNOWN_GRANT_ANSWERS["refresh"]

    def answer(value: str, **form: str) -> tuple[int, Any]:
        got = rows.refresh("second", value, **form)
        return got.status_code, got.body

    assert answer("value-without-a-row") == refused
    assert answer(_token(rows, revoked_at=utcnow()).value) == refused
    of_another_profile = _token(rows, profile="third", resource=own_resource("third"))
    assert answer(of_another_profile.value) == refused
    # A token of another client.
    assert answer(_token(rows, "kept").value) == refused
    status, body = answer(_token(rows).value, scope="memory:read memory:admin")
    assert (status, body["error"]) == (400, "invalid_scope")
    assert decision.asked == []


def test_the_question_comes_before_the_audience(
    rows: OAuthRows,  # noqa: F811
    monkeypatch: pytest.MonkeyPatch,
    decision: _Decision,
) -> None:
    use_profiles(monkeypatch, SECOND)
    seeded = _token(rows)
    foreign = {"resource": "https://other.example.net/mcp"}

    decision.outcome = "refuse"
    refused = rows.refresh("second", seeded.value, **foreign)
    assert (refused.status_code, refused.body) == UNKNOWN_GRANT_ANSWERS["refresh"]

    decision.outcome = "allow"
    assert rows.refresh("second", seeded.value, **foreign).body["error"] == "invalid_target"


def test_real_rows_decide(
    rows: OAuthRows,  # noqa: F811
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    use_profiles(monkeypatch, SECOND)
    seeded = _token(rows, "kept")
    refused = UNKNOWN_GRANT_ANSWERS["refresh"]
    row = AccountHostProfile.user_id == USER_ID, AccountHostProfile.host_profile == "second"

    def answer() -> tuple[int, Any]:
        got = rows.refresh("second", seeded.value, client_id_of("kept", "second"))
        return got.status_code, got.body

    def write(statement: Any) -> None:
        with rows.factory() as db:
            db.execute(statement.where(*row))
            db.commit()

    assert answer()[0] == 200
    write(update(AccountHostProfile).values(state="ended"))
    assert answer() == refused
    write(delete(AccountHostProfile))
    assert answer() == refused
    use_profiles(monkeypatch, replace(SECOND, self_start=True))
    assert answer() == refused


def test_only_the_refresh_grant_uses_this_helper() -> None:
    tree = ast.parse(Path(oauth2_server.__file__).read_text(encoding="utf-8"))
    helper = _refuse_refresh_without_profile_access.__name__
    callers = [
        (owner.name, function.name)
        for owner in ast.walk(tree)
        if isinstance(owner, ast.ClassDef)
        for function in owner.body
        if isinstance(function, ast.FunctionDef)
        for node in ast.walk(function)
        if isinstance(node, ast.Call) and ast.unparse(node.func) == helper
    ]
    assert callers == [("RefreshTokenGrant", "validate_token_request")]
    names = [node.id for node in ast.walk(tree) if isinstance(node, ast.Name)]
    assert names.count(helper) == 1

    (grant,) = [
        node
        for node in tree.body
        if isinstance(node, ast.ClassDef) and node.name == "RefreshTokenGrant"
    ]
    (validate,) = [
        node
        for node in grant.body
        if isinstance(node, ast.FunctionDef) and node.name == "validate_token_request"
    ]
    # The docstring, the library's validation, the credential, the question.
    first, second, third = validate.body[1:4]
    assert ast.unparse(first) == "super().validate_token_request()"
    assert ast.unparse(second).startswith("credential = ")
    assert isinstance(third, ast.Expr) and isinstance(third.value, ast.Call)
    assert ast.unparse(third.value.func) == helper

    modules = {node.module for node in ast.walk(tree) if isinstance(node, ast.ImportFrom)}
    assert "auth.session_grant" in modules
    assert "auth.host_profile_access" not in modules
