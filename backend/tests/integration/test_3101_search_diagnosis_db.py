"""The search diagnosis of a context on Postgres (#3101).

* what each count holds: live rows only, the three origins (a row taken over
  by the connector indexer counts as ``resource`` by its ``source_type``),
  the types, the rows not in the search index;
* the scope: one context of one workspace, a private context counts the
  caller's rows and their linked accounts' only;
* the sample: the 200 newest rows not from a connected source;
* the cost: two statements after the permission check, and statement 2's
  plan never walks the global ``idx_created_at``;
* a cancelled statement is the driver error ``is_query_cancel`` reads, and
  the route answers it with a 503;
* over HTTP: session, editor, viewer, another person's private context,
  another workspace, a bearer credential.

Every test works in its own workspaces and deletes what it committed, by its
own users and workspaces: later files in the same CI shard read whole tables.
"""

from __future__ import annotations

import contextlib
from collections.abc import AsyncIterator
from datetime import timedelta
from typing import Any
from unittest.mock import AsyncMock, patch
from uuid import UUID, uuid4

import pytest
from sqlalchemy import delete, event, select, text, update
from sqlalchemy.dialects import postgresql
from sqlalchemy.exc import DBAPIError
from sqlalchemy.ext.asyncio import AsyncSession

from auth.workspace_roles import ContextRole, WorkspaceRole
from models.auth import (
    AuditLog,
    Context,
    ContextMember,
    IdentityLink,
    User,
    Workspace,
    WorkspaceMember,
)
from models.memory import Memory
from services import search_diagnosis as sd
from services.identity_link_service import IdentityLinkService
from utils.datetime import utcnow

pytestmark = pytest.mark.asyncio(loop_scope="session")

_committed: dict[str, list] = {"users": [], "workspaces": []}


@pytest.fixture(autouse=True)
async def _delete_committed_rows(db_session: AsyncSession):
    """Delete every row the test committed, by its own users and workspaces."""
    for ids in _committed.values():
        ids.clear()
    yield
    users, workspaces = _committed["users"], _committed["workspaces"]
    db = db_session
    await db.rollback()
    await db.execute(delete(AuditLog).where(AuditLog.user_id.in_(users)))
    await db.execute(delete(IdentityLink).where(IdentityLink.user_id.in_(users)))
    await db.execute(delete(Memory).where(Memory.workspace_id.in_(workspaces)))
    ctx_ids = select(Context.id).where(Context.workspace_id.in_(workspaces))
    await db.execute(delete(ContextMember).where(ContextMember.context_id.in_(ctx_ids)))
    await db.execute(delete(Context).where(Context.workspace_id.in_(workspaces)))
    await db.execute(delete(WorkspaceMember).where(WorkspaceMember.workspace_id.in_(workspaces)))
    await db.execute(update(User).where(User.user_id.in_(users)).values(current_workspace_id=None))
    await db.execute(delete(Workspace).where(Workspace.id.in_(workspaces)))
    await db.execute(delete(User).where(User.user_id.in_(users)))
    await db.commit()
    for ids in _committed.values():
        ids.clear()


async def _user(db: AsyncSession, prefix: str) -> str:
    uid = f"{prefix}_{uuid4().hex[:10]}"
    db.add(
        User(
            user_id=uid,
            email=f"{uid}@example.com",
            name=uid,
            role="user",
            is_initial_admin=False,
            auth_method="oauth",
        )
    )
    await db.flush()
    _committed["users"].append(uid)
    return uid


async def _workspace(db: AsyncSession, owner: str) -> UUID:
    ws = Workspace(id=uuid4(), name=f"sd-{uuid4().hex[:8]}", owner_user_id=owner, plan_name="pro")
    db.add(ws)
    await db.flush()
    _committed["workspaces"].append(ws.id)
    db.add(WorkspaceMember(workspace_id=ws.id, user_id=owner, role=WorkspaceRole.OWNER))
    await db.flush()
    return ws.id


async def _member(
    db: AsyncSession, ws: UUID, user_id: str, role: WorkspaceRole, contexts: list[UUID]
) -> None:
    db.add(
        WorkspaceMember(
            workspace_id=ws, user_id=user_id, role=role, allowed_context_ids=list(contexts)
        )
    )
    await db.flush()


