"""The workspace an MCP request works in, on PostgreSQL (#3419).

One account with a standard workspace (its current one), a membership in a
shared workspace and a workspace of the host profile ``second``. Each request
goes through ``mcp_asgi_app`` with an OAuth access token of the account: the
authentication, the services and the rows are the real ones. Replaced: the
embedding pipeline and the vector search (the candidates in a given order).
"""

from __future__ import annotations

import json
import re
import secrets
from collections.abc import AsyncIterator, Iterator
from contextlib import contextmanager
from dataclasses import dataclass, field, replace
from typing import Any
from unittest.mock import AsyncMock, patch
from uuid import UUID, uuid4

import pytest
import pytest_asyncio
from sqlalchemy import delete, func, select, text, update
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

import db.redis
import mcp_server.transport as transport
from auth.host_profile_access import add_account_host_profile
from auth.oauth_token_storage import hash_oauth_token
from config.settings import get_settings
from mcp_server.session import MCPSessionManager
from mcp_server.tools import invalidate_rate_limit_cache
from mcp_server.tools._capacity_gate import invalidate_capacity_candidate_cache
from mcp_server.tools.restricted import RESTRICTED_TOOLS
from models.account_host_profile import AccountHostProfile
from models.auth import (
    Context,
    OAuth2Client,
    OAuth2Token,
    OAuthGrantSetting,
    UsageStats,
    User,
    Workspace,
    WorkspaceMember,
)
from models.memory import Memory
from services import profile_workspace
from services.profile_workspace import ensure_profile_workspace
from services.quota_service import QuotaService
from services.search_service import SearchService
from tests._request_limits import limit_commands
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
SECOND_HOST = b"second.example.org"
SECOND_MCP = "https://second.example.org/mcp"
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
#: The kind of the workspace, known by id only (#3423).
KIND_READ = "SELECT workspaces"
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
    await _statements_on_the_default_host(world, era, [*TOKEN_READ, "SELECT users", KIND_READ])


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
        [
            *TOKEN_READ,
            "SELECT users",
            *([KIND_READ] if profiles else []),  # of the current workspace
            "SELECT workspace_members",
            *([KIND_READ] if profiles else []),  # of the one in the URL
        ],
        workspace_id_from_url=str(world.shared.workspace),
    )


# ----------------------------------------------------- an additional host profile

ACCESS_READ = ["SAVEPOINT", "SELECT account_host_profiles", "RELEASE SAVEPOINT"]
NO_ACCESS = b'{"error": "access_denied", "error_description": ' + (
    b'"This account cannot use this service."}'
)
NO_WORKSPACE = b'{"error": "workspace_not_available", "error_description": ' + (
    b'"No workspace is available for this connection."}'
)
NOT_FOUND = "Not found."


