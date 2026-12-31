"""Pins of the MCP endpoint on the default host profile (#3420).

Each test runs with ``HOST_PROFILES`` empty, with an entry that is not enabled
and with an enabled one, always on the default host, and expects one answer.
The literals are the challenge, the scope refusal, the origins and the served
paths as recorded before an additional profile served the endpoint.
"""

from __future__ import annotations

import json
from typing import Any
from unittest.mock import AsyncMock

import httpx
import pytest

import mcp_server.transport as transport
from api.main import app
from config.settings import get_settings
from mcp_server.public import transport as public_transport
from tests.auth._host_profiles import LISTED, SECOND, use_profiles
from tests.mcp_server.test_mcp_host_profile_pins import (
    DEFAULT_HOST,
    DEFAULT_ORIGINS,
    ERAS,
    INITIALIZE,
    JSON_TYPE,
    KEY,
    NO_CREDENTIAL,
    NO_CREDENTIAL_CHALLENGE,
    TOKEN,
    Answer,
    Endpoint,
    bearer,
    era,
    make_endpoint,
    replace_stores,
)
from tests.mcp_server.test_transport_tool_profiles import _modern_headers, _modern_request

METADATA = 'resource_metadata="https://memory.example.com/.well-known/oauth-protected-resource"'
SCOPE_CHALLENGE = (
    'Bearer realm="Kagura Memory Cloud", error="insufficient_scope", '
    'error_description="This tool needs the memory:write scope", '
    f'scope="memory:read memory:write", {METADATA}'
).encode()
#: The answer to a call of ``remember``; ``CODE`` is the code of the era.
SCOPE_REFUSED = (
    b'{"jsonrpc": "2.0", "id": 4, "error": {"code": CODE, "message": "remember needs the OAuth '
    b'scope memory:write, which this connection\'s authorization does not grant.", "data": '
    b'{"error": "insufficient_scope", "required_scope": "memory:write", "help": "Reconnect this '
    b"server in your MCP client and approve access that includes memory:write, then call the "
    b'tool again. Tools the current authorization covers keep working."}}}'
)
WORKSPACE_PATH = "/mcp/w/0b7f2c1e-4d3a-4e5f-9a8b-1c2d3e4f5a6b"
PUBLIC_PATH = f"/mcp/public/pmcp_{'A' * 22}"
NOT_PUBLISHED = (
    b'{"error": "not_found", "error_description": '
    b'"No public MCP endpoint is published at this address."}'
)


@pytest.fixture(params=[(), (LISTED,), (SECOND,)], ids=["empty", "listed", "enabled"], autouse=True)
def _profiles(request: pytest.FixtureRequest, monkeypatch: pytest.MonkeyPatch) -> None:
    use_profiles(monkeypatch, *request.param)


@pytest.fixture
def endpoint(monkeypatch: pytest.MonkeyPatch) -> Endpoint:
    """The real authentication; every key and every token is known, with ``memory:read``."""
    endpoint = make_endpoint(monkeypatch, DEFAULT_HOST)
    replace_stores(monkeypatch, endpoint)
    return endpoint


# ------------------------------------------------------------------ the challenge


@pytest.mark.usefixtures("endpoint")
@pytest.mark.parametrize(
    ("attributes", "expected"),
    [
        ({}, f'Bearer realm="Kagura Memory Cloud", {METADATA}'),
        (
            {"error": "invalid_token", "error_description": 'a "quoted"\r\ntext'},
            'Bearer realm="Kagura Memory Cloud", error="invalid_token", '
            f"error_description=\"a 'quoted'  text\", {METADATA}",
        ),
        (
            {
                "error": "insufficient_scope",
                "error_description": "This tool needs the memory:write scope",
                "scope": "memory:read memory:write",
            },
            SCOPE_CHALLENGE.decode(),
        ),
    ],
    ids=["none", "error", "scope"],
)
def test_the_challenge(attributes: dict[str, str], expected: str) -> None:
    assert transport._bearer_challenge(**attributes) == expected.encode()


def _call(name: str) -> dict[str, Any]:
    params = {"name": name, "arguments": {}}
    return {"jsonrpc": "2.0", "id": 4, "method": "tools/call", "params": params}


