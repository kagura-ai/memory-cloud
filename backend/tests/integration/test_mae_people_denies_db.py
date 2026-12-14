"""Refused operations and exports by people, against Postgres (#3165, PR 1b).

At ``MEMORY_ACCESS_EVENTS_PEOPLE=denies`` (patched through ``people_level``)
the real services write, for session, OAuth and plain-key principals:

- exactly one deny row per refused request, at the operation's raise or
  silent-return site, the same for a missing target and a refused one
  (uniformity pairs per operation), attributed to the caller's scope (the
  key's workspace, the MCP-bound workspace, else the current workspace) and
  holding only what the caller named;
- one row per completed context export, and a deny row for a refused one;
- nothing for successful reads, for a recall's related-memory filter, for
  principals that are not people, or at ``off``.

Agents get the same deny rows (written at every level), and a memory deny no
longer stores the memory's own context. Run on a private database only
(``REQUIRE_TEST_DATABASE=1 TEST_DATABASE_URL=...``).
"""

from __future__ import annotations

import json
from collections.abc import AsyncIterator, Iterator
from contextlib import ExitStack, asynccontextmanager
from dataclasses import dataclass
from typing import Any
from unittest.mock import AsyncMock, patch
from uuid import UUID, uuid4

import pytest
import pytest_asyncio
from sqlalchemy import delete, event, select, text
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from auth.agent_scope import AgentScope, set_agent_scope
from auth.history_principal import set_history_principal
from auth.workspace_roles import ContextRole, WorkspaceRole
from mcp_server.tools._capacity_gate import invalidate_capacity_candidate_cache
from models.agent import Agent
from models.auth import AuditLog, Context, ContextMember, User, Workspace, WorkspaceMember
from models.memory import Memory
from models.memory_access_event import MemoryAccessEvent
from models.schemas import (
    ExploreRequest,
    ForgetRequest,
    PatchMemoryRequest,
    UpdateMemoryRequest,
)
from services.memory_access_event_writer import reset_request_deny_claim
from utils.datetime import utcnow
from utils.exceptions import MemoryGoneError, NotFoundException

pytestmark = pytest.mark.asyncio(loop_scope="session")

WRITER = "services.memory_access_event_writer"
MARK_TEXT = "zz-marker-body-7f3a"
MARK_SECRET = "kagura_SECRETlooking0123456789abcdef"
MARK_ADDRESS = "marker.person@example.test"
MARK_NAME = "Marker Q Person"


@dataclass
class World:
    factory: async_sessionmaker
    owner: str
    member: str
    local: str
    ws: UUID
    ws2: UUID
    ctx_a: UUID
    ctx_p: UUID
    ctx_w2: UUID
    m_shared: UUID
    m_private: UUID
    m_other_ws: UUID
    m_guardrail: UUID
    m_tombstone: UUID
    agent: UUID


def _memory(ws: UUID, ctx: UUID, author: str, **extra: Any) -> Memory:
    fields: dict[str, Any] = {
        "id": uuid4(),
        "workspace_id": ws,
        "context_id": ctx,
        "user_id": author,
        "summary": f"Runbook note {MARK_TEXT}",
        "content": f"body {MARK_TEXT} {MARK_SECRET} {MARK_ADDRESS}",
        "type": "note",
        "scope": "persistent",
        "client": "test",
        "importance": 0.5,
        "embedding_status": "success",
        "tags": [],
        "source_type": "manual",
    }
    fields.update(extra)
    return Memory(**fields)