@dataclass
class Confined:
    """The account of ``world`` on the host of the profile ``second``."""

    world: World
    token: str
    #: The account's workspace of the profile, and the one of another account.
    own: Place
    foreign: Place
    keys: int = 0

    async def ask(self, era: str, method: str, params: dict | None = None, **kw: Any) -> Answer:
        return await self.world.ask(
            era, method, params, **({"host": SECOND_HOST, "token": self.token} | kw)
        )

    async def tool(self, era: str, name: str, args: dict[str, Any], **kw: Any) -> dict[str, Any]:
        answer = await self.ask(era, "tools/call", {"name": name, "arguments": args}, **kw)
        assert answer.status == 200, answer.body
        return json.loads(json.loads(answer.body)["result"]["content"][0]["text"])

    async def append(self, era: str, **kw: Any) -> dict[str, Any]:
        self.keys += 1
        args = {"content": "a new note", "idempotency_key": f"key-{self.keys}"}
        return await self.tool(era, "append_memory", args, **kw)

    async def works_in(self, era: str, **kw: Any) -> UUID | None:
        """The context a call lands in that names none."""
        answer = await self.append(era, **kw)
        assert answer["status"] == "success", answer
        async with self.world.rows.maker() as session:
            return await session.scalar(
                select(Memory.context_id).where(Memory.id == UUID(answer["memory_id"]))
            )

    async def open(self) -> str:
        answer = await self.ask("session", "initialize", {"protocolVersion": "2025-03-26"})
        session_id = answer.header(b"mcp-session-id")
        assert answer.status == 200 and session_id is not None
        return session_id.decode()

    async def change(self, statement: Any) -> None:
        await self.world.rows.execute(statement)

    async def end_access(self) -> None:
        await self.change(self._access().values(state="ended", ended_at=func.now()))

    async def give_access_back(self) -> None:
        await self.change(self._access().values(state="active", ended_at=None))

    def _access(self) -> Any:
        return update(AccountHostProfile).where(
            AccountHostProfile.user_id == self.world.account,
            AccountHostProfile.host_profile == "second",
        )

    async def rows(self, *places: Place) -> dict[str, list[Any]]:
        """Every column of the contexts and memories of the places."""
        found = {}
        async with self.world.rows.maker() as session:
            for table in ("contexts", "memories"):
                found[table] = list(
                    await session.scalars(
                        text(
                            f"SELECT to_jsonb(t) FROM {table} t "  # noqa: S608 - fixed names
                            "WHERE workspace_id = ANY(:ws) ORDER BY id"
                        ),
                        {"ws": [place.workspace for place in places]},
                    )
                )
        return found

    async def count(self, model: Any, *where: Any) -> int:
        async with self.world.rows.maker() as session:
            return await session.scalar(select(func.count()).select_from(model).where(*where)) or 0


async def _profile_place(rows: TurnWorld, user_id: str) -> Place:
    async with rows.maker() as session:
        await add_account_host_profile(session, user_id, "second", via="operator")
        await session.commit()
        prepared = await ensure_profile_workspace(session, user_id, "second")
    assert prepared.workspace_id is not None and prepared.context_id is not None
    rows.workspaces.append(prepared.workspace_id)
    memory = await rows.memory(prepared.context_id, tags=["home"])
    return Place(prepared.workspace_id, prepared.context_id, memory)


@pytest_asyncio.fixture(loop_scope="session")
async def confined(world: World, monkeypatch) -> Confined:
    use_profiles(monkeypatch, SECOND)
    monkeypatch.setattr(profile_workspace, "ensure_kagura_memories_collection", AsyncMock())
    own = await _profile_place(world.rows, world.account)
    foreign = await _profile_place(world.rows, await world.rows.user("foreign"))
    token = await world.add_token(profile="second", resource=SECOND_MCP)
    return Confined(world, token, own, foreign)


def _named_by_context(context: UUID) -> list[tuple[str, dict[str, Any]]]:
    sent = {"context_id": str(context)}
    return [
        ("append_memory", {"content": "c", "idempotency_key": "k", **sent}),
        ("search_memories", {"query": "summary", **sent}),
        ("list_memories", sent),
        ("list_memory_tags", sent),
    ]


def _named_by_memory(memory: UUID) -> list[tuple[str, dict[str, Any]]]:
    sent = {"memory_id": str(memory)}
    return [("read_memory", sent), ("set_memory_pin", {"pinned": True, **sent})]


def _neutral(answer: Answer, *ids: UUID) -> tuple[int, bytes]:
    body = re.sub(rb'(correlation_id[\\": ]+)[\w-]+', rb"\1<id>", answer.body)
    for value in ids:
        body = body.replace(str(value).encode(), b"<id>")
    return answer.status, body


@ERAS
@pytest.mark.parametrize("place", ["standard", "shared", "foreign"])
async def test_a_place_outside_the_profile_answers_like_a_random_id(
    confined: Confined, era: str, place: str
) -> None:
    world = confined.world
    outside = confined.foreign if place == "foreign" else getattr(world, place)
    world.candidates[:] = [outside.memory]
    before = await confined.rows(world.standard, world.shared, confined.foreign, confined.own)
    unknown = uuid4()
    calls = [
        *zip(_named_by_context(outside.context), _named_by_context(unknown), strict=True),
        *zip(_named_by_memory(outside.memory), _named_by_memory(unknown), strict=True),
    ]
    assert {name for (name, _args), _ in calls} == set(RESTRICTED_TOOLS)
    for (name, args), (_, random_args) in calls:
        answers = [
            await confined.ask(era, "tools/call", {"name": name, "arguments": sent})
            for sent in (args, random_args)
        ]
        named = [_neutral(a, outside.context, outside.memory, unknown) for a in answers]
        assert named[0] == named[1], name
        assert NOT_FOUND.encode() in named[0][1], name
    after = await confined.rows(world.standard, world.shared, confined.foreign, confined.own)
    assert after == before


