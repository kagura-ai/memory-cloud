"""The config API key routes and the membership of a key's workspace (#2928).

On real PostgreSQL rows, over HTTP with the session dependency:

* ``POST /config/api-keys/{key_id}/regenerate`` rotates a workspace-scoped key
  only while its owner holds the key's workspace; otherwise it answers the
  route's 404 and changes nothing;
* deleting or revoking one's own key works for everyone; the operation-history
  record goes to the key's workspace only when the owner holds it (a key whose
  owner does not is recorded like a global key: not at all);
* a member's key: regenerate, revoke and delete record into the workspace as
  before;
* a public-bound key is held through the workspace of its bound context: the
  same rules for a bound key whose owner has no membership row there, and for
  a member's bound key; a bound key of a soft-deleted context is not rotated
  (the same 404);
* lock order: a rotation locks the caller's ``users`` row (``FOR KEY SHARE``)
  first, as user deletion, account erasure and member removal take that row
  before they sweep the user's contexts and keys, so a rotation never mints a
  replacement such a sweep has passed; a bound key's rotation then locks its
  context (``FOR KEY SHARE``) before it revokes the key, the order user
  deletion takes (the doomed contexts, then the keys bound to them), and a
  workspace-scoped key's rotation locks its workspace the same way (#3052,
  the order the deletion of the workspace's sole owner takes: the workspace,
  then its keys in the cascade); an edit of the context or the workspace does
  not hold the rotation up; the key's MCP default context is locked the same
  way, and then the key itself ``FOR UPDATE`` (#3058): of two concurrent
  rotations of one key the second waits and gets the route's 400 for a
  revoked key, and exactly one replacement exists;
* a REST request authenticated by a key holds no lock on the key row past
  authentication (the dependency commits the ``last_used_at`` stamp), so a
  rotation of that key and the request locking the key's workspace ``FOR
  UPDATE`` afterwards both finish.
"""

from __future__ import annotations

import asyncio
from types import SimpleNamespace
from unittest.mock import MagicMock
from uuid import uuid4

import pytest
import pytest_asyncio
from fastapi import FastAPI, Request
from httpx import ASGITransport, AsyncClient
from sqlalchemy import delete, func, select, text, update
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker
from starlette.exceptions import HTTPException as StarletteHTTPException

from auth.api_keys import APIKeyManager
from auth.workspace_roles import WorkspaceRole
from models.auth import APIKey, Context, User, Workspace, WorkspaceMember
from models.operation_history import OperationHistory

pytestmark = pytest.mark.asyncio(loop_scope="session")

NOT_FOUND = {
    "error": "HTTP-404",
    "message": "API key not found or not owned by you",
    "details": {},
}


def _app(factory) -> FastAPI:
    from api.main import http_exception_handler, memory_cloud_exception_handler
    from api.routes import api_keys
    from db.base import get_db
    from utils.exceptions import MemoryCloudException

    app = FastAPI()
    app.include_router(api_keys.router, prefix="/api/v1")
    app.add_exception_handler(MemoryCloudException, memory_cloud_exception_handler)  # type: ignore[arg-type]
    app.add_exception_handler(StarletteHTTPException, http_exception_handler)  # type: ignore[arg-type]

    @app.middleware("http")
    async def browser_session(request: Request, call_next):
        user_id = request.headers.get("x-test-session")
        request.state.user = (
            {"user_id": user_id, "sub": user_id, "email": f"{user_id}@example.test"}
            if user_id
            else None
        )
        return await call_next(request)

    async def request_db():
        async with factory() as db:
            yield db
            await db.commit()

    app.dependency_overrides[get_db] = request_db
    return app


