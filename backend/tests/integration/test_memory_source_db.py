"""The creation source of a memory on Postgres (#3346).

Every write authenticates for real: an OAuth access token or an API key goes
through the adapter of its surface (MCP or REST), and only the session source
and the MCP rate limiter are replaced.

* One reference per client registration and workspace, whatever the client says
  about itself; no verified client is ``unknown``.
* Edits by others, trash and restore, session rollback, context restore, token
  refresh and key rotation keep it; a new registration gets a new one.
* The source filter runs before paging and counting, joins the other filters,
  is the same on MCP and REST and for the observations of a memory, and never
  shows a row the caller could not read without it.
"""

from __future__ import annotations

import asyncio
import json
from collections.abc import AsyncIterator, Iterator
from datetime import datetime, timedelta
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock, MagicMock, patch
from uuid import UUID, uuid4

import httpx
import pytest
import pytest_asyncio
from fastapi import BackgroundTasks
from sqlalchemy import delete, func, select, text, update
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from api.main import app
from auth.api_keys import APIKeyManager
from db.base import get_db
from models.agent import Agent, AgentContextBinding
from models.auth import APIKey, OAuth2Client, OAuth2Token
from models.measurement import Measurement
from models.memory import Memory
from models.memory_source import MemorySource
from services.memory_source import delete_orphaned_sources
from tests.integration._surfaces import Surfaces
from tests.integration._turn_world import TurnWorld, backend_pid, wait_blocked
from utils.datetime import utcnow

pytestmark = pytest.mark.asyncio(loop_scope="session")

T0 = datetime(2026, 3, 10, 8, 0, 0)
NOBODY = "msrc_" + "0" * 22


class SourceWorld(TurnWorld):
    """Committed rows plus the credentials that write to them."""

    def __init__(self, maker: async_sessionmaker[AsyncSession]) -> None:
        super().__init__(maker)
        self.clients: list[str] = []

    async def oauth_client(self, owner: str | None = None, name: str = "An App") -> str:
        """A registration, as dynamic client registration stores one."""
        client_id = f"oauth_{uuid4().hex}"
        async with self.maker() as db:
            db.add(
                OAuth2Client(
                    client_id=client_id,
                    client_secret_hash="0" * 64,
                    client_name=name,
                    owner_id=owner,
                    redirect_uris=["http://localhost/callback"],
                    grant_types=["authorization_code", "refresh_token"],
                    response_types=["code"],
                )
            )
            await db.commit()
        self.clients.append(client_id)
        return client_id

    async def token(self, client_id: str, user: str) -> str:
        """An access token of the client; a refresh issues another one like it."""
        token = f"at-{uuid4().hex}"
        async with self.maker() as db:
            db.add(
                OAuth2Token(
                    client_id=client_id,
                    user_id=user,
                    access_token=token,
                    refresh_token=f"rt-{uuid4().hex}",
                    scope="memory:read memory:write",
                )
            )
            await db.commit()
        return token

    async def app(self, user: str, name: str = "An App") -> str:
        return await self.token(await self.oauth_client(name=name), user)

    async def key(self, user: str, ws: UUID, **fields: Any) -> tuple[str, str]:
        """(plaintext, public id) of a new API key."""
        async with self.maker() as db:
            plain, row = await APIKeyManager(db).create_key(
                name=fields.pop("name", f"key-{uuid4().hex[:6]}"),
                user_id=user,
                workspace_id=ws,
                **fields,
            )
            await db.commit()
            return plain, row.public_id

    async def agent(self, ws: UUID, owner: str, ctx: UUID, **binding: Any) -> UUID:
        async with self.maker() as db:
            agent = Agent(workspace_id=ws, name=f"a-{uuid4().hex[:8]}", owner_user_id=owner)
            db.add(agent)
            await db.flush()
            db.add(
                AgentContextBinding(
                    agent_id=agent.id,
                    context_id=ctx,
                    **{"can_read": True, "write_policy": "direct", "created_by": owner, **binding},
                )
            )
            await db.commit()
            return agent.id

    async def ref(self, memory_id: str | UUID) -> str | None:
        async with self.maker() as db:
            return await db.scalar(
                select(Memory.source_ref).where(Memory.id == UUID(str(memory_id)))
            )

    async def sources(self, ws: UUID) -> list[tuple[str, str]]:
        async with self.maker() as db:
            rows = await db.execute(
                select(MemorySource.kind, MemorySource.subject)
                .where(MemorySource.workspace_id == ws)
                .order_by(MemorySource.created_at)
            )
            return [(kind, subject) for kind, subject in rows]

    async def cleanup(self) -> None:
        await self.execute(delete(OAuth2Client).where(OAuth2Client.client_id.in_(self.clients)))
        await self.execute(delete(APIKey).where(APIKey.user_id.in_(self.users)))
        await super().cleanup()


