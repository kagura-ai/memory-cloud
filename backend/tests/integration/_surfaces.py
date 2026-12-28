"""MCP and REST over committed rows, a session per request (#3345).

The real dispatcher, routes and access checks run; only the session source, the
MCP rate limiter and the REST sign-in are replaced.
"""

from __future__ import annotations

import contextlib
import json
from collections.abc import AsyncIterator, Iterator
from typing import Any
from unittest.mock import AsyncMock, patch
from uuid import UUID

import httpx
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from auth.agent_scope import AgentScope, set_agent_scope


class Surfaces:
    def __init__(self, maker: async_sessionmaker[AsyncSession]) -> None:
        self._maker = maker

    async def _db(self) -> AsyncIterator[AsyncSession]:
        async with self._maker() as db:
            yield db
            await db.commit()

    @contextlib.contextmanager
    def patched(self) -> Iterator[Surfaces]:
        with (
            patch("db.base.get_db", new=self._db),
            patch("mcp_server.tools._check_rate_limit", AsyncMock(return_value=(True, 0, 1000))),
        ):
            yield self

    async def mcp(
        self,
        tool: str,
        user: str,
        ws: UUID,
        ctx: UUID,
        *,
        agent: AgentScope | None = None,
        **args: Any,
    ) -> dict[str, Any]:
        from mcp_server.tools import execute_tool_call

        set_agent_scope(agent)
        try:
            result = await execute_tool_call(tool, {"context_id": str(ctx), **args}, user, ws)
        finally:
            set_agent_scope(None)
        return json.loads(result[0].text)

    @contextlib.asynccontextmanager
    async def rest(self, user: str, ws: UUID) -> AsyncIterator[httpx.AsyncClient]:
        import api.routes.measurements as measurements
        import api.routes.memory as memory
        from api.main import app
        from auth.dependencies import get_user_from_api_key_or_session

        for module in (memory, measurements):
            app.dependency_overrides[module.get_db] = self._db
        app.dependency_overrides[get_user_from_api_key_or_session] = lambda: {
            "user_id": user,
            "current_workspace_id": ws,
            "api_key_workspace_id": None,
            "auth_type": "session",
        }
        try:
            async with httpx.AsyncClient(
                transport=httpx.ASGITransport(app=app), base_url="http://t"
            ) as client:
                yield client
        finally:
            app.dependency_overrides.clear()