@pytest_asyncio.fixture(loop_scope="session")
async def world(async_engine, monkeypatch, fernet_api_key_secret):
    """Workspace X (owner + member); an outsider holding a key row scoped to X."""
    from api.routes import api_keys

    monkeypatch.setattr(api_keys, "schedule_security_notification", MagicMock())
    factory = async_sessionmaker(async_engine, class_=AsyncSession, expire_on_commit=False)
    tag = uuid4().hex[:8]
    owner, member, outsider = (f"ck-{role}-{tag}" for role in ("owner", "member", "outsider"))
    users = [owner, member, outsider]
    x = uuid4()
    async with factory() as db:
        db.add_all(
            [User(user_id=uid, email=f"{uid}@example.test", name=uid, role="user") for uid in users]
        )
        await db.flush()
        db.add(Workspace(id=x, name=f"ck-{tag}", owner_user_id=owner, plan_name="promax"))
        await db.flush()
        db.add_all(
            [
                WorkspaceMember(workspace_id=x, user_id=owner, role=WorkspaceRole.OWNER),
                WorkspaceMember(workspace_id=x, user_id=member, role=WorkspaceRole.MEMBER),
            ]
        )
        await db.flush()
        manager = APIKeyManager(db)
        # Inserted directly: a key row scoped to X whose owner is not in X.
        _, outsider_key = await manager.create_key(
            name="outside-x", user_id=outsider, workspace_id=x
        )
        member_secret, member_key = await manager.create_key(
            name="member-x", user_id=member, workspace_id=x
        )
        await db.commit()
        world = SimpleNamespace(
            factory=factory,
            app=_app(factory),
            member=member,
            outsider=outsider,
            x=x,
            outsider_key=outsider_key.public_id,
            member_key=member_key.public_id,
            member_secret=member_secret,
        )
    try:
        yield world
    finally:
        async with factory() as db:
            await db.execute(delete(OperationHistory).where(OperationHistory.workspace_id == x))
            await db.execute(delete(APIKey).where(APIKey.user_id.in_(users)))
            await db.execute(delete(WorkspaceMember).where(WorkspaceMember.workspace_id == x))
            await db.execute(delete(Workspace).where(Workspace.id == x))
            await db.execute(delete(User).where(User.user_id.in_(users)))
            await db.commit()


async def _call(world, method: str, path: str, user_id: str):
    async with AsyncClient(
        transport=ASGITransport(app=world.app), base_url="https://testserver"
    ) as client:
        return await client.request(
            method, f"/api/v1/config/api-keys{path}", headers={"x-test-session": user_id}
        )


async def _history(world) -> list[tuple[str, str | None]]:
    async with world.factory() as db:
        rows = await db.execute(
            select(OperationHistory.operation, OperationHistory.target_id)
            .where(OperationHistory.workspace_id == world.x)
            .order_by(OperationHistory.operation)
        )
        return [(op, target) for op, target in rows.all()]


async def _keys_of(world, user_id: str) -> list[tuple[str, bool]]:
    async with world.factory() as db:
        rows = await db.execute(
            select(APIKey.public_id, APIKey.revoked_at.is_not(None))
            .where(APIKey.user_id == user_id)
            .order_by(APIKey.public_id)
        )
        return [(public_id, bool(revoked)) for public_id, revoked in rows.all()]


async def test_regenerate_requires_the_owner_to_hold_the_key_workspace(world):
    before = await _keys_of(world, world.outsider)

    response = await _call(world, "POST", f"/{world.outsider_key}/regenerate", world.outsider)

    assert (response.status_code, response.json()) == (404, NOT_FOUND)
    assert await _keys_of(world, world.outsider) == before
    assert await _history(world) == []


@pytest.mark.parametrize(("method", "suffix"), [("DELETE", ""), ("POST", "/revoke")])
async def test_deleting_or_revoking_ones_own_key_records_only_into_a_held_workspace(
    world, method, suffix
):
    response = await _call(world, method, f"/{world.outsider_key}{suffix}", world.outsider)

    assert response.status_code == 204, response.text
    remaining = dict(await _keys_of(world, world.outsider))
    assert remaining.get(world.outsider_key, True) is True  # deleted or revoked
    assert await _history(world) == []


