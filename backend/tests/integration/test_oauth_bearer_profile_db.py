"""OAuth access tokens and the host profile of a request, on PostgreSQL (#3408).

A token of another profile is compared with an unknown token sent the same way:
the answer with its headers, the statements, the Redis commands, the log lines
and the counters. Rows of an additional profile are seeded here; the harness is
the one of ``tests/integration/test_oauth_bearer_audience_pins_db.py``.
"""
# ruff: noqa: F811 - the fixtures are imported

from __future__ import annotations

from uuid import uuid4

import pytest

import mcp_server.auth as mcp_auth
import mcp_server.transport as transport
from mcp_server.profile_connection import ProfileConnection
from tests.auth._host_profiles import SECOND, use_profiles
from tests.integration.test_oauth_bearer_audience_pins_db import (  # noqa: F401
    DEFAULT_HOST,
    ERAS,
    MCP_ACCEPTED,
    MCP_OTHER_RESOURCE,
    MCP_UNKNOWN,
    REST_ACCEPTED,
    REST_UNKNOWN,
    UNKNOWN,
    Bearers,
    bearers,
    world,
)

pytestmark = [pytest.mark.asyncio(loop_scope="session"), pytest.mark.timeout(60)]

SECOND_HOST = b"second.example.org"
SECOND_MCP = "https://second.example.org/mcp"
MISMATCH_LINE = "MCP auth failed: method=oauth2, reason=audience_mismatch"
OTHER_PROFILE = pytest.mark.parametrize(
    ("profile", "host"),
    [
        pytest.param("second", DEFAULT_HOST, id="second-on-the-default-host"),
        pytest.param(None, SECOND_HOST, id="default-on-the-host-of-second"),
    ],
)


@pytest.fixture(autouse=True)
def _second(monkeypatch: pytest.MonkeyPatch) -> None:
    use_profiles(monkeypatch, SECOND)


@OTHER_PROFILE
async def test_a_token_of_another_profile_on_the_rest_api(
    bearers: Bearers, profile: str | None, host: bytes
) -> None:
    token = await bearers.seed(profile=profile, grant_id=uuid4())
    before = await bearers.stored(token)
    unknown = await bearers.rest(UNKNOWN, host)
    assert await bearers.rest(token, host) == unknown
    assert unknown.answer == REST_UNKNOWN
    assert unknown.events == ["invalid_oauth_bearer_attempt"]
    assert (unknown.counted, unknown.refused) == ({}, {})
    assert before["host_profile_id"] == profile
    assert await bearers.stored(token) == before


@ERAS
@OTHER_PROFILE
async def test_a_token_of_another_profile_on_the_mcp_endpoint(
    bearers: Bearers, profile: str | None, host: bytes, era_name: str
) -> None:
    token = await bearers.seed(profile=profile, grant_id=uuid4())
    before = await bearers.stored(token)
    unknown = await bearers.mcp(UNKNOWN, era_name, host)
    assert await bearers.mcp(token, era_name, host) == unknown
    assert unknown.answer == MCP_UNKNOWN
    assert unknown.lines[0] == "MCP auth failed: method=oauth2, reason=invalid_or_expired_token"
    assert (unknown.counted, unknown.refused) == ({}, {})
    assert await bearers.stored(token) == before


async def test_a_token_of_the_profile_itself_on_the_rest_api(bearers: Bearers) -> None:
    token = await bearers.seed(profile="second", grant_id=uuid4())
    seen = await bearers.rest(token, SECOND_HOST)
    assert seen.answer == REST_UNKNOWN
    assert seen.events == ["oauth_bearer_audience_refused", "invalid_oauth_bearer_attempt"]
    assert (seen.counted, seen.refused) == ({}, {})


@ERAS
async def test_a_token_of_the_profile_without_an_audience_on_the_mcp_endpoint(
    bearers: Bearers, era_name: str
) -> None:
    token = await bearers.seed(profile="second", grant_id=uuid4())
    seen = await bearers.mcp(token, era_name, SECOND_HOST)
    # #3419: without the default context stored for the client on the default profile.
    status, body, _statements, redis = MCP_OTHER_RESOURCE
    assert seen.answer == (status, body, ["SELECT oauth_tokens"], redis)
    assert seen.lines[0] == MISMATCH_LINE
    assert seen.refused == {("mcp", "audience_mismatch", "<client>"): 1}


@ERAS
async def test_a_token_bound_to_the_profiles_resource_on_the_mcp_endpoint(
    bearers: Bearers, monkeypatch: pytest.MonkeyPatch, era_name: str
) -> None:
    async def connection(_user_id: str, *, host_profile: str) -> ProfileConnection:
        assert host_profile == "second"
        return ProfileConnection(uuid4(), None)

    # The workspace of the account is the subject of test_mcp_profile_endpoint_db.py.
    monkeypatch.setattr(transport, "resolve_profile_connection", connection)
    token = await bearers.seed(SECOND_MCP, profile="second", grant_id=uuid4())
    before = await bearers.stored(token)
    seen = await bearers.mcp(token, era_name, SECOND_HOST)
    status, body, _statements, redis = MCP_ACCEPTED
    assert seen.answer == (status, body, ["SELECT oauth_tokens"], redis)
    assert (seen.lines, seen.refused) == ([], {})
    # The usage counter has no class of its own for the audience of a profile.
    assert seen.counted == {("mcp", "<client>", "other", "memory"): 1}
    assert await bearers.stored(token) == before


async def test_the_credential_carries_what_the_row_stores(bearers: Bearers) -> None:
    grant_id = uuid4()
    token = await bearers.seed(profile="second", grant_id=grant_id)
    grant = await mcp_auth._verify_oauth2_token(token, host_profile="second")
    assert grant is not None
    assert (grant.host_profile, grant.grant_id) == ("second", grant_id)

    plain = await mcp_auth._verify_oauth2_token(await bearers.seed(), host_profile="default")
    assert plain is not None
    assert (plain.host_profile, plain.grant_id) == ("default", None)


async def test_a_token_of_the_default_profile_on_the_default_host(bearers: Bearers) -> None:
    token = await bearers.seed()
    assert (await bearers.rest(token)).answer == REST_ACCEPTED
    for era_name in ("session", "stateless"):
        assert (await bearers.mcp(token, era_name)).answer == MCP_ACCEPTED


async def test_the_default_host_and_an_audience_on_a_host_of_second(bearers: Bearers) -> None:
    token = await bearers.seed("https://second.example.org/mcp")
    before = await bearers.stored(token)
    rest = await bearers.rest(token)
    unknown = await bearers.rest(UNKNOWN)
    assert (rest.answer, rest.headers) == (unknown.answer, unknown.headers)
    assert rest.events == ["oauth_bearer_audience_refused", "invalid_oauth_bearer_attempt"]
    assert (rest.counted, rest.refused) == ({}, {})
    for era_name in ("session", "stateless"):
        seen = await bearers.mcp(token, era_name)
        assert seen.answer == MCP_OTHER_RESOURCE
        assert seen.refused == {("mcp", "audience_mismatch", "<client>"): 1}
    assert await bearers.stored(token) == before
