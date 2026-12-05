"""A key issued by someone other than its holder never reaches the holder's
private contexts, on real rows.

The holder M is a member of workspace W with three contexts in its reach:
its own private context, a shared context it edits, and the owner's private
context. Principals: M's own key, a key the owner provisioned for M (plain),
and the same provisioned key bound to an agent in ``shadow`` and in
``enforce`` mode (bound to all three contexts, so the binding never decides).

* the permission chokepoints (read, write, list, memory by id, the
  cross-context memory filter): the own key reaches M's private context and
  the shared one; every delegated principal the shared one only; nobody the
  owner's private context;
* the MCP tools (list_contexts, get_context_info, list, changes_since,
  reference, update_memory, forget, remember, create_context) the same way;
* a delegated key creates no context and makes none private;
* a delegated key acts as an editor at most in every shared context: the
  holder's workspace owner role and an owner context membership (of a
  workspace owner or an ordinary member) give it no owner-only operation on
  REST or MCP, a viewer stays a viewer, the holder's own key is unchanged.

Embedding, vector store and quota calls are stubbed; every session is on the
test database (``db.base`` is pointed at the test engine).
"""

from __future__ import annotations

import json
from collections.abc import AsyncIterator
from dataclasses import dataclass, field
from typing import Any
from unittest.mock import AsyncMock, MagicMock, patch
from uuid import UUID, uuid4

import pytest
import pytest_asyncio
from sqlalchemy import delete, func, select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from auth.agent_scope import AgentScope, set_agent_scope
from auth.credential_delegation import set_credential_delegated
from auth.workspace_roles import WorkspaceRole
from mcp_server.tools._capacity_gate import invalidate_capacity_candidate_cache
from mcp_server.tools._helpers import _mcp_key_workspace_scope
from models.agent import AGENT_ENFORCEMENT_ENFORCE, AGENT_ENFORCEMENT_SHADOW, Agent
from models.auth import APIKey, Context, ContextMember, User, Workspace, WorkspaceMember
from models.memory import Memory

pytestmark = pytest.mark.asyncio(loop_scope="session")

# (name, delegated, agent mode or None)
PRINCIPALS = [
    ("own_key", False, None),
    ("delegated_plain", True, None),
    ("delegated_agent_shadow", True, AGENT_ENFORCEMENT_SHADOW),
    ("delegated_agent_enforce", True, AGENT_ENFORCEMENT_ENFORCE),
]
PRINCIPAL_IDS = [p[0] for p in PRINCIPALS]


@dataclass
class World:
    session: AsyncSession
    factory: async_sessionmaker[AsyncSession]
    owner: str
    member: str
    ws: UUID
    agent: UUID
    ctx: dict[str, UUID] = field(default_factory=dict)
    mem: dict[str, UUID] = field(default_factory=dict)


def _memory(ws: UUID, ctx: UUID, author: str, summary: str) -> Memory:
    return Memory(
        id=uuid4(),
        workspace_id=ws,
        context_id=ctx,
        user_id=author,
        summary=summary,
        content=f"{summary} content",
        type="decision",
        scope="persistent",
        client="test",
        importance=0.9,
        embedding_status="success",
        tags=["delegation"],
    )