async def test_clearing_the_default_context_of_ones_own_key_still_works(world):
    async with AsyncClient(
        transport=ASGITransport(app=world.app), base_url="https://testserver"
    ) as client:
        response = await client.patch(
            f"/api/v1/config/api-keys/{world.outsider_key}",
            headers={"x-test-session": world.outsider},
            json={"default_context_id": None},
        )

    assert response.status_code == 200, response.text
    assert await _history(world) == []


async def test_a_members_key_regenerates_and_records_into_the_workspace(world):
    response = await _call(world, "POST", f"/{world.member_key}/regenerate", world.member)

    assert response.status_code == 200, response.text
    new_key = response.json()["id"]
    assert await _history(world) == [
        ("credential.issued", new_key),
        ("credential.revoked", world.member_key),
    ]


@pytest.mark.parametrize(("method", "suffix"), [("DELETE", ""), ("POST", "/revoke")])
async def test_a_members_delete_or_revoke_records_into_the_workspace(world, method, suffix):
    response = await _call(world, method, f"/{world.member_key}{suffix}", world.member)

    assert response.status_code == 204, response.text
    assert await _history(world) == [("credential.revoked", world.member_key)]


async def test_listing_ones_own_keys_shows_every_key(world):
    response = await _call(world, "GET", "", world.outsider)

    assert response.status_code == 200, response.text
    assert [k["id"] for k in response.json()] == [world.outsider_key]
    async with world.factory() as db:
        assert (
            await db.scalar(
                select(func.count()).select_from(APIKey).where(APIKey.user_id == world.outsider)
            )
            == 1
        )


# ---------------------------------------------------------------------------
# Public-bound keys: held through the workspace of the bound context
# ---------------------------------------------------------------------------


@pytest_asyncio.fixture(loop_scope="session")
async def bound(world):
    """A public context of X with two public-bound keys: the member's, and
    one of the outsider, who holds no membership row in X."""
    context_id = uuid4()
    async with world.factory() as db:
        db.add(
            Context(
                id=context_id,
                workspace_id=world.x,
                name=f"ck-pub-{uuid4().hex[:8]}",
                created_by=world.member,
                is_public=True,
            )
        )
        await db.flush()
        manager = APIKeyManager(db)
        _, member_bound = await manager.create_key(
            name="member-bound", user_id=world.member, bound_context_id=context_id
        )
        _, outsider_bound = await manager.create_key(
            name="outside-bound", user_id=world.outsider, bound_context_id=context_id
        )
        await db.commit()
        bound = SimpleNamespace(
            context_id=context_id,
            member_key=member_bound.public_id,
            outsider_key=outsider_bound.public_id,
        )
    try:
        yield bound
    finally:
        async with world.factory() as db:
            await db.execute(delete(APIKey).where(APIKey.bound_context_id == context_id))
            await db.execute(delete(Context).where(Context.id == context_id))
            await db.commit()


async def test_a_bound_key_is_rotated_only_while_its_owner_holds_the_contexts_workspace(
    world, bound
):
    before = await _keys_of(world, world.outsider)

    response = await _call(world, "POST", f"/{bound.outsider_key}/regenerate", world.outsider)

    assert (response.status_code, response.json()) == (404, NOT_FOUND)
    assert await _keys_of(world, world.outsider) == before
    assert await _history(world) == []


async def test_a_bound_key_of_a_soft_deleted_context_is_not_rotated(world, bound):
    async with world.factory() as db:
        await db.execute(
            update(Context).where(Context.id == bound.context_id).values(deleted_at=func.now())
        )
        await db.commit()
    before = await _keys_of(world, world.member)

    response = await _call(world, "POST", f"/{bound.member_key}/regenerate", world.member)

    assert (response.status_code, response.json()) == (404, NOT_FOUND)
    assert await _keys_of(world, world.member) == before
    assert await _history(world) == []


async def _blocked_by(world, holder_pid: int, task: asyncio.Task, timeout: float = 15):
    """The statement the backend ``holder_pid`` blocks, or None once ``task``
    finished without waiting on it."""

    async def poll() -> str | None:
        while not task.done():
            async with world.factory() as observer:
                query = await observer.scalar(
                    text(
                        "SELECT query FROM pg_stat_activity "
                        "WHERE :pid = ANY(pg_blocking_pids(pid)) LIMIT 1"
                    ),
                    {"pid": holder_pid},
                )
            if query is not None:
                return query
            await asyncio.sleep(0.02)
        return None

    return await asyncio.wait_for(poll(), timeout)


