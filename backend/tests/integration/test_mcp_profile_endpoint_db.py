"""The MCP endpoint of an additional host profile, on PostgreSQL and Redis (#3420).

Every request goes through the application. ``second`` has its browser pages on
``second.example.org`` and its issuer, where the endpoint is, on
``www.second.example.org``. Replaced: the embedding pipeline and the vector
search (the candidates in a given order), and what ``oauth_world`` replaces but
for the two handlers of the MCP endpoint, which are the real ones here.

Run on a private database only (``REQUIRE_TEST_DATABASE=1 TEST_DATABASE_URL=...``).
"""

from __future__ import annotations

import json
import re
import secrets
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from dataclasses import dataclass, field
from typing import Any
from unittest.mock import AsyncMock, patch
from urllib.parse import parse_qs, urlsplit
from uuid import UUID, uuid4

import httpx
import pytest
import pytest_asyncio
from sqlalchemy import delete, select

import mcp_server.transport as transport
import mcp_server.transport_stateless as transport_stateless
from auth.host_profile_access import add_account_host_profile
from auth.oauth_token_storage import hash_oauth_token
from auth.session import SESSION_COOKIE_NAME
from config.constants import APP_VERSION
from mcp_server.session import MCPSessionManager
from mcp_server.tools import invalidate_rate_limit_cache
from mcp_server.tools._capacity_gate import invalidate_capacity_candidate_cache
from mcp_server.tools.restricted import RESTRICTED_TOOLS
from mcp_server.tools.restricted._handlers import caller_scope_of
from mcp_server.transport import SERVER_INFO_META_KEY
from models.auth import OAuth2Token, UsageStats
from models.memory import Memory
from models.memory_write_receipt import MemoryWriteReceipt
from services import profile_workspace
from services.profile_workspace import ensure_profile_workspace
from services.search_service import SearchService
from tests._request_limits import keep_request_limit_io, limit_commands
from tests.auth._host_profiles import THIRD, use_profiles
from tests.auth.test_oauth_surface_table import SPLIT
from tests.integration._oauth_profile_pins import (
    CALLBACK,
    MEMORY_SCOPE,
    ORIGIN,
    OTHER_SCOPE,
    REST_PATH,
    VERIFIER,
    Recorded,
)
from tests.integration._turn_world import TurnWorld
from tests.integration.test_oauth_host_profile_walk_db import world
from tests.integration.test_oauth_profile_authorize_db import RESOURCE, Second, second
from tests.mcp_server.test_transport_tool_profiles import _modern_headers, _modern_request
from utils.datetime import utcnow

pytestmark = [pytest.mark.asyncio(loop_scope="session"), pytest.mark.timeout(120)]

#: Shared fixtures.
__all__ = ["second", "world"]

#: The real ones: ``oauth_world`` replaces both.
HANDLE_POST = transport.handle_streamable_http_post
HANDLE_STATELESS = transport_stateless.handle_stateless_post

BROWSER = "https://second.example.org"
ISSUER = "https://www.second.example.org"
THIRD_MCP = "https://third.example.net/mcp"
METADATA = f"{ISSUER}/.well-known/oauth-protected-resource/mcp"
READ_ONLY = "memory:read"
ERAS = pytest.mark.parametrize("era", ["session", "stateless"])
INITIALIZE = {"protocolVersion": "2025-03-26"}