@pytest_asyncio.fixture(loop_scope="session")
async def world(async_engine) -> AsyncIterator[World]:
    """W: owner O, member M (reaches shared A), and a ``local:`` admin-style
    account L (member, reaches A). O's private context P. W2: owned by O, M a
    member, context C2. An agent of O's bound to A (read)."""
    from services.agent_binding_service import AgentBindingService

    factory = async_sessionmaker(async_engine, class_=AsyncSession, expire_on_commit=False)
    invalidate_capacity_candidate_cache()
    tag = uuid4().hex[:8]
    owner, member = f"mae-d-owner-{tag}", f"mae-d-member-{tag}"
    local = f"local:{MARK_NAME.replace(' ', '.').lower()}-{tag}"
    users = [owner, member, local]
    async with factory() as s:
        s.add(User(email=f"{owner}@example.test", user_id=owner, name=owner, role="user"))
        s.add(
            User(
                email=MARK_ADDRESS.replace("@", f"+{tag}@"),
                user_id=member,
                name=MARK_NAME,
                role="user",
            )
        )
        s.add(User(email=f"{local}@local", user_id=local, name=local, role="user"))
        await s.flush()
        ws = Workspace(
            id=uuid4(),
            name=f"mae-d-{tag}",
            plan_name="pro",
            owner_user_id=owner,
            daily_api_limit=50000,
            weekly_api_limit=250000,
        )
        ws2 = Workspace(
            id=uuid4(),
            name=f"mae-d2-{tag}",
            plan_name="pro",
            owner_user_id=owner,
            daily_api_limit=50000,
            weekly_api_limit=250000,
        )
        s.add_all([ws, ws2])
        await s.flush()
        a = Context(
            id=uuid4(), workspace_id=ws.id, name=f"a-{tag}", created_by=owner, is_private=False
        )
        p = Context(
            id=uuid4(), workspace_id=ws.id, name=f"p-{tag}", created_by=owner, is_private=True
        )
        c2 = Context(
            id=uuid4(), workspace_id=ws2.id, name=f"c2-{tag}", created_by=owner, is_private=False
        )
        s.add_all([a, p, c2])
        await s.flush()
        s.add_all(
            [
                WorkspaceMember(workspace_id=ws.id, user_id=owner, role=WorkspaceRole.OWNER),
                WorkspaceMember(
                    workspace_id=ws.id,
                    user_id=member,
                    role=WorkspaceRole.MEMBER,
                    allowed_context_ids=[a.id],
                ),
                WorkspaceMember(
                    workspace_id=ws.id,
                    user_id=local,
                    role=WorkspaceRole.MEMBER,
                    allowed_context_ids=[a.id],
                ),
                WorkspaceMember(workspace_id=ws2.id, user_id=owner, role=WorkspaceRole.OWNER),
                WorkspaceMember(
                    workspace_id=ws2.id,
                    user_id=member,
                    role=WorkspaceRole.MEMBER,
                    allowed_context_ids=[c2.id],
                ),
            ]
        )
        # The member reads A as a context viewer: it may delete plain rows
        # there (workspace member role) but not guardrails (context editor).
        s.add(ContextMember(context_id=a.id, user_id=member, role=ContextRole.VIEWER))
        shared = _memory(ws.id, a.id, owner)
        private = _memory(ws.id, p.id, owner)
        other = _memory(ws2.id, c2.id, owner)
        guardrail = _memory(
            ws.id, a.id, owner, details={"tool_trigger": {"tool": "Bash", "pattern": "rm -rf"}}
        )
        tombstone = _memory(ws.id, a.id, member, deleted_at=utcnow())
        s.add_all([shared, private, other, guardrail, tombstone])
        agent = Agent(workspace_id=ws.id, name=f"mae-d-agent-{tag}", owner_user_id=owner)
        s.add(agent)
        await s.flush()
        await AgentBindingService(s).create_binding(
            agent=agent,
            context_id=a.id,
            created_by=owner,
            can_read=True,
            write_policy="direct",
            is_default=True,
        )
        for uid in users:
            await s.execute(
                text("UPDATE users SET current_workspace_id = :ws WHERE user_id = :u"),
                {"ws": ws.id, "u": uid},
            )
        await s.commit()
    world = World(
        factory=factory,
        owner=owner,
        member=member,
        local=local,
        ws=ws.id,
        ws2=ws2.id,
        ctx_a=a.id,
        ctx_p=p.id,
        ctx_w2=c2.id,
        m_shared=shared.id,
        m_private=private.id,
        m_other_ws=other.id,
        m_guardrail=guardrail.id,
        m_tombstone=tombstone.id,
        agent=agent.id,
    )

    async def _db() -> AsyncIterator[AsyncSession]:
        async with factory() as session:
            yield session

    try:
        with (
            patch("db.base.get_db", new=_db),
            patch("mcp_server.tools._check_rate_limit", AsyncMock(return_value=(True, 0, 1000))),
        ):
            yield world
    finally:
        set_history_principal()
        set_agent_scope(None)
        async with factory() as s:
            await s.execute(text("ALTER TABLE memory_access_events DISABLE TRIGGER USER"))
            await s.execute(
                delete(MemoryAccessEvent).where(MemoryAccessEvent.workspace_id.in_([ws.id, ws2.id]))
            )
            await s.execute(text("ALTER TABLE memory_access_events ENABLE TRIGGER USER"))
            await s.commit()
            for stmt in (
                delete(AuditLog).where(AuditLog.user_id.in_(users)),
                delete(Memory).where(Memory.workspace_id.in_([ws.id, ws2.id])),
                text("DELETE FROM usage_stats WHERE user_id = ANY(:ids)").bindparams(ids=users),
                text(
                    "UPDATE users SET current_workspace_id = NULL WHERE user_id = ANY(:ids)"
                ).bindparams(ids=users),
                delete(Workspace).where(Workspace.id.in_([ws.id, ws2.id])),
                delete(User).where(User.user_id.in_(users)),
            ):
                await s.execute(stmt)
                await s.commit()
        invalidate_capacity_candidate_cache()