@pytest_asyncio.fixture(loop_scope="session")
async def world(async_engine) -> AsyncIterator[SourceWorld]:
    w = SourceWorld(async_sessionmaker(async_engine, class_=AsyncSession, expire_on_commit=False))
    try:
        yield w
    finally:
        await w.cleanup()


@pytest.fixture(autouse=True)
def _surfaces(world: SourceWorld, fernet_api_key_secret) -> Iterator[None]:
    with (
        Surfaces(world.maker).patched(),
        patch("services.memory_service.spawn_embedding_task", MagicMock()),
        patch("db.qdrant.delete_points_from_qdrant", AsyncMock()),
        patch("db.qdrant.delete_chunk_points", AsyncMock()),
        patch("db.qdrant.delete_context_points", AsyncMock(), create=True),
        patch("db.qdrant.update_memory_payload_in_qdrant", AsyncMock()),
    ):
        yield


async def _mcp(credential: str, tool: str, ws: UUID, ctx: UUID, **args: Any) -> dict[str, Any]:
    """One MCP call: the credential is authenticated, then the tool runs as it."""
    from mcp_server.auth import authenticate_mcp_request
    from mcp_server.tools import execute_tool_call

    async def call() -> dict[str, Any]:
        user, _ctx, _ws = await authenticate_mcp_request(f"Bearer {credential}")
        result = await execute_tool_call(tool, {"context_id": str(ctx), **args}, user, ws)
        return json.loads(result[0].text)

    # A task of its own, so the principal ends with the call.
    return await asyncio.create_task(call())


async def _remember(credential: str, ws: UUID, ctx: UUID, **args: Any) -> str:
    body = await _mcp(
        credential,
        "remember",
        ws,
        ctx,
        **{"summary": "Deploys run on Tuesday.", "content": "c", "type": "note", **args},
    )
    assert body["status"] == "success", body
    return body["memory_id"]


async def _rest(
    world: SourceWorld, credential: str, method: str, path: str, **kw: Any
) -> httpx.Response:
    async def _db() -> AsyncIterator[AsyncSession]:
        async with world.maker() as session:
            yield session
            await session.commit()

    app.dependency_overrides[get_db] = _db
    try:
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url="http://t"
        ) as client:
            return await client.request(
                method, path, headers={"Authorization": f"Bearer {credential}"}, **kw
            )
    finally:
        app.dependency_overrides.clear()


async def _setup(world: SourceWorld, **context: Any) -> tuple[str, UUID, UUID]:
    owner = await world.user("src")
    ws = await world.workspace(owner)
    return owner, ws, await world.context(ws, owner, **{"is_private": False, **context})


# ----------------------------------------------------------------- the capture


async def test_every_client_has_its_own_source(world: SourceWorld) -> None:
    """Two apps under one name, two keys, an agent with two keys: five sources,
    each the same on its next write."""
    owner, ws, ctx = await _setup(world)
    agent = await world.agent(ws, owner, ctx)
    clients = {
        "app": [await world.app(owner, "Same Name")],
        "same name": [await world.app(owner, "Same Name")],
        "key": [(await world.key(owner, ws))[0]],
        "other key": [(await world.key(owner, ws))[0]],
        "agent": [(await world.key(owner, ws, agent_id=agent))[0] for _ in range(2)],
    }
    refs: dict[str, set[str | None]] = {}
    for name, credentials in clients.items():
        for credential in (*credentials, *credentials):
            memory = await _remember(credential, ws, ctx)
            refs.setdefault(name, set()).add(await world.ref(memory))
    assert all(len(r) == 1 for r in refs.values()), refs
    distinct = {ref for r in refs.values() for ref in r}
    assert len(distinct) == 5 and None not in distinct
    assert all(ref.startswith("msrc_") and len(ref) == 27 for ref in distinct if ref)
    assert [kind for kind, _ in await world.sources(ws)] == [
        "oauth_client",
        "oauth_client",
        "api_key",
        "api_key",
        "agent",
    ]


async def test_mcp_and_rest_writes_of_one_client_are_one_source(world: SourceWorld) -> None:
    owner, ws, ctx = await _setup(world)
    plain, public_id = await world.key(owner, ws)
    over_mcp = await world.ref(await _remember(plain, ws, ctx))
    response = await _rest(
        world,
        plain,
        "POST",
        "/api/v1/memory/remember",
        json={
            "summary": "Deploys run on Friday.",
            "content": "c",
            "type": "note",
            "context": {"context_id": str(ctx)},
        },
    )
    assert response.status_code in (200, 201), response.text
    assert await world.ref(response.json()["memory_id"]) == over_mcp
    assert await world.sources(ws) == [("api_key", public_id)]


