"""Statements and Redis commands of the MCP endpoint, recorded as literals (#3403).

Each row sends one request to ``mcp_asgi_app`` with a live or an unknown
credential on real rows and holds the answer's status, the shapes of the SQL
statements, the commands of the session store's Redis client and those of the
application's asyncio Redis client. A row is recorded with ``HOST_PROFILES``
empty and with one entry that is not enabled, before an MCP session was bound
to a host profile.

What the endpoint does after it admitted a request is not the subject: the two
request handlers are replaced by stand-ins that answer 200.
"""

from __future__ import annotations

import secrets
import sys
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from dataclasses import dataclass
from typing import Any
from uuid import uuid4

import fakeredis.aioredis
import pytest
import pytest_asyncio
from sqlalchemy import delete
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

import db.redis
import mcp_server.transport as transport
import mcp_server.transport_stateless as transport_stateless
from auth import host_profile_access as access
from auth.api_keys import APIKeyManager
from auth.oauth_token_storage import hash_oauth_token
from auth.session import SESSION_COOKIE_NAME
from mcp_server.session import MCPSessionManager
from models.auth import APIKey, OAuth2Client, OAuth2Token, User
from tests.api.test_session_mfa_gate import RENEWAL_TTL, RecordingRedis
from tests.auth._host_profiles import LISTED, recording_store, use_profiles
from tests.auth._mfa_policy import no_policy_db, set_policy
from tests.integration._sign_in_pins import bind_get_db, commands, shapes
from tests.integration._slot_world import StatementRecorder
from tests.mcp_server.test_mcp_host_profile_pins import Answer, Endpoint, bearer, era
from utils.datetime import utcnow

pytestmark = [pytest.mark.asyncio(loop_scope="session"), pytest.mark.timeout(60)]

DEFAULT_HOST = b"memory.example.com"
LISTED_HOST = b"listed.example.org"

STATES = pytest.mark.parametrize(
    ("profiles", "host"),
    [
        pytest.param((), DEFAULT_HOST, id="empty"),
        pytest.param((LISTED,), DEFAULT_HOST, id="listed"),
        pytest.param((LISTED,), LISTED_HOST, id="listed-host"),
    ],
)
ERAS = pytest.mark.parametrize("era_name", ["session", "stateless"])


class RecordingAsyncRedis:
    """Forwards to an asyncio fake and records each command with its first argument."""

    def __init__(self) -> None:
        self._fake = fakeredis.aioredis.FakeRedis(decode_responses=True)
        self.commands: list[tuple[str, Any]] = []

    def __getattr__(self, name: str) -> Any:
        real = getattr(self._fake, name)
        if not callable(real):
            return real

        def _call(*args: Any, **kwargs: Any) -> Any:
            self.commands.append((name, args[0] if args else ""))
            return real(*args, **kwargs)

        return _call


@dataclass
class World:
    """One account with a live API key, a live OAuth token and a web session."""

    engine: Any
    endpoint: Endpoint
    store: RecordingRedis
    redis: RecordingAsyncRedis
    user_id: str
    sid: str
    api_key: str
    token: str

    async def record(
        self, host: bytes, headers: dict[bytes, bytes], era_name: str = "session"
    ) -> tuple[Answer, list[str], list[tuple[str, str]], list[tuple[str, Any]]]:
        """One request: the answer, the statements, the session store's commands and
        the asyncio client's."""
        body, era_headers = era(era_name)
        self.store.commands.clear()
        self.redis.commands.clear()
        with StatementRecorder(self.engine) as recorder:
            answer = await self.endpoint.call(body, era_headers | headers, host=host)
        stored = commands(self.store, {self.sid: "<sid>", self.user_id: "<user>"})
        return answer, shapes(recorder.statements), stored, list(self.redis.commands)


@pytest_asyncio.fixture(loop_scope="session")
async def world(async_engine, monkeypatch) -> AsyncIterator[World]:
    maker = async_sessionmaker(async_engine, class_=AsyncSession, expire_on_commit=False)
    tag = f"mcp-pin-{uuid4().hex[:12]}"
    token = secrets.token_urlsafe(32)
    async with maker() as session:
        session.add(User(user_id=tag, email=f"{tag}@example.test", role="user"))
        session.add(
            OAuth2Client(
                client_id=tag,
                client_name="OAuth client",
                client_secret_hash="unused",
                redirect_uris=["https://client.example.test/callback"],
                grant_types=["authorization_code"],
                response_types=["code"],
                scope="memory:read memory:write",
                provider="custom",
            )
        )
        await session.flush()
        session.add(
            OAuth2Token(
                client_id=tag,
                user_id=tag,
                access_token=hash_oauth_token(token),
                scope="memory:read memory:write",
                issued_at=utcnow(),
                expires_in=3600,
            )
        )
        api_key, _ = await APIKeyManager(session).create_key(name="own", user_id=tag)
        await session.commit()

    # Every database session of the path runs on the recorded engine, the
    # access reader's own one included; the sign-in policy is off.
    bind_get_db(monkeypatch, maker)

    @asynccontextmanager
    async def _own() -> AsyncIterator[AsyncSession]:
        async with maker() as session:
            yield session

    monkeypatch.setattr(access, "_access_db", _own)
    set_policy(monkeypatch, "off")
    no_policy_db(monkeypatch)

    # The application's asyncio client, in every module that holds its getter.
    redis = RecordingAsyncRedis()
    real = db.redis.get_redis_client
    for module in list(sys.modules.values()):
        if getattr(module, "__dict__", {}).get("get_redis_client") is real:
            monkeypatch.setattr(module, "get_redis_client", lambda: redis)
    # The wrapper records what the application's getter hands out.
    await db.redis.get_redis_client().get("probe")
    assert redis.commands == [("get", "probe")]
    redis.commands.clear()

    manager, store = recording_store(monkeypatch, RENEWAL_TTL)
    sid = manager.create_session(
        {"sub": tag, "user_id": tag, "email": f"{tag}@example.test", "name": "A", "role": "user"},
        amr="pwd",
    )
    endpoint = Endpoint(DEFAULT_HOST, manager=MCPSessionManager())
    monkeypatch.setattr(transport, "get_session_manager", lambda: endpoint.manager)

    async def answered(send: Any, session_id: str | None = None) -> None:
        headers = [[b"mcp-session-id", session_id.encode()]] if session_id else []
        await send({"type": "http.response.start", "status": 200, "headers": headers})
        await send({"type": "http.response.body", "body": b"{}"})

    async def handle_post(_scope, _receive, send, session, _headers) -> None:
        await answered(send, session.session_id)

    async def handle_stateless(send, _body, _headers, **_kwargs) -> None:
        await answered(send)

    monkeypatch.setattr(transport, "handle_streamable_http_post", handle_post)
    monkeypatch.setattr(transport_stateless, "handle_stateless_post", handle_stateless)
    try:
        yield World(async_engine, endpoint, store, redis, tag, sid, api_key, token)
    finally:
        async with maker() as session:
            await session.execute(delete(APIKey).where(APIKey.user_id == tag))
            await session.execute(delete(OAuth2Client).where(OAuth2Client.client_id == tag))
            await session.execute(delete(User).where(User.user_id == tag))
            await session.commit()