@dataclass
class Served:
    """The account of ``second`` with its workspace of the profile."""

    second: Second
    rows: TurnWorld
    workspace: UUID
    context: UUID
    manager: MCPSessionManager = field(default_factory=MCPSessionManager)
    #: What the vector search finds, in order.
    candidates: list[UUID] = field(default_factory=list)

    async def token(
        self,
        *,
        profile: str | None = "second",
        resource: str | None = RESOURCE,
        scope: str = MEMORY_SCOPE,
        client: str | None = None,
        user: str | None = None,
    ) -> str:
        """A stored live access token; the value a request sends."""
        world = self.second.world
        token = secrets.token_urlsafe(32)
        row = OAuth2Token(
            client_id=client or (self.second.web if profile else world.web),
            user_id=user or world.user_id,
            access_token=hash_oauth_token(token),
            scope=scope,
            resource=resource,
            issued_at=utcnow(),
            expires_in=3600,
        )
        row.host_profile = profile
        row.grant_id = uuid4()
        async with world.maker() as session:
            session.add(row)
            await session.commit()
        return token

    async def prepare(self, user_id: str, profile: str) -> tuple[UUID, UUID]:
        """The workspace of an account that may use ``profile``, and its context."""
        async with self.rows.maker() as session:
            prepared = await ensure_profile_workspace(session, user_id, profile)
        assert prepared.workspace_id is not None and prepared.context_id is not None
        self.rows.workspaces.append(prepared.workspace_id)
        return prepared.workspace_id, prepared.context_id

    async def written(self) -> list[Any]:
        async with self.rows.maker() as session:
            found = await session.execute(
                select(Memory.id, Memory.content).where(Memory.workspace_id == self.workspace)
            )
            return [tuple(row) for row in found]


@pytest_asyncio.fixture(loop_scope="session")
async def served(second: Second, monkeypatch) -> AsyncIterator[Served]:  # noqa: F811
    use_profiles(monkeypatch, SPLIT, THIRD)
    async with serve(second, monkeypatch) as built:
        yield built


@asynccontextmanager
async def serve(second: Second, monkeypatch) -> AsyncIterator[Served]:  # noqa: F811
    """The endpoint of ``second``, a profile that is in place already."""
    monkeypatch.setattr(transport, "handle_streamable_http_post", HANDLE_POST)
    monkeypatch.setattr(transport_stateless, "handle_stateless_post", HANDLE_STATELESS)
    keep_request_limit_io(monkeypatch)
    maker, user_id = second.world.maker, second.world.user_id
    monkeypatch.setattr("db.base.async_session_factory", maker)
    monkeypatch.setattr(profile_workspace, "ensure_kagura_memories_collection", AsyncMock())
    rows = TurnWorld(maker)
    built = Served(second, rows, uuid4(), uuid4())
    built.workspace, built.context = await built.prepare(user_id, "second")
    monkeypatch.setattr(transport, "get_session_manager", lambda: built.manager)

    async def search(*_args: Any, **_kwargs: Any) -> list[dict[str, Any]]:
        return [{"id": str(m), "score": 0.9 - n / 100} for n, m in enumerate(built.candidates)]

    invalidate_capacity_candidate_cache()
    invalidate_rate_limit_cache()
    try:
        with (
            patch.object(SearchService, "hybrid_search", new=AsyncMock(side_effect=search)),
            patch("services.memory_service.process_pending_embedding", new=AsyncMock()),
        ):
            yield built
    finally:
        users = [user_id, *rows.users]
        async with maker() as session:
            await session.execute(delete(UsageStats).where(UsageStats.user_id.in_(users)))
            await session.execute(delete(OAuth2Token).where(OAuth2Token.user_id.in_(users)))
            await session.commit()
        await rows.cleanup()


@dataclass
class Client:
    """An MCP client at one address; it sends JSON-RPC in one era."""

    served: Served
    era: str
    token: str | None = None
    url: str = RESOURCE
    session: str | None = None

    def built(self, method: str, params: dict[str, Any] | None = None) -> dict[str, Any]:
        """The arguments of one POST request."""
        headers: dict[bytes, bytes] = {}
        if self.era == "stateless":
            body = _modern_request(method, **(params or {}))
            headers |= _modern_headers(body)
        else:
            body = {"jsonrpc": "2.0", "id": 4, "method": method, "params": params or {}}
        return {"json": body, "headers": headers | self.sent()}

    def sent(self) -> dict[bytes, bytes]:
        headers = {}
        if self.token is not None:
            headers[b"authorization"] = f"Bearer {self.token}".encode()
        if self.session is not None:
            headers[b"mcp-session-id"] = self.session.encode()
        return headers

    async def ask(self, method: str, params: dict[str, Any] | None = None) -> httpx.Response:
        world = self.served.second.world
        return await world.request("POST", self.url, **self.built(method, params))

    async def record(self, method: str, params: dict[str, Any] | None = None) -> Recorded:
        world = self.served.second.world
        return await world.record("POST", self.url, **self.built(method, params))

    async def open(self) -> dict[str, Any]:
        """The handshake of the era; a session id is kept."""
        hello = "initialize" if self.era == "session" else "server/discover"
        answer = await self.ask(hello, INITIALIZE if self.era == "session" else None)
        assert answer.status_code == 200, answer.text
        self.session = answer.headers.get("mcp-session-id")
        assert (self.session is not None) == (self.era == "session")
        return answer.json()["result"]

    async def tool(self, name: str, **arguments: Any) -> dict[str, Any]:
        answer = await self.ask("tools/call", {"name": name, "arguments": arguments})
        assert answer.status_code == 200, answer.text
        reply = json.loads(answer.json()["result"]["content"][0]["text"])
        assert reply["status"] == "success", reply
        return reply