async def test_what_a_client_says_about_itself_changes_nothing(world: SourceWorld) -> None:
    owner, ws, ctx = await _setup(world)
    victim, writer = await world.app(owner, "Victim"), await world.app(owner, "Writer")
    theirs = await world.ref(await _remember(victim, ws, ctx))
    plain = await world.ref(await _remember(writer, ws, ctx))
    claimed = await _remember(
        writer,
        ws,
        ctx,
        details={"source_ref": theirs, "client": "Victim", "client_id": "oauth_x"},
        tags=["source_ref", str(theirs)],
        source_uri=f"source://{theirs}",
        source_type="api",
        context={"source_ref": theirs},
    )
    assert await world.ref(claimed) == plain != theirs
    # An argument of that name is refused or ignored, never stored.
    body = await _mcp(
        writer, "remember", ws, ctx, summary="x y z", content="c", type="note", source_ref=theirs
    )
    if body["status"] == "success":
        assert await world.ref(body["memory_id"]) == plain


async def test_a_session_and_rows_without_a_client_are_unknown(world: SourceWorld) -> None:
    from auth.history_principal import set_history_principal
    from models.schemas import RememberRequest
    from services.memory_service import MemoryService

    owner, ws, ctx = await _setup(world)
    request = RememberRequest(summary="From the browser.", content="c", type="note")

    async def write(kind: Any) -> UUID:
        set_history_principal(kind, session_ref="ref" if kind == "session" else None)
        async with world.maker() as db:
            response = await MemoryService(db).remember(
                request.model_copy(), owner, current_context_id=ctx
            )
            return response.memory_id

    for kind in ("session", "system", "unknown"):
        assert await world.ref(await asyncio.create_task(write(kind))) is None
    indexed = await world.memory(ctx, source="resource_ingest", source_type="connector")
    assert await world.ref(indexed) is None
    assert await world.sources(ws) == []


async def test_workspaces_cannot_match_their_references(world: SourceWorld) -> None:
    owner, ws, ctx = await _setup(world)
    other_ws = await world.workspace(owner)
    other_ctx = await world.context(other_ws, owner)
    app = await world.app(owner)
    here = await world.ref(await _remember(app, ws, ctx))
    there = await world.ref(await _remember(app, other_ws, other_ctx))
    assert here and there and here != there
    body = await _mcp(app, "list", other_ws, other_ctx, filters={"source_ref": here})
    assert (body["memories"], body["total"]) == ([], 0)


async def test_a_failed_write_registers_nothing(world: SourceWorld) -> None:
    """The row and its source are one transaction, and a retry on the same
    service gets a source that exists."""
    from auth.history_principal import set_history_principal
    from models.schemas import RememberRequest
    from repositories.memory import MemoryRepository
    from services.memory_service import MemoryService

    owner, ws, ctx = await _setup(world)
    client_id = await world.oauth_client()

    async def write() -> UUID:
        set_history_principal("oauth", client_id=client_id)
        async with world.maker() as db:
            service = MemoryService(db)
            with (
                patch.object(MemoryRepository, "create", AsyncMock(side_effect=RuntimeError("no"))),
                pytest.raises(RuntimeError),
            ):
                await service.remember(
                    RememberRequest(summary="First try.", content="c", type="note"),
                    owner,
                    current_context_id=ctx,
                )
            assert await world.sources(ws) == []
            response = await service.remember(
                RememberRequest(summary="Second try.", content="c", type="note"),
                owner,
                current_context_id=ctx,
            )
            return response.memory_id

    memory = await asyncio.create_task(write())
    async with world.maker() as db:
        stored = await db.scalar(select(MemorySource.public_id).filter_by(workspace_id=ws))
    assert stored is not None and await world.ref(memory) == stored


async def test_two_first_writes_at_once_are_one_source(world: SourceWorld) -> None:
    from auth.history_principal import set_history_principal
    from services.memory_source import resolve_source_ref

    _owner, ws, _ctx = await _setup(world)
    set_history_principal("oauth", client_id="oauth_race")
    try:
        async with world.maker() as first, world.maker() as second:
            pid = await backend_pid(second)
            one = await resolve_source_ref(first, ws)
            waiting = asyncio.create_task(resolve_source_ref(second, ws))
            await wait_blocked(world.maker, pid)
            await first.commit()
            two = await waiting
            await second.commit()
    finally:
        set_history_principal()
    assert one == two
    assert await world.sources(ws) == [("oauth_client", "oauth_race")]


