"""The ``WWW-Authenticate`` challenge of mcp_server.transport.

First its sanitizer, then the metadata document that a challenge names on each
host profile (#3420).

Pins the header-value sanitizer added in #592. ``error_description`` lands
in the RFC 6750 ``WWW-Authenticate: Bearer ...`` quoted-attribute value,
and a stray ``"`` or CR/LF would close the attribute early or split the
HTTP response (CWE-93). The sanitizer must neutralize all three.
"""

import re
import sys
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit
from uuid import UUID

_BACKEND_SRC = Path(__file__).resolve().parents[2] / "src"
if str(_BACKEND_SRC) not in sys.path:
    sys.path.insert(0, str(_BACKEND_SRC))

import pytest  # noqa: E402
from fastapi.testclient import TestClient  # noqa: E402

import mcp_server.auth as mcp_auth  # noqa: E402
import mcp_server.transport as transport  # noqa: E402
from api.main import app  # noqa: E402
from auth.mcp_resource import mcp_resource_identifier  # noqa: E402
from auth.oauth_profile import oauth_profile  # noqa: E402
from mcp_server.auth import OAuthGrant  # noqa: E402
from mcp_server.profile_connection import ProfileConnection  # noqa: E402
from mcp_server.transport import _sanitize_challenge_attr_value  # noqa: E402
from tests.auth._host_profiles import SECOND, use_profiles  # noqa: E402
from tests.auth.test_oauth_surface_table import SPLIT  # noqa: E402
from tests.mcp_server.test_mcp_host_profile_pins import (  # noqa: E402
    ACCOUNT,
    DEFAULT_HOST,
    ERAS,
    FRONTEND,
    INITIALIZE,
    TOKEN,
    WORKSPACE,
    Answer,
    Endpoint,
    bearer,
    era,
    make_endpoint,
)
from tests.mcp_server.test_transport_tool_profiles import (  # noqa: E402
    _modern_headers,
    _modern_request,
)


class TestSanitizeChallengeAttrValue:
    """Three characters must always be stripped: ``\\r``, ``\\n``, ``"``."""

    @pytest.mark.parametrize(
        ("raw", "expected"),
        [
            ('Bad token: "', "Bad token: '"),
            ("Bad token: \r\n", "Bad token:   "),
            ('Bad: "x"\r\nfake-header: y', "Bad: 'x'  fake-header: y"),
            ("plain message", "plain message"),
            ("", ""),
        ],
    )
    def test_strips_crlf_and_quotes(self, raw: str, expected: str) -> None:
        result = _sanitize_challenge_attr_value(raw)
        assert result == expected
        assert "\r" not in result
        assert "\n" not in result
        assert '"' not in result

    def test_attacker_payload_cannot_inject_fake_resource_metadata(self) -> None:
        """A poisoned error_description must not be able to inject a fake
        ``resource_metadata="https://evil.example/..."`` attribute by closing
        the legitimate ``error_description="..."`` attribute early.
        """
        payload = '"\r\nresource_metadata="https://evil.example/x"'
        result = _sanitize_challenge_attr_value(payload)
        # The closing quote that would have terminated error_description is
        # replaced by an apostrophe, and the CR/LF that would have started a
        # new header line is replaced by spaces. The payload becomes inert.
        assert '"' not in result
        assert "\r" not in result
        assert "\n" not in result


# ---------------------------------------- the document a challenge names (#3420)

#: The profiles in place, the host asked, the id of its profile and the write tool there.
SIDES = pytest.mark.parametrize(
    ("profile", "host", "side", "tool"),
    [
        pytest.param(SECOND, DEFAULT_HOST, "default", "remember", id="default"),
        pytest.param(SECOND, b"second.example.org", "second", "append_memory", id="one-host"),
        pytest.param(SPLIT, b"www.second.example.org", "second", "append_memory", id="two-hosts"),
    ],
)


class _Tokens:
    """What the token store answers: no token, or one bound to ``resource``."""

    def __init__(self) -> None:
        self.known = True
        self.resource: str | None = None

    async def verify(self, _token: str, *, host_profile: str) -> OAuthGrant | None:
        if not self.known:
            return None
        return OAuthGrant(
            ACCOUNT,
            "memory:read",
            self.resource,
            client_id="client-1",
            host_profile=host_profile,
        )