def challenge(answer: httpx.Response | Recorded) -> dict[str, str]:
    """The attributes of the challenge, which names the document of ``second``."""
    value = answer.headers["www-authenticate"]
    assert value.startswith('Bearer realm="second.example.org", ')
    found = dict(re.findall(r'(\w+)="([^"]*)"', value))
    assert found["resource_metadata"] == METADATA
    return found


# --------------------------------------------------------------------- the walk


@ERAS
async def test_from_the_first_refusal_to_the_end_of_the_connection(
    served: Served, era: str
) -> None:
    await walk(served, era)


async def walk(served: Served, era: str) -> None:
    """A client from its first request on. Every address is taken from the answer before."""
    second, world = served.second, served.second.world  # noqa: F811
    client = Client(served, era)

    async def get(url: str) -> dict[str, Any]:
        answer = await world.request("GET", url, follow_redirects=True)
        assert answer.status_code == 200, url
        return answer.json()

    # --- discovery
    refused = await client.ask("ping")
    assert refused.status_code == 401
    assert "error" not in challenge(refused)
    protected = await get(challenge(refused)["resource_metadata"])
    assert protected["resource"] == client.url
    assert protected["scopes_supported"] == ["memory:read", "memory:write"]
    (issuer,) = protected["authorization_servers"]
    server = await get(f"{issuer}/.well-known/oauth-authorization-server")
    assert server["issuer"] == issuer

    # --- authorize and approve, on the host the browser meets
    asked = world.authorize_url(
        second.web,
        resource=protected["resource"],
        scope=" ".join(protected["scopes_supported"]),
    )
    page = f"{server['authorization_endpoint']}?{urlsplit(asked).query}"
    assert page == f"{BROWSER}{asked}"
    cookie = {"cookie": f"{SESSION_COOKIE_NAME}={second.sid}"}
    assert (await world.request("GET", page, headers=cookie)).status_code == 200
    form = await second.form(second.web, asked)
    approved = await world.request("POST", page, headers=cookie, data=form)
    assert approved.status_code == 303, approved.text
    code = parse_qs(urlsplit(approved.headers["location"]).query)["code"][0]

    # --- the token endpoint
    async def token(**fields: str) -> dict[str, Any]:
        data = {"client_id": second.web, "resource": protected["resource"], **fields}
        answer = await world.request("POST", server["token_endpoint"], data=data)
        assert answer.status_code == 200, answer.text
        return answer.json()

    issued = await token(
        grant_type="authorization_code",
        code=code,
        redirect_uri=CALLBACK,
        code_verifier=VERIFIER,
    )

    # --- the endpoint
    client.token = issued["access_token"]
    hello = await client.open()
    named = hello["serverInfo"] if era == "session" else hello["_meta"][SERVER_INFO_META_KEY]
    assert named == {"name": urlsplit(issuer).hostname, "version": APP_VERSION}
    listed = (await client.ask("tools/list")).json()["result"]["tools"]
    assert [tool["name"] for tool in listed] == list(RESTRICTED_TOOLS)

    saved = await client.tool(
        "append_memory", content="The first note.", idempotency_key="first", tags=["walk"]
    )
    memory = saved["memory_id"]
    served.candidates[:] = [UUID(memory)]
    read = await client.tool("read_memory", memory_id=memory)
    assert read["memory"]["content"] == "The first note."
    found = await client.tool("search_memories", query="note")
    assert [row["memory_id"] for row in found["results"]] == [memory]
    assert (await client.tool("set_memory_pin", memory_id=memory, pinned=True))["changed"] is True
    shown = await client.tool("list_memories")
    assert [(row["memory_id"], row["pinned"]) for row in shown["memories"]] == [(memory, True)]
    tags = await client.tool("list_memory_tags")
    assert tags["tags"] == [{"tag": "walk", "count": 1}]
    assert await served.written() == [(UUID(memory), "The first note.")]

    # --- refresh
    renewed = await token(grant_type="refresh_token", refresh_token=issued["refresh_token"])
    old = await client.ask("ping")
    assert (old.status_code, challenge(old)["error"]) == (401, "invalid_token")
    client.token = renewed["access_token"]
    # The session goes on with the new token.
    assert (await client.tool("read_memory", memory_id=memory))["memory"]["memory_id"] == memory

    # --- the end of the connection
    ended = await world.request(
        "POST",
        server["revocation_endpoint"],
        data={"client_id": second.web, "token": renewed["refresh_token"]},
    )
    assert ended.status_code == 200
    last = await client.ask("tools/call", {"name": "list_memories", "arguments": {}})
    assert (last.status_code, challenge(last)["error"]) == (401, "invalid_token")


