"""The record of a credential issued on an additional host profile (#3417).

The real ``authenticate_mcp_request`` over the session stand-in of the token
tests. The audience table refuses such a token, so these tests answer for the
table; every other step is the real one.
"""

from __future__ import annotations

from typing import Any
from uuid import UUID

import pytest

from auth import audience_policy
from auth.history_principal import get_history_principal
from mcp_server.auth import (
    MissingCredentialsError,
    ProfileCredential,
    authenticate_mcp_request,
    get_mcp_oauth_scopes,
    get_mcp_profile_credential,
    set_mcp_profile_credential,
)
from mcp_server.tools._helpers import get_mcp_credential_default_context
from tests.auth.test_oauth_bearer_profile import ProfileDb, token_row
from tests.mcp_server.test_mcp_oauth_token_profile import use_db
from utils.exceptions import InvalidTokenError

TOKEN = "Bearer opaque-oauth-token"
CONTEXT = UUID("0b7f2c1e-4d3a-4e5f-9a8b-1c2d3e4f5a6b")


@pytest.fixture(autouse=True)
def _clean(monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setenv("FRONTEND_URL", "https://memory.example.com")
    set_mcp_profile_credential(ProfileCredential("stale", "stale"))
    yield
    set_mcp_profile_credential(None)


@pytest.fixture
def accepted(monkeypatch: pytest.MonkeyPatch) -> None:
    """The audience table accepts whatever it is asked."""
    monkeypatch.setattr(audience_policy, "verdict", lambda *_args: audience_policy.ACCEPT)


async def test_a_token_of_an_additional_profile_sets_the_record(monkeypatch, accepted) -> None:
    use_db(monkeypatch, ProfileDb(token_row(host_profile="second"), default_context=CONTEXT))
    answer = await authenticate_mcp_request(TOKEN, host_profile="second")
    assert answer == ("user-1", None, None)
    assert get_mcp_profile_credential() == ProfileCredential("second", "client-1")
    assert get_mcp_oauth_scopes() == {"memory:read", "memory:write"}
    # #3419: the default context stored for the client is of the default profile.
    assert get_mcp_credential_default_context() is None


async def test_a_token_of_the_default_profile_does_not(monkeypatch) -> None:
    use_db(monkeypatch, ProfileDb(token_row()))
    assert await authenticate_mcp_request(TOKEN) == ("user-1", None, None)
    assert get_mcp_profile_credential() is None
    assert get_mcp_oauth_scopes() == {"memory:read", "memory:write"}


async def test_a_default_token_without_a_client_id_is_accepted_as_before(monkeypatch) -> None:
    row = token_row()
    row.client_id = None
    use_db(monkeypatch, ProfileDb(row))
    assert await authenticate_mcp_request(TOKEN) == ("user-1", None, None)
    assert get_mcp_profile_credential() is None


async def test_the_audience_is_judged_first(monkeypatch) -> None:
    use_db(monkeypatch, ProfileDb(token_row(host_profile="second")))
    with pytest.raises(InvalidTokenError, match="different resource"):
        await authenticate_mcp_request(TOKEN, host_profile="second")
    assert get_mcp_profile_credential() is None


@pytest.mark.parametrize("client_id", [None, ""])
async def test_without_a_client_id_the_token_is_refused(monkeypatch, accepted, client_id) -> None:
    row = token_row(host_profile="second")
    row.client_id = client_id
    use_db(monkeypatch, ProfileDb(row, default_context=CONTEXT))
    with pytest.raises(InvalidTokenError):
        await authenticate_mcp_request(TOKEN, host_profile="second")
    assert get_mcp_profile_credential() is None
    assert get_mcp_oauth_scopes() is None
    assert get_mcp_credential_default_context() is None
    assert get_history_principal().kind == "unknown"


async def test_an_api_key_and_a_cookie_leave_no_record(monkeypatch) -> None:
    async def verified(*_args: Any, **_kwargs: Any) -> Any:
        return ("user-1", None, None)

    monkeypatch.setattr("mcp_server.auth._verify_api_key", verified)
    await authenticate_mcp_request("Bearer kagura_example")
    assert get_mcp_profile_credential() is None

    async def of_cookie(*_args: Any, **_kwargs: Any) -> str:
        return "user-1"

    set_mcp_profile_credential(ProfileCredential("stale", "stale"))
    monkeypatch.setattr("mcp_server.auth._verify_session_cookie", of_cookie)
    await authenticate_mcp_request(None, "session_id=x")
    assert get_mcp_profile_credential() is None


async def test_a_request_without_a_credential_clears_the_record() -> None:
    with pytest.raises(MissingCredentialsError):
        await authenticate_mcp_request(None, None)
    assert get_mcp_profile_credential() is None