@pytest_asyncio.fixture(loop_scope="session")
async def world(async_engine) -> AsyncIterator[World]:
    factory = async_sessionmaker(async_engine, class_=AsyncSession, expire_on_commit=False)
    invalidate_capacity_candidate_cache()
    tag = uuid4().hex[:8]
    owner, member = f"dk-owner-{tag}", f"dk-member-{tag}"
    async with factory() as s:
        for uid in (owner, member):
            s.add(User(email=f"{uid}@example.test", user_id=uid, name=uid, role="user"))
        await s.flush()
        ws = Workspace(
            id=uuid4(),
            name=f"dk-{tag}",
            plan_name="pro",
            owner_user_id=owner,
            daily_api_limit=50000,
            weekly_api_limit=250000,
        )
        s.add(ws)
        await s.flush()
        contexts = {
            "member_private": Context(
                id=uuid4(), workspace_id=ws.id, name=f"mp-{tag}", created_by=member, is_private=True
            ),
            "shared": Context(
                id=uuid4(), workspace_id=ws.id, name=f"sh-{tag}", created_by=owner, is_private=False
            ),
            "owner_private": Context(
                id=uuid4(), workspace_id=ws.id, name=f"op-{tag}", created_by=owner, is_private=True
            ),
        }
        s.add_all(list(contexts.values()))
        await s.flush()
        cid = {k: v.id for k, v in contexts.items()}
        s.add_all(
            [
                WorkspaceMember(workspace_id=ws.id, user_id=owner, role=WorkspaceRole.OWNER),
                WorkspaceMember(
                    workspace_id=ws.id,
                    user_id=member,
                    role=WorkspaceRole.MEMBER,
                    allowed_context_ids=list(cid.values()),
                ),
                ContextMember(context_id=cid["shared"], user_id=member, role="editor"),
            ]
        )
        mems = {
            "member_private": _memory(ws.id, cid["member_private"], member, "member private"),
            "member_private_2": _memory(ws.id, cid["member_private"], member, "member private 2"),
            "shared": _memory(ws.id, cid["shared"], member, "shared note"),
            "shared_2": _memory(ws.id, cid["shared"], member, "shared note 2"),
            "owner_private": _memory(ws.id, cid["owner_private"], owner, "owner private"),
        }
        s.add_all(list(mems.values()))
        agent = Agent(workspace_id=ws.id, name=f"dk-agent-{tag}", owner_user_id=owner)
        s.add(agent)
        await s.flush()
        from services.agent_binding_service import AgentBindingService

        for context_id in cid.values():
            await AgentBindingService(s).create_binding(
                agent=agent,
                context_id=context_id,
                created_by=owner,
                can_read=True,
                write_policy="direct",
            )
        await s.commit()
        w = World(
            session=s,
            factory=factory,
            owner=owner,
            member=member,
            ws=ws.id,
            agent=agent.id,
            ctx=cid,
            mem={k: v.id for k, v in mems.items()},
        )
        try:
            yield w
        finally:
            set_agent_scope(None)
            await s.rollback()
            for stmt in (
                delete(APIKey).where(APIKey.user_id.in_([owner, member])),
                delete(Workspace).where(Workspace.id == w.ws),
                delete(User).where(User.user_id.in_([owner, member])),
            ):
                await s.execute(stmt)
                await s.commit()
            invalidate_capacity_candidate_cache()


@pytest.fixture
def live(world: World) -> Any:
    async def _db() -> AsyncIterator[AsyncSession]:
        yield world.session

    from services.memory_service import MemoryService

    quota = MagicMock(
        check_memory_quota=AsyncMock(return_value=(True, None)),
        check_memories_per_day=AsyncMock(return_value=None),
        reserve_memories_per_day=AsyncMock(return_value=None),
        release_memories_per_day=AsyncMock(return_value=None),
    )
    with (
        patch("db.base.get_db", new=_db),
        patch("services.memory_service.process_pending_embedding", new=AsyncMock()),
        patch(
            "services.embedding_service.EmbeddingService",
            return_value=MagicMock(embed=AsyncMock(return_value=[0.1])),
        ),
        patch("services.quota_service.QuotaService", return_value=quota),
        patch("services.memory_service.add_memory_to_qdrant", new=AsyncMock()),
        patch("services.memory_service.delete_memory_from_qdrant", new=AsyncMock()),
        patch("services.content_chunk_writer.write_content_chunks", new=AsyncMock()),
        patch("db.qdrant.delete_points_from_qdrant", new=AsyncMock()),
        patch("db.qdrant.update_memory_payload_in_qdrant", new=AsyncMock()),
        patch("services.memory_service.update_memory_payload_in_qdrant", new=AsyncMock()),
        patch.object(MemoryService, "_delete_memory_point", new=AsyncMock()),
        patch.object(MemoryService, "_point_to_delete", new=AsyncMock(return_value=None)),
        patch("mcp_server.tools._check_rate_limit", AsyncMock(return_value=(True, 0, 1000))),
        patch(
            "services.context_service.ContextService._ensure_context_collection",
            new=AsyncMock(return_value=None),
        ),
    ):
        yield world


def _apply_principal(w: World, delegated: bool, mode: str | None) -> None:
    """The contextvars the auth adapters set for such a key (agent scope
    first: clearing it clears the delegation flag)."""
    set_agent_scope(
        None
        if mode is None
        else AgentScope(agent_id=w.agent, enforcement_mode=mode, workspace_id=w.ws)
    )
    set_credential_delegated(delegated)


def _clear() -> None:
    set_agent_scope(None)