@pytest.mark.timeout(90)
async def test_a_bound_key_rotation_waits_on_its_context_before_the_key(world, bound):
    """A deletion holding the context (as user deletion locks the doomed
    contexts before the keys bound to them) makes the rotation wait before it
    revokes anything; the deletion then takes the key at once, and the
    rotation finds the context gone and answers 404."""
    before = await _keys_of(world, world.member)
    async with world.factory() as holder:
        await holder.execute(
            select(Context.id).where(Context.id == bound.context_id).with_for_update()
        )
        pid = await holder.scalar(text("SELECT pg_backend_pid()"))
        task = asyncio.create_task(
            _call(world, "POST", f"/{bound.member_key}/regenerate", world.member)
        )
        try:
            waiting = await _blocked_by(world, pid, task)
            assert waiting is not None, "the rotation never waited on the context"
            assert waiting.startswith("SELECT contexts.id"), waiting
            assert "FOR KEY SHARE" in waiting, waiting
            await holder.execute(
                select(APIKey.id)
                .where(APIKey.bound_context_id == bound.context_id)
                .order_by(APIKey.id)
                .with_for_update(nowait=True)
            )
            await holder.execute(delete(APIKey).where(APIKey.bound_context_id == bound.context_id))
            await holder.execute(delete(Context).where(Context.id == bound.context_id))
            await holder.commit()
        finally:
            await holder.rollback()
            response = await asyncio.wait_for(task, 30)

    assert (response.status_code, response.json()) == (404, NOT_FOUND)
    assert await _keys_of(world, world.member) == [k for k in before if k[0] != bound.member_key]
    assert await _history(world) == []


@pytest.mark.timeout(90)
@pytest.mark.parametrize("kind", ["bound", "workspace"])
async def test_a_rotation_waits_on_the_callers_user_row_before_anything_else(world, bound, kind):
    """User deletion, account erasure and member removal lock the user's row
    ``FOR UPDATE`` before they sweep the user's contexts and keys. A rotation
    waits on that row first, holding no context or key: the sweep takes both
    at once and deletes the key, and the rotation then reads the key gone and
    answers 404 instead of minting a replacement the sweep has passed."""
    key = bound.member_key if kind == "bound" else world.member_key
    before = await _keys_of(world, world.member)
    async with world.factory() as holder:
        await holder.execute(
            select(User.user_id).where(User.user_id == world.member).with_for_update()
        )
        pid = await holder.scalar(text("SELECT pg_backend_pid()"))
        task = asyncio.create_task(_call(world, "POST", f"/{key}/regenerate", world.member))
        try:
            waiting = await _blocked_by(world, pid, task)
            assert waiting is not None, "the rotation never waited on the user row"
            assert waiting.startswith("SELECT users.user_id"), waiting
            assert "FOR KEY SHARE" in waiting, waiting
            await holder.execute(
                select(Context.id)
                .where(Context.id == bound.context_id)
                .with_for_update(nowait=True)
            )
            await holder.execute(
                select(APIKey.id)
                .where(APIKey.user_id == world.member)
                .order_by(APIKey.id)
                .with_for_update(nowait=True)
            )
            await holder.execute(delete(APIKey).where(APIKey.public_id == key))
            await holder.commit()
        finally:
            await holder.rollback()
            response = await asyncio.wait_for(task, 30)

    assert (response.status_code, response.json()) == (404, NOT_FOUND)
    assert await _keys_of(world, world.member) == [k for k in before if k[0] != key]
    assert await _history(world) == []