@pytest.fixture(autouse=True)
def _no_write_deadline() -> Iterator[None]:
    """These tests count rows; the 0.5 s write deadline is not their subject.

    On a stalled CI runner a write past the deadline is dropped by design
    (``memory_access_event_write_failed`` ``error_type=deadline``), which made
    a uniformity pair see one row instead of two. The deadline itself is
    covered in ``test_mae_people_writer_db.py`` and the writer's unit tests.
    """
    with patch(f"{WRITER}.MAE_WRITE_DEADLINE_S", 30.0):
        yield


@pytest.fixture(autouse=True)
def _fresh_request() -> Iterator[None]:
    set_history_principal()
    set_agent_scope(None)
    reset_request_deny_claim()
    yield
    set_history_principal()
    set_agent_scope(None)


@pytest_asyncio.fixture(loop_scope="session")
async def mark(world: World) -> int:
    """The id the rows of this test start after."""
    async with world.factory() as s:
        return int(
            (
                await s.execute(text("SELECT coalesce(max(id), 0) FROM memory_access_events"))
            ).scalar()
        )


def _level(stack: ExitStack, level: str = "denies") -> None:
    stack.enter_context(patch(f"{WRITER}.people_level", return_value=level))


async def _rows(w: World, after: int) -> list[MemoryAccessEvent]:
    async with w.factory() as s:
        return list(
            (
                await s.execute(
                    select(MemoryAccessEvent)
                    .where(
                        MemoryAccessEvent.id > after,
                        MemoryAccessEvent.workspace_id.in_([w.ws, w.ws2]),
                    )
                    .order_by(MemoryAccessEvent.id)
                )
            ).scalars()
        )


def _shape(row: MemoryAccessEvent) -> dict[str, Any]:
    """Every column but the id, the time and the requested id itself."""
    out = {
        c.name: getattr(row, c.name)
        for c in row.__table__.columns
        if c.name not in ("id", "occurred_at", "event_metadata")
    }
    out["metadata_keys"] = sorted((row.event_metadata or {}).keys())
    out["access"] = (row.event_metadata or {}).get("access")
    return out


@asynccontextmanager
async def _session(w: World) -> AsyncIterator[AsyncSession]:
    async with w.factory() as s:
        yield s


async def _refused(call) -> None:
    """Run one refused request: its own claim, the error swallowed."""
    reset_request_deny_claim()
    try:
        await call()
    except (NotFoundException, MemoryGoneError):
        # The refusal itself is expected; the caller checks the rows it wrote.
        return


def _as(kind: str, **kw: Any) -> None:
    set_history_principal(kind, **kw)  # type: ignore[arg-type]


# ---------------------------------------------------------------------------
# Uniformity pairs: a missing memory and a refused one write the same row.
# ---------------------------------------------------------------------------


def _ops(w: World):
    """(MAE operation, access, call(user, memory_id)) per §4.2.2 site."""
    from services.feedback_service import FeedbackService
    from services.memory_service import MemoryService

    def svc(s: AsyncSession) -> MemoryService:
        return MemoryService(s)

    async def reference(user: str, mid: UUID) -> None:
        async with _session(w) as s:
            await svc(s).reference(mid, user)

    async def reference_version(user: str, mid: UUID) -> None:
        async with _session(w) as s:
            await svc(s).reference(mid, user, version=1)

    async def list_revisions(user: str, mid: UUID) -> None:
        async with _session(w) as s:
            await svc(s).list_revisions(mid, user)

    async def update(user: str, mid: UUID) -> None:
        async with _session(w) as s:
            await svc(s).update_memory(UpdateMemoryRequest(memory_id=mid, importance=0.9), user)

    async def patch_(user: str, mid: UUID) -> None:
        async with _session(w) as s:
            await svc(s).patch_memory(mid, PatchMemoryRequest(importance=0.9), user)

    async def forget(user: str, mid: UUID) -> None:
        async with _session(w) as s:
            res = await svc(s).forget(ForgetRequest(memory_id=mid), user)
            assert res.deleted_count == 0

    async def explore(user: str, mid: UUID) -> None:
        async with _session(w) as s:
            await svc(s).explore(ExploreRequest(memory_id=mid), user)

    return [
        ("reference", "read", reference),
        ("reference", "read", reference_version),
        ("reference", "read", list_revisions),
        ("update", "write", update),
        ("update", "write", patch_),
        ("forget", "write", forget),
        ("explore", "read", explore),
    ], FeedbackService