# What each principal reaches: its own private context only with its own key.
def _expected(name: str) -> dict[str, bool]:
    own = name == "own_key"
    return {"member_private": own, "shared": True, "owner_private": False}


# ------------------------------------------------------------- chokepoints


@pytest.mark.parametrize(("name", "delegated", "mode"), PRINCIPALS, ids=PRINCIPAL_IDS)
async def test_permission_chokepoints(live, name, delegated, mode) -> None:
    from services.capacity_lock import CapacityPolicy
    from services.context_service import ContextService
    from services.permission_service import PermissionService, reachable_memory_filter
    from utils.exceptions import AuthorizationError, NotFoundException

    w: World = live
    expected = _expected(name)
    _apply_principal(w, delegated, mode)
    try:
        perms = PermissionService(w.session)
        for key, reach in expected.items():
            context_id = w.ctx[key]
            # read
            try:
                await perms.resolve_context_for_workspace_read(
                    w.member, context_id, capacity=CapacityPolicy.ALLOWED, key_workspace_id=w.ws
                )
                read = True
            except NotFoundException:
                read = False
            assert read is reach, (name, key, "read")
            # write (the REST/MCP write resolvers)
            try:
                await perms.check_context_write(
                    w.member, context_id, capacity=CapacityPolicy.ALLOWED, key_workspace_id=w.ws
                )
                write = True
            except (NotFoundException, AuthorizationError):
                write = False
            assert write is reach, (name, key, "write")
            try:
                await ContextService(w.session).get_context(w.member, context_id, slot=None)
                mcp_write_gate = True
            except NotFoundException:
                mcp_write_gate = False
            assert mcp_write_gate is reach, (name, key, "get_context")
            # memory by id (reference / update / forget), read and write
            author = w.owner if key == "owner_private" else w.member
            for access in ("read", "write"):
                allowed = await perms.can_access_memory(
                    user_id=w.member,
                    memory_user_id=author,
                    workspace_id=w.ws,
                    context_id=context_id,
                    access=access,
                    memory_id=w.mem[key],
                )
                assert allowed is reach, (name, key, access, "memory")
        # list
        listed = {c.id for c in await perms.get_accessible_contexts(w.member, w.ws)}
        assert listed == {w.ctx[k] for k, v in expected.items() if v}, name
        # cross-context memory filter (no context named)
        clause = await reachable_memory_filter(w.session, w.member, key_workspace_id=w.ws)
        seen = set(
            (
                await w.session.execute(
                    select(Memory.context_id).where(
                        clause, Memory.user_id == w.member, Memory.workspace_id == w.ws
                    )
                )
            ).scalars()
        )
        own_contexts = {w.ctx["member_private"], w.ctx["shared"]}
        assert seen == {
            c for c in own_contexts if c != w.ctx["member_private"] or expected["member_private"]
        }
    finally:
        _clear()


# ---------------------------------------------------------------- MCP tools


async def _tool(
    w: World, tool: str, args: dict[str, Any], delegated: bool, mode: str | None
) -> dict:
    from mcp_server.tools import execute_tool_call

    token = _mcp_key_workspace_scope.set(w.ws)
    _apply_principal(w, delegated, mode)
    try:
        result = await execute_tool_call(tool, args, w.member, w.ws)
    finally:
        _mcp_key_workspace_scope.reset(token)
        _clear()
    return json.loads(result[0].text)


def _ok(body: dict) -> bool:
    return body.get("status") == "success" or body.get("success") is True


@pytest.mark.parametrize(("name", "delegated", "mode"), PRINCIPALS, ids=PRINCIPAL_IDS)
async def test_mcp_read_tools(live, name, delegated, mode) -> None:
    w: World = live
    expected = _expected(name)

    listed = await _tool(w, "list_contexts", {}, delegated, mode)
    ids = {c["id"] for c in listed.get("contexts", [])}
    assert ids == {str(w.ctx[k]) for k, v in expected.items() if v}, (name, listed)

    for key, reach in expected.items():
        cid = str(w.ctx[key])
        for tool, args in (
            ("get_context_info", {"context_id": cid}),
            ("list", {"context_id": cid}),
            ("changes_since", {"context_id": cid, "since": "2000-01-01T00:00:00Z"}),
            ("reference", {"context_id": cid, "memory_id": str(w.mem[key])}),
        ):
            body = await _tool(w, tool, args, delegated, mode)
            assert _ok(body) is reach, (name, key, tool, body)
            if not reach:
                assert "owner private" not in json.dumps(body)
                assert "member private" not in json.dumps(body)