@pytest.mark.timeout(90)
async def test_a_bound_key_rotation_does_not_wait_on_an_edit_of_its_context(world, bound):
    """``FOR KEY SHARE``, the lock the new key's foreign key takes anyway: a
    transaction editing the context (``FOR NO KEY UPDATE``) does not hold the
    rotation up."""
    async with world.factory() as holder:
        await holder.execute(
            update(Context).where(Context.id == bound.context_id).values(description="edited")
        )
        try:
            response = await asyncio.wait_for(
                _call(world, "POST", f"/{bound.member_key}/regenerate", world.member), 10
            )
        finally:
            await holder.rollback()

    assert response.status_code == 200, response.text


async def _blocked_pid(world, holder_pid: int, task: asyncio.Task, timeout: float = 15):
    """The backend ``holder_pid`` blocks, or None once ``task`` ended without
    waiting on it."""

    async def poll() -> int | None:
        while not task.done():
            async with world.factory() as observer:
                pid = await observer.scalar(
                    text("SELECT pid FROM pg_stat_activity WHERE :h = ANY(pg_blocking_pids(pid))"),
                    {"h": holder_pid},
                )
            if pid is not None:
                return pid
            await asyncio.sleep(0.02)
        return None

    return await asyncio.wait_for(poll(), timeout)


async def _tuple_locks(world, pid: int) -> list[str]:
    """The relations of the row locks ``pid`` waits for (a row lock waiter
    holds the tuple lock of the row it waits on)."""
    async with world.factory() as observer:
        rows = await observer.scalars(
            text(
                "SELECT relation::regclass::text FROM pg_locks "
                "WHERE pid = :pid AND locktype = 'tuple'"
            ),
            {"pid": pid},
        )
        return list(rows.all())


@pytest.mark.timeout(90)
async def test_a_workspace_key_rotation_waits_on_its_workspace_before_the_key(world):
    """#3052: deleting or erasing a workspace's sole owner locks the workspace
    row first and reaches the members' keys only in the workspace delete
    cascade. The rotation of a workspace-scoped key locks that row ``FOR KEY
    SHARE`` (the lock the replacement's foreign key takes anyway) before it
    revokes the key, so it waits holding no key: the deletion takes the key at
    once, and the rotation finds the workspace gone and answers 404."""
    async with world.factory() as holder:
        await holder.execute(select(Workspace.id).where(Workspace.id == world.x).with_for_update())
        holder_pid = await holder.scalar(text("SELECT pg_backend_pid()"))
        task = asyncio.create_task(
            _call(world, "POST", f"/{world.member_key}/regenerate", world.member)
        )
        try:
            pid = await _blocked_pid(world, holder_pid, task)
            assert pid is not None, "the rotation never waited on the workspace row"
            assert await _tuple_locks(world, pid) == ["workspaces"]
            await holder.execute(
                select(APIKey.id)
                .where(APIKey.workspace_id == world.x)
                .order_by(APIKey.id)
                .with_for_update(nowait=True)
            )
            await holder.execute(delete(APIKey).where(APIKey.workspace_id == world.x))
            await holder.execute(
                delete(WorkspaceMember).where(WorkspaceMember.workspace_id == world.x)
            )
            await holder.execute(delete(Workspace).where(Workspace.id == world.x))
            await holder.commit()
        finally:
            await holder.rollback()
            response = await asyncio.wait_for(task, 30)

    assert (response.status_code, response.json()) == (404, NOT_FOUND)
    assert await _keys_of(world, world.member) == []
    assert await _history(world) == []


@pytest.mark.timeout(90)
async def test_a_workspace_key_rotation_does_not_wait_on_an_edit_of_its_workspace(world):
    """``FOR KEY SHARE``: a transaction editing the workspace row (``FOR NO
    KEY UPDATE``) does not hold the rotation up."""
    async with world.factory() as holder:
        await holder.execute(
            update(Workspace).where(Workspace.id == world.x).values(name=f"edited-{uuid4().hex}")
        )
        try:
            response = await asyncio.wait_for(
                _call(world, "POST", f"/{world.member_key}/regenerate", world.member), 10
            )
        finally:
            await holder.rollback()

    assert response.status_code == 200, response.text


def _rest_key_auth(name: str):
    """The REST dependency that turns an API key into a principal."""
    from auth import dependencies

    return getattr(dependencies, name)


