"""A Bearer token on the REST API and the MCP endpoint, on PostgreSQL (#3408).

Each row sends one live or unknown OAuth access token and holds, as literals,
the answer, the shapes of the SQL statements, the commands of the session
store's Redis client and those of the application's asyncio Redis client. The
rows run with ``HOST_PROFILES`` empty and with one entry that is not enabled.

``Bearers`` is the harness; the other database tests of the Bearer checks use
it too. The account, its client and the endpoint are those of
``tests/integration/test_mcp_host_profile_pins_db.py``.
"""
# ruff: noqa: F811 - the fixture is imported

from __future__ import annotations

import secrets
from collections.abc import Callable
from contextlib import ExitStack
from dataclasses import dataclass
from typing import Any
from uuid import UUID

import httpx
import pytest
import pytest_asyncio
from fastapi import Depends, FastAPI
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker
from structlog.testing import capture_logs

import db.base
from auth import oauth_usage_observation as obs
from auth.dependencies import get_user_from_api_key_or_session
from auth.mcp_resource import SURFACE_RESOURCE_PATH
from auth.oauth_token_storage import hash_oauth_token
from auth.oauth_usage_observation import OAuthUsageObserver
from models.auth import OAuth2Token
from tests._request_limits import leave_out_request_limit_io
from tests.auth._host_profiles import LISTED, use_profiles
from tests.integration._sign_in_pins import commands, shapes
from tests.integration._slot_world import StatementRecorder
from tests.integration.test_mcp_host_profile_pins_db import (  # noqa: F401
    DEFAULT_HOST,
    ERAS,
    World,
    world,
)
from tests.mcp_server.test_mcp_host_profile_pins import UNKNOWN_BEARER, bearer, era, warnings
from utils.datetime import utcnow

pytestmark = [pytest.mark.asyncio(loop_scope="session"), pytest.mark.timeout(60)]

#: The function the REST dependency was declared with; the fixture replaces the name.
_GET_DB = db.base.get_db

ORIGIN = "https://memory.example.com"
MCP = f"{ORIGIN}/mcp"
SURFACE = f"{ORIGIN}{SURFACE_RESOURCE_PATH}"
OTHER = "https://other.example/api"
ON_LISTED_HOST = "https://listed.example.org/aud"
UNDER_LISTED_HOST = "https://x.listed.example.org/"
MEMORY = "memory:read memory:write"
UNKNOWN = "unknown-token"

STATES = pytest.mark.parametrize(
    "profiles", [pytest.param((), id="empty"), pytest.param((LISTED,), id="listed")]
)


@dataclass(frozen=True)
class Seen:
    """One request: its answer and what it ran, logged and counted."""

    status: int
    body: bytes
    headers: list[tuple[bytes, bytes]]
    statements: list[str]
    #: The commands of the session store, then those of the asyncio client.
    redis: tuple[list[Any], list[Any]]
    #: Warning events of the structured loggers, in order.
    events: list[str]
    #: Warning lines of the MCP modules, in order.
    lines: list[str]
    counted: dict[tuple, int]
    refused: dict[tuple, int]

    @property
    def answer(self) -> tuple[int, bytes, list[str], tuple[list[Any], list[Any]]]:
        """Status, body, statements and Redis commands: what the literals hold."""
        return self.status, self.body, self.statements, self.redis