@pytest.mark.parametrize(("name", "delegated", "mode"), PRINCIPALS, ids=PRINCIPAL_IDS)
async def test_mcp_write_tools(live, name, delegated, mode) -> None:
    w: World = live
    expected = _expected(name)
    for key in ("member_private", "shared"):
        reach = expected[key]
        cid = str(w.ctx[key])
        first, second = w.mem[key], w.mem[f"{key}_2"]
        upd = await _tool(
            w,
            "update_memory",
            {"context_id": cid, "memory_id": str(first), "importance": 0.3},
            delegated,
            mode,
        )
        assert _ok(upd) is reach, (name, key, upd)
        rem = await _tool(
            w,
            "remember",
            {"context_id": cid, "summary": f"{name} wrote here", "content": "x", "type": "note"},
            delegated,
            mode,
        )
        assert _ok(rem) is reach, (name, key, rem)
        fgt = await _tool(
            w, "forget", {"context_id": cid, "memory_id": str(second)}, delegated, mode
        )
        assert (fgt.get("deleted_count") == 1) is reach, (name, key, fgt)
        w.session.expunge_all()
        row = (await w.session.execute(select(Memory).where(Memory.id == second))).scalar_one()
        assert (row.deleted_at is not None) is reach, (name, key)
        if reach:
            # Restore for the next principal.
            row.deleted_at = None
            await w.session.commit()
    # Nobody writes into the owner's private context.
    body = await _tool(
        w,
        "update_memory",
        {
            "context_id": str(w.ctx["owner_private"]),
            "memory_id": str(w.mem["owner_private"]),
            "importance": 0.1,
        },
        delegated,
        mode,
    )
    assert not _ok(body), (name, body)
    w.session.expunge_all()
    count = await w.session.scalar(
        select(func.count()).select_from(Memory).where(Memory.context_id == w.ctx["owner_private"])
    )
    assert count == 1


async def test_a_delegated_key_creates_no_context_and_makes_none_private(live) -> None:
    from services.context_service import ContextService
    from utils.exceptions import AuthorizationError

    w: World = live
    set_credential_delegated(True)
    try:
        with pytest.raises(AuthorizationError):
            await ContextService(w.session).create_context(
                workspace_id=w.ws,
                name=f"dk-new-{uuid4().hex[:6]}",
                created_by=w.owner,
                is_private=True,
            )
        with pytest.raises(AuthorizationError):
            await ContextService(w.session).update_context(
                w.owner, w.ctx["shared"], is_private=True
            )
    finally:
        set_credential_delegated(False)
    w.session.expunge_all()
    shared = await w.session.get(Context, w.ctx["shared"])
    assert shared is not None and shared.is_private is False


# ------------------------------------------- a holder with an owner/admin role


async def test_a_delegated_key_held_by_an_owner_edits_but_does_not_own(live) -> None:
    """A delegated key whose holder is (or becomes) workspace owner/admin
    reaches every shared context like its holder but acts as an editor there:
    it deletes, merges away and reconfigures no context."""
    from mcp_server.tools import execute_tool_call
    from services.capacity_lock import CapacityPolicy
    from services.permission_service import PermissionService
    from utils.exceptions import AuthorizationError

    w: World = live
    perms = PermissionService(w.session)
    shared = w.ctx["shared"]
    kw = {"capacity": CapacityPolicy.ALLOWED, "key_workspace_id": w.ws}

    # The holder's own credential owns every context of the workspace.
    _, role = await perms.check_context_access(w.owner, shared, required_role="owner", **kw)
    assert role == "owner"

    set_credential_delegated(True)
    try:
        await perms.resolve_context_for_workspace_read(w.owner, shared, **kw)
        await perms.check_context_write(w.owner, shared, **kw)
        with pytest.raises(AuthorizationError):
            await perms.check_context_owner(w.owner, shared, **kw)
    finally:
        set_credential_delegated(False)

    token = _mcp_key_workspace_scope.set(w.ws)
    set_credential_delegated(True)
    try:
        result = await execute_tool_call(
            "delete_context", {"context_id": str(shared)}, w.owner, w.ws
        )
    finally:
        _mcp_key_workspace_scope.reset(token)
        _clear()
    assert not _ok(json.loads(result[0].text)), result[0].text
    w.session.expunge_all()
    still = await w.session.get(Context, shared)
    assert still is not None and still.deleted_at is None