def _key_request() -> Request:
    return Request(
        {"type": "http", "method": "POST", "path": "/api/v1/memory/remember", "headers": []}
    )


@pytest.mark.timeout(60)
@pytest.mark.parametrize("auth", ["get_user_from_api_key_or_session", "verify_api_key_user"])
async def test_a_request_authenticated_by_a_key_holds_no_key_row_past_authentication(world, auth):
    """The first use of a key in its throttle window writes ``last_used_at``.
    The REST dependency commits that write before the route runs, so the
    request holds no lock on its key row: another transaction locks the row at
    once and reads the stamp."""
    async with world.factory() as request_db:
        principal = await _rest_key_auth(auth)(
            _key_request(), api_key=world.member_secret, db=request_db
        )
        assert principal["user_id"] == world.member
        try:
            async with world.factory() as other:
                stamped = await other.scalar(
                    select(APIKey.last_used_at)
                    .where(APIKey.public_id == world.member_key)
                    .with_for_update(nowait=True)
                )
                await other.rollback()
        finally:
            await request_db.rollback()

    assert stamped is not None


@pytest.mark.timeout(90)
@pytest.mark.parametrize("auth", ["get_user_from_api_key_or_session", "verify_api_key_user"])
async def test_a_rotation_and_a_request_with_the_key_do_not_deadlock(world, auth):
    """A rotation locks the key's workspace (``FOR KEY SHARE``) before the key
    (#3052). A REST request authenticated by that key that then locks the
    workspace ``FOR UPDATE`` (the memory quota check, a context creation) must
    not hold the key row while it waits: the rotation would wait on the request
    and the request on the rotation. Both finish."""
    async with world.factory() as request_db:
        await _rest_key_auth(auth)(_key_request(), api_key=world.member_secret, db=request_db)
        request_pid = await request_db.scalar(text("SELECT pg_backend_pid()"))
        task = asyncio.create_task(
            _call(world, "POST", f"/{world.member_key}/regenerate", world.member)
        )
        try:
            # The rotation finishes, or waits on the request (on the key row a
            # request that kept its stamp uncommitted would hold).
            await _blocked_pid(world, request_pid, task)
            await asyncio.wait_for(
                request_db.execute(
                    select(Workspace.id).where(Workspace.id == world.x).with_for_update()
                ),
                30,
            )
            await request_db.commit()
        finally:
            await request_db.rollback()
            response = await asyncio.wait_for(task, 30)

    assert response.status_code == 200, response.text


@pytest.mark.parametrize(("method", "suffix"), [("DELETE", ""), ("POST", "/revoke")])
async def test_deleting_or_revoking_a_bound_key_records_only_into_a_held_workspace(
    world, bound, method, suffix
):
    response = await _call(world, method, f"/{bound.outsider_key}{suffix}", world.outsider)

    assert response.status_code == 204, response.text
    remaining = dict(await _keys_of(world, world.outsider))
    assert remaining.get(bound.outsider_key, True) is True  # deleted or revoked
    assert await _history(world) == []


async def test_a_members_bound_key_regenerates_and_records_into_the_workspace(world, bound):
    response = await _call(world, "POST", f"/{bound.member_key}/regenerate", world.member)

    assert response.status_code == 200, response.text
    new_key = response.json()["id"]
    assert await _history(world) == [
        ("credential.issued", new_key),
        ("credential.revoked", bound.member_key),
    ]


@pytest.mark.parametrize(("method", "suffix"), [("DELETE", ""), ("POST", "/revoke")])
async def test_a_members_bound_key_delete_or_revoke_records_into_the_workspace(
    world, bound, method, suffix
):
    response = await _call(world, method, f"/{bound.member_key}{suffix}", world.member)

    assert response.status_code == 204, response.text
    assert await _history(world) == [("credential.revoked", bound.member_key)]