@ERAS
async def test_the_six_operations_reach_the_workspace_of_the_profile(
    confined: Confined, era: str
) -> None:
    own = confined.own
    confined.world.candidates[:] = [own.memory]
    for name, args in [*_named_by_context(own.context), *_named_by_memory(own.memory)]:
        assert (await confined.tool(era, name, args))["status"] == "success", name


# ------------------------------------------------------------------ the one context


async def _all_six(confined: Confined, era: str, place: Place) -> dict[str, dict[str, Any]]:
    """The answers of the six operations that name the context or the memory of ``place``."""
    calls = [*_named_by_context(place.context), *_named_by_memory(place.memory)]
    return {name: await confined.tool(era, name, args) for name, args in calls}


async def _beside(confined: Confined, **context: Any) -> Place:
    """Another context of the account's workspace of the profile, with a memory."""
    rows, own = confined.world.rows, confined.own
    made = await rows.context(own.workspace, confined.world.account, **context)
    return Place(own.workspace, made, await rows.memory(made, tags=["beside"]))


@ERAS
@pytest.mark.parametrize("plan", ["free", "pro"])
async def test_the_first_context_stays_the_one_of_every_call(
    confined: Confined, era: str, plan: str
) -> None:
    """On ``free`` only the oldest context takes writes: it is the one worked in."""
    own = confined.own
    await confined.change(
        update(Workspace).where(Workspace.id == own.workspace).values(plan_name=plan)
    )
    assert await confined.works_in(era) == own.context

    renamed = update(Context).where(Context.id == own.context).values(name="renamed")
    await confined.change(renamed)
    named = await _beside(confined, name="default")
    assert await confined.works_in(era) == own.context
    listed = await confined.tool(era, "list_memories", {"limit": 100})
    assert str(own.memory) in {row["memory_id"] for row in listed["memories"]}
    assert str(named.memory) not in {row["memory_id"] for row in listed["memories"]}
    tags = await confined.tool(era, "list_memory_tags", {})
    assert [row["tag"] for row in tags["tags"]] == ["home"]
    # The end of the other one changes nothing either.
    await confined.change(
        update(Context).where(Context.id == named.context).values(deleted_at=utcnow())
    )
    assert await confined.works_in(era) == own.context


@ERAS
async def test_another_context_of_the_workspace_answers_like_a_random_id(
    confined: Confined, era: str
) -> None:
    """Its id and the id of a memory in it, in all six; it is the account's own, too."""
    beside = await _beside(confined)
    unknown = Place(confined.own.workspace, uuid4(), uuid4())
    confined.world.candidates[:] = [beside.memory]
    before = await confined.rows(confined.own)
    answers = [await _all_six(confined, era, place) for place in (beside, unknown)]
    assert set(answers[0]) == set(RESTRICTED_TOOLS)
    assert answers[0] == answers[1]
    for name, answer in answers[0].items():
        code = "context_not_found" if RESTRICTED_TOOLS[name].takes_context else "not_found"
        assert answer == {"status": "error", "error": code, "message": NOT_FOUND}, name
    assert await confined.rows(confined.own) == before


UNAVAILABLE = {
    "status": "error",
    "error": "context_unavailable",
    "message": "The storage of this account is not available. Only an administrator can restore it.",
}
NOT_PREPARED = {
    "status": "error",
    "error": "context_not_prepared",
    "message": (
        "The storage of this account is not prepared yet. Signing in again on the website "
        "completes it; then repeat the call."
    ),
}