async def test_a_delegated_key_registers_no_recipient_pubkey(live) -> None:
    """A recipient key registered with a delegated key would be bound to the
    holder while its private half sits with the key's issuer."""
    from mcp_server.tools import execute_tool_call
    from models.secrets import RecipientPubkey
    from services.secret_store_service import SecretStoreService
    from utils.exceptions import AuthorizationError

    w: World = live
    pubkey = "age1" + "q" * 58
    set_credential_delegated(True)
    try:
        with pytest.raises(AuthorizationError):
            await SecretStoreService(w.session).register_pubkey(
                workspace_id=w.ws, actor_user_id=w.member, pubkey=pubkey
            )
    finally:
        set_credential_delegated(False)
    await w.session.rollback()

    token = _mcp_key_workspace_scope.set(w.ws)
    set_credential_delegated(True)
    try:
        result = await execute_tool_call(
            "secret_register_pubkey", {"pubkey": pubkey}, w.member, w.ws
        )
    finally:
        _mcp_key_workspace_scope.reset(token)
        _clear()
    body = json.loads(result[0].text)
    assert not _ok(body), body
    w.session.expunge_all()
    count = await w.session.scalar(
        select(func.count())
        .select_from(RecipientPubkey)
        .where(RecipientPubkey.workspace_id == w.ws)
    )
    assert count == 0


# ------------------------------------- a holder who owns a context as a member


async def _make_context_owner(w: World, holder: str) -> None:
    """The holder becomes an owner of the shared context by context
    membership: a new owner row for the workspace owner, the member's editor
    row raised to owner. The context gets its search config row (the MCP
    search-config tool answers not found without one)."""
    from models.config import ContextSearchConfig

    if not await w.session.scalar(
        select(func.count())
        .select_from(ContextSearchConfig)
        .where(ContextSearchConfig.context_id == w.ctx["shared"])
    ):
        w.session.add(ContextSearchConfig(context_id=w.ctx["shared"]))
    if holder == w.owner:
        w.session.add(ContextMember(context_id=w.ctx["shared"], user_id=w.owner, role="owner"))
    else:
        row = await w.session.scalar(
            select(ContextMember).where(
                ContextMember.context_id == w.ctx["shared"], ContextMember.user_id == w.member
            )
        )
        assert row is not None
        row.role = "owner"
    await w.session.commit()


async def _undo_context_owner(w: World, holder: str) -> None:
    await w.session.rollback()
    if holder == w.owner:
        await w.session.execute(
            delete(ContextMember).where(
                ContextMember.context_id == w.ctx["shared"], ContextMember.user_id == w.owner
            )
        )
    else:
        row = await w.session.scalar(
            select(ContextMember).where(
                ContextMember.context_id == w.ctx["shared"], ContextMember.user_id == w.member
            )
        )
        assert row is not None
        row.role = "editor"
    await w.session.commit()


async def _holder_tool(w: World, holder: str, tool: str, args: dict[str, Any], delegated: bool):
    from mcp_server.tools import execute_tool_call

    token = _mcp_key_workspace_scope.set(w.ws)
    set_credential_delegated(delegated)
    try:
        result = await execute_tool_call(tool, args, holder, w.ws)
    finally:
        _mcp_key_workspace_scope.reset(token)
        _clear()
    return json.loads(result[0].text)