async def _context(db: AsyncSession, ws: UUID, creator: str, *, private: bool = False) -> UUID:
    ctx = Context(
        id=uuid4(),
        workspace_id=ws,
        name=f"sd_{uuid4().hex[:8]}",
        display_name="Search diagnosis",
        created_by=creator,
        is_private=private,
    )
    db.add(ctx)
    await db.flush()
    return ctx.id


async def _row(db: AsyncSession, user_id: str, ws: UUID, ctx: UUID, **over: Any) -> UUID:
    values: dict[str, Any] = {
        "id": uuid4(),
        "user_id": user_id,
        "workspace_id": ws,
        "context_id": ctx,
        "summary": "row",
        "content": "content",
        "type": "note",
        "importance": 0.5,
        "confidence": 1.0,
        "client": "pytest",
        "source": "mcp_remember",
        "source_type": "manual",
        "created_at": utcnow() - timedelta(days=1),
        "embedding_status": "success",
        "tags": [],
    }
    values.update(over)
    mem = Memory(**values)
    db.add(mem)
    await db.flush()
    return mem.id


async def _clone(
    db: AsyncSession, template: UUID, n: int, *, ws: UUID, ctx: UUID, newer_by: timedelta
) -> None:
    """Insert ``n`` copies of ``template`` into ``ws``/``ctx`` in one statement.

    Copy ``k`` (1..n) is ``k`` seconds newer than ``newer_by`` after the template.
    """
    cols = (
        (
            await db.execute(
                text(
                    "SELECT column_name FROM information_schema.columns "
                    "WHERE table_name = 'memories' AND is_generated = 'NEVER' "
                    "ORDER BY ordinal_position"
                )
            )
        )
        .scalars()
        .all()
    )
    override = {
        "id": "gen_random_uuid()",
        "workspace_id": "CAST(:ws AS uuid)",
        "context_id": "CAST(:ctx AS uuid)",
        "created_at": "t.created_at + make_interval(secs => :newer + g)",
    }
    names = ", ".join(f'"{c}"' for c in cols)
    values = ", ".join(override.get(c, f't."{c}"') for c in cols)
    await db.execute(
        text(
            f"INSERT INTO memories ({names}) SELECT {values} "  # noqa: S608 — catalog names
            "FROM memories t, generate_series(1, :n) g WHERE t.id = :tid"
        ),
        {
            "ws": str(ws),
            "ctx": str(ctx),
            "newer": newer_by.total_seconds(),
            "n": n,
            "tid": template,
        },
    )


async def _context_obj(db: AsyncSession, ctx: UUID) -> Context:
    return (await db.execute(select(Context).where(Context.id == ctx))).scalar_one()


# ── counts ──────────────────────────────────────────────────────────────────


async def test_counts_by_origin_type_and_index_state(db_session):
    db = db_session
    owner = await _user(db, "sdc")
    ws = await _workspace(db, owner)
    ctx = await _context(db, ws, owner)
    other_ctx = await _context(db, ws, owner)
    other_owner = await _user(db, "sdo")
    other_ws = await _workspace(db, other_owner)
    far_ctx = await _context(db, other_ws, other_owner)

    await _row(db, owner, ws, ctx, type="note")
    await _row(db, owner, ws, ctx, type="note", embedding_status="pending")
    await _row(db, owner, ws, ctx, type="note", source="admin_recovery")
    await _row(db, owner, ws, ctx, type="conversation", source="conversation_turn")
    await _row(
        db,
        owner,
        ws,
        ctx,
        type="conversation",
        source="conversation_turn",
        embedding_status="failed",
    )
    await _row(
        db, owner, ws, ctx, type="document", source="resource_ingest", source_type="connector"
    )
    # Taken over by the indexer: ``source`` stays, ``source_type`` is restamped.
    await _row(db, owner, ws, ctx, type="document", source="mcp_remember", source_type="connector")
    # Not counted: soft-deleted, another context, another workspace.
    await _row(db, owner, ws, ctx, type="note", deleted_at=utcnow())
    await _row(db, owner, ws, other_ctx, type="note")
    await _row(db, other_owner, other_ws, far_ctx, type="note")
    await db.commit()

    out = await sd.diagnose_context(db, await _context_obj(db, ctx), user_id=owner)
    assert out["memories"] == 7
    assert out["origins"] == {"remembered": 3, "resource": 2, "turn": 2}
    assert out["types"] == [
        {"type": "note", "count": 3},
        {"type": "conversation", "count": 2},
        {"type": "document", "count": 2},
    ]
    assert out["other_types"] == {"types": 0, "count": 0}
    assert out["not_embedded"] == 2
    # Connector rows are never in the sample.
    assert out["text_sample"]["rows"] == 5
    assert out["text_sample"]["limit"] == sd.SAMPLE_ROWS
    assert out["text_sample"]["content_chars"] == sd.CONTENT_CHARS