@pytest.mark.parametrize("index", range(7))
@pytest.mark.parametrize(
    "principal",
    [
        ("session", {"session_ref": "s" * 32}),
        ("oauth", {"client_id": "client-mae-d"}),
        ("api_key", {"credential_id": "akey_maed01", "key_prefix": "kagura_md"}),
    ],
)
async def test_person_missing_and_refused_write_the_same_row(
    world: World, mark: int, index: int, principal
) -> None:
    ops, _ = _ops(world)
    operation, access, call = ops[index]
    kind, kw = principal
    _as(kind, **kw)
    missing = uuid4()
    with ExitStack() as stack:
        _level(stack)
        await _refused(lambda: call(world.member, missing))
        await _refused(lambda: call(world.member, world.m_private))
    rows = await _rows(world, mark)
    assert len(rows) == 2, [(r.operation, r.event_metadata) for r in rows]
    a, b = rows
    assert _shape(a) == _shape(b)
    assert a.event_metadata == {"requested_memory_id": str(missing), "access": access}
    assert b.event_metadata == {"requested_memory_id": str(world.m_private), "access": access}
    assert a.operation == operation and a.outcome == "denied"
    assert a.policy_decision == "rbac_denied"
    assert a.principal_type == kind
    assert a.workspace_id == world.ws  # the caller's current workspace
    assert a.context_id is None and a.memory_id is None and a.context_private is None
    assert a.agent_id is None and a.user_id == world.member
    assert a.auth_session_ref == (kw.get("session_ref") if kind == "session" else None)
    assert a.credential_id == (kw.get("credential_id") if kind == "api_key" else None)
    assert a.api_key_prefix == (kw.get("key_prefix") if kind == "api_key" else None)
    assert (a.client_id is not None) is (kind == "oauth")


async def test_forget_guardrail_refusal_writes_the_same_row(world: World, mark: int) -> None:
    from services.memory_service import MemoryService

    _as("session", session_ref="g" * 32)
    with ExitStack() as stack:
        _level(stack)
        for mid in (uuid4(), world.m_guardrail):
            reset_request_deny_claim()
            async with _session(world) as s:
                res = await MemoryService(s).forget(ForgetRequest(memory_id=mid), world.member)
            assert res.deleted_count == 0
    a, b = await _rows(world, mark)
    assert _shape(a) == _shape(b)
    assert b.event_metadata == {"requested_memory_id": str(world.m_guardrail), "access": "write"}


async def test_feedback_on_a_missing_memory(world: World, mark: int) -> None:
    from services.feedback_service import FeedbackService

    _as("api_key", credential_id="akey_fb")
    missing = uuid4()
    with ExitStack() as stack:
        _level(stack)
        for mid, ctx in ((missing, world.ctx_a), (world.m_private, world.ctx_a)):
            reset_request_deny_claim()
            async with _session(world) as s:
                with pytest.raises(NotFoundException):
                    await FeedbackService(s).record_feedback(ctx, mid, True, world.member)
    a, b = await _rows(world, mark)
    assert _shape(a) == _shape(b)
    assert a.operation == "feedback"
    assert a.event_metadata == {"requested_memory_id": str(missing), "access": "write"}


async def test_forget_bulk_two_refused_groups_one_row(world: World, mark: int) -> None:
    from services.memory_service import MemoryService

    _as("session", session_ref="k" * 32)
    async with world.factory() as s:
        # A second guardrail group the member may not delete (another type).
        s.add(
            _memory(
                world.ws,
                world.ctx_a,
                world.owner,
                type="decision",
                details={"tool_trigger": {"tool": "Bash", "pattern": "dd if="}},
            )
        )
        await s.commit()
    with ExitStack() as stack:
        _level(stack)
        async with _session(world) as s:
            count, _, _ = await MemoryService(s).forget_bulk(
                world.member, context_id=world.ctx_a, dry_run=True
            )
    rows = await _rows(world, mark)
    assert count >= 1  # the plain rows stay deletable
    assert len(rows) == 1
    assert rows[0].operation == "forget"
    assert rows[0].event_metadata == {"requested_context_id": str(world.ctx_a), "access": "write"}