async def test_a_batch_and_a_combined_write_carry_it(world: SourceWorld) -> None:
    owner, ws, ctx = await _setup(world)
    app = await world.app(owner)
    ref = await world.ref(await _remember(app, ws, ctx))
    combined = {
        "observations": [{"metric": "weight", "value": 70.5}],
        "idempotency_key": "k",
    }
    first = await _remember(app, ws, ctx, summary="Weigh-in of the day.", **combined)
    assert await world.ref(first) == ref
    # A retry through another client of the person answers the first write.
    again = await _remember(
        await world.app(owner), ws, ctx, summary="Weigh-in of the day.", **combined
    )
    assert (again, await world.ref(again)) == (first, ref)
    for atomic in (False, True):
        body = await _mcp(
            app,
            "remember_batch",
            ws,
            ctx,
            atomic=atomic,
            items=[
                {"summary": f"Item {i} {atomic}", "content": "c", "type": "note"} for i in range(2)
            ],
        )
        ids = [r["memory_id"] for r in body["results"]]
        assert len(ids) == 2
        assert {await world.ref(i) for i in ids} == {ref}


# ------------------------------------------------------------- what keeps it


async def test_an_edit_by_another_client_keeps_it(world: SourceWorld) -> None:
    owner, ws, ctx = await _setup(world)
    author = await world.app(owner)
    editor, _ = await world.key(owner, ws)
    memory = await _remember(author, ws, ctx, tags=["a"])
    ref = await world.ref(memory)

    body = await _mcp(
        editor, "update_memory", ws, ctx, memory_id=memory, summary="Now by another client."
    )
    assert body["status"] == "success", body
    response = await _rest(
        world, editor, "PATCH", f"/api/v1/memory/{memory}", json={"content": "Edited over REST."}
    )
    assert response.status_code == 200, response.text
    assert response.json()["source_ref"] == ref
    assert await world.ref(memory) == ref

    # The editor is a source of its own; both read the creator's.
    assert await world.ref(await _remember(editor, ws, ctx)) not in (ref, None)
    for reader in (author, editor):
        body = await _mcp(reader, "reference", ws, ctx, memory_id=memory)
        assert body["memory"]["source_ref"] == ref
        assert body["memory"]["summary"] == "Now by another client."
        old = await _mcp(reader, "reference", ws, ctx, memory_id=memory, version=1)
        assert old["memory"]["source_ref"] == ref


async def test_trash_restore_and_session_rollback_keep_it(world: SourceWorld) -> None:
    owner, ws, ctx = await _setup(world)
    author, other = await world.app(owner), await world.app(owner)
    memory = await _remember(author, ws, ctx)
    ref = await world.ref(memory)
    assert ref is not None

    assert (await _mcp(other, "forget", ws, ctx, memory_id=memory))["status"] == "success"
    body = await _mcp(other, "list", ws, ctx, filters={"source_ref": ref})
    assert (body["memories"], body["total"]) == ([], 0)
    assert (await _mcp(other, "restore_memory", ws, ctx, memory_id=memory))["status"] == "success"
    assert await world.ref(memory) == ref

    since = utcnow().isoformat()
    await _mcp(other, "update_memory", ws, ctx, memory_id=memory, summary="An edit to undo.")
    body = await _mcp(other, "rollback_session", ws, ctx, since=since, dry_run=False)
    assert body["status"] == "rolled_back", body

    body = await _mcp(other, "list", ws, ctx, filters={"source_ref": ref})
    assert [(m["memory_id"], m["summary"], m["source_ref"]) for m in body["memories"]] == [
        (memory, "Deploys run on Tuesday.", ref)
    ]


async def test_a_context_delete_and_restore_keeps_it(world: SourceWorld) -> None:
    from services.context_restore import restore_deleted_context
    from services.context_service import ContextService

    owner, ws, ctx = await _setup(world)
    memory = await _remember(await world.app(owner), ws, ctx)
    ref = await world.ref(memory)
    async with world.maker() as db:
        await ContextService(db).delete_context(owner, ctx)
    async with world.maker() as db:
        await restore_deleted_context(db, ctx, dry_run=False)
    assert ref is not None and await world.ref(memory) == ref


async def test_a_refreshed_token_is_the_same_client_and_a_new_registration_is_not(
    world: SourceWorld,
) -> None:
    owner, ws, ctx = await _setup(world)
    client_id = await world.oauth_client(name="An App")
    refs = [
        await world.ref(await _remember(await world.token(client_id, owner), ws, ctx))
        for _ in range(2)
    ]
    again = await world.ref(await _remember(await world.app(owner, "An App"), ws, ctx))
    assert refs[0] == refs[1] != again


