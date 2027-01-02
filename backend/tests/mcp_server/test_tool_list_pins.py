"""Recorded ``tools/list`` answers, and what an unlisted name answers (#3417).

* The result of ``tools/list`` on both transports for a plain connection, a
  connector key and a ``?strict=1`` URL, as one digest per case. The digest
  covers every definition whole, so an edited tool definition changes it:
  record it again then. The server's name and version (``_meta``) are left out.
* The names of the fixed tool set of an additional host profile are not tools
  for any other credential: an API key and a full OAuth token get the
  unknown-tool answer, a token without ``memory:write`` gets the scope
  challenge an unknown name always got.
"""

# ruff: noqa: F811  (the imported fixture is used by name)

from __future__ import annotations

import hashlib
import json
from contextlib import nullcontext

import pytest

import mcp_server.auth as mcp_auth
from tests.mcp_server.test_connector_key_scope_mcp import (  # noqa: F401  (fixture)
    _legacy,
    _stateless,
    as_connector,
    dispatch,
    scope_mode,
)

NAMES = [
    "append_memory",
    "search_memories",
    "list_memories",
    "read_memory",
    "list_memory_tags",
    "set_memory_pin",
]
DRIVERS = pytest.mark.parametrize("drive", [_legacy, _stateless], ids=["session", "stateless"])

#: ``(transport, case)`` to the number of tools and the digest of the result.
RECORDED: dict[tuple[str, str], tuple[int, str]] = {
    ("session", "plain"): (22, "4dbf7f401224610a0d7570b830c96324"),
    ("session", "connector"): (7, "1db3c0384fd9bbb92d570e1153cb8638"),
    ("session", "strict"): (22, "4dbf7f401224610a0d7570b830c96324"),
    ("stateless", "plain"): (22, "73a017f0136e0e05b3a5f5aedd2b4728"),
    ("stateless", "connector"): (7, "26f69dfd7a93a12989816a0d727a7562"),
    ("stateless", "strict"): (22, "73a017f0136e0e05b3a5f5aedd2b4728"),
}


@pytest.fixture
def scopes():
    """The scopes of the request's OAuth token, as the authentication sets them."""

    def grant(*names: str) -> None:
        mcp_auth._mcp_oauth_scopes.set(frozenset(names))

    mcp_auth._mcp_oauth_scopes.set(None)
    yield grant
    mcp_auth._mcp_oauth_scopes.set(None)


@pytest.mark.asyncio
@pytest.mark.parametrize("case", ["plain", "connector", "strict"])
@DRIVERS
async def test_the_tool_list_is_the_recorded_one(drive, case, scope_mode) -> None:
    with as_connector() if case == "connector" else nullcontext():
        answer = await drive(b"strict=1" if case == "strict" else b"", "tools/list")
    assert answer.status == 200
    result = answer.body["result"]
    result.pop("_meta", None)
    digest = hashlib.sha256(json.dumps(result, sort_keys=True).encode()).hexdigest()[:32]
    era = "session" if drive is _legacy else "stateless"
    assert (len(result["tools"]), digest) == RECORDED[era, case]


@pytest.mark.asyncio
@pytest.mark.parametrize("token", [None, ("memory:read", "memory:write")], ids=["key", "oauth"])
@pytest.mark.parametrize("name", NAMES)
@DRIVERS
async def test_a_name_of_the_fixed_set_is_unknown_to_every_other_credential(
    drive, name, token, scopes, dispatch
) -> None:
    if token is not None:
        scopes(*token)
    answer = await drive(b"", "tools/call", name=name, arguments={})
    assert answer.status == 200
    result = answer.body["result"]
    assert result["isError"] is True
    assert json.loads(result["content"][0]["text"]) == {
        "status": "error",
        "error": "unknown_tool",
        "message": f"Unknown tool: {name}",
        "help": (
            "Call tools/list to see the tools this URL lists; describe_tools() names the rest. "
            "?add_tools=<name> on the URL adds one to the list, and ?profile=full lists every tool."
        ),
    }
    assert dispatch.handled == []
    dispatch.rate.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize("name", NAMES)
@DRIVERS
async def test_a_read_only_token_gets_the_scope_challenge_for_such_a_name(
    drive, name, scopes, dispatch
) -> None:
    scopes("memory:read")
    answer = await drive(b"", "tools/call", name=name, arguments={})
    assert answer.status == 403
    challenge = dict(answer.messages[0]["headers"])[b"www-authenticate"].decode()
    assert 'error="insufficient_scope"' in challenge
    assert 'scope="memory:read memory:write"' in challenge
    error = answer.body["error"]
    assert error["code"] == (-32002 if drive is _legacy else -32603)
    assert error["message"] == (
        "This tool call needs the OAuth scope memory:write, which this connection's "
        "authorization does not grant."
    )
    assert error["data"]["error"] == "insufficient_scope"
    assert error["data"]["required_scope"] == "memory:write"
    assert dispatch.handled == []