async def test_patch_on_an_authorized_tombstone_writes_no_deny(world: World, mark: int) -> None:
    from services.memory_service import MemoryService

    _as("session", session_ref="t" * 32)
    with ExitStack() as stack:
        _level(stack)
        async with _session(world) as s:
            with pytest.raises(MemoryGoneError):
                await MemoryService(s).patch_memory(
                    world.m_tombstone, PatchMemoryRequest(importance=0.2), world.member
                )
    assert await _rows(world, mark) == []


# ---------------------------------------------------------------------------
# Context level, attribution and the MCP face
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "scope,expected",
    [("none", "ws"), ("key", "ws2"), ("bound", "ws2")],
)
async def test_refused_context_read_attribution(world: World, mark: int, scope, expected) -> None:
    from services.capacity_lock import CapacityPolicy
    from services.permission_service import PermissionService

    if scope == "key":
        _as(
            "api_key",
            credential_id="akey_scoped",
            key_prefix="kagura_sc",
            scope_workspace_id=world.ws2,
        )
    elif scope == "bound":
        # An MCP connection bound by URL to W2 (the transport sets the scope).
        _as("oauth", client_id="client-bound", scope_workspace_id=world.ws2)
    else:
        _as("session", session_ref="c" * 32)
    with ExitStack() as stack:
        _level(stack)
        for ctx in (uuid4(), world.ctx_p):
            reset_request_deny_claim()
            async with _session(world) as s:
                with pytest.raises(NotFoundException):
                    await PermissionService(s).resolve_context_for_workspace_read(
                        world.member,
                        ctx,
                        capacity=CapacityPolicy.ALLOWED,
                        operation="recall",
                    )
    a, b = await _rows(world, mark)
    assert _shape(a) == _shape(b)
    assert a.workspace_id == (world.ws if expected == "ws" else world.ws2)
    assert a.context_id is None
    assert b.event_metadata == {"requested_context_id": str(world.ctx_p), "access": "read"}


async def test_check_context_access_deny_branches(world: World, mark: int) -> None:
    from services.capacity_lock import CapacityPolicy
    from services.permission_service import PermissionService

    _as("session", session_ref="r" * 32)
    with ExitStack() as stack:
        _level(stack)
        for ctx in (uuid4(), world.ctx_p):
            reset_request_deny_claim()
            async with _session(world) as s:
                with pytest.raises(NotFoundException):
                    await PermissionService(s).check_context_access(
                        world.member, ctx, capacity=CapacityPolicy.BLOCKED, operation="feedback"
                    )
    a, b = await _rows(world, mark)
    assert _shape(a) == _shape(b)
    assert a.operation == "feedback"


async def test_mcp_reference_miss_and_refused_context(world: World, mark: int) -> None:
    from mcp_server.tools import execute_tool_call

    _as("session", session_ref="m" * 32)
    missing = uuid4()
    with ExitStack() as stack:
        _level(stack)
        for args in (
            {"memory_id": str(missing), "context_id": str(world.ctx_a)},
            {"memory_id": str(world.m_private), "context_id": str(world.ctx_p)},
        ):
            reset_request_deny_claim()
            result = await execute_tool_call("reference", args, world.member, world.ws)
            assert json.loads(result[0].text)["status"] == "error"
    a, b = await _rows(world, mark)
    assert a.operation == b.operation == "reference"
    assert a.event_metadata == {"requested_memory_id": str(missing), "access": "read"}
    # The private context is refused by the MCP context pre-gate.
    assert b.event_metadata == {"requested_context_id": str(world.ctx_p), "access": "read"}
    assert a.surface == b.surface


async def test_mcp_writes_refused_at_the_context_pre_gate(world: World, mark: int) -> None:
    """remember / update_memory / forget on a context the caller cannot reach:
    one row each, written by the MCP pre-gate. No reset between the calls:
    each tool call starts its own claim."""
    from mcp_server.tools import execute_tool_call

    _as("oauth", client_id="client-write")
    ctx = str(world.ctx_p)
    calls = [
        (
            "remember",
            {"context_id": ctx, "summary": "a refused note", "content": "c", "type": "note"},
        ),
        (
            "update_memory",
            {"context_id": ctx, "memory_id": str(world.m_private), "summary": "a refused edit"},
        ),
        ("forget", {"context_id": ctx, "memory_id": str(world.m_private)}),
    ]
    reset_request_deny_claim()
    with ExitStack() as stack:
        _level(stack)
        for tool, args in calls:
            result = await execute_tool_call(tool, args, world.member, world.ws)
            assert json.loads(result[0].text)["error"] == "context_not_found", tool
    rows = await _rows(world, mark)
    assert [r.operation for r in rows] == ["remember", "update", "forget"]
    for row in rows:
        assert row.outcome == "denied"
        assert row.event_metadata == {"requested_context_id": ctx, "access": "write"}
        assert row.principal_type == "oauth"


