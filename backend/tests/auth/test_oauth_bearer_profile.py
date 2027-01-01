"""An OAuth access token within the host profile of the request (#3408).

The lookup compares the row's host profile in SQL: a token of another profile
is not found, and the REST API answers, logs and counts the request as one with
an unknown token. The session stand-in answers a token only to a statement that
asks for its profile; the rows themselves are in
``tests/integration/test_oauth_bearer_profile_db.py``.
"""

from __future__ import annotations

from types import SimpleNamespace
from typing import Any
from unittest.mock import MagicMock

import pytest
from fastapi.testclient import TestClient
from sqlalchemy.dialects import postgresql
from structlog.testing import capture_logs

import auth.oauth2_bearer as bearer
from auth.oauth2_bearer import find_active_oauth_token
from tests.auth._host_profiles import LISTED, SECOND, use_profiles
from tests.auth.test_audience_policy import REST_STORED
from tests.auth.test_oauth_usage_rest_hook import _BEARER, _WORKSPACE, _app, _install
from tests.integration._sign_in_pins import shapes

ORIGIN = "https://memory.example.com"
DEFAULT_HOST = "memory.example.com"
SECOND_HOST = "second.example.org"
TOKEN = "opaque-oauth-token"


@pytest.fixture(autouse=True)
def _origin(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("FRONTEND_URL", ORIGIN)
    monkeypatch.delenv("MCP_BASE_PATH", raising=False)


def token_row(
    *,
    host_profile: str | None = None,
    scope: str | None = "memory:read memory:write",
    resource: str | None = None,
    grant_id: Any = None,
    revoked: bool = False,
    expired: bool = False,
) -> SimpleNamespace:
    return SimpleNamespace(
        id=7,
        user_id="user-1",
        scope=scope,
        resource=resource,
        client_id="client-1",
        host_profile=host_profile,
        grant_id=grant_id,
        is_revoked=lambda: revoked,
        is_expired=lambda: expired,
    )


class ProfileDb:
    """A session double that answers a token only within the profile the statement names."""

    def __init__(self, token: Any, *, client: Any = None, default_context: Any = None) -> None:
        self.token = token
        self.client = client
        self.default_context = default_context
        self.statements: list[Any] = []

    async def execute(self, statement: Any, *_args: Any, **_kwargs: Any) -> Any:
        self.statements.append(statement)
        (shape,) = shapes([" ".join(str(statement).split())])
        if shape == "SELECT oauth_tokens":
            # No bound profile: the comparison is with NULL, the default profile.
            asked = statement.compile().params.get("host_profile_id_1")
            held = self.token is not None and self.token.host_profile == asked
            value = self.token if held else None
        else:
            value = {
                "SELECT users": _WORKSPACE,
                "SELECT oauth_clients": self.client,
                "SELECT oauth_grant_settings": self.default_context,
            }[shape]
        return SimpleNamespace(scalar_one_or_none=lambda: value)

    @property
    def shapes(self) -> list[str]:
        return shapes([" ".join(str(statement).split()) for statement in self.statements])


class Lines:
    """Stands in for a module's structured logger: every line, of every level."""

    def __init__(self) -> None:
        self.lines: list[tuple[str, str, dict[str, Any]]] = []

    def __getattr__(self, level: str) -> Any:
        if level not in ("debug", "info", "warning", "error"):
            raise AttributeError(level)
        return lambda event, **keywords: self.lines.append((level, event, keywords))


@pytest.fixture
def lines(monkeypatch: pytest.MonkeyPatch) -> list[tuple[str, str, dict[str, Any]]]:
    """What ``auth.oauth2_bearer`` logs, its debug lines included."""
    recorder = Lines()
    monkeypatch.setattr(bearer, "logger", recorder)
    return recorder.lines


NOT_FOUND = ("debug", "oauth_bearer_token_not_found", {})
REFUSED = ("warning", "oauth_bearer_audience_refused", {})


# ------------------------------------------------------------------ the lookup


def _compiled(statement: Any) -> Any:
    return statement.compile(dialect=postgresql.dialect())


async def test_the_statement_of_the_default_profile() -> None:
    db = ProfileDb(None)
    await find_active_oauth_token(TOKEN, db, host_profile="default")  # type: ignore[arg-type]
    (statement,) = db.statements
    compiled = _compiled(statement)
    condition = str(compiled).split("WHERE", 1)[1]
    assert "oauth_tokens.access_token IN (" in condition
    assert "oauth_tokens.host_profile_id IS NOT DISTINCT FROM NULL" in condition
    assert condition.count(" AND ") == 1
    assert list(compiled.params) == ["access_token_1"]


async def test_the_statement_of_an_additional_profile() -> None:
    db = ProfileDb(None)
    await find_active_oauth_token(TOKEN, db, host_profile="second")  # type: ignore[arg-type]
    (statement,) = db.statements
    compiled = _compiled(statement)
    assert "oauth_tokens.host_profile_id IS NOT DISTINCT FROM %(host_profile_id_1)s" in str(
        compiled
    )
    assert compiled.params["host_profile_id_1"] == "second"


async def test_the_profile_is_a_required_keyword() -> None:
    db: Any = ProfileDb(None)
    with pytest.raises(TypeError):
        await find_active_oauth_token(TOKEN, db)  # type: ignore[call-arg]
    with pytest.raises(TypeError):
        await find_active_oauth_token(TOKEN, db, "default")  # type: ignore[misc]
    assert db.statements == []


@pytest.mark.parametrize("profile", ["default", "second", ""])
async def test_an_empty_token_is_none_without_a_statement(profile: str) -> None:
    db: Any = ProfileDb(token_row())
    assert await find_active_oauth_token("", db, host_profile=profile) is None
    assert db.statements == []


@pytest.mark.parametrize("token", [TOKEN, ""])
@pytest.mark.parametrize("profile", [7, None, MagicMock()], ids=["int", "none", "mock"])
async def test_a_profile_that_is_no_string_is_an_error(profile: Any, token: str) -> None:
    db: Any = ProfileDb(token_row())
    with pytest.raises(ValueError, match="^Invalid host profile id$"):
        await find_active_oauth_token(token, db, host_profile=profile)
    assert db.statements == []


async def test_the_empty_string_is_no_profile() -> None:
    db: Any = ProfileDb(token_row())
    with pytest.raises(ValueError, match="^Invalid host profile id$"):
        await find_active_oauth_token(TOKEN, db, host_profile="")
    assert db.statements == []


@pytest.mark.parametrize(("stored", "asked"), [(None, "default"), ("second", "second")])
async def test_a_row_of_the_profile(lines, stored: str | None, asked: str) -> None:
    row = token_row(host_profile=stored)
    db: Any = ProfileDb(row)
    assert await find_active_oauth_token(TOKEN, db, host_profile=asked) is row
    assert lines == []


@pytest.mark.parametrize("state", ["revoked", "expired"])
@pytest.mark.parametrize(("stored", "asked"), [(None, "default"), ("second", "second")])
async def test_an_inactive_row_of_the_profile(
    lines, stored: str | None, asked: str, state: str
) -> None:
    db: Any = ProfileDb(token_row(host_profile=stored, **{state: True}))
    assert await find_active_oauth_token(TOKEN, db, host_profile=asked) is None
    assert lines == [("debug", f"oauth_bearer_token_{state}", {"token_id": 7})]


@pytest.mark.parametrize("state", [{}, {"revoked": True}, {"expired": True}], ids=repr)
@pytest.mark.parametrize(
    ("stored", "asked"), [("second", "default"), (None, "second"), ("second", "third")]
)
async def test_a_row_of_another_profile_is_not_found(
    lines, stored: str | None, asked: str, state: dict[str, bool]
) -> None:
    db: Any = ProfileDb(token_row(host_profile=stored, **state))
    assert await find_active_oauth_token(TOKEN, db, host_profile=asked) is None
    assert lines == [NOT_FOUND]
    assert len(db.statements) == 1


# ---------------------------------------------------------------- the REST API


def read(db: ProfileDb, host: str = DEFAULT_HOST) -> tuple[tuple[int, str, str | None], list[str]]:
    """``GET /_t/read`` on ``host``: the answer, and the warning events of the application."""
    client = TestClient(_app(db), raise_server_exceptions=False)  # type: ignore[arg-type]
    with capture_logs() as events:
        response = client.get("/_t/read", headers={**_BEARER, "Host": host})
    answer = (response.status_code, response.text, response.headers.get("www-authenticate"))
    return answer, [e["event"] for e in events if e["log_level"] in ("warning", "error")]


INVALID = (401, '{"detail":"Invalid or expired Bearer token"}', None)
INVALID_LINE = ["invalid_oauth_bearer_attempt"]


@pytest.mark.parametrize("state", [{}, {"revoked": True}], ids=["live", "revoked"])
@pytest.mark.parametrize(("stored", "host"), [("second", DEFAULT_HOST), (None, SECOND_HOST)])
def test_a_token_of_another_profile_is_an_unknown_token(
    monkeypatch, lines, stored: str | None, host: str, state: dict[str, bool]
) -> None:
    use_profiles(monkeypatch, SECOND)
    observer = _install(monkeypatch, "on")
    assert observer is not None
    principals: list[tuple[Any, ...]] = []
    monkeypatch.setattr(
        "auth.history_principal.set_history_principal",
        lambda *args, **kwargs: principals.append((*args, *kwargs)),
    )

    unknown = ProfileDb(None)
    expected = read(unknown, host)
    assert expected == (INVALID, INVALID_LINE)
    expected_lines = list(lines)
    lines.clear()
    principals.clear()

    db = ProfileDb(token_row(host_profile=stored, **state))
    assert read(db, host) == expected
    assert lines == expected_lines == [NOT_FOUND]
    assert db.shapes == unknown.shapes == ["SELECT oauth_tokens"]
    assert (observer._counts, observer._refusals) == ({}, {})
    # The reset at the start of the request, and nothing after it.
    assert principals == [()]


def test_a_token_of_the_requests_own_additional_profile_is_refused(monkeypatch, lines) -> None:
    use_profiles(monkeypatch, SECOND)
    db = ProfileDb(token_row(host_profile="second"))
    assert read(db, SECOND_HOST) == (INVALID, INVALID_LINE)
    assert lines == [REFUSED]
    assert db.shapes == ["SELECT oauth_tokens"]


# ------------------------------- the audience names a host of a configured entry

ON_AN_ENTRY = [
    pytest.param(LISTED, "https://listed.example.org/aud", id="listed"),
    pytest.param(LISTED, "https://LISTED.example.org.:8443/x", id="listed-another-form"),
    pytest.param(SECOND, "https://second.example.org/mcp", id="second-mcp"),
    pytest.param(SECOND, "https://www.second.example.org/x", id="second-other-host"),
]
#: What the default profile accepts beside a configured entry.
STILL_ACCEPTED = [
    *REST_STORED,
    "https://x.listed.example.org/",
    "https://x.second.example.org/mcp",
]


@pytest.fixture
def rejected(monkeypatch) -> list[tuple[tuple, dict[str, Any]]]:
    """Every call for the record of a rejected credential."""
    calls: list[tuple[tuple, dict[str, Any]]] = []

    async def record(*args: Any, **kwargs: Any) -> None:
        calls.append((args, kwargs))

    monkeypatch.setattr("services.sign_in_records.record_rejected_credential", record)
    return calls


@pytest.mark.parametrize(("entry", "resource"), ON_AN_ENTRY)
def test_the_default_profile_refuses_an_audience_on_a_host_of_the_entry(
    monkeypatch, rejected, entry, resource: str
) -> None:
    use_profiles(monkeypatch, entry)
    observer = _install(monkeypatch, "on")
    assert observer is not None
    db = ProfileDb(token_row(resource=resource))
    assert read(db) == (INVALID, ["oauth_bearer_audience_refused", *INVALID_LINE])
    assert db.shapes == ["SELECT oauth_tokens"]
    assert (observer._counts, observer._refusals) == ({}, {})
    # Recorded like every invalid Bearer token.
    ((args, kwargs),) = rejected
    assert len(args) == 1
    assert kwargs == {"kind": "oauth_bearer", "credential": TOKEN, "surface": "rest"}


@pytest.mark.parametrize("entry", [LISTED, SECOND], ids=["listed", "second"])
def test_the_default_profile_accepts_every_other_audience(monkeypatch, rejected, entry) -> None:
    use_profiles(monkeypatch, entry)
    for resource in STILL_ACCEPTED:
        db = ProfileDb(token_row(resource=resource))
        (status, _body, _challenge), events = read(db)
        assert (status, events) == (200, []), resource
        assert db.shapes == ["SELECT oauth_tokens", "SELECT users"]
    assert rejected == []


def test_without_a_configured_profile_every_audience_is_accepted(monkeypatch) -> None:
    use_profiles(monkeypatch)
    for resource in (*STILL_ACCEPTED, *(param.values[1] for param in ON_AN_ENTRY)):
        assert read(ProfileDb(token_row(resource=resource)))[0][0] == 200, resource