async def _assert_served_without_a_context(
    confined: Confined, era: str, expected: dict[str, str], *places: Place
) -> None:
    """The handshake and the list answer; all six calls give the one refusal."""
    hello = "initialize" if era == "session" else "server/discover"
    assert (await confined.ask(era, hello)).status == 200
    listed = await confined.ask(era, "tools/list")
    assert len(json.loads(listed.body)["result"]["tools"]) == len(RESTRICTED_TOOLS)
    assert await confined.append(era) == expected
    for place in (*places, Place(confined.own.workspace, uuid4(), uuid4())):
        answers = await _all_six(confined, era, place)
        assert answers == dict.fromkeys(RESTRICTED_TOOLS, expected)


@ERAS
async def test_a_removed_context_is_replaced_by_no_other(confined: Confined, era: str) -> None:
    beside = await _beside(confined, name="notes")
    own = update(Context).where(Context.id == confined.own.context)
    await confined.change(own.values(deleted_at=utcnow()))
    before = await confined.rows(confined.own)
    await _assert_served_without_a_context(confined, era, UNAVAILABLE, confined.own, beside)
    assert await confined.rows(confined.own) == before
    # Restored, it is worked in again.
    await confined.change(own.values(deleted_at=None))
    assert await confined.works_in(era) == confined.own.context


@ERAS
async def test_before_the_context_is_prepared(confined: Confined, era: str) -> None:
    held = Context.workspace_id == confined.own.workspace
    await confined.change(delete(Memory).where(Memory.workspace_id == confined.own.workspace))
    await confined.change(delete(Context).where(held))
    await _assert_served_without_a_context(confined, era, NOT_PREPARED)
    assert await confined.count(Context, held) == 0
    # The next sign-in completes it.
    async with confined.world.rows.maker() as session:
        prepared = await ensure_profile_workspace(session, confined.world.account, "second")
    assert await confined.works_in(era) == prepared.context_id


@ERAS
async def test_a_first_context_the_account_does_not_reach_is_refused(
    confined: Confined, era: str
) -> None:
    """Private to another person, as one an administrator made again is."""
    beside = await _beside(confined, name="notes")
    administrator = await confined.world.rows.user("administrator")
    await confined.change(
        update(Context).where(Context.id == confined.own.context).values(created_by=administrator)
    )
    before = await confined.rows(confined.own)
    # Its memories are the account's own, and are refused with it.
    await _assert_served_without_a_context(confined, era, UNAVAILABLE, confined.own, beside)
    assert await confined.rows(confined.own) == before


@ERAS
async def test_no_other_setting_picks_the_context(confined: Confined, era: str) -> None:
    own, world = confined.own, confined.world
    beside = await world.rows.context(own.workspace, world.account)
    for query in (f"context={world.standard.context}", "context=garbage", f"context={beside}"):
        assert await confined.works_in(era, query=query.encode()) == own.context, query
    for stored in (world.standard.context, beside):
        await world.set_client_default(stored)
        assert await confined.works_in(era) == own.context


@ERAS
async def test_the_url_changes_neither_the_handshake_nor_the_tools(
    confined: Confined, era: str
) -> None:
    hello = "initialize" if era == "session" else "server/discover"
    for method in (hello, "tools/list"):
        plain = await confined.ask(era, method)
        assert plain.status == 200
        for query in (
            f"guardrails={confined.own.context}",
            f"guardrails={confined.world.standard.context}",
            f"context={confined.world.standard.context}",
            "strict=1",
            "profile=full",
            "tools=recall&strict=1",
        ):
            answer = await confined.ask(era, method, query=query.encode())
            assert (answer.status, answer.body) == (200, plain.body), (method, query)


@ERAS
async def test_a_call_counts_in_the_workspace_of_the_profile(confined: Confined, era: str) -> None:
    world = confined.world
    await confined.append(era)
    async with world.rows.maker() as session:
        charged = await session.execute(
            select(UsageStats.endpoint, UsageStats.workspace_id).where(
                UsageStats.user_id == world.account
            )
        )
        assert [tuple(row) for row in charged] == [("mcp:append_memory", confined.own.workspace)]
        used = [
            (await QuotaService(session).check_mcp_rate_limit(place.workspace))[1]
            for place in (confined.own, world.standard, world.shared)
        ]
    assert used == [1, 0, 0]