async def test_mcp_forget_of_many_stale_ids_writes_one_row(world: World, mark: int) -> None:
    """Each id's forget runs under the handler's timeout (a child task): the
    request still writes one row, for the first refused id."""
    from mcp_server.tools import execute_tool_call

    _as("session", session_ref="g" * 32)
    ids = [str(uuid4()) for _ in range(5)]
    with ExitStack() as stack:
        _level(stack)
        await execute_tool_call(
            "forget", {"context_id": str(world.ctx_a), "memory_ids": ids}, world.member, world.ws
        )
    rows = await _rows(world, mark)
    assert len(rows) == 1
    assert rows[0].operation == "forget"
    assert rows[0].event_metadata == {"requested_memory_id": ids[0], "access": "write"}


async def test_related_memory_filter_writes_no_person_deny(world: World, mark: int) -> None:
    from services.permission_service import PermissionService

    _as("session", session_ref="f" * 32)
    with ExitStack() as stack:
        _level(stack)
        async with _session(world) as s:
            ok = await PermissionService(s).can_access_memory(
                user_id=world.member,
                memory_user_id=world.owner,
                workspace_id=world.ws,
                context_id=world.ctx_p,
                operation="recall",
                memory_id=world.m_private,
            )
    assert ok is False
    assert await _rows(world, mark) == []


@pytest.mark.parametrize(
    "kind", ["unknown", "system", "operator", "resource_token", "management_grant"]
)
async def test_non_person_principals_write_nothing(world: World, mark: int, kind: str) -> None:
    from services.memory_service import MemoryService

    _as(kind, credential_id="cred-x")
    with ExitStack() as stack:
        _level(stack)
        async with _session(world) as s:
            with pytest.raises(NotFoundException):
                await MemoryService(s).reference(uuid4(), world.member)
    assert await _rows(world, mark) == []


async def test_successful_reads_write_nothing_at_denies(world: World, mark: int) -> None:
    from services.memory_service import MemoryService

    _as("session", session_ref="o" * 32)
    with ExitStack() as stack:
        _level(stack)
        async with _session(world) as s:
            await MemoryService(s).reference(world.m_shared, world.member, record_access=False)
    assert await _rows(world, mark) == []


async def test_off_writes_nothing_and_touches_no_table(
    world: World, mark: int, async_engine
) -> None:
    from api.routes.contexts import export_context
    from services.context_service import ContextService
    from services.memory_service import MemoryService

    statements: list[str] = []

    def _listen(conn, cursor, statement, *args):  # noqa: ANN001
        if "memory_access_events" in statement:
            statements.append(statement)

    recorder = AsyncMock()
    event.listen(async_engine.sync_engine, "before_cursor_execute", _listen)
    try:
        with patch(f"{WRITER}.record_memory_access_event", new=recorder):
            for kind, kw in (
                ("session", {"session_ref": "x" * 32}),
                ("oauth", {"client_id": "client-off"}),
                ("api_key", {"credential_id": "akey_off"}),
            ):
                _as(kind, **kw)
                await _refused(lambda: _ref(world, uuid4()))
                await _refused(lambda: _ref(world, world.m_private))
                async with _session(world) as s:
                    await MemoryService(s).reference(
                        world.m_shared, world.member, record_access=False
                    )
                async with _session(world) as s:
                    await export_context(
                        context_id=world.ctx_a,
                        user={"user_id": world.member},
                        service=ContextService(s),
                    )
    finally:
        event.remove(async_engine.sync_engine, "before_cursor_execute", _listen)
    recorder.assert_not_awaited()
    assert statements == []
    assert await _rows(world, mark) == []


async def _ref(w: World, mid: UUID) -> None:
    from services.memory_service import MemoryService

    async with _session(w) as s:
        await MemoryService(s).reference(mid, w.member)


# ---------------------------------------------------------------------------
# Export
# ---------------------------------------------------------------------------


