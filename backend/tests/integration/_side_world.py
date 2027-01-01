"""One account, its workspaces and the application, for the tests of the workspace side (#3423).

Every request goes through ``api.main.app`` with real credentials: a web
session, an API key, an OAuth access token. The rows are committed through
sessions of their own and deleted by id afterwards. Replaced: the embedding
pipeline, the vector search (every live memory of the named context) and the
usage writer of the request log, whose statements run after the answer.
"""

from __future__ import annotations

import json
import secrets
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from dataclasses import dataclass
from typing import Any
from unittest.mock import AsyncMock, patch
from uuid import UUID, uuid4

import httpx
from sqlalchemy import delete, select, update
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

import api.main as main
import db.redis
from auth.api_keys import APIKeyManager
from auth.oauth_token_storage import hash_oauth_token
from auth.oidc_bearer import OIDCPrincipal, identity_principal
from auth.session import SESSION_COOKIE_NAME
from config.settings import get_settings
from mcp_server.tools import invalidate_rate_limit_cache
from mcp_server.tools._capacity_gate import invalidate_capacity_candidate_cache
from models.auth import APIKey, OAuth2Client, OAuth2Token, UsageStats, User, Workspace
from models.memory import Memory
from services.search_service import SearchService
from tests.api.test_session_mfa_gate import RENEWAL_TTL, RecordingRedis
from tests.auth._host_profiles import recording_store
from tests.auth._mfa_policy import set_policy
from tests.integration._sign_in_pins import _rebind
from tests.integration._turn_world import TurnWorld
from tests.integration.test_mcp_host_profile_pins_db import RecordingAsyncRedis
from tests.mcp_server.test_transport_tool_profiles import _modern_headers, _modern_request
from utils.datetime import utcnow

DEFAULT = "https://memory.example.com"
SECOND_URL = "https://second.example.org"


@dataclass(frozen=True)
class Place:
    """A workspace with one shared context and one memory in it."""

    workspace: UUID
    context: UUID
    memory: UUID

    def named(self, text: str) -> str:
        """``text`` with the ids of this place replaced by their roles."""
        for name in ("workspace", "context", "memory"):
            text = text.replace(str(getattr(self, name)), f"<{name}>")
        return text


@dataclass
class SideWorld:
    engine: Any
    rows: TurnWorld
    client: httpx.AsyncClient
    store: RecordingRedis
    redis: RecordingAsyncRedis
    sessions: Any
    account: str
    other: str
    oauth_client: str
    standard: Place
    foreign: Place

    @property
    def maker(self) -> async_sessionmaker[AsyncSession]:
        return self.rows.maker

    async def place(self, owner: str, *, profile: str | None = None, author: str = "") -> Place:
        workspace = await self.rows.workspace(owner)
        if profile is not None:
            await self.rows.execute(
                update(Workspace).where(Workspace.id == workspace).values(host_profile_id=profile)
            )
        context = await self.rows.context(workspace, author or owner, is_private=False)
        return Place(workspace, context, await self.rows.memory(context))

    async def select_workspace(self, workspace: UUID | None, user: str = "") -> None:
        await self.rows.execute(
            update(User)
            .where(User.user_id == (user or self.account))
            .values(current_workspace_id=workspace)
        )

    async def current_workspace(self) -> UUID | None:
        async with self.maker() as session:
            return await session.scalar(
                select(User.current_workspace_id).where(User.user_id == self.account)
            )

    async def key(self, **bound: Any) -> tuple[str, APIKey]:
        """A live API key of the account, global unless ``bound`` says otherwise."""
        async with self.maker() as session:
            plain, row = await APIKeyManager(session).create_key(
                name=f"k-{uuid4().hex[:8]}", user_id=self.account, **bound
            )
            await session.commit()
            await session.refresh(row)
        return plain, row

    async def token(self, *, profile: str | None = None, resource: str | None = None) -> str:
        """A live OAuth access token of the account."""
        token = secrets.token_urlsafe(32)
        row = OAuth2Token(
            client_id=self.oauth_client,
            user_id=self.account,
            access_token=hash_oauth_token(token),
            scope="memory:read memory:write",
            resource=resource,
            issued_at=utcnow(),
            expires_in=3600,
        )
        row.host_profile = profile
        row.grant_id = uuid4() if profile else None
        async with self.maker() as session:
            session.add(row)
            await session.commit()
        return token

    def session(self) -> dict[str, str]:
        """The headers of a web session of the account on the default host."""
        sid = self.sessions.create_session(
            {
                "sub": self.account,
                "user_id": self.account,
                "email": f"{self.account}@example.com",
                "name": "A",
                "role": "user",
            },
            amr="pwd",
        )
        return {"cookie": f"{SESSION_COOKIE_NAME}={sid}"}

    async def mcp(
        self,
        token: str,
        tool: str | None = None,
        arguments: dict[str, Any] | None = None,
        *,
        path: str = "/mcp",
        base: str = DEFAULT,
    ) -> httpx.Response:
        """One stateless MCP request: a tool call, or ``ping`` without a tool."""
        if tool is None:
            body = _modern_request("ping")
        else:
            body = _modern_request("tools/call", name=tool, arguments=arguments or {})
        headers = {k.decode(): v.decode() for k, v in _modern_headers(body).items()}
        return await self.client.post(
            base + path, json=body, headers=headers | {"authorization": f"Bearer {token}"}
        )