async def test_one_call_of_a_batch_names_a_foreign_context(confined: Confined) -> None:
    session_id = await confined.open()

    def call(number: int, args: dict[str, Any]) -> dict[str, Any]:
        params = {"name": "list_memories", "arguments": args}
        return {"jsonrpc": "2.0", "id": number, "method": "tools/call", "params": params}

    answer = await confined.world.send(
        [call(1, {"context_id": str(confined.world.standard.context)}), call(2, {})],
        host=SECOND_HOST,
        token=confined.token,
        session=session_id,
    )
    replies = {
        reply["id"]: json.loads(reply["result"]["content"][0]["text"])
        for reply in json.loads(answer.body)
    }
    assert replies[1]["message"] == NOT_FOUND
    assert [row["memory_id"] for row in replies[2]["memories"]] == [str(confined.own.memory)]


# ----------------------------------------------------------------------- refusals


async def test_ended_access_counts_at_the_next_request(confined: Confined) -> None:
    session_id = await confined.open()
    held = confined.world.manager._sessions[session_id]
    assert (await confined.ask("session", "ping", session=session_id)).status == 200

    await confined.end_access()
    active = held.last_active_at
    for era, sent in (
        ("stateless", {}),
        ("session", {}),
        ("session", {"session": session_id}),
        ("session", {"session": session_id, "method_": "DELETE"}),
        ("session", {"session": session_id, "method_": "GET"}),
    ):
        verb = sent.pop("method_", "POST")
        if verb == "POST":
            answer = await confined.ask(era, "ping", **sent)
        else:
            answer = await confined.world.send(
                None, host=SECOND_HOST, token=confined.token, method=verb, **sent
            )
        assert (answer.status, answer.body) == (403, NO_ACCESS), (era, verb)
        assert answer.header(b"www-authenticate") is None
    assert confined.world.manager._sessions == {session_id: held}
    assert held.last_active_at == active

    await confined.give_access_back()
    again = await confined.ask("session", "ping", session=session_id)
    assert again.status == 200
    assert confined.world.manager._sessions == {session_id: held}


@ERAS
@pytest.mark.parametrize(
    "read",
    [
        "auth.host_profile_access._account_rows",
        "services.profile_workspace.owned_profile_workspace_id",
        "services.profile_workspace._pick_context",
    ],
)
async def test_a_failed_read_is_a_503_and_passes(
    confined: Confined, monkeypatch, era: str, read: str
) -> None:
    async def fails(session: AsyncSession, *_args: Any, **_kwargs: Any) -> None:
        # A real failure of the database, on the session of the request.
        await session.execute(text("SELECT 1 FROM no_such_table"))

    with monkeypatch.context() as patched:
        patched.setattr(read, fails)
        answer = await confined.ask(era, "ping")
    assert (answer.status, answer.header(b"retry-after")) == (503, b"5")
    assert b"no_such_table" not in answer.body
    assert (await confined.ask(era, "ping")).status == 200


@ERAS
@pytest.mark.parametrize("case", ["no-member", "not-owner", "deleted", "never-prepared"])
async def test_without_a_workspace_of_the_profile_nothing_else_is_used(
    confined: Confined, era: str, case: str
) -> None:
    world = confined.world
    member = (
        WorkspaceMember.workspace_id == confined.own.workspace,
        WorkspaceMember.user_id == world.account,
    )
    account, token = world.account, confined.token
    if case == "no-member":
        await confined.change(delete(WorkspaceMember).where(*member))
    elif case == "not-owner":
        await confined.change(update(WorkspaceMember).where(*member).values(role="admin"))
    elif case == "deleted":
        await confined.change(
            update(Workspace)
            .where(Workspace.id == confined.own.workspace)
            .values(deleted_at=utcnow())
        )
    else:
        account = await world.rows.user("unprepared")
        standard = await world.rows.workspace(account)
        await confined.change(
            update(User).where(User.user_id == account).values(current_workspace_id=standard)
        )
        async with world.rows.maker() as session:
            await add_account_host_profile(session, account, "second", via="operator")
            await session.commit()
        token = await world.add_token(profile="second", resource=SECOND_MCP, user=account)
    owned = Workspace.owner_user_id == account
    before = await confined.count(Workspace, owned)
    answer = await confined.ask(era, "ping", token=token)
    assert (answer.status, answer.body) == (403, NO_WORKSPACE)
    assert answer.header(b"www-authenticate") is None
    assert await confined.count(Workspace, owned) == before
    assert world.manager._sessions == {}