async def test_person_export_at_denies(world: World, mark: int) -> None:
    from api.routes.contexts import export_context
    from services.context_service import ContextService

    _as("api_key", credential_id="akey_exp", key_prefix="kagura_ex")
    with ExitStack() as stack:
        _level(stack)
        async with _session(world) as s:
            export = await export_context(
                context_id=world.ctx_a, user={"user_id": world.member}, service=ContextService(s)
            )
        reset_request_deny_claim()
        async with _session(world) as s:
            with pytest.raises(NotFoundException):
                await export_context(
                    context_id=world.ctx_p,
                    user={"user_id": world.member},
                    service=ContextService(s),
                )
    ok, refused = await _rows(world, mark)
    assert (ok.operation, ok.outcome) == ("export", "success")
    assert ok.context_id == world.ctx_a and ok.workspace_id == world.ws
    assert ok.result_count == export.memory_count
    assert ok.context_private is False and ok.credential_id == "akey_exp"
    assert (refused.operation, refused.outcome) == ("export", "denied")
    assert refused.event_metadata == {"requested_context_id": str(world.ctx_p), "access": "read"}


async def test_agent_export_is_written_at_off(world: World, mark: int) -> None:
    from api.routes.contexts import export_context
    from services.context_service import ContextService

    _as("api_key", credential_id="akey_agentx", key_prefix="kagura_ag")
    set_agent_scope(
        AgentScope(agent_id=world.agent, enforcement_mode="enforce", workspace_id=world.ws)
    )
    async with _session(world) as s:
        await export_context(
            context_id=world.ctx_a, user={"user_id": world.owner}, service=ContextService(s)
        )
    (row,) = await _rows(world, mark)
    assert (row.operation, row.outcome, row.agent_id) == ("export", "success", world.agent)
    assert row.credential_id == "akey_agentx"


# ---------------------------------------------------------------------------
# Agents: the same deny rows, and the leak fix
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("index", range(7))
async def test_agent_missing_and_refused_write_the_same_row(
    world: World, mark: int, index: int
) -> None:
    ops, _ = _ops(world)
    operation, access, call = ops[index]
    _as("api_key", credential_id="akey_agent", key_prefix="kagura_ag")
    set_agent_scope(
        AgentScope(agent_id=world.agent, enforcement_mode="enforce", workspace_id=world.ws)
    )
    missing = uuid4()
    await _refused(lambda: call(world.member, missing))
    await _refused(lambda: call(world.member, world.m_private))
    a, b = await _rows(world, mark)
    assert _shape(a) == _shape(b)
    assert a.agent_id == world.agent and a.workspace_id == world.ws
    assert a.event_metadata == {"requested_memory_id": str(missing), "access": access}
    assert b.event_metadata == {"requested_memory_id": str(world.m_private), "access": access}
    assert a.operation == operation


async def test_agent_memory_deny_never_stores_the_memory_context(world: World, mark: int) -> None:
    from services.memory_service import MemoryService

    _as("api_key", credential_id="akey_agent2")
    set_agent_scope(
        AgentScope(agent_id=world.agent, enforcement_mode="enforce", workspace_id=world.ws)
    )
    # Another workspace's memory (key_workspace_mismatch), then a private one.
    for mid in (world.m_other_ws, world.m_private):
        reset_request_deny_claim()
        async with _session(world) as s:
            with pytest.raises(NotFoundException):
                await MemoryService(s).reference(mid, world.member, key_workspace_id=world.ws)
    rows = await _rows(world, mark)
    assert [r.event_metadata for r in rows] == [
        {"requested_memory_id": str(world.m_other_ws), "access": "read"},
        {"requested_memory_id": str(world.m_private), "access": "read"},
    ]
    serialized = repr([_shape(r) for r in rows])
    assert str(world.ctx_w2) not in serialized and str(world.ws2) not in serialized
    assert str(world.ctx_p) not in serialized


# ---------------------------------------------------------------------------
# Privacy: nothing copied from the account, the memory or a secret
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "principal",
    [
        ("session", {"session_ref": "p" * 32}),
        ("oauth", {"client_id": "client-privacy"}),
        ("api_key", {"credential_id": "akey_priv", "key_prefix": "kagura_pv"}),
    ],
)
@pytest.mark.parametrize("who", ["member", "local"])
async def test_no_marker_in_any_row(world: World, mark: int, principal, who: str) -> None:
    from api.routes.contexts import export_context
    from mcp_server.tools import execute_tool_call
    from services.context_service import ContextService

    user = world.member if who == "member" else world.local
    kind, kw = principal
    _as(kind, **kw)
    cookie = "kagura_session=" + MARK_SECRET
    with ExitStack() as stack:
        _level(stack)
        async with _session(world) as s:
            await export_context(
                context_id=world.ctx_a, user={"user_id": user}, service=ContextService(s)
            )
        reset_request_deny_claim()
        await execute_tool_call(
            "recall",
            {"context_id": str(world.ctx_p), "query": f"{MARK_TEXT} {MARK_ADDRESS} {MARK_SECRET}"},
            user,
            world.ws,
        )
        reset_request_deny_claim()
        await _refused(lambda: _ref_as(world, user, world.m_private))
    rows = await _rows(world, mark)
    assert {r.outcome for r in rows} == {"success", "denied"}
    serialized = repr([{c.name: getattr(r, c.name) for c in r.__table__.columns} for r in rows])
    for marker in (MARK_TEXT, MARK_SECRET, MARK_ADDRESS, MARK_NAME, cookie):
        assert marker not in serialized
    if who == "local":
        # The account id is stored as issued; nothing else of the account.
        assert all(r.user_id == world.local for r in rows)