@pytest.mark.parametrize("route", ["personal", "member"])
async def test_a_regenerated_key_is_the_same_source(world: SourceWorld, route: str) -> None:
    from api.routes import api_keys, member_credentials

    owner, ws, ctx = await _setup(world)
    plain, public_id = await world.key(owner, ws, name="laptop")
    ref = await world.ref(await _remember(plain, ws, ctx))
    untouched = await world.ref(await _remember((await world.key(owner, ws))[0], ws, ctx))
    request = SimpleNamespace(client=None, headers={})
    async with world.maker() as db:
        if route == "personal":
            response = await api_keys.regenerate_api_key(
                public_id,
                request,
                BackgroundTasks(),
                {"user_id": owner, "sub": owner},
                APIKeyManager(db),
                db,
            )
            replacement = response.api_key
        else:
            response = await member_credentials.regenerate_api_key(
                ws,
                owner,
                request,
                BackgroundTasks(),
                {"user_id": owner, "sub": owner},
                db,
                key_id=public_id,
            )
            replacement = response.key
    assert ref is not None
    assert await world.ref(await _remember(replacement, ws, ctx)) == ref
    # A new key under the old one's name is not the old one.
    same_name = await world.ref(await _remember((await world.key(owner, ws, name="b"))[0], ws, ctx))
    assert len({ref, untouched, same_name}) == 3
    assert ("api_key", public_id) not in await world.sources(ws)


async def test_a_rotated_connector_key_is_the_same_source(connector_world) -> None:
    from services.connector_provisioning import ConnectorProvisioningService

    db = connector_world.db
    owner = await connector_world.user("src-conn")
    ws = await connector_world.workspace(owner)
    connector = (await connector_world.connector(ws, owner)).connector
    old = await db.scalar(select(APIKey.public_id).where(APIKey.connector_id == connector.id))
    db.add_all(
        MemorySource(workspace_id=ws.id, kind="api_key", subject=s, public_id=p)
        for s, p in ((old, "msrc_connector"), ("akey_other", "msrc_other"))
    )
    await db.flush()
    rotated = await ConnectorProvisioningService(db).rotate_kmc_key(
        workspace_id=ws.id, connector_id=connector.id, user_id=owner
    )
    new = await db.scalar(
        select(APIKey.public_id).where(
            APIKey.connector_id == connector.id, APIKey.revoked_at.is_(None)
        )
    )
    assert rotated.plaintext_kmc_api_key and new != old
    rows = await db.execute(
        select(MemorySource.subject, MemorySource.public_id).filter_by(workspace_id=ws.id)
    )
    assert dict(rows.tuples().all()) == {new: "msrc_connector", "akey_other": "msrc_other"}


async def test_an_external_id_replacement_is_a_new_memory(world: SourceWorld) -> None:
    """``update_memory(external_id=...)`` stores a new row and trashes the old
    one, so the replacement names who replaced it."""
    owner, ws, ctx = await _setup(world)
    author, replacer = await world.app(owner), await world.app(owner)
    details = {"external_id": "doc-1"}
    first = await _remember(author, ws, ctx, details=details)
    body = await _mcp(
        replacer,
        "update_memory",
        ws,
        ctx,
        external_id="doc-1",
        summary="Replaced by another client.",
        content="c2",
        type="note",
        details=details,
    )
    assert body["status"] == "success", body
    second = body["memory_id"]
    assert second != first
    refs = {await world.ref(first), await world.ref(second)}
    assert len(refs) == 2 and None not in refs


async def test_a_context_merge_keeps_it(world: SourceWorld) -> None:
    from services.context_service import ContextService

    owner, ws, ctx = await _setup(world)
    target = await world.context(ws, owner, is_private=False)
    ref = await world.ref(await _remember(await world.app(owner), ws, ctx))
    await world.memory(ctx, summary="legacy")
    async with world.maker() as db:
        with (
            patch("services.permission_service.PermissionService.check_context_owner", AsyncMock()),
            patch("db.qdrant.copy_context_points", AsyncMock(return_value=set())),
        ):
            await ContextService(db).merge_contexts(owner, ctx, target)
    async with world.maker() as db:
        copies = dict(
            (
                await db.execute(
                    select(Memory.summary, Memory.source_ref).where(Memory.context_id == target)
                )
            )
            .tuples()
            .all()
        )
    assert ref is not None
    assert copies == {"Deploys run on Tuesday.": ref, "legacy": None}


# ---------------------------------------------------------------- the filter