@pytest.mark.asyncio
@pytest.mark.parametrize("form", ["session", "batch", "stateless"])
async def test_the_answer_to_a_call_without_the_scope(endpoint: Endpoint, form: str) -> None:
    body: Any = _call("remember")
    headers = bearer(TOKEN)
    if form == "stateless":
        body = _modern_request("tools/call", name="remember", arguments={})
        headers |= _modern_headers(body)
    else:
        opened = await endpoint.call(INITIALIZE, bearer(TOKEN))
        headers[b"mcp-session-id"] = opened.header(b"mcp-session-id") or b""
    if form == "batch":
        body = [{"jsonrpc": "2.0", "id": 3, "method": "ping"}, body]
    answer = await endpoint.call(body, headers)
    refused = SCOPE_REFUSED.replace(b"CODE", b"-32603" if form == "stateless" else b"-32002")
    expected = [JSON_TYPE, [b"www-authenticate", SCOPE_CHALLENGE]]
    if form == "batch":
        refused = b'[{"jsonrpc": "2.0", "id": 3, "result": {}}, ' + refused + b"]"
        expected.insert(1, [b"mcp-session-id", headers[b"mcp-session-id"]])
    assert answer == Answer(403, expected, refused)


# ------------------------------------------------- origins and two credentials


@pytest.mark.usefixtures("endpoint")
def test_the_origins() -> None:
    """The three settings are set (``make_endpoint``); no host of a profile is among them."""
    assert transport._allowed_origins() == set(DEFAULT_ORIGINS)


async def send_pairs(
    host: bytes, body: dict[str, Any], headers: list[tuple[bytes, bytes]]
) -> Answer:
    """One request whose headers are given as pairs, so a name may occur twice."""
    messages: list[Any] = []

    async def receive() -> dict[str, Any]:
        return {"type": "http.request", "body": json.dumps(body).encode(), "more_body": False}

    async def send(message: Any) -> None:
        messages.append(message)

    scope = {
        "type": "http",
        "method": "POST",
        "path": "/mcp/",
        "query_string": b"",
        "headers": [(b"host", host), *headers],
    }
    await transport.mcp_asgi_app(scope, receive, send)
    return Answer(
        messages[0]["status"],
        [list(header) for header in messages[0]["headers"]],
        b"".join(message.get("body", b"") for message in messages[1:]),
    )


@pytest.mark.asyncio
@ERAS
@pytest.mark.parametrize(
    ("first", "last", "lookup"),
    [(KEY, TOKEN, ("oauth", TOKEN)), (TOKEN, KEY, ("api_key", KEY))],
    ids=["token-last", "key-last"],
)
async def test_the_last_of_two_authorization_headers_counts(
    endpoint: Endpoint, era_name: str, first: str, last: str, lookup: tuple[str, str]
) -> None:
    body, headers = era(era_name)
    pairs = [*headers.items(), *bearer(first).items(), *bearer(last).items()]
    assert (await send_pairs(DEFAULT_HOST, body, pairs)).status == 200
    assert endpoint.lookups == [lookup]


# -------------------------------------------------------- through the application


@pytest.mark.asyncio
@pytest.mark.parametrize("path", ["/mcp", "/mcp/", "/mcp/sse", PUBLIC_PATH, WORKSPACE_PATH])
async def test_the_paths_without_credentials(monkeypatch: pytest.MonkeyPatch, path: str) -> None:
    settings = get_settings()
    monkeypatch.setattr(settings, "frontend_url", "https://memory.example.com")
    monkeypatch.setattr(settings, "mcp_public_domains_enabled", False)
    monkeypatch.setattr(settings, "mcp_public_endpoints_enabled", True)
    load = AsyncMock(return_value=(None, False))
    monkeypatch.setattr(public_transport, "_load", load)
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://memory.example.com"
    ) as client:
        answer = await client.post(path, json=INITIALIZE)
    if path == PUBLIC_PATH:
        assert (answer.status_code, answer.content) == (404, NOT_PUBLISHED)
        assert "www-authenticate" not in answer.headers
        load.assert_awaited_once_with(PUBLIC_PATH.removeprefix("/mcp/public/"))
    else:
        assert (answer.status_code, answer.content) == (401, NO_CREDENTIAL)
        assert answer.headers["www-authenticate"] == NO_CREDENTIAL_CHALLENGE.decode()
        load.assert_not_awaited()
    assert answer.headers["content-type"] == "application/json"