@pytest.mark.parametrize("holder_kind", ["workspace_owner", "member"])
async def test_a_delegated_key_never_owns_a_context_its_holder_owns_as_a_member(
    live, holder_kind
) -> None:
    """A context membership with the owner role gives a delegated key editor
    rights, whatever the holder's workspace role: memories are read and
    written, owner-only changes are refused on REST and MCP. The holder's own
    key keeps owning the context."""
    from api.routes.context_search_config import update_context_search_config
    from models.schemas import ContextSearchConfigUpdate
    from services.capacity_lock import CapacityPolicy
    from services.permission_service import PermissionService
    from utils.exceptions import AuthorizationError

    w: World = live
    holder = w.owner if holder_kind == "workspace_owner" else w.member
    shared = w.ctx["shared"]
    cid = str(shared)
    perms = PermissionService(w.session)
    kw = {"capacity": CapacityPolicy.ALLOWED, "key_workspace_id": w.ws}
    await _make_context_owner(w, holder)
    try:
        # The holder's own key owns the context.
        _, role = await perms.check_context_access(holder, shared, required_role="owner", **kw)
        assert role == "owner"

        # A delegated key: editor, owner checks refused with the delegated reason.
        set_credential_delegated(True)
        try:
            _, role = await perms.check_context_access(holder, shared, **kw)
            assert role == "editor"
            await perms.check_context_write(holder, shared, **kw)
            with pytest.raises(AuthorizationError) as refused:
                await perms.check_context_owner(holder, shared, **kw)
            assert refused.value.reason == "delegated_credential"
            assert await perms.can_manage_context(holder, shared) is False
            # REST: an owner-only search setting (session or API key route).
            with pytest.raises(AuthorizationError):
                await update_context_search_config(
                    context_id=shared,
                    update_data=ContextSearchConfigUpdate(
                        semantic_weight=0.6,
                        bm25_weight=0.4,
                        fetch_factor=3,
                        use_rerank=False,
                        reranker_provider="voyage",
                        reranker_model="rerank-2",
                        user_fact_mark="off",
                    ),
                    user={"user_id": holder, "api_key_workspace_id": w.ws},
                    db=w.session,
                )
        finally:
            set_credential_delegated(False)
        await w.session.rollback()

        # MCP: owner-only tools refused, nothing changed.
        for tool, args in (
            ("delete_context", {"context_id": cid}),
            ("update_context", {"context_id": cid, "summary": "taken over"}),
            ("update_context", {"context_id": cid, "is_locked": True}),
            ("update_search_config", {"context_id": cid, "user_fact_mark": "off"}),
        ):
            body = await _holder_tool(w, holder, tool, args, delegated=True)
            assert not _ok(body), (holder_kind, tool, args, body)
            assert "permission_denied" in json.dumps(body), (holder_kind, tool, args, body)
        w.session.expunge_all()
        ctx = await w.session.get(Context, shared)
        assert ctx is not None and ctx.deleted_at is None
        assert ctx.summary != "taken over" and not ctx.is_locked

        # MCP: memories are still read and written.
        body = await _holder_tool(
            w,
            holder,
            "remember",
            {"context_id": cid, "summary": "delegated note", "content": "x", "type": "note"},
            delegated=True,
        )
        assert _ok(body), body
        body = await _holder_tool(w, holder, "list", {"context_id": cid}, delegated=True)
        assert _ok(body), body
        body = await _holder_tool(
            w,
            holder,
            "update_memory",
            {"context_id": cid, "memory_id": str(w.mem["shared"]), "importance": 0.4},
            delegated=True,
        )
        assert _ok(body), body

        # The holder's own key still changes an owner-only field.
        body = await _holder_tool(
            w, holder, "update_context", {"context_id": cid, "summary": "own"}, delegated=False
        )
        assert _ok(body), body
        w.session.expunge_all()
        ctx = await w.session.get(Context, shared)
        assert ctx is not None and ctx.summary == "own"
    finally:
        set_credential_delegated(False)
        await _undo_context_owner(w, holder)


async def test_a_delegated_key_of_a_viewer_member_stays_a_viewer(live) -> None:
    """The cap never raises a role: a context viewer stays a viewer."""
    from services.capacity_lock import CapacityPolicy
    from services.permission_service import PermissionService
    from utils.exceptions import AuthorizationError

    w: World = live
    shared = w.ctx["shared"]
    kw = {"capacity": CapacityPolicy.ALLOWED, "key_workspace_id": w.ws}
    row = await w.session.scalar(
        select(ContextMember).where(
            ContextMember.context_id == shared, ContextMember.user_id == w.member
        )
    )
    assert row is not None
    row.role = "viewer"
    await w.session.commit()
    perms = PermissionService(w.session)
    set_credential_delegated(True)
    try:
        _, role = await perms.check_context_access(w.member, shared, **kw)
        assert role == "viewer"
        with pytest.raises(AuthorizationError):
            await perms.check_context_write(w.member, shared, **kw)
    finally:
        set_credential_delegated(False)
        await w.session.rollback()
        row = await w.session.scalar(
            select(ContextMember).where(
                ContextMember.context_id == shared, ContextMember.user_id == w.member
            )
        )
        assert row is not None
        row.role = "editor"
        await w.session.commit()