def tool_answer(response: httpx.Response) -> dict[str, Any]:
    """The JSON object a tool answered."""
    assert response.status_code == 200, response.text
    return json.loads(response.json()["result"]["content"][0]["text"])


@asynccontextmanager
async def side_world(async_engine: Any, monkeypatch: Any) -> AsyncIterator[SideWorld]:
    maker = async_sessionmaker(async_engine, class_=AsyncSession, expire_on_commit=False)
    monkeypatch.setattr("db.base.async_session_factory", maker)
    monkeypatch.setattr(get_settings(), "frontend_url", DEFAULT)
    monkeypatch.setattr(get_settings(), "mcp_public_domains_enabled", False)
    monkeypatch.delenv("MCP_BASE_PATH", raising=False)
    set_policy(monkeypatch, "off")
    redis = RecordingAsyncRedis()
    _rebind(monkeypatch, "get_redis_client", db.redis.get_redis_client, lambda: redis)
    sessions, store = recording_store(monkeypatch, RENEWAL_TTL)
    monkeypatch.setattr(main, "_session_middleware_manager", sessions)
    monkeypatch.setattr("api.middleware.request_logger.log_usage", AsyncMock())

    rows = TurnWorld(maker)
    account, other = await rows.user("side"), await rows.user("other")
    monkeypatch.setitem(
        main.app.dependency_overrides, identity_principal, lambda: OIDCPrincipal(account)
    )
    oauth_client = f"client-{uuid4().hex[:12]}"
    async with maker() as session:
        session.add(
            OAuth2Client(
                client_id=oauth_client,
                client_name="OAuth client",
                client_secret_hash="unused",
                redirect_uris=["https://client.example.test/callback"],
                grant_types=["authorization_code"],
                response_types=["code"],
                scope="memory:read memory:write",
                provider="custom",
            )
        )
        await session.commit()

    async def search(*_args: Any, **kwargs: Any) -> list[dict[str, Any]]:
        async with maker() as session:
            found = await session.scalars(
                select(Memory.id).where(Memory.workspace_id.in_(rows.workspaces))
            )
            return [{"id": str(memory_id), "score": 0.9} for memory_id in found]

    invalidate_capacity_candidate_cache()
    invalidate_rate_limit_cache()
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=main.app, raise_app_exceptions=False), base_url=DEFAULT
    ) as client:
        world = SideWorld(
            async_engine,
            rows,
            client,
            store,
            redis,
            sessions,
            account,
            other,
            oauth_client,
            None,  # type: ignore[arg-type]
            None,  # type: ignore[arg-type]
        )
        world.standard = await world.place(account)
        world.foreign = await world.place(other)
        await world.select_workspace(world.standard.workspace)
        try:
            with (
                patch.object(SearchService, "hybrid_search", new=AsyncMock(side_effect=search)),
                patch("services.memory_service.process_pending_embedding", new=AsyncMock()),
            ):
                yield world
        finally:
            async with maker() as session:
                await session.execute(delete(APIKey).where(APIKey.user_id.in_(rows.users)))
                await session.execute(
                    delete(OAuth2Client).where(OAuth2Client.client_id == oauth_client)
                )
                await session.execute(delete(UsageStats).where(UsageStats.user_id.in_(rows.users)))
                await session.execute(
                    update(User)
                    .where(User.user_id.in_(rows.users))
                    .values(current_workspace_id=None)
                )
                owned = await session.scalars(
                    select(Workspace.id).where(Workspace.owner_user_id.in_(rows.users))
                )
                rows.workspaces = list({*rows.workspaces, *owned})
                await session.commit()
            await rows.cleanup()
