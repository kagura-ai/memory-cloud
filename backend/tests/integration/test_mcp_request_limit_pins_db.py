"""The MCP endpoint of the default host while another host profile is enabled (#3428).

Recorded before the endpoint of a host profile counted requests: answers, SQL
statements and Redis commands of the default host, which counts none. The
account, its credentials and the recorders are those of
``test_mcp_host_profile_pins_db.py``, which also replaces the two request
handlers: a batch shows what happens in front of them.
"""

from __future__ import annotations

from typing import Any

import pytest

from config.settings import get_settings
from tests.auth._host_profiles import SECOND, use_profiles
from tests.integration._sign_in_pins import shapes
from tests.integration._slot_world import StatementRecorder
from tests.integration.test_mcp_host_profile_pins_db import (
    KEY_AGAIN,
    KEY_FIRST_USE,
    TOKEN,
    UNKNOWN_TOKEN,
    World,
    world,
)
from tests.mcp_server.test_mcp_host_profile_pins import (
    ERAS,
    FRONTEND,
    JSON_TYPE,
    NO_CREDENTIAL,
    NO_CREDENTIAL_CHALLENGE,
    UNKNOWN_BEARER,
    UNKNOWN_BEARER_CHALLENGE,
    Answer,
    bearer,
    era,
)

pytestmark = [pytest.mark.asyncio(loop_scope="session"), pytest.mark.timeout(60)]

#: Shared fixture.
__all__ = ["world"]

PING = {"jsonrpc": "2.0", "id": 2, "method": "ping"}
REFUSED = Answer(401, [JSON_TYPE, [b"www-authenticate", UNKNOWN_BEARER_CHALLENGE]], UNKNOWN_BEARER)


@pytest.fixture(autouse=True)
def _second_is_enabled(monkeypatch: pytest.MonkeyPatch) -> None:
    use_profiles(monkeypatch, SECOND)
    monkeypatch.setattr(get_settings(), "frontend_url", FRONTEND)


async def _record(
    world: World,  # noqa: F811
    body: Any,
    headers: dict[bytes, bytes],
    method: str = "POST",
) -> tuple[Answer, list[str]]:
    """One request on the default host: the answer and the statements. No Redis command."""
    world.store.commands.clear()
    world.redis.commands.clear()
    with StatementRecorder(world.engine) as recorder:
        answer = await world.endpoint.call(body, headers, method=method)
    assert (world.store.commands, world.redis.commands) == ([], [])
    return answer, shapes(recorder.statements)


def _served(answer: Answer, era_name: str) -> bool:
    """200 of a stand-in handler; the handshake also names its session."""
    names = [name for name, _value in answer.headers]
    expected = [b"mcp-session-id"] if era_name == "session" else []
    return (answer.status, names, answer.body) == (200, expected, b"{}")


@ERAS
async def test_a_live_api_key(world: World, era_name: str) -> None:  # noqa: F811
    body, headers = era(era_name)
    for statements in (KEY_FIRST_USE, KEY_AGAIN):
        answer, seen = await _record(world, body, headers | bearer(world.api_key))
        assert _served(answer, era_name)
        assert seen == statements


@ERAS
async def test_a_live_oauth_token(world: World, era_name: str) -> None:  # noqa: F811
    body, headers = era(era_name)
    answer, seen = await _record(world, body, headers | bearer(world.token))
    assert _served(answer, era_name)
    assert seen == TOKEN


@ERAS
async def test_no_credential(world: World, era_name: str) -> None:  # noqa: F811
    challenge = [b"www-authenticate", NO_CREDENTIAL_CHALLENGE]
    assert await _record(world, *era(era_name)) == (
        Answer(401, [JSON_TYPE, challenge], NO_CREDENTIAL),
        [],
    )


@ERAS
async def test_an_unknown_token_is_looked_up_each_time(
    world: World,  # noqa: F811
    era_name: str,
) -> None:
    body, headers = era(era_name)
    for _ in range(35):
        assert await _record(world, body, headers | bearer("unknown-token")) == (
            REFUSED,
            UNKNOWN_TOKEN,
        )


async def test_an_open_session(world: World) -> None:  # noqa: F811
    body, _ = era("session")
    opened, _ = await _record(world, body, bearer(world.token))
    session_id = opened.header(b"mcp-session-id")
    assert session_id is not None
    sent = bearer(world.token) | {b"mcp-session-id": session_id}
    named = [b"mcp-session-id", session_id]

    assert await _record(world, [PING] * 50, sent) == (Answer(200, [named], b"{}"), TOKEN)
    stream, seen = await _record(world, None, sent, "GET")
    assert (stream.status, stream.header(b"allow"), seen) == (405, b"POST, DELETE", TOKEN)
    assert await _record(world, None, sent, "DELETE") == (Answer(204, [], b""), TOKEN)
