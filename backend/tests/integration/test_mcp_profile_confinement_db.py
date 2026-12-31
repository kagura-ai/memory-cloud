"""The workspace an MCP request works in, on PostgreSQL (#3419).

One account with a standard workspace (its current one), a membership in a
shared workspace and a workspace of the host profile ``second``. Each request
goes through ``mcp_asgi_app`` with an OAuth access token of the account: the
authentication, the services and the rows are the real ones. Replaced: the
embedding pipeline and the vector search (the candidates in a given order).
"""

from __future__ import annotations

import json
import secrets
from collections.abc import AsyncIterator, Iterator
from contextlib import contextmanager
from dataclasses import dataclass, field
from typing import Any
from unittest.mock import AsyncMock, patch
from uuid import UUID, uuid4

import pytest
import pytest_asyncio
from sqlalchemy import delete, select, update
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

import db.redis
import mcp_server.transport as transport
from auth.oauth_token_storage import hash_oauth_token
from config.settings import get_settings
from mcp_server.session import MCPSessionManager
from mcp_server.tools import invalidate_rate_limit_cache
from mcp_server.tools._capacity_gate import invalidate_capacity_candidate_cache
from models.auth import OAuth2Client, OAuth2Token, OAuthGrantSetting, UsageStats, User
from services.search_service import SearchService
from tests.api.test_session_mfa_gate import RENEWAL_TTL, RecordingRedis
from tests.auth._host_profiles import LISTED, SECOND, recording_store, use_profiles
from tests.integration._sign_in_pins import _rebind, shapes
from tests.integration._slot_world import StatementRecorder
from tests.integration._turn_world import TurnWorld
from tests.integration.test_mcp_host_profile_pins_db import RecordingAsyncRedis
from tests.mcp_server.test_mcp_host_profile_pins import Answer, bearer
from tests.mcp_server.test_transport_tool_profiles import _modern_headers, _modern_request
from utils.datetime import utcnow

pytestmark = [pytest.mark.asyncio(loop_scope="session"), pytest.mark.timeout(60)]

FRONTEND = "https://memory.example.com"
DEFAULT_HOST = b"memory.example.com"
ERAS = pytest.mark.parametrize("era", ["session", "stateless"])


@dataclass(frozen=True)
class Place:
    """A workspace with one context and one memory in it."""

    workspace: UUID
    context: UUID
    memory: UUID


@dataclass
class World:
    """The account, its places and the endpoint."""

    engine: Any
    rows: TurnWorld
    store: RecordingRedis
    redis: RecordingAsyncRedis
    manager: MCPSessionManager
    account: str
    client: str
    token: str
    standard: Place
    shared: Place
    #: What the vector search finds, in order.
    candidates: list[UUID] = field(default_factory=list)

    async def add_token(
        self, *, profile: str | None = None, resource: str | None = None, user: str | None = None
    ) -> str:
        """A live access token of the client; the value a request sends."""
        token = secrets.token_urlsafe(32)
        row = OAuth2Token(
            client_id=self.client,
            user_id=user or self.account,
            access_token=hash_oauth_token(token),
            scope="memory:read memory:write",
            resource=resource,
            issued_at=utcnow(),
            expires_in=3600,
        )
        row.host_profile = profile
        row.grant_id = uuid4() if profile else None
        async with self.rows.maker() as session:
            session.add(row)
            await session.commit()
        return token

    async def send(
        self,
        body: Any,
        headers: dict[bytes, bytes] | None = None,
        *,
        host: bytes = DEFAULT_HOST,
        token: str | None = None,
        method: str = "POST",
        query: bytes = b"",
        session: str | None = None,
        **scope: Any,
    ) -> Answer:
        raw = json.dumps(body).encode() if body is not None else b""
        messages: list[Any] = []

        async def receive() -> dict[str, Any]:
            return {"type": "http.request", "body": raw, "more_body": False}

        async def send(message: Any) -> None:
            messages.append(message)

        sent = bearer(token or self.token) | (headers or {})
        if session is not None:
            sent[b"mcp-session-id"] = session.encode()
        await transport.mcp_asgi_app(
            {
                "type": "http",
                "method": method,
                "path": "/mcp/",
                "query_string": query,
                "headers": [(b"host", host), *sent.items()],
                **scope,
            },
            receive,
            send,
        )
        return Answer(
            messages[0]["status"],
            [list(header) for header in messages[0]["headers"]],
            b"".join(message.get("body", b"") for message in messages[1:]),
        )

    async def ask(self, era: str, method: str, params: dict | None = None, **kwargs: Any) -> Answer:
        """One JSON-RPC request in the given era."""
        if era == "stateless":
            body = _modern_request(method, **(params or {}))
            return await self.send(body, _modern_headers(body), **kwargs)
        body = {"jsonrpc": "2.0", "id": 4, "method": method, "params": params or {}}
        return await self.send(body, **kwargs)

    @contextmanager
    def recording(self) -> Iterator[StatementRecorder]:
        self.store.commands.clear()
        self.redis.commands.clear()
        with StatementRecorder(self.engine) as recorder:
            yield recorder

    async def current_workspace(self) -> UUID | None:
        async with self.rows.maker() as session:
            return await session.scalar(
                select(User.current_workspace_id).where(User.user_id == self.account)
            )

    async def set_client_default(self, context: UUID) -> None:
        async with self.rows.maker() as session:
            await session.merge(
                OAuthGrantSetting(
                    user_id=self.account, client_id=self.client, default_context_id=context
                )
            )
            await session.commit()