@pytest.mark.timeout(90)
async def test_two_concurrent_rotations_of_one_key_mint_one_replacement(world, monkeypatch):
    """#3058: the rotation reads the key ``FOR UPDATE`` after its parent rows.
    The second of two rotations of the same key waits on the first one's key
    lock, then reads the key revoked and gets the route's 400; exactly one
    replacement exists."""
    first_minted = asyncio.Event()
    release_first = asyncio.Event()
    first_pid: list[int] = []
    real_create = APIKeyManager.create_key

    async def pause_first_after_mint(manager, *args, **kwargs):
        result = await real_create(manager, *args, **kwargs)
        if not first_pid:
            first_pid.append(await manager.db.scalar(text("SELECT pg_backend_pid()")))
            first_minted.set()
            await release_first.wait()
        return result

    monkeypatch.setattr(APIKeyManager, "create_key", pause_first_after_mint)
    path = f"/{world.member_key}/regenerate"
    first = asyncio.create_task(_call(world, "POST", path, world.member))
    second: asyncio.Task | None = None
    try:
        await asyncio.wait_for(first_minted.wait(), 15)
        second = asyncio.create_task(_call(world, "POST", path, world.member))
        waiter = await _blocked_pid(world, first_pid[0], second)
        assert waiter is not None, "the second rotation never waited on the first"
        assert await _tuple_locks(world, waiter) == ["api_keys"]
        release_first.set()
        first_response = await asyncio.wait_for(first, 30)
        second_response = await asyncio.wait_for(second, 30)
    finally:
        release_first.set()
        await asyncio.gather(first, *([second] if second else []), return_exceptions=True)

    assert first_response.status_code == 200, first_response.text
    assert (second_response.status_code, second_response.json()["message"]) == (
        400,
        "Cannot regenerate a revoked key",
    )
    keys = await _keys_of(world, world.member)
    assert sorted(revoked for _, revoked in keys) == [False, True]
    assert (world.member_key, True) in keys
    assert (first_response.json()["id"], False) in keys
    assert await _history(world) == [
        ("credential.issued", first_response.json()["id"]),
        ("credential.revoked", world.member_key),
    ]


@pytest.mark.timeout(90)
async def test_a_rotation_waits_on_the_keys_default_context_before_the_key(world):
    """#3058: the replacement references the key's MCP default context, so the
    rotation locks that context (``FOR KEY SHARE``) before the key. A deletion
    holding the context (``ON DELETE SET NULL`` then reaches the key) takes the
    key at once; the rotation then mints a replacement without the default."""
    context_id = uuid4()
    async with world.factory() as db:
        db.add(
            Context(
                id=context_id,
                workspace_id=world.x,
                name=f"ck-default-{uuid4().hex[:8]}",
                created_by=world.member,
            )
        )
        await db.flush()
        await db.execute(
            update(APIKey)
            .where(APIKey.public_id == world.member_key)
            .values(default_context_id=context_id)
        )
        await db.commit()
    try:
        async with world.factory() as holder:
            await holder.execute(
                select(Context.id).where(Context.id == context_id).with_for_update()
            )
            holder_pid = await holder.scalar(text("SELECT pg_backend_pid()"))
            task = asyncio.create_task(
                _call(world, "POST", f"/{world.member_key}/regenerate", world.member)
            )
            try:
                pid = await _blocked_pid(world, holder_pid, task)
                assert pid is not None, "the rotation never waited on the default context"
                assert await _tuple_locks(world, pid) == ["contexts"]
                await holder.execute(
                    select(APIKey.id)
                    .where(APIKey.public_id == world.member_key)
                    .with_for_update(nowait=True)
                )
                await holder.execute(delete(Context).where(Context.id == context_id))
                await holder.commit()
            finally:
                await holder.rollback()
                response = await asyncio.wait_for(task, 30)
    finally:
        async with world.factory() as db:
            await db.execute(delete(Context).where(Context.id == context_id))
            await db.commit()

    assert response.status_code == 200, response.text
    async with world.factory() as db:
        replacement = await db.scalar(
            select(APIKey).where(APIKey.public_id == response.json()["id"])
        )
    assert replacement is not None
    assert replacement.default_context_id is None