async def _mixed(world: SourceWorld) -> SimpleNamespace:
    """Seven memories of client A, three of B, four without a source, in turn;
    A's half tagged ``x``, one day apart."""
    owner, ws, ctx = await _setup(world)
    reader, _ = await world.key(owner, ws)
    a, b = "msrc_" + "A" * 22, "msrc_" + "B" * 22
    ids: dict[str | None, list[str]] = {a: [], b: [], None: []}
    order = [a, b, None, a, None, a, b, a, None, a, b, a, None, a]
    for i, ref in enumerate(order):
        at = T0 + timedelta(days=i)
        memory = await world.memory(
            ctx,
            source_ref=ref,
            created_at=at,
            updated_at=at,
            tags=["x"] if len(ids[ref]) % 2 == 0 else ["y"],
        )
        ids[ref].append(str(memory))
    return SimpleNamespace(owner=owner, ws=ws, ctx=ctx, reader=reader, a=a, b=b, ids=ids)


async def test_the_filter_runs_before_pages_and_counts(world: SourceWorld) -> None:
    m = await _mixed(world)
    for value, ref in ((m.a, m.a), (m.b, m.b), ("unknown", None)):
        expected = m.ids[ref][::-1]  # newest first
        got: list[str] = []
        cursor = None
        while True:
            page = {"cursor": cursor} if cursor else {}
            body = await _mcp(
                m.reader, "list", m.ws, m.ctx, filters={"source_ref": value}, limit=2, **page
            )
            assert body["total"] == len(expected), body
            got += [i["memory_id"] for i in body["memories"]]
            assert {i["source_ref"] for i in body["memories"]} == {value}
            cursor = body["next_cursor"]
            if cursor is None:
                break
        assert got == expected

        rest: list[str] = []
        for offset in range(0, len(expected) + 1, 2):
            response = await _rest(
                world,
                m.reader,
                "GET",
                "/api/v1/memory/list",
                params={
                    "context_id": str(m.ctx),
                    "source_ref": value,
                    "limit": 2,
                    "offset": offset,
                },
            )
            page = response.json()
            assert page["total"] == len(expected), page
            assert {i["source_ref"] for i in page["memories"]} <= {value}
            rest += [i["id"] for i in page["memories"]]
            assert page["has_more"] is (len(rest) < len(expected))
        assert rest == expected


async def test_the_filter_joins_tag_time_and_context_filters(world: SourceWorld) -> None:
    m = await _mixed(world)
    elsewhere = await world.context(m.ws, m.owner, is_private=False)
    foreign = await world.memory(elsewhere, source_ref=m.a, tags=["x"])
    tagged = m.ids[m.a][::2]
    body = await _mcp(
        m.reader,
        "list",
        m.ws,
        m.ctx,
        filters={"source_ref": m.a, "tags": ["x"]},
        order_by="created_at",
    )
    assert [i["memory_id"] for i in body["memories"]] == tagged[::-1]
    after = (T0 + timedelta(days=4)).isoformat()
    body = await _mcp(
        m.reader,
        "list",
        m.ws,
        m.ctx,
        filters={"source_ref": m.a, "tags": ["x"], "created_after": after},
    )
    late = [i for i in tagged if m.ids[m.a].index(i) >= 2]
    assert [i["memory_id"] for i in body["memories"]] == late[::-1]
    assert body["total"] == len(late)

    params: dict[str, Any] = {"context_id": str(m.ctx), "source_ref": m.a, "tags": "x"}
    page = (await _rest(world, m.reader, "GET", "/api/v1/memory/list", params=params)).json()
    assert ([i["id"] for i in page["memories"]], page["total"]) == (tagged[::-1], len(tagged))
    # Without a context: the caller's own memories, wherever they are.
    del params["context_id"]
    page = (await _rest(world, m.reader, "GET", "/api/v1/memory/list", params=params)).json()
    assert {i["id"] for i in page["memories"]} == {*tagged, str(foreign)}
    assert page["total"] == len(tagged) + 1

    # The Time Memory window of the REST list.
    trigger = {"trigger": {"from": "2026-07-01T00:00:00", "until": "2026-07-02T00:00:00"}}
    timed = await world.memory(m.ctx, type="time", details=trigger, source_ref=m.a)
    await world.memory(m.ctx, type="time", details=trigger, source_ref=m.b)
    params = {
        "context_id": str(m.ctx),
        "source_ref": m.a,
        "trigger_from": "2026-07-01T00:00:00",
    }
    page = (await _rest(world, m.reader, "GET", "/api/v1/memory/list", params=params)).json()
    assert ([i["id"] for i in page["memories"]], page["total"]) == ([str(timed)], 1)