async def test_a_batch(served: Served) -> None:
    client = Client(served, "session", await served.token())
    await client.open()

    def call(number: int, name: str, **arguments: Any) -> dict[str, Any]:
        params = {"name": name, "arguments": arguments}
        return {"jsonrpc": "2.0", "id": number, "method": "tools/call", "params": params}

    async def send(*calls: dict[str, Any]) -> httpx.Response:
        return await served.second.world.request(
            "POST", client.url, json=list(calls), headers=client.sent()
        )

    append = call(1, "append_memory", content="in a batch", idempotency_key="batch")
    answer = await send(append, call(2, "list_memories"))
    assert answer.status_code == 200
    replies = [json.loads(a["result"]["content"][0]["text"]) for a in answer.json()]
    assert [reply["status"] for reply in replies] == ["success", "success"]
    assert replies[1]["total"] == 1

    client.token = await served.token(scope=READ_ONLY)
    more = call(1, "append_memory", content="not allowed", idempotency_key="refused")
    answer = await send(more, call(2, "list_memories"))
    assert answer.status_code == 403
    assert (challenge(answer)["error"], challenge(answer)["scope"]) == (
        "insufficient_scope",
        "memory:read memory:write",
    )
    first, other = answer.json()
    assert first["error"]["data"]["error"] == "insufficient_scope"
    assert json.loads(other["result"]["content"][0]["text"])["total"] == 1
    assert [content for _id, content in await served.written()] == ["in a batch"]


# ---------------------------------------------------- credentials that are refused

LOOKUP = ["SELECT oauth_tokens"]


def _counted(kind: str) -> list[tuple[str, str]]:
    """The commands of the first count of a minute."""
    return [("incr", kind), ("ttl", kind), ("expire", kind)]


#: A token that was read from the header and refused (#3428).
REFUSED_TOKEN = [("get", "refused"), *_counted("refused"), *_counted("client")]
#: Token of the default side or of a profile -> the audience it carries.
TOKENS: dict[str, tuple[str | None, str | None]] = {
    "default-none": (None, None),
    "default-mcp": (None, f"{ORIGIN}/mcp"),
    "default-surface": (None, f"{ORIGIN}/resource/api-mcp"),
    "default-with-the-resource-here": (None, RESOURCE),
    "own-none": ("second", None),
    "own-default-mcp": ("second", f"{ORIGIN}/mcp"),
    "own-surface": ("second", f"{ORIGIN}/resource/api-mcp"),
    "own-resource-of-third": ("second", THIRD_MCP),
    "own-beneath": ("second", f"{RESOURCE}/sub"),
    "own-base-url": ("second", f"{BROWSER}/mcp"),
    "third": ("third", THIRD_MCP),
    "third-with-the-resource-here": ("third", RESOURCE),
}


