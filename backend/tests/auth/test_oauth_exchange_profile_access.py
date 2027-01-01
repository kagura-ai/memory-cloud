"""A code exchange on an additional host profile asks the access decision (#3418).

``auth.session_grant.host_profile_access_sync`` is replaced by the recording
stand-in ``decision``, except where a test says that the real rows decide.
"""

from __future__ import annotations

import ast
import uuid
from dataclasses import replace
from datetime import timedelta
from pathlib import Path
from typing import Any

import pytest
from sqlalchemy import delete, update

from auth import oauth2_server
from config.settings import get_settings
from models.account_host_profile import AccountHostProfile
from models.auth import OAuth2Client, OAuth2Token
from tests.api.test_oauth_unknown_row_pins import UNKNOWN_GRANT_ANSWERS
from tests.auth._host_profiles import LISTED, SECOND, THIRD, use_profiles
from tests.auth._oauth_server_layer import (
    UNKNOWN_VALUE,
    USER_ID,
    OAuthRows,
    Seeded,
    add_access,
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
REFUSED_EVENT = "oauth_exchange_profile_access_refused"
REFUSED = (400, {"error": "invalid_grant"})
UNAVAILABLE = (400, {"error": "temporarily_unavailable"})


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


# --- the question ---------------------------------------------------------------------


@pytest.mark.parametrize("outcome", ["refuse", "start", "unavailable"])
def test_a_refused_exchange_changes_nothing(
    rows: OAuthRows,  # noqa: F811
    monkeypatch: pytest.MonkeyPatch,
    decision: _Decision,  # noqa: F811
    outcome: str,
) -> None:
    use_profiles(monkeypatch, SECOND)
    seeded = _code(rows)
    before, counts = rows.columns(seeded), rows.counts()
    assert before is not None
    decision.outcome = outcome

    answer = rows.exchange("second", seeded.value)

    expected = UNAVAILABLE if outcome == "unavailable" else REFUSED
    assert (answer.status_code, answer.body) == expected
    assert "retry-after" not in {name.lower() for name, _ in answer.headers}
    assert rows.columns(seeded) == before
    assert rows.counts() == counts
    assert rows.log.named(REFUSED_EVENT) == [
        {"outcome": outcome, "client_id": client_id_of("web", "second"), "profile": "second"}
    ]
    assert "oauth_refresh_profile_access_refused" not in rows.log.events()

    decision.outcome = "allow"
    assert rows.exchange("second", seeded.value).status_code == 200
    (token,) = rows.all(OAuth2Token)
    assert (token.grant_id, token.host_profile, token.resource) == (
        before["grant_id"],
        "second",
        own_resource("second"),
    )
    assert rows.columns(seeded) is None
    assert decision.asked == [(USER_ID, "second")] * 2


def test_allow_logs_no_refusal(
    rows: OAuthRows,  # noqa: F811
    monkeypatch: pytest.MonkeyPatch,
    decision: _Decision,  # noqa: F811
) -> None:
    use_profiles(monkeypatch, SECOND)
    assert rows.exchange("second", _code(rows).value).status_code == 200
    assert decision.asked == [(USER_ID, "second")]
    assert rows.log.named(REFUSED_EVENT) == []


def test_the_setting_of_the_refresh_does_not_cover_the_exchange(
    rows: OAuthRows,  # noqa: F811
    monkeypatch: pytest.MonkeyPatch,
    decision: _Decision,  # noqa: F811
) -> None:
    use_profiles(monkeypatch, SECOND)
    monkeypatch.setattr(get_settings(), "oauth_refresh_profile_access_check", False)
    decision.outcome = "refuse"
    answer = rows.exchange("second", _code(rows).value)
    assert (answer.status_code, answer.body) == REFUSED
    assert decision.asked == [(USER_ID, "second")]


def test_the_question_comes_before_the_audience(
    rows: OAuthRows,  # noqa: F811
    monkeypatch: pytest.MonkeyPatch,
    decision: _Decision,  # noqa: F811
) -> None:
    use_profiles(monkeypatch, SECOND)
    seeded = _code(rows)
    before = rows.columns(seeded)
    foreign = {"resource": "https://other.example.net/mcp"}

    decision.outcome = "refuse"
    refused = rows.exchange("second", seeded.value, **foreign)
    assert (refused.status_code, refused.body) == REFUSED
    assert rows.columns(seeded) == before

    decision.outcome = "allow"
    assert rows.exchange("second", seeded.value, **foreign).body["error"] == "invalid_target"
    assert rows.columns(seeded) == before


def test_a_consumed_code_asks_nothing(
    rows: OAuthRows,  # noqa: F811
    monkeypatch: pytest.MonkeyPatch,
    decision: _Decision,  # noqa: F811
) -> None:
    use_profiles(monkeypatch, SECOND)
    seeded = _code(rows)
    assert rows.exchange("second", seeded.value).status_code == 200
    again = rows.exchange("second", seeded.value)
    assert (again.status_code, again.body) == UNKNOWN_CODE
    assert decision.asked == [(USER_ID, "second")]


def test_real_rows_decide(
    rows: OAuthRows,  # noqa: F811
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    use_profiles(monkeypatch, SECOND)
    seeded = _code(rows)
    row = AccountHostProfile.user_id == USER_ID, AccountHostProfile.host_profile == "second"

    def answer() -> tuple[int, Any]:
        got = rows.exchange("second", seeded.value)
        return got.status_code, got.body

    def write(statement: Any) -> None:
        with rows.factory() as db:
            db.execute(statement.where(*row))
            db.commit()

    write(update(AccountHostProfile).values(state="ended"))
    assert answer() == REFUSED
    write(delete(AccountHostProfile))
    assert answer() == REFUSED
    use_profiles(monkeypatch, replace(SECOND, self_start=True))
    assert answer() == REFUSED
    with rows.factory() as db:
        add_access(db, "second")
        db.commit()
    assert answer()[0] == 200


# --- who asks -------------------------------------------------------------------------


def _callers(tree: ast.Module, helper: str) -> list[str]:
    """The functions of the module that call ``helper``, one entry per call."""
    found: list[str] = []

    def visit(node: ast.AST, owner: str) -> None:
        if isinstance(node, ast.ClassDef | ast.FunctionDef | ast.AsyncFunctionDef):
            owner = f"{owner}.{node.name}".lstrip(".")
        if isinstance(node, ast.Call) and ast.unparse(node.func) == helper:
            found.append(owner)
        for child in ast.iter_child_nodes(node):
            visit(child, owner)

    visit(tree, "")
    return found


def test_who_asks() -> None:
    tree = ast.parse(Path(oauth2_server.__file__).read_text(encoding="utf-8"))
    helper = "_refuse_without_profile_access"
    exchange = "AuthorizationCodeGrant.validate_token_request"
    assert sorted(_callers(tree, helper)) == [exchange, "_refuse_refresh_without_profile_access"]
    assert _callers(tree, "profile_access_sync") == [helper]
    # Used by its name nowhere else: not handed on, not under another name.
    names = [node.id for node in ast.walk(tree) if isinstance(node, ast.Name)]
    assert names.count(helper) == 2

    (validate,) = [
        function
        for node in tree.body
        if isinstance(node, ast.ClassDef) and node.name == "AuthorizationCodeGrant"
        for function in node.body
        if isinstance(function, ast.FunctionDef) and function.name == "validate_token_request"
    ]
    # The docstring, the library's validation, the code, the question.
    first, second, third = validate.body[1:4]
    assert ast.unparse(first) == "super().validate_token_request()"
    assert ast.unparse(second).startswith("code = ")
    assert isinstance(third, ast.Expr) and isinstance(third.value, ast.Call)
    assert ast.unparse(third.value.func) == helper