@dataclass
class Bearers:
    """Tokens of one client of one account, presented on either route family."""

    world: World
    maker: async_sessionmaker[AsyncSession]
    app: FastAPI
    observer: OAuthUsageObserver
    caplog: pytest.LogCaptureFixture

    async def seed(
        self,
        resource: str | None = None,
        *,
        scope: str = MEMORY,
        profile: str | None = None,
        grant_id: UUID | None = None,
    ) -> str:
        """A live token of the account's client; the value a request sends."""
        token = secrets.token_urlsafe(32)
        row = OAuth2Token(
            client_id=self.world.user_id,
            user_id=self.world.user_id,
            access_token=hash_oauth_token(token),
            scope=scope,
            resource=resource,
            issued_at=utcnow(),
            expires_in=3600,
        )
        row.host_profile = profile
        row.grant_id = grant_id
        async with self.maker() as session:
            session.add(row)
            await session.commit()
        return token

    async def stored(self, token: str) -> dict[str, Any]:
        """The token's row, column by column."""
        async with self.maker() as session:
            result = await session.execute(
                select(OAuth2Token.__table__).where(
                    OAuth2Token.__table__.c.access_token == hash_oauth_token(token)
                )
            )
            return dict(result.mappings().one())

    async def mcp(self, token: str, era_name: str = "session", host: bytes = DEFAULT_HOST) -> Seen:
        """``token`` on the MCP endpoint of ``host``."""
        body, headers = era(era_name)

        async def send() -> tuple[int, bytes, list[tuple[bytes, bytes]]]:
            answer = await self.world.endpoint.call(body, headers | bearer(token), host=host)
            return answer.status, answer.body, [(name, value) for name, value in answer.headers]

        return await self._seen(send)

    async def rest(self, token: str, host: bytes = DEFAULT_HOST) -> Seen:
        """``token`` on a GET route of the REST API on ``host``."""

        async def send() -> tuple[int, bytes, list[tuple[bytes, bytes]]]:
            async with httpx.AsyncClient(
                transport=httpx.ASGITransport(app=self.app), base_url=f"https://{host.decode()}"
            ) as client:
                answer = await client.get("/_t/read", headers={"Authorization": f"Bearer {token}"})
            return answer.status_code, answer.content, list(answer.headers.raw)

        return await self._seen(send)

    async def _seen(self, send: Callable[[], Any]) -> Seen:
        account = self.world.user_id
        self.world.store.commands.clear()
        self.world.redis.commands.clear()
        self.observer._counts.clear()
        self.observer._refusals.clear()
        self.caplog.clear()
        with ExitStack() as stack:
            recorder = stack.enter_context(StatementRecorder(self.world.engine))
            events = stack.enter_context(capture_logs())
            status, body, headers = await send()

        def named(table: dict[Any, int]) -> dict[tuple, int]:
            return {
                tuple("<client>" if part == account else part for part in key): count
                for key, count in table.items()
            }

        return Seen(
            status=status,
            body=body.replace(account.encode(), b"<account>"),
            headers=headers,
            statements=shapes(recorder.statements),
            redis=(
                commands(self.world.store, {self.world.sid: "<sid>", account: "<account>"}),
                list(self.world.redis.commands),
            ),
            events=[e["event"] for e in events if e["log_level"] in ("warning", "error")],
            lines=warnings(self.caplog),
            counted=named(self.observer._counts),
            refused=named(self.observer._refusals),
        )


@pytest_asyncio.fixture(loop_scope="session")
async def bearers(async_engine, world, monkeypatch, caplog) -> Bearers:
    monkeypatch.setenv("FRONTEND_URL", ORIGIN)
    monkeypatch.delenv("MCP_BASE_PATH", raising=False)
    leave_out_request_limit_io(monkeypatch)
    app = FastAPI()

    @app.get("/_t/read")
    async def read(user: dict = Depends(get_user_from_api_key_or_session)) -> dict:
        return {"user_id": user["user_id"], "scope": user["oauth_scope"]}

    app.dependency_overrides[_GET_DB] = db.base.get_db
    observer = OAuthUsageObserver(session_factory=lambda: None)  # type: ignore[arg-type]
    monkeypatch.setattr(obs, "_observer", observer)
    maker = async_sessionmaker(async_engine, class_=AsyncSession, expire_on_commit=False)
    return Bearers(world, maker, app, observer, caplog)


NO_REDIS: tuple[list[Any], list[Any]] = ([], [])