async def _refused(
    served: Served,
    sent: dict[str, Any],
    error: str | None,
    statements: list[str],
    redis: list[tuple[str, str]],
) -> None:
    answer = await served.second.world.record("POST", RESOURCE, **sent)
    assert (answer.status, challenge(answer).get("error")) == (401, error)
    assert (answer.statements, answer.store) == (statements, [])
    assert limit_commands(answer.redis) == redis
    assert served.manager._sessions == {}
    assert await served.written() == []


def _first(era: str) -> tuple[str, dict[str, Any] | None]:
    """A request that would open a session, or write."""
    if era == "session":
        return "initialize", INITIALIZE
    arguments = {"content": "c", "idempotency_key": "k"}
    return "tools/call", {"name": "append_memory", "arguments": arguments}


@ERAS
@pytest.mark.parametrize("name", TOKENS)
async def test_a_token_that_is_not_bound_to_the_endpoint(
    served: Served, era: str, name: str
) -> None:
    profile, resource = TOKENS[name]
    token = await served.token(profile=profile, resource=resource)
    sent = Client(served, era, token).built(*_first(era))
    await _refused(served, sent, "invalid_token", LOOKUP, REFUSED_TOKEN)


@ERAS
async def test_a_key_and_a_session_are_no_credential(served: Served, era: str) -> None:
    for key in ("kagura_a-key-of-the-account", "kagura_a-key-of-a-connector"):
        sent = Client(served, era, key).built(*_first(era))
        await served.second.world.redis.fake.flushall()
        await _refused(served, sent, "invalid_token", [], REFUSED_TOKEN)
    sent = Client(served, era).built(*_first(era))
    cookie = f"{SESSION_COOKIE_NAME}={served.second.sid}".encode()
    sent["headers"] = sent["headers"] | {b"cookie": cookie}
    await _refused(served, sent, None, [], [])


@ERAS
@pytest.mark.parametrize("valid", ["first", "last"])
async def test_two_authorization_headers(served: Served, era: str, valid: str) -> None:
    good = await served.token()
    sent = Client(served, era, good).built(*_first(era))
    other = (b"authorization", b"Bearer opaque-other-token")
    pairs = list(sent["headers"].items())
    sent["headers"] = [*pairs, other] if valid == "first" else [other, *pairs]
    await _refused(served, sent, "invalid_request", [], [])


# ----------------------------------------------------- the profile's token elsewhere


@ERAS
async def test_the_token_of_the_profile_is_of_no_use_elsewhere(served: Served, era: str) -> None:
    client = Client(served, era, await served.token())
    assert (await client.ask("ping")).status_code == 200

    client.url = f"{ORIGIN}/mcp"
    default = await client.ask("ping")
    assert default.status_code == 401
    assert f'"{ORIGIN}/.well-known/oauth-protected-resource"' in default.headers["www-authenticate"]

    client.url = f"{BROWSER}/mcp"
    elsewhere = await client.record("ping")
    assert (elsewhere.status, elsewhere.body["message"]) == (404, "Not Found")
    assert (elsewhere.statements, elsewhere.headers) == ([], {})

    # Nor by the REST API: the browser host serves this read to a session only, the
    # issuer not at all (#3425).
    for origin, status in ((ORIGIN, 401), (BROWSER, 401), (ISSUER, 404)):
        rest = await served.second.world.request(
            "GET", f"{origin}{REST_PATH}", headers=client.sent()
        )
        assert rest.status_code == status, origin


# ----------------------------------------------------------------------- sessions