# The statements of each credential, the same with and without a listed profile.
# ``UPDATE api_keys`` is the write of ``last_used_at`` for a key not used
# recently: the first request of a key only.
KEY_FIRST_USE = ["SELECT api_keys", "UPDATE api_keys", "SELECT users"]
KEY_AGAIN = ["SELECT api_keys", "SELECT users"]
UNKNOWN_KEY = ["SELECT api_keys"]
TOKEN = ["SELECT oauth_tokens", "SELECT oauth_grant_settings", "SELECT users"]
UNKNOWN_TOKEN = ["SELECT oauth_tokens"]

RENEWING_READ = [
    ("get", "session:<sid>"),
    ("expire", "session:<sid>"),
    ("sadd", "user_sessions:<user>"),
    ("expire", "user_sessions:<user>"),
]


@STATES
@ERAS
async def test_a_live_api_key(world: World, monkeypatch, profiles, host, era_name) -> None:
    use_profiles(monkeypatch, *profiles)
    answer, *recorded = await world.record(host, bearer(world.api_key), era_name)
    assert answer.status == 200
    assert recorded == [KEY_FIRST_USE, [], []]


@STATES
async def test_a_live_api_key_that_names_its_session(
    world: World, monkeypatch, profiles, host
) -> None:
    use_profiles(monkeypatch, *profiles)
    opened, *_ = await world.record(host, bearer(world.api_key))
    session_id = opened.header(b"mcp-session-id")
    assert session_id is not None

    again, *recorded = await world.record(
        host, bearer(world.api_key) | {b"mcp-session-id": session_id}
    )
    assert (again.status, again.header(b"mcp-session-id")) == (200, session_id)
    assert list(world.endpoint.manager._sessions) == [session_id.decode()]
    assert recorded == [KEY_AGAIN, [], []]


@STATES
@ERAS
async def test_an_unknown_api_key(world: World, monkeypatch, profiles, host, era_name) -> None:
    use_profiles(monkeypatch, *profiles)
    answer, *recorded = await world.record(host, bearer(f"kagura_{'x' * 40}"), era_name)
    assert answer.status == 401
    assert recorded == [UNKNOWN_KEY, [], []]


@STATES
@ERAS
async def test_a_live_oauth_token(world: World, monkeypatch, profiles, host, era_name) -> None:
    use_profiles(monkeypatch, *profiles)
    answer, *recorded = await world.record(host, bearer(world.token), era_name)
    assert answer.status == 200
    assert recorded == [TOKEN, [], []]


@STATES
@ERAS
async def test_an_unknown_oauth_token(world: World, monkeypatch, profiles, host, era_name) -> None:
    use_profiles(monkeypatch, *profiles)
    answer, *recorded = await world.record(host, bearer("unknown-token"), era_name)
    assert answer.status == 401
    assert recorded == [UNKNOWN_TOKEN, [], []]


@STATES
@ERAS
async def test_a_session_cookie(world: World, monkeypatch, profiles, host, era_name) -> None:
    use_profiles(monkeypatch, *profiles)
    cookie = f"{SESSION_COOKIE_NAME}={world.sid}".encode()
    answer, statements, stored, other = await world.record(host, {b"cookie": cookie}, era_name)
    assert answer.status == 200
    # A listed profile: the endpoint, with no session middleware in front, reads
    # the access rows itself, and the session once before it renews it.
    if profiles:
        assert statements == ["SELECT account_host_profiles", "SELECT users"]
        assert stored == [("get", "session:<sid>"), *RENEWING_READ]
    else:
        assert statements == ["SELECT users"]
        assert stored == RENEWING_READ
    assert other == []


@STATES
@ERAS
async def test_no_credential(world: World, monkeypatch, profiles, host, era_name) -> None:
    use_profiles(monkeypatch, *profiles)
    answer, *recorded = await world.record(host, {}, era_name)
    assert answer.status == 401
    assert recorded == [[], [], []]