MCP_ACCEPTED = (
    200,
    b"{}",
    ["SELECT oauth_tokens", "SELECT oauth_grant_settings", "SELECT users"],
    NO_REDIS,
)
MCP_OTHER_RESOURCE = (
    401,
    b'{"error": "invalid_token", "error_description": "The access token was issued for a '
    b'different resource. Re-authorize this server to get a token for it."}',
    ["SELECT oauth_tokens", "SELECT oauth_grant_settings"],
    NO_REDIS,
)
MCP_NO_MEMORY_SCOPE = (
    200,
    b"{}",
    [
        "SELECT oauth_tokens",
        "SELECT oauth_clients",
        "SELECT oauth_grant_settings",
        "SELECT users",
    ],
    NO_REDIS,
)
MCP_UNKNOWN = (401, UNKNOWN_BEARER, ["SELECT oauth_tokens"], NO_REDIS)
REST_ACCEPTED = (
    200,
    b'{"user_id":"<account>","scope":"memory:read memory:write"}',
    ["SELECT oauth_tokens", "SELECT users"],
    NO_REDIS,
)
REST_UNKNOWN = (
    401,
    b'{"detail":"Invalid or expired Bearer token"}',
    ["SELECT oauth_tokens"],
    NO_REDIS,
)


@STATES
@ERAS
@pytest.mark.parametrize("resource", [None, MCP, SURFACE], ids=["none", "mcp", "surface"])
async def test_the_mcp_endpoint_accepts(
    bearers: Bearers, monkeypatch, profiles, era_name, resource
) -> None:
    use_profiles(monkeypatch, *profiles)
    seen = await bearers.mcp(await bearers.seed(resource), era_name)
    assert seen.answer == MCP_ACCEPTED


@STATES
@ERAS
@pytest.mark.parametrize(
    "resource",
    [OTHER, ON_LISTED_HOST, UNDER_LISTED_HOST],
    ids=["other", "on-the-listed-host", "under-the-listed-host"],
)
async def test_the_mcp_endpoint_refuses_another_resource(
    bearers: Bearers, monkeypatch, profiles, era_name, resource
) -> None:
    use_profiles(monkeypatch, *profiles)
    seen = await bearers.mcp(await bearers.seed(resource), era_name)
    assert seen.answer == MCP_OTHER_RESOURCE


@STATES
@ERAS
async def test_the_mcp_endpoint_with_a_token_that_names_no_memory_scope(
    bearers: Bearers, monkeypatch, profiles, era_name
) -> None:
    use_profiles(monkeypatch, *profiles)
    seen = await bearers.mcp(await bearers.seed(scope="openid"), era_name)
    assert seen.answer == MCP_NO_MEMORY_SCOPE


@STATES
@ERAS
async def test_the_mcp_endpoint_with_an_unknown_token(
    bearers: Bearers, monkeypatch, profiles, era_name
) -> None:
    use_profiles(monkeypatch, *profiles)
    assert (await bearers.mcp(UNKNOWN, era_name)).answer == MCP_UNKNOWN


@STATES
@pytest.mark.parametrize(
    "resource",
    [None, MCP, SURFACE, OTHER, UNDER_LISTED_HOST],
    ids=["none", "mcp", "surface", "other", "under-the-listed-host"],
)
async def test_the_rest_api_accepts(bearers: Bearers, monkeypatch, profiles, resource) -> None:
    use_profiles(monkeypatch, *profiles)
    assert (await bearers.rest(await bearers.seed(resource))).answer == REST_ACCEPTED


async def test_the_rest_api_without_a_listed_host(bearers: Bearers, monkeypatch) -> None:
    use_profiles(monkeypatch)
    assert (await bearers.rest(await bearers.seed(ON_LISTED_HOST))).answer == REST_ACCEPTED


@STATES
async def test_the_rest_api_with_an_unknown_token(bearers: Bearers, monkeypatch, profiles) -> None:
    use_profiles(monkeypatch, *profiles)
    assert (await bearers.rest(UNKNOWN)).answer == REST_UNKNOWN
