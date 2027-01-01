"""What the MCP endpoint calls itself on an additional host profile (#3427).

Every method whose answer names the server is asked in its protocol era. The answers of
the default profile are recorded in ``tests/api/test_profile_texts_default_pins.py``.
"""

from __future__ import annotations

import json
from dataclasses import replace
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock
from uuid import uuid4

import pytest

import mcp_server.tools as mcp_tools
import mcp_server.transport as transport
from config.constants import APP_VERSION
from config.host_profiles import HostProfile
from mcp_server.profile_connection import ProfileConnection
from mcp_server.public import transport as public_transport
from mcp_server.transport_stateless import handle_stateless_post
from tests.auth._host_profiles import LISTED, SECOND, use_profiles
from tests.auth.test_oauth_surface_table import SPLIT
from tests.mcp_server.test_mcp_host_profile_pins import (
    FRONTEND,
    INITIALIZE,
    TOKEN,
    Endpoint,
    bearer,
    make_endpoint,
)
from tests.mcp_server.test_mcp_profile_endpoint import _bound_to
from tests.mcp_server.test_transport_tool_profiles import _modern_headers, _modern_request

META = "io.modelcontextprotocol/serverInfo"
NAMED = replace(SPLIT, display_name="第二の “Notes”")
HERE = {"name": "www.second.example.org", "title": "第二の “Notes”", "version": APP_VERSION}


@pytest.mark.parametrize(
    ("profile", "expected"),
    [
        (SECOND, {"name": "second.example.org"}),
        (SPLIT, {"name": "www.second.example.org"}),
        (replace(SECOND, display_name="Notes"), {"name": "second.example.org", "title": "Notes"}),
        (NAMED, {"name": HERE["name"], "title": HERE["title"]}),
        (
            replace(SECOND, oauth_issuer="https://www.second.example.org:8443"),
            {"name": "www.second.example.org"},
        ),
    ],
    ids=["one-host", "two-hosts", "named", "japanese", "port"],
)
def test_the_names_of_a_profile(
    monkeypatch: pytest.MonkeyPatch, profile: HostProfile, expected: dict[str, str]
) -> None:
    use_profiles(monkeypatch, profile)
    assert transport.server_info("second") == {**expected, "version": APP_VERSION}


@pytest.mark.parametrize("host_profile", ["default", "listed", "unknown"])
def test_without_an_enabled_entry_it_is_the_default(
    monkeypatch: pytest.MonkeyPatch, host_profile: str
) -> None:
    use_profiles(monkeypatch, SECOND, replace(LISTED, display_name="Listed"))
    assert transport.server_info(host_profile) is transport.SERVER_INFO


@pytest.fixture
def endpoint(monkeypatch: pytest.MonkeyPatch) -> Endpoint:
    """The endpoint of ``second`` with a token of it; a tool answers a constant."""
    monkeypatch.setenv("FRONTEND_URL", FRONTEND)
    monkeypatch.delenv("MCP_BASE_PATH", raising=False)
    use_profiles(monkeypatch, NAMED)
    built = make_endpoint(monkeypatch, b"www.second.example.org")
    _bound_to(monkeypatch, "https://www.second.example.org/mcp", "second")

    async def connection(_user_id: str, *, host_profile: str) -> ProfileConnection:
        return ProfileConnection(uuid4(), None)

    monkeypatch.setattr(transport, "resolve_profile_connection", connection)
    result = [SimpleNamespace(type="text", text="{}")]
    monkeypatch.setattr(mcp_tools, "execute_tool_call", AsyncMock(return_value=result))
    return built


@pytest.mark.asyncio
async def test_the_handshake(endpoint: Endpoint) -> None:
    answer = await endpoint.call(INITIALIZE, bearer(TOKEN))
    assert answer.status == 200, answer.body
    assert json.loads(answer.body)["result"]["serverInfo"] == HERE


STATELESS = [
    ("server/discover", {}),
    ("ping", {}),
    ("tools/list", {}),
    ("tools/call", {"name": "list_memories", "arguments": {}}),
]


@pytest.mark.asyncio
@pytest.mark.parametrize(("method", "params"), STATELESS, ids=[row[0] for row in STATELESS])
async def test_every_stateless_answer(
    endpoint: Endpoint, method: str, params: dict[str, Any]
) -> None:
    body = _modern_request(method, **params)
    answer = await endpoint.call(body, _modern_headers(body) | bearer(TOKEN))
    assert answer.status == 200, answer.body
    assert json.loads(answer.body)["result"]["_meta"] == {META: HERE}
    assert b"kagura" not in answer.body.lower()


def _recorder(sent: list[Any]) -> Any:
    async def send(message: Any) -> None:
        sent.append(message)

    return send


@pytest.mark.asyncio
async def test_the_list_outside_the_fixed_set(monkeypatch: pytest.MonkeyPatch) -> None:
    """The handler called directly, without a credential of the profile."""
    use_profiles(monkeypatch, NAMED)
    sent: list[Any] = []
    body = _modern_request("tools/list")
    await handle_stateless_post(
        _recorder(sent),
        body,
        _modern_headers(body),
        user_id="user-1",
        workspace_id=None,
        host_profile="second",
    )
    assert json.loads(sent[1]["body"])["result"]["_meta"] == {META: HERE}


@pytest.mark.asyncio
async def test_discover_handed_to_the_session_handler(monkeypatch: pytest.MonkeyPatch) -> None:
    use_profiles(monkeypatch, NAMED)
    sent: list[Any] = []
    scope = {"type": "http", "headers": [(b"host", b"second.example.org")], "query_string": b""}
    session: Any = SimpleNamespace(session_id="mcp-1", user_id="user-1", workspace_id=None)
    body = {"jsonrpc": "2.0", "id": 1, "method": "server/discover"}
    await transport._dispatch_message(scope, _recorder(sent), session, body)
    assert json.loads(sent[1]["body"])["result"]["_meta"] == {META: HERE}


def test_the_public_endpoint_keeps_its_name(monkeypatch: pytest.MonkeyPatch) -> None:
    use_profiles(monkeypatch, NAMED)
    expected = {META: {"name": "kagura-memory-cloud-public", "version": APP_VERSION}}
    assert public_transport._public_complete({})["_meta"] == expected
    assert public_transport.PUBLIC_SERVER_INFO == expected[META]