async def test_a_session_of_another_side_or_account_is_not_found(served: Served) -> None:
    world, manager = served.second.world, served.manager
    other = await served.rows.user("other")
    async with world.maker() as session:
        await add_account_host_profile(session, other, "second", via="operator")
        await add_account_host_profile(session, world.user_id, "third", via="operator")
        await session.commit()
    await served.prepare(other, "second")
    await served.prepare(world.user_id, "third")
    default = await served.token(profile=None, resource=f"{ORIGIN}/mcp")
    owners = {
        "default": Client(served, "session", default, f"{ORIGIN}/mcp"),
        "account": Client(served, "session", await served.token(user=other)),
        "third": Client(
            served,
            "session",
            await served.token(profile="third", resource=THIRD_MCP),
            THIRD_MCP,
        ),
    }
    mine = Client(served, "session", await served.token())
    bodies = set()
    for name, owner in owners.items():
        await owner.open()
        assert owner.session is not None
        held = manager._sessions[owner.session]
        active = held.last_active_at
        mine.session = owner.session
        for method in ("POST", "GET", "DELETE"):
            sent = mine.built("ping") if method == "POST" else {"headers": mine.sent()}
            answer = await world.request(method, mine.url, **sent)
            assert answer.status_code == 404, (name, method)
            bodies.add(answer.content.replace(owner.session.encode(), b"<session>"))
        assert manager._sessions[owner.session] is held
        assert held.last_active_at == active
        assert (await owner.ask("ping")).status_code == 200
    assert len(bodies) == 1


async def test_two_grants_of_the_account_may_use_one_session(served: Served) -> None:
    second = served.second  # noqa: F811
    web = Client(served, "session", await served.token())
    await web.open()
    append = {"content": "the same", "idempotency_key": "one-key"}
    first = await web.tool("append_memory", **append)

    reader = Client(served, "session", await served.token(scope=READ_ONLY), session=web.session)
    refused = await reader.ask("tools/call", {"name": "append_memory", "arguments": append})
    assert (refused.status_code, challenge(refused)["error"]) == (403, "insufficient_scope")
    assert (await reader.tool("list_memories"))["total"] == 1

    # Another client: the same key is a write of its own.
    other = Client(served, "session", await served.token(client=second.secret), session=web.session)
    again = await other.tool("append_memory", **append)
    assert again["replayed"] is False and again["memory_id"] != first["memory_id"]
    async with served.rows.maker() as session:
        filed = await session.execute(
            select(MemoryWriteReceipt.caller_scope, MemoryWriteReceipt.memory_id).where(
                MemoryWriteReceipt.context_id == served.context
            )
        )
        assert {scope: str(memory) for scope, memory in filed} == {
            caller_scope_of(second.web): first["memory_id"],
            caller_scope_of(second.secret): again["memory_id"],
        }


async def test_a_minted_session_is_adopted_after_a_restart(served: Served) -> None:
    client = Client(served, "session", await served.token())
    await client.open()
    served.manager = MCPSessionManager()
    assert (await client.ask("ping")).status_code == 200
    (adopted,) = served.manager._sessions.values()
    assert (adopted.session_id, adopted.host_profile) == (client.session, "second")
    assert adopted.workspace_id == served.workspace


# ------------------------------------------------------------- what a request reads


@ERAS
async def test_an_account_that_may_not_use_the_profile_any_more(served: Served, era: str) -> None:
    client = Client(served, era, await served.token())
    await client.open()
    await served.second.withdraw()
    for session in {client.session, None}:
        client.session = session
        answer = await client.ask("ping")
        assert (answer.status_code, answer.json()["error"]) == (403, "access_denied")
        assert "www-authenticate" not in answer.headers


@ERAS
@pytest.mark.parametrize(
    ("scope", "client_read"),
    [(MEMORY_SCOPE, []), (OTHER_SCOPE, ["SELECT oauth_clients"])],
    ids=["memory-scope", "no-memory-scope"],
)
async def test_the_statements_before_the_operation(
    served: Served, era: str, scope: str, client_read: list[str]
) -> None:
    client = Client(served, era, await served.token(scope=scope))
    seen = await client.record("ping")
    assert seen.status == 200
    assert seen.statements == [
        "SELECT oauth_tokens",
        *client_read,
        "SAVEPOINT",
        "SELECT account_host_profiles",
        "RELEASE SAVEPOINT",
        "SELECT workspaces",
        "SELECT contexts",
        "SELECT workspaces",
    ]
    assert seen.store == []
    assert limit_commands(seen.redis) == [("get", "refused"), *_counted("user")]