async def test_a_bad_value_is_refused_and_an_unmatched_one_is_empty(world: SourceWorld) -> None:
    m = await _mixed(world)
    for bad in ("oauth_abc", "An App", "", "msrc_short"):
        body = await _mcp(m.reader, "list", m.ws, m.ctx, filters={"source_ref": bad})
        assert (body["status"], body["error"]) == ("error", "validation_error"), body
        for path in ("memory/list", f"contexts/{m.ctx}/measurements"):
            response = await _rest(
                world,
                m.reader,
                "GET",
                f"/api/v1/{path}",
                params={"context_id": str(m.ctx), "source_ref": bad},
            )
            assert response.status_code == 422, (path, bad, response.text)
    body = await _mcp(m.reader, "list", m.ws, m.ctx, filters={"source_ref": NOBODY})
    assert (body["status"], body["memories"], body["total"]) == ("success", [], 0)


async def test_a_caller_that_sends_no_filter_sees_every_row(world: SourceWorld) -> None:
    m = await _mixed(world)
    body = await _mcp(m.reader, "list", m.ws, m.ctx)
    assert body["total"] == 14
    page = (
        await _rest(
            world, m.reader, "GET", "/api/v1/memory/list", params={"context_id": str(m.ctx)}
        )
    ).json()
    assert page["total"] == 14
    response = await _rest(
        world,
        m.reader,
        "POST",
        "/api/v1/memory/reference",
        json={"memory_id": m.ids[None][0]},
    )
    assert response.json()["source_ref"] == "unknown"


@pytest.mark.parametrize("value", [NOBODY, "unknown"])
async def test_recall_refuses_the_filter(world: SourceWorld, value: str) -> None:
    """Refused before any search, instead of answering as if it had filtered."""
    m = await _mixed(world)
    with patch("services.search_service.SearchService.hybrid_search", AsyncMock()) as search:
        body = await _mcp(m.reader, "recall", m.ws, m.ctx, query="q", filters={"source_ref": value})
        assert (body["status"], body["error"]) == ("error", "validation_error"), body
        assert "recall does not filter by source" in json.dumps(body)
        response = await _rest(
            world,
            m.reader,
            "POST",
            "/api/v1/memory/recall",
            json={"query": "q", "filters": {"context_id": str(m.ctx), "source_ref": value}},
        )
        assert response.status_code == 422, response.text
        assert "recall does not filter by source" in response.text
    search.assert_not_called()


# ---------------------------------------------------------------- not a grant


async def test_a_reference_opens_nothing(world: SourceWorld) -> None:
    """Private contexts, other workspaces and agent bindings read as without it."""
    owner, ws, ctx = await _setup(world)
    private = await world.context(ws, owner)
    app = await world.app(owner)
    secret = await _remember(app, ws, private)
    ref = await world.ref(secret)
    shared = await _remember(app, ws, ctx, type="decision")
    note = await _remember(app, ws, ctx, type="note")
    assert ref == await world.ref(shared)

    member, stranger = await world.user("src-m"), await world.user("src-s")
    await world.member(ws, member)
    stranger_ws = await world.workspace(stranger)
    for user, user_ws in ((member, ws), (stranger, stranger_ws)):
        key, _ = await world.key(user, user_ws)
        body = await _mcp(key, "list", user_ws, private, filters={"source_ref": ref})
        assert body["error"] == "context_not_found", body
        response = await _rest(
            world,
            key,
            "GET",
            "/api/v1/memory/list",
            params={"context_id": str(private), "source_ref": ref},
        )
        assert response.status_code == 404
        # The view without a context stays the caller's own.
        page = (
            await _rest(world, key, "GET", "/api/v1/memory/list", params={"source_ref": ref})
        ).json()
        assert (page["memories"], page["total"]) == ([], 0)

    # Another person's row in a private context stays out of the owner's list.
    await world.memory(private, user_id=member, source_ref=ref)
    body = await _mcp(app, "list", ws, private, filters={"source_ref": ref})
    assert ([i["memory_id"] for i in body["memories"]], body["total"]) == ([secret], 1)

    agent = await world.agent(ws, owner, ctx, allowed_memory_types=["note"])
    bound, _ = await world.key(owner, ws, agent_id=agent)
    body = await _mcp(bound, "list", ws, ctx, filters={"source_ref": ref})
    assert ([i["memory_id"] for i in body["memories"]], body["total"]) == ([note], 1)


# --------------------------------------------------------------- measurements