async def test_the_sample_classifies_and_leaves_connector_rows_out(db_session):
    db = db_session
    owner = await _user(db, "sds")
    ws = await _workspace(db, owner)
    ctx = await _context(db, ws, owner)
    now = utcnow()
    await _row(db, owner, ws, ctx, summary="日本語のメモ", created_at=now - timedelta(hours=3))
    await _row(db, owner, ws, ctx, summary="model RTX4090", created_at=now - timedelta(hours=2))
    await _row(
        db,
        owner,
        ws,
        ctx,
        summary="plain",
        content="本文 SKU-123",
        created_at=now - timedelta(hours=1),
    )
    await _row(db, owner, ws, ctx, summary="met on 2024-12-04", created_at=now)
    # Newest of all, kana and code-like, but from a connected source.
    await _row(
        db,
        owner,
        ws,
        ctx,
        summary="連携 RTX4090",
        source="resource_ingest",
        source_type="connector",
        created_at=now + timedelta(minutes=1),
    )
    await _row(
        db,
        owner,
        ws,
        ctx,
        summary="連携 gpt-4o",
        source="mcp_remember",
        source_type="connector",
        created_at=now + timedelta(minutes=2),
    )
    await db.commit()

    out = await sd.diagnose_context(db, await _context_obj(db, ctx), user_id=owner)
    assert out["text_sample"] == {
        "rows": 4,
        "limit": sd.SAMPLE_ROWS,
        "content_chars": sd.CONTENT_CHARS,
        "cjk": 2,
        "code_like": 2,
    }


async def test_the_sample_reads_only_the_first_content_characters(db_session):
    db = db_session
    owner = await _user(db, "sdp")
    ws = await _workspace(db, owner)
    ctx = await _context(db, ws, owner)
    await _row(
        db, owner, ws, ctx, summary="plain", content="a" * sd.CONTENT_CHARS + " 日本語 RTX4090"
    )
    await db.commit()
    out = await sd.diagnose_context(db, await _context_obj(db, ctx), user_id=owner)
    assert out["text_sample"]["rows"] == 1
    assert (out["text_sample"]["cjk"], out["text_sample"]["code_like"]) == (0, 0)


async def test_the_sample_takes_the_newest_rows(db_session):
    db = db_session
    owner = await _user(db, "sdn")
    ws = await _workspace(db, owner)
    ctx = await _context(db, ws, owner)
    base = utcnow() - timedelta(days=10)
    for i in range(5):
        await _row(db, owner, ws, ctx, summary="かなのメモ", created_at=base + timedelta(seconds=i))
    for i in range(sd.SAMPLE_ROWS):
        await _row(
            db,
            owner,
            ws,
            ctx,
            summary="plain words",
            created_at=base + timedelta(hours=1, seconds=i),
        )
    await db.commit()
    out = await sd.diagnose_context(db, await _context_obj(db, ctx), user_id=owner)
    assert out["memories"] == sd.SAMPLE_ROWS + 5
    assert out["text_sample"]["rows"] == sd.SAMPLE_ROWS
    assert out["text_sample"]["cjk"] == 0