async def _place(rows: TurnWorld, owner: str) -> Place:
    workspace = await rows.workspace(owner)
    context = await rows.context(workspace, owner, is_private=False)
    return Place(workspace, context, await rows.memory(context, tags=["home"]))


@pytest_asyncio.fixture(loop_scope="session")
async def world(async_engine, monkeypatch) -> AsyncIterator[World]:
    maker = async_sessionmaker(async_engine, class_=AsyncSession, expire_on_commit=False)
    monkeypatch.setattr("db.base.async_session_factory", maker)
    monkeypatch.setattr(get_settings(), "frontend_url", FRONTEND)
    monkeypatch.delenv("MCP_BASE_PATH", raising=False)

    rows = TurnWorld(maker)
    account = await rows.user("confined")
    standard = await _place(rows, account)
    other = await rows.user("other")
    shared = await _place(rows, other)
    await rows.member(shared.workspace, account, "admin")
    client = f"client-{uuid4().hex[:12]}"
    async with maker() as session:
        session.add(
            OAuth2Client(
                client_id=client,
                client_name="OAuth client",
                client_secret_hash="unused",
                redirect_uris=["https://client.example.test/callback"],
                grant_types=["authorization_code"],
                response_types=["code"],
                scope="memory:read memory:write",
                provider="custom",
            )
        )
        await session.execute(
            update(User)
            .where(User.user_id == account)
            .values(current_workspace_id=standard.workspace)
        )
        await session.commit()

    redis = RecordingAsyncRedis()
    _rebind(monkeypatch, "get_redis_client", db.redis.get_redis_client, lambda: redis)
    _, store = recording_store(monkeypatch, RENEWAL_TTL)
    manager = MCPSessionManager()
    monkeypatch.setattr(transport, "get_session_manager", lambda: manager)
    w = World(async_engine, rows, store, redis, manager, account, client, "", standard, shared)
    w.token = await w.add_token()

    async def search(*_args: Any, **_kwargs: Any) -> list[dict[str, Any]]:
        return [{"id": str(m), "score": 0.9 - n / 100} for n, m in enumerate(w.candidates)]

    invalidate_capacity_candidate_cache()
    invalidate_rate_limit_cache()
    try:
        with (
            patch.object(SearchService, "hybrid_search", new=AsyncMock(side_effect=search)),
            patch("services.memory_service.process_pending_embedding", new=AsyncMock()),
        ):
            yield w
    finally:
        async with maker() as session:
            await session.execute(delete(OAuth2Client).where(OAuth2Client.client_id == client))
            await session.execute(delete(UsageStats).where(UsageStats.user_id.in_(rows.users)))
            await session.execute(
                update(User).where(User.user_id.in_(rows.users)).values(current_workspace_id=None)
            )
            await session.commit()
        await rows.cleanup()


# ------------------------------------------------------- the default host profile

TOKEN_READ = ["SELECT oauth_tokens", "SELECT oauth_grant_settings"]
#: The check of a default context: one statement, whose text begins with the subquery
#: that reads the linked accounts, then the seat of a member of a shared workspace.
CONTEXT_CHECK = ["SELECT identity_links", "SELECT workspace_members"]
STATES = pytest.mark.parametrize(
    "profiles",
    [
        pytest.param((), id="empty"),
        pytest.param((LISTED,), id="listed"),
        pytest.param((SECOND,), id="enabled"),
    ],
)


async def _statements_on_the_default_host(
    world: World, era: str, expected: list[str], **sent: Any
) -> None:
    with world.recording() as recorder:
        answer = await world.ask(era, "ping", **sent)
    assert answer.status == 200
    assert shapes(recorder.statements) == expected
    assert (world.store.commands, world.redis.commands) == ([], [])
    assert await world.current_workspace() == world.standard.workspace


@ERAS
async def test_a_request_without_a_default_reads_the_current_workspace(
    world: World, monkeypatch, era: str
) -> None:
    """While a profile is enabled; the other two states are recorded in
    ``test_oauth_bearer_audience_pins_db.py``."""
    use_profiles(monkeypatch, SECOND)
    await _statements_on_the_default_host(world, era, [*TOKEN_READ, "SELECT users"])


@STATES
@ERAS
@pytest.mark.parametrize("source", ["url", "client"])
async def test_a_default_context_binds_a_request_on_the_default_host(
    world: World, monkeypatch, profiles, era: str, source: str
) -> None:
    use_profiles(monkeypatch, *profiles)
    sent: dict[str, Any] = {}
    if source == "url":
        sent["query"] = f"context={world.shared.context}".encode()
    else:
        await world.set_client_default(world.shared.context)
    await _statements_on_the_default_host(world, era, [*TOKEN_READ, *CONTEXT_CHECK], **sent)


@STATES
@ERAS
async def test_a_workspace_in_the_url_on_the_default_host(
    world: World, monkeypatch, profiles, era: str
) -> None:
    use_profiles(monkeypatch, *profiles)
    await _statements_on_the_default_host(
        world,
        era,
        [*TOKEN_READ, "SELECT users", "SELECT workspace_members"],
        workspace_id_from_url=str(world.shared.workspace),
    )