async def test_observations_filter_by_the_source_of_their_memory(world: SourceWorld) -> None:
    owner, ws, ctx = await _setup(world)
    reader, _ = await world.key(owner, ws)
    a, b = "msrc_" + "A" * 22, "msrc_" + "B" * 22
    rows = {
        1: await world.memory(ctx, source_ref=a, tags=["x"]),
        2: await world.memory(ctx, source_ref=a, tags=["y"]),
        4: await world.memory(ctx, source_ref=b, tags=["x"]),
        8: await world.memory(ctx),
        16: None,
        32: await world.memory(ctx, source_ref=a, deleted_at=utcnow()),
    }
    async with world.maker() as db:
        db.add_all(
            Measurement(
                context_id=ctx,
                memory_id=memory,
                metric="weight",
                unit="kg",
                value=value,
                measured_at=T0 + timedelta(hours=value),
            )
            for value, memory in rows.items()
        )
        await db.commit()

    for args, expected in (
        ({}, [16, 8, 4, 2, 1]),
        ({"source_ref": a}, [2, 1]),
        ({"source_ref": b}, [4]),
        # Of a memory without a recorded source; a standalone row has none to match.
        ({"source_ref": "unknown"}, [8]),
        ({"source_ref": NOBODY}, []),
        ({"source_ref": a, "tags": ["x"]}, [1]),
    ):
        listed = await _mcp(reader, "list_measurements", ws, ctx, **args)
        assert [r["value"] for r in listed["measurements"]] == expected, args
        assert all("source_ref" not in r for r in listed["measurements"])
        summary = await _mcp(reader, "list_measurement_metrics", ws, ctx, **args)
        assert [(r["count"], r["latest_value"]) for r in summary["metrics"]] == (
            [(len(expected), expected[0])] if expected else []
        )
        base = f"/api/v1/contexts/{ctx}/measurements"
        page = (await _rest(world, reader, "GET", base, params=args)).json()
        assert [r["value"] for r in page["measurements"]] == expected
        page = (await _rest(world, reader, "GET", f"{base}/metrics", params=args)).json()
        assert [r["count"] for r in page["metrics"]] == ([len(expected)] if expected else [])

    # A cursor belongs to its source filter.
    first = await _mcp(reader, "list_measurements", ws, ctx, source_ref=a, limit=1)
    cursor = first["next_cursor"]
    second = await _mcp(reader, "list_measurements", ws, ctx, source_ref=a, limit=1, cursor=cursor)
    assert ([r["value"] for r in second["measurements"]], second["next_cursor"]) == ([1], None)
    for other in ({}, {"source_ref": b}, {"source_ref": "unknown"}):
        body = await _mcp(reader, "list_measurements", ws, ctx, cursor=cursor, **other)
        assert body["error"] == "validation_error", other


# ------------------------------------------------------------- the registry


async def test_the_registry_forgets_deleted_credentials(world: SourceWorld) -> None:
    """Rows of a deleted key or client go; a revoked key's and an agent's stay,
    and no memory changes."""
    owner, ws, ctx = await _setup(world)
    agent = await world.agent(ws, owner, ctx)
    gone, gone_id = await world.key(owner, ws)
    revoked, revoked_id = await world.key(owner, ws)
    client_id = await world.oauth_client()
    bound, _ = await world.key(owner, ws, agent_id=agent)
    memories = [
        await _remember(c, ws, ctx)
        for c in (gone, revoked, await world.token(client_id, owner), bound)
    ]
    before = [await world.ref(m) for m in memories]
    await world.execute(
        update(APIKey).where(APIKey.public_id == revoked_id).values(revoked_at=utcnow())
    )
    await world.execute(delete(APIKey).where(APIKey.public_id == gone_id))
    await world.execute(delete(OAuth2Client).where(OAuth2Client.client_id == client_id))
    async with world.maker() as db:
        await delete_orphaned_sources(db)
        await db.commit()
    assert await world.sources(ws) == [("api_key", revoked_id), ("agent", str(agent))]
    assert [await world.ref(m) for m in memories] == before and None not in before


async def test_deleting_a_person_takes_their_credentials_sources(world: SourceWorld) -> None:
    from services.user_deletion_service import delete_user_rows

    owner, ws, ctx = await _setup(world)
    member = await world.user("src-gone")
    await world.member(ws, member, role="admin")
    key, _ = await world.key(member, ws)
    app = await world.token(await world.oauth_client(owner=member), member)
    keeps, keeps_id = await world.key(owner, ws)
    for credential in (key, app, keeps):
        await _remember(credential, ws, ctx)
    assert len(await world.sources(ws)) == 3
    async with world.maker() as db:
        await delete_user_rows(db, member)
        await db.commit()
    assert await world.sources(ws) == [("api_key", keeps_id)]


async def test_a_deleted_workspace_takes_its_sources(world: SourceWorld) -> None:
    owner, ws, ctx = await _setup(world)
    await _remember(await world.app(owner), ws, ctx)
    await world.execute(delete(Memory).where(Memory.workspace_id == ws))
    await world.execute(text("DELETE FROM workspaces WHERE id = :ws"), {"ws": ws})
    async with world.maker() as db:
        left = await db.scalar(
            select(func.count()).select_from(MemorySource).filter_by(workspace_id=ws)
        )
    assert left == 0