@pytest.fixture
def tokens(monkeypatch: pytest.MonkeyPatch) -> _Tokens:
    tokens = _Tokens()
    monkeypatch.setattr(mcp_auth, "_verify_oauth2_token", tokens.verify)

    async def connection(_user_id: str, *, host_profile: str) -> ProfileConnection:
        return ProfileConnection(WORKSPACE, UUID(int=1))

    monkeypatch.setattr(transport, "resolve_profile_connection", connection)
    return tokens


@pytest.fixture
def endpoint(monkeypatch: pytest.MonkeyPatch, tokens: _Tokens) -> Endpoint:
    monkeypatch.setenv("FRONTEND_URL", FRONTEND)
    monkeypatch.delenv("MCP_BASE_PATH", raising=False)
    return make_endpoint(monkeypatch, DEFAULT_HOST)


def _attributes(answer: Answer) -> dict[str, str]:
    challenge = answer.header(b"www-authenticate")
    assert challenge is not None and challenge.startswith(b"Bearer ")
    return dict(re.findall(r'(\w+)="([^"]*)"', challenge.decode("ascii")))


def _resource_behind(url: str) -> str:
    """The ``resource`` of the document at ``url``, asked as a client does."""
    address = urlsplit(url)
    client = TestClient(app, base_url=f"{address.scheme}://{address.netloc}")
    answer = client.get(url)
    assert answer.status_code == 200, url
    return answer.json()["resource"]


@SIDES
@pytest.mark.asyncio
async def test_every_challenge_names_the_document_of_its_own_profile(
    endpoint: Endpoint,
    tokens: _Tokens,
    monkeypatch: pytest.MonkeyPatch,
    profile: Any,
    host: bytes,
    side: str,
    tool: str,
) -> None:
    use_profiles(monkeypatch, profile)
    settings = oauth_profile(side)
    assert settings is not None
    own = settings.mcp_resource
    assert side != "default" or own == mcp_resource_identifier()
    named: set[str] = set()

    async def challenged(
        status: int, error: str | None, body: Any, headers: dict[bytes, bytes]
    ) -> None:
        answer = await endpoint.call(body, headers, host=host)
        attributes = _attributes(answer)
        assert (answer.status, attributes.get("error")) == (status, error)
        named.add(attributes["resource_metadata"])

    for era_name in ("session", "stateless"):
        body, headers = era(era_name)
        await challenged(401, None, body, headers)
        tokens.known = False
        await challenged(401, "invalid_token", body, headers | bearer(TOKEN))
        tokens.known, tokens.resource = True, "https://other.example/mcp"
        await challenged(401, "invalid_token", body, headers | bearer(TOKEN))

    tokens.resource = own
    opened = await endpoint.call(INITIALIZE, bearer(TOKEN), host=host)
    assert opened.status == 200
    session = bearer(TOKEN) | {b"mcp-session-id": opened.header(b"mcp-session-id") or b""}
    params = {"name": tool, "arguments": {}}
    call = {"jsonrpc": "2.0", "id": 4, "method": "tools/call", "params": params}
    ping = {"jsonrpc": "2.0", "id": 5, "method": "ping"}
    await challenged(403, "insufficient_scope", call, session)
    await challenged(403, "insufficient_scope", [ping, call], session)
    modern = _modern_request("tools/call", **params)
    await challenged(403, "insufficient_scope", modern, bearer(TOKEN) | _modern_headers(modern))

    (document,) = named
    monkeypatch.setattr(transport.get_settings(), "mcp_public_domains_enabled", False)
    assert _resource_behind(document) == own


@ERAS
@pytest.mark.asyncio
async def test_a_name_outside_the_fixed_tool_set_gets_no_scope_challenge(
    endpoint: Endpoint, tokens: _Tokens, monkeypatch: pytest.MonkeyPatch, era_name: str
) -> None:
    use_profiles(monkeypatch, SECOND)
    tokens.resource = "https://second.example.org/mcp"
    host = b"second.example.org"
    params = {"name": "remember", "arguments": {}}
    if era_name == "stateless":
        body = _modern_request("tools/call", **params)
        headers = bearer(TOKEN) | _modern_headers(body)
    else:
        opened = await endpoint.call(INITIALIZE, bearer(TOKEN), host=host)
        headers = bearer(TOKEN) | {b"mcp-session-id": opened.header(b"mcp-session-id") or b""}
        body = {"jsonrpc": "2.0", "id": 4, "method": "tools/call", "params": params}
    answer = await endpoint.call(body, headers, host=host)
    assert answer.status == 200
    assert answer.header(b"www-authenticate") is None
