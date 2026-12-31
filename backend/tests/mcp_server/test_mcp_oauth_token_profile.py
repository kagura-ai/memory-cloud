"""An OAuth access token within the host profile of an MCP request (#3408).

The real ``authenticate_mcp_request`` and ``_verify_oauth2_token`` over the
session stand-in of ``tests/auth/test_oauth_bearer_profile.py``, which answers
a token only to a statement that asks for its host profile.
"""

from __future__ import annotations

import logging
from typing import Any
from uuid import UUID

import pytest

import mcp_server.auth as mcp_auth
from auth.history_principal import get_history_principal
from mcp_server.auth import OAuthGrant, authenticate_mcp_request, get_mcp_oauth_scopes
from mcp_server.tools._helpers import get_mcp_credential_default_context
from tests.auth._host_profiles import SECOND, use_profiles
from tests.auth.test_oauth_bearer_profile import ProfileDb, token_row
from tests.auth.test_oauth_usage_rest_hook import _install
from tests.mcp_server.test_mcp_host_profile_pins import ERAS, bearer, era, make_endpoint
from utils.exceptions import InvalidTokenError

ORIGIN = "https://memory.example.com"
TOKEN = "opaque-oauth-token"
CONTEXT = UUID("0b7f2c1e-4d3a-4e5f-9a8b-1c2d3e4f5a6b")
GRANT = UUID("7a1d9e40-52c6-4f0b-8f3e-6b5a4c3d2e1f")
UNKNOWN_LINE = "MCP auth failed: method=oauth2, reason=invalid_or_expired_token"
MISMATCH_LINE = "MCP auth failed: method=oauth2, reason=audience_mismatch"
OTHER_PROFILE = pytest.mark.parametrize(
    ("stored", "asked"), [("second", "default"), (None, "second")]
)


@pytest.fixture(autouse=True)
def _origin(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("FRONTEND_URL", ORIGIN)
    monkeypatch.delenv("MCP_BASE_PATH", raising=False)


@pytest.fixture
def rejected(monkeypatch: pytest.MonkeyPatch) -> list[tuple[tuple, dict[str, Any]]]:
    """Every call for the record of a rejected credential."""
    calls: list[tuple[tuple, dict[str, Any]]] = []

    async def record(*args: Any, **kwargs: Any) -> None:
        calls.append((args, kwargs))

    monkeypatch.setattr("services.sign_in_records.record_rejected_credential", record)
    return calls


def use_db(monkeypatch: pytest.MonkeyPatch, db: ProfileDb) -> ProfileDb:
    async def sessions() -> Any:
        yield db

    monkeypatch.setattr("db.base.get_db", sessions)
    return db


def module_lines(caplog: pytest.LogCaptureFixture) -> list[str]:
    return [
        record.getMessage()
        for record in caplog.records
        if record.name == mcp_auth.__name__ and record.levelno >= logging.WARNING
    ]


async def refused(host_profile: str) -> str:
    """The message of the refusal; nothing of the credential is set."""
    with pytest.raises(InvalidTokenError) as caught:
        await authenticate_mcp_request(f"Bearer {TOKEN}", host_profile=host_profile)
    principal = get_history_principal()
    assert (principal.kind, principal.client_id) == ("unknown", None)
    assert get_mcp_oauth_scopes() is None
    assert get_mcp_credential_default_context() is None
    return str(caught.value)


@pytest.mark.parametrize("state", [{}, {"revoked": True}, {"expired": True}], ids=repr)
@OTHER_PROFILE
async def test_a_token_of_another_profile_is_an_unknown_token(
    monkeypatch, caplog, rejected, stored: str | None, asked: str, state: dict[str, bool]
) -> None:
    observer = _install(monkeypatch, "on")
    assert observer is not None
    answers = []
    for row in (None, token_row(host_profile=stored, **state)):
        caplog.clear()
        rejected.clear()
        db = use_db(monkeypatch, ProfileDb(row, default_context=CONTEXT))
        message = await refused(asked)
        answers.append(
            (
                message,
                module_lines(caplog),
                list(rejected),
                db.shapes,
                dict(observer._counts),
                dict(observer._refusals),
            )
        )
    assert answers[0] == answers[1]
    assert answers[1] == (
        "Invalid or expired Bearer token",
        [UNKNOWN_LINE],
        [((None,), {"kind": "oauth_bearer", "credential": TOKEN, "surface": "mcp"})],
        ["SELECT oauth_tokens"],
        {},
        {},
    )


@ERAS
@pytest.mark.parametrize(
    ("stored", "host"), [("second", b"memory.example.com"), (None, b"second.example.org")]
)
async def test_the_answer_on_the_wire_is_the_one_of_an_unknown_token(
    monkeypatch, era_name: str, stored: str | None, host: bytes
) -> None:
    use_profiles(monkeypatch, SECOND)
    endpoint = make_endpoint(monkeypatch, host)
    body, headers = era(era_name)
    use_db(monkeypatch, ProfileDb(None))
    unknown = await endpoint.call(body, headers | bearer(TOKEN))
    assert unknown.status == 401
    assert unknown.header(b"www-authenticate") is not None

    use_db(monkeypatch, ProfileDb(token_row(host_profile=stored)))
    assert await endpoint.call(body, headers | bearer(TOKEN)) == unknown


async def test_a_token_of_the_requests_own_additional_profile_is_refused_for_its_audience(
    monkeypatch, caplog, rejected
) -> None:
    observer = _install(monkeypatch, "on")
    assert observer is not None
    db = use_db(monkeypatch, ProfileDb(token_row(host_profile="second")))
    assert "different resource" in await refused("second")
    assert db.shapes == ["SELECT oauth_tokens", "SELECT oauth_grant_settings"]
    assert module_lines(caplog) == [MISMATCH_LINE]
    assert rejected == []
    assert observer._refusals == {("mcp", "audience_mismatch", "client-1"): 1}


# --------------------------------------------------------------- the credential


@pytest.mark.parametrize("grant_id", [GRANT, None], ids=["grant-id", "none"])
@pytest.mark.parametrize(("stored", "asked"), [("second", "second"), (None, "default")])
async def test_the_credential_carries_the_profile_and_the_grant_id(
    monkeypatch, stored: str | None, asked: str, grant_id: UUID | None
) -> None:
    row = token_row(host_profile=stored, grant_id=grant_id)
    use_db(monkeypatch, ProfileDb(row, default_context=CONTEXT))
    grant = await mcp_auth._verify_oauth2_token(TOKEN, host_profile=asked)
    assert grant is not None
    assert (grant.host_profile, grant.grant_id) == (asked, grant_id)
    assert (grant.user_id, grant.client_id, grant.default_context_id) == (
        "user-1",
        "client-1",
        CONTEXT,
    )


def test_a_grant_built_without_them_is_one_of_the_default_profile() -> None:
    grant = OAuthGrant("user-1", "memory:read", None)
    assert (grant.host_profile, grant.grant_id) == ("default", None)


async def test_the_profile_is_a_required_keyword() -> None:
    with pytest.raises(TypeError):
        await mcp_auth._verify_oauth2_token(TOKEN)  # type: ignore[call-arg]