async def _ref_as(w: World, user: str, mid: UUID) -> None:
    from services.memory_service import MemoryService

    async with _session(w) as s:
        await MemoryService(s).reference(mid, user)


# ---------------------------------------------------------------------------
# Review follow-ups (PR #3185): binding denies, slot refusals, MCP forget
# ---------------------------------------------------------------------------


def _agent_scope(w: World) -> None:
    set_agent_scope(AgentScope(agent_id=w.agent, enforcement_mode="enforce", workspace_id=w.ws))


@pytest.mark.parametrize("index", range(7))
async def test_agent_binding_deny_of_a_memory_writes_the_missing_row(
    world: World, mark: int, index: int
) -> None:
    """The owner reaches P by RBAC, the agent is not bound to it: the binding
    refuses an existing memory. Its row is the missing memory's row, so it
    never names P (a context id read from the database)."""
    ops, _ = _ops(world)
    operation, access, call = ops[index]
    _as("api_key", credential_id="akey_agentb", key_prefix="kagura_ab")
    _agent_scope(world)
    missing = uuid4()
    await _refused(lambda: call(world.owner, missing))
    await _refused(lambda: call(world.owner, world.m_private))
    rows = await _rows(world, mark)
    assert len(rows) == 2, [(r.policy_decision, r.event_metadata) for r in rows]
    a, b = rows
    assert _shape(a) == _shape(b)
    assert a.policy_decision == "rbac_denied" and a.operation == operation
    assert b.event_metadata == {"requested_memory_id": str(world.m_private), "access": access}
    assert str(world.ctx_p) not in repr([_shape(r) for r in rows])


_SLOT = "services.permission_service.PermissionService._slot_suspended_once"


@pytest.mark.parametrize("index", range(7))
@pytest.mark.parametrize("who", ["person", "agent"])
async def test_slot_refusal_writes_no_deny_row(
    world: World, mark: int, index: int, who: str
) -> None:
    """A slot-suspended workspace refuses after authorization succeeded; the
    design leaves slot refusals out of the trail (they are no access cause)."""
    ops, _ = _ops(world)
    _operation, _access, call = ops[index]
    if who == "agent":
        _as("api_key", credential_id="akey_agents", key_prefix="kagura_as")
        _agent_scope(world)
    else:
        _as("session", session_ref="z" * 32)
    with ExitStack() as stack:
        _level(stack)
        stack.enter_context(patch(_SLOT, AsyncMock(return_value=True)))
        await _refused(lambda: call(world.owner, world.m_shared))
    assert await _rows(world, mark) == []


async def test_forget_bulk_slot_refusal_writes_no_deny_row(world: World, mark: int) -> None:
    from services.memory_service import MemoryService

    _as("session", session_ref="y" * 32)
    with ExitStack() as stack:
        _level(stack)
        stack.enter_context(patch(_SLOT, AsyncMock(return_value=True)))
        async with _session(world) as s:
            count, _, _ = await MemoryService(s).forget_bulk(
                world.owner, context_id=world.ctx_a, dry_run=True
            )
    assert count == 0
    assert await _rows(world, mark) == []


@pytest.mark.parametrize("target", ["missing", "tombstone"])
async def test_agent_mcp_forget_of_a_missing_id_writes_only_the_deny(
    world: World, mark: int, target: str
) -> None:
    """The declared context gives the success row a workspace: a missing or
    forgotten id must stop at its deny row, as a refused id does."""
    from mcp_server.tools import execute_tool_call

    _as("api_key", credential_id="akey_agentf", key_prefix="kagura_af")
    _agent_scope(world)
    mid = str(uuid4()) if target == "missing" else str(world.m_tombstone)
    await execute_tool_call(
        "forget", {"context_id": str(world.ctx_a), "memory_id": mid}, world.owner, world.ws
    )
    rows = await _rows(world, mark)
    assert [(r.operation, r.outcome) for r in rows] == [("forget", "denied")]
    assert rows[0].event_metadata == {"requested_memory_id": mid, "access": "write"}