async def test_a_private_context_counts_the_callers_and_linked_rows(db_session):
    db = db_session
    owner = await _user(db, "sdv")
    linked = await _user(db, "sdl")
    someone = await _user(db, "sdx")
    ws = await _workspace(db, owner)
    ctx = await _context(db, ws, owner, private=True)
    await IdentityLinkService(db).link(owner, linked)
    await _row(db, owner, ws, ctx, type="note")
    await _row(db, linked, ws, ctx, type="idea", summary="リンク")
    await _row(db, someone, ws, ctx, type="secret", summary="他人のメモ")
    await db.commit()
    out = await sd.diagnose_context(db, await _context_obj(db, ctx), user_id=owner)
    assert out["memories"] == 2
    assert {t["type"] for t in out["types"]} == {"note", "idea"}
    assert out["text_sample"]["rows"] == 2
    assert out["text_sample"]["cjk"] == 1


async def test_two_statements_after_the_permission_check(db_session):
    db = db_session
    owner = await _user(db, "sdq")
    ws = await _workspace(db, owner)
    ctx = await _context(db, ws, owner)
    await _row(db, owner, ws, ctx)
    await db.commit()
    context = await _context_obj(db, ctx)

    statements: list[str] = []

    def _count(conn, cursor, statement, parameters, context_, executemany):
        if "set_config" not in statement:
            statements.append(statement)

    engine = db.bind.sync_engine
    event.listen(engine, "before_cursor_execute", _count)
    try:
        await sd.diagnose_context(db, context, user_id=owner)
    finally:
        event.remove(engine, "before_cursor_execute", _count)
    assert len(statements) == 2, statements


async def test_the_sample_plan_does_not_walk_the_global_created_at_index(db_session):
    db = db_session
    owner = await _user(db, "sdi")
    ws = await _workspace(db, owner)
    ctx = await _context(db, ws, owner)
    other = await _user(db, "sdj")
    other_ws = await _workspace(db, other)
    busy = await _context(db, other_ws, other)
    old = utcnow() - timedelta(days=400)
    target = await _row(db, owner, ws, ctx, created_at=old)
    elsewhere = await _row(db, other, other_ws, busy, created_at=old + timedelta(days=30))
    await _clone(db, target, 299, ws=ws, ctx=ctx, newer_by=timedelta(0))
    await _clone(db, elsewhere, 20_000, ws=other_ws, ctx=busy, newer_by=timedelta(days=1))
    await db.commit()
    await db.execute(text("ANALYZE memories"))

    stmt = sd.sample_statement(workspace_id=ws, context_id=ctx, user_id=owner, is_private=False)
    sql = str(stmt.compile(dialect=postgresql.dialect(), compile_kwargs={"literal_binds": True}))
    assert "MATERIALIZED" in sql
    plan = "\n".join((await db.execute(text("EXPLAIN " + sql))).scalars().all())
    await db.rollback()
    assert "idx_created_at" not in plan, plan

    out = await sd.diagnose_context(db, await _context_obj(db, ctx), user_id=owner)
    assert out["memories"] == 300
    assert out["text_sample"]["rows"] == sd.SAMPLE_ROWS


# ── the cancelled statement ─────────────────────────────────────────────────


async def _cancelled(db: AsyncSession) -> DBAPIError:
    """The driver error of a statement Postgres cancelled at its timeout."""
    await db.execute(text("SET LOCAL statement_timeout = 10"))
    try:
        await db.execute(text("SELECT pg_sleep(1)"))
    except DBAPIError as exc:
        await db.rollback()
        return exc
    raise AssertionError("pg_sleep(1) was not cancelled")


async def test_a_cancelled_statement_is_a_query_cancel(db_session):
    exc = await _cancelled(db_session)
    assert sd.is_query_cancel(exc) is True


# ── over HTTP ───────────────────────────────────────────────────────────────


@contextlib.asynccontextmanager
async def _client(db: AsyncSession, principal: dict | None):
    import httpx

    import api.routes.context_search_config as routes
    from api.main import app
    from db.base import get_db as orig_get_db

    async def _db() -> AsyncIterator[AsyncSession]:
        yield db

    for fn in {orig_get_db, routes.get_db}:
        app.dependency_overrides[fn] = _db
    try:
        with contextlib.ExitStack() as stack:
            if principal is not None:
                stack.enter_context(
                    patch("auth.dependencies.get_current_user", AsyncMock(return_value=principal))
                )
            async with httpx.AsyncClient(
                transport=httpx.ASGITransport(app=app), base_url="http://t"
            ) as client:
                yield client
    finally:
        app.dependency_overrides.clear()