# ---------------------------------------------- the current workspace, statements


@ERAS
@pytest.mark.parametrize("current", ["profile", "none"])
async def test_the_current_workspace_is_neither_read_nor_written(
    confined: Confined, era: str, current: str
) -> None:
    value = confined.own.workspace if current == "profile" else None
    account = User.user_id == confined.world.account
    await confined.change(update(User).where(account).values(current_workspace_id=value))
    assert await confined.works_in(era) == confined.own.context
    assert await confined.world.current_workspace() == value


@ERAS
@pytest.mark.parametrize("case", ["accepted", "no-access", "no-workspace"])
async def test_the_statements_of_a_request_on_the_profile(
    confined: Confined, era: str, case: str
) -> None:
    """The token, then one session: the access rows (in a SAVEPOINT, so that a
    failed read leaves the session usable), the workspace, its context and its plan.
    One counter for an accepted request, two for a refused one (#3428)."""
    expected = ["SELECT oauth_tokens", *ACCESS_READ]
    if case == "no-access":
        await confined.end_access()
    else:
        expected.append("SELECT workspaces")
    if case == "no-workspace":
        await confined.change(
            update(Workspace)
            .where(Workspace.id == confined.own.workspace)
            .values(deleted_at=utcnow())
        )
    elif case == "accepted":
        expected += ["SELECT contexts", "SELECT workspaces"]
    with confined.world.recording() as recorder:
        answer = await confined.ask(era, "ping")
    assert answer.status == (200 if case == "accepted" else 403)
    assert shapes(recorder.statements) == expected
    counted = ["user"] if case == "accepted" else ["refused", "client"]
    redis = [("get", "refused")]
    for kind in counted:
        redis += [("pipeline", ""), ("expire", kind)]
    assert confined.world.store.commands == []
    assert limit_commands(confined.world.redis.commands) == redis
    assert await confined.world.current_workspace() == confined.world.standard.workspace


@ERAS
@pytest.mark.parametrize(
    ("token", "statements"),
    [("unknown", ["SELECT oauth_tokens"]), ("other-resource", ["SELECT oauth_tokens"])],
)
async def test_a_refused_token_asks_nothing_about_the_account(
    confined: Confined, era: str, token: str, statements: list[str]
) -> None:
    if token == "other-resource":
        token = await confined.world.add_token(profile="second", resource=f"{FRONTEND}/mcp")
    with confined.world.recording() as recorder:
        assert (await confined.ask(era, "ping", token=token)).status == 401
    assert shapes(recorder.statements) == statements


@ERAS
async def test_a_profile_that_the_account_could_start_is_refused(
    confined: Confined, monkeypatch, era: str
) -> None:
    use_profiles(monkeypatch, replace(SECOND, self_start=True))
    rows = delete(AccountHostProfile).where(AccountHostProfile.user_id == confined.world.account)
    await confined.change(rows)
    answer = await confined.ask(era, "ping")
    assert (answer.status, answer.body) == (403, NO_ACCESS)


@ERAS
async def test_the_account_on_the_default_host_keeps_its_workspace(
    confined: Confined, era: str
) -> None:
    world = confined.world
    await confined.append(era)
    for name, args, status in (
        ("list", {"context_id": str(world.standard.context)}, "success"),
        ("list", {"context_id": str(world.shared.context)}, "success"),
        ("list", {}, "error"),
    ):
        answer = await confined.tool(era, name, args, host=DEFAULT_HOST, token=world.token)
        assert answer["status"] == status, args
    with world.recording() as recorder:
        assert (await world.ask(era, "ping")).status == 200
    assert shapes(recorder.statements) == [*TOKEN_READ, "SELECT users", KIND_READ]
    # A token belongs to the profile it was issued on.
    assert (await world.ask(era, "ping", host=SECOND_HOST)).status == 401
    assert (await world.ask(era, "ping", token=confined.token)).status == 401