def _principal(user_id: str) -> dict:
    return {"user_id": user_id, "sub": user_id, "email": f"{user_id}@example.com", "role": "user"}


def _url(ctx: UUID) -> str:
    return f"/api/v1/contexts/{ctx}/search-config/diagnosis"


async def test_http_roles_privacy_and_credentials(db_session):
    db = db_session
    owner = await _user(db, "sdh")
    editor = await _user(db, "sde")
    viewer = await _user(db, "sdw")
    outsider = await _user(db, "sdz")
    ws = await _workspace(db, owner)
    ctx = await _context(db, ws, owner)
    private = await _context(db, ws, editor, private=True)
    await _member(db, ws, editor, WorkspaceRole.MEMBER, [ctx, private])
    await _member(db, ws, viewer, WorkspaceRole.VIEWER, [ctx])
    db.add(ContextMember(context_id=ctx, user_id=editor, role=ContextRole.EDITOR))
    outsider_ws = await _workspace(db, outsider)
    await _row(db, owner, ws, ctx, type="note", summary="日本語")
    await _row(db, editor, ws, private, type="note")
    await db.commit()

    async with _client(db, _principal(owner)) as c:
        r = await c.get(_url(ctx))
    assert r.status_code == 200, r.text
    assert r.json() == {
        "context_id": str(ctx),
        "memories": 1,
        "origins": {"remembered": 1, "resource": 0, "turn": 0},
        "types": [{"type": "note", "count": 1}],
        "other_types": {"types": 0, "count": 0},
        "not_embedded": 0,
        "text_sample": {
            "rows": 1,
            "limit": sd.SAMPLE_ROWS,
            "content_chars": sd.CONTENT_CHARS,
            "cjk": 1,
            "code_like": 0,
        },
    }

    async with _client(db, _principal(editor)) as c:
        r = await c.get(_url(ctx))
    assert r.status_code == 200, r.text

    async with _client(db, _principal(viewer)) as c:
        r = await c.get(_url(ctx))
    assert r.status_code == 403, r.text

    # The workspace owner does not reach another person's private context.
    async with _client(db, _principal(owner)) as c:
        r = await c.get(_url(private))
    assert r.status_code == 404, r.text

    # Another workspace's context.
    async with _client(db, _principal(outsider)) as c:
        r = await c.get(_url(ctx))
    assert r.status_code == 404, r.text
    assert outsider_ws  # the outsider is a member of a workspace of its own

    async with _client(db, _principal(owner)) as c:
        r = await c.get(_url(ctx), headers={"Authorization": "Bearer kagura_" + "0" * 40})
    assert r.status_code == 403, r.text

    async with _client(db, None) as c:
        r = await c.get(_url(ctx))
    assert r.status_code == 401, r.text


async def test_http_a_cancelled_statement_is_a_503(db_session):
    db = db_session
    owner = await _user(db, "sdt")
    ws = await _workspace(db, owner)
    ctx = await _context(db, ws, owner)
    await db.commit()
    exc = await _cancelled(db)

    import api.routes.context_search_config as routes

    with patch.object(routes, "diagnose_context", AsyncMock(side_effect=exc)):
        async with _client(db, _principal(owner)) as c:
            r = await c.get(_url(ctx))
    assert r.status_code == 503, r.text
    assert r.json()["error"] == "search_diagnosis_timeout"
    assert r.json()["message"] == "The search diagnosis took too long. Try again later."

    # Any other driver error is re-raised to the app's database handler.
    other = DBAPIError("SELECT 1", {}, Exception("boom"))
    with patch.object(routes, "diagnose_context", AsyncMock(side_effect=other)):
        async with _client(db, _principal(owner)) as c:
            r = await c.get(_url(ctx))
    assert r.json()["error"] == "DB-002", r.text
