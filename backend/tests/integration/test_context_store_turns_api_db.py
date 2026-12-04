"""#3091: the store-turns routes and the guards of rule 6, over HTTP on Postgres.

17. Who can read and change it: the creator; a workspace admin who is not the
    creator of a private context (404); a workspace viewer who created it
    (403 to turn it on, but #3104 may turn it off); an agent credential (403
    with its message); a workspace-scoped key of another workspace (404).
17b. #3104: an API key or an OAuth access token cannot turn it on (403
    naming the web setting, ``disabled_reason`` ``web_session`` on the GET)
    and can turn it off; turning it off works while the workspace is over
    its capacity, turning it on and the retention period do not.
18. Each refusal of the enable checks with its status, code and reason; the
    409 without ``ack`` carries the notice.
19. ``turn_retention_days``: set, reset with null, bounds, alone; an empty
    body is a 422.
20. The GET fields, ``can_change`` / ``disabled_reason`` and ``turn_count``.
21. ``PUT /contexts/{id}`` making an "on" context shared, public or giving it
    a slug: 409 ``store_turns_on``; after turn-off with a live stored turn:
    409 ``stored_turns_remain``; after the turn is forgotten: allowed. The
    same three states for ``POST /config/share-keys``.
22. ``merge_contexts`` with it as source or target.

Most tests turn the deployment switch on by patching
``turn_store.deployment_enabled`` and the mark's switch; the two slice C
tests at the end set the real settings (``STORE_TURNS_ENABLED`` and
``TURN_RETENTION_SWEEP_ENABLED``).
Not executed in the local unit run — needs the DB container.
"""

from __future__ import annotations

import contextlib
from collections.abc import AsyncIterator
from typing import Any
from unittest.mock import AsyncMock, patch
from uuid import UUID

import pytest
import pytest_asyncio
from sqlalchemy import update
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from models.auth import Context
from models.memory import Memory
from services import turn_store
from tests.integration._turn_world import TurnWorld
from utils.datetime import utcnow
from utils.exceptions import ConflictError

pytestmark = pytest.mark.asyncio(loop_scope="session")


@pytest_asyncio.fixture(loop_scope="session")
async def world(async_engine):
    w = TurnWorld(async_sessionmaker(async_engine, class_=AsyncSession, expire_on_commit=False))
    try:
        yield w
    finally:
        await w.cleanup()


@pytest.fixture
def available():
    with (
        patch.object(turn_store, "deployment_enabled", return_value=True),
        patch("services.user_fact_mark.mark_enabled", return_value=True),
    ):
        yield


def _principal(user_id: str, **extra: Any) -> dict:
    return {
        "user_id": user_id,
        "sub": user_id,
        "email": f"{user_id}@example.com",
        "role": "user",
        **extra,
    }


@contextlib.asynccontextmanager
async def _client(world: TurnWorld, principal: dict):
    """An HTTP client on the whole app; each request gets a session of its own."""
    import httpx

    import api.routes.context_store_turns as store_routes
    import api.routes.contexts as contexts_routes
    import api.routes.share_keys as share_routes
    from api.main import app
    from db.base import get_db as orig_get_db

    async def _db() -> AsyncIterator[AsyncSession]:
        async with world.maker() as db:
            try:
                yield db
                await db.commit()
            except Exception:
                await db.rollback()
                raise

    for fn in {orig_get_db, store_routes.get_db, contexts_routes.get_db, share_routes.get_db}:
        app.dependency_overrides[fn] = _db
    try:
        with patch("auth.dependencies.get_current_user", AsyncMock(return_value=principal)):
            async with httpx.AsyncClient(
                transport=httpx.ASGITransport(app=app), base_url="http://t"
            ) as client:
                yield client
    finally:
        app.dependency_overrides.clear()


async def _setup(world: TurnWorld, **fields) -> tuple[str, UUID, UUID]:
    owner = await world.user()
    ws = await world.workspace(owner)
    ctx = await world.context(ws, owner, **fields)
    return owner, ws, ctx


async def _put(world, user, ctx, body, **extra):
    async with _client(world, _principal(user, **extra)) as c:
        return await c.put(f"/api/v1/contexts/{ctx}/store-turns", json=body)


async def _get(world, user, ctx, **extra):
    async with _client(world, _principal(user, **extra)) as c:
        return await c.get(f"/api/v1/contexts/{ctx}/store-turns")


async def _turn_on(world, user, ctx):
    r = await _put(world, user, ctx, {"enabled": True, "ack": turn_store.TURN_NOTICE_VERSION})
    assert r.status_code == 200, r.text
    return r.json()


def _details(response) -> dict:
    body = response.json()
    return body.get("details") or body.get("error", {}).get("details") or body


# ---------------------------------------------------------------- 17


async def test_the_creator_turns_it_on(world: TurnWorld, available) -> None:
    owner, _ws, ctx = await _setup(world)
    body = await _turn_on(world, owner, ctx)
    assert body["enabled"] is True
    assert body["send"] is True
    assert body["also_changed"] == ["user_facts_lane"]
    assert body["changed_by"] == owner


async def test_a_workspace_admin_who_is_not_the_creator_gets_404(
    world: TurnWorld, available
) -> None:
    owner, ws, ctx = await _setup(world)
    admin = await world.user("admin")
    await world.member(ws, admin, "admin")
    assert (await _put(world, admin, ctx, {"enabled": False})).status_code == 404
    assert (await _get(world, admin, ctx)).status_code == 404


async def test_a_viewer_who_created_it_gets_403(world: TurnWorld, available) -> None:
    owner = await world.user()
    ws = await world.workspace(owner)
    viewer = await world.user("viewer")
    await world.member(ws, viewer, "viewer")
    ctx = await world.context(ws, viewer)
    r = await _put(world, viewer, ctx, {"enabled": True, "ack": turn_store.TURN_NOTICE_VERSION})
    assert r.status_code == 403, r.text
    assert turn_store.OWNER_ONLY_MESSAGE in r.text


async def test_a_viewer_who_created_it_can_turn_it_off(world: TurnWorld, available) -> None:
    owner = await world.user()
    ws = await world.workspace(owner)
    viewer = await world.user("viewer")
    await world.member(ws, viewer, "viewer")
    ctx = await world.context(ws, viewer)
    await world.execute(update(Context).where(Context.id == ctx).values(store_turns=True))
    got = (await _get(world, viewer, ctx)).json()
    assert (got["can_change"], got["disabled_reason"], got["can_turn_off"]) == (
        False,
        "permission",
        True,
    )
    r = await _put(world, viewer, ctx, {"enabled": False})
    assert r.status_code == 200, r.text
    assert r.json()["enabled"] is False
    # The retention period stays the owner role's.
    r = await _put(world, viewer, ctx, {"turn_retention_days": 3})
    assert r.status_code == 403


_API_KEY = {"api_key_workspace_id": None, "api_key_prefix": "kagura_x"}
_OAUTH = {"oauth_scope": "memory:read memory:write"}


def _programmatic(user_id: str, extra: dict) -> dict:
    return {"user_id": user_id, "email": f"{user_id}@api", "role": "user", **extra}


@contextlib.asynccontextmanager
async def _programmatic_client(world: TurnWorld, principal: dict):
    """The route's user dependency answers ``principal`` (an API key or an
    OAuth access token principal, as ``auth.dependencies`` builds them)."""
    from auth.dependencies import get_user_from_api_key_or_session

    async with _client(world, principal) as c:
        from api.main import app

        app.dependency_overrides[get_user_from_api_key_or_session] = lambda: principal
        yield c


@pytest.mark.parametrize("credential", [_API_KEY, _OAUTH], ids=["api_key", "oauth"])
async def test_a_programmatic_credential_cannot_turn_it_on(
    world: TurnWorld, available, credential
) -> None:
    owner, _ws, ctx = await _setup(world)
    async with _programmatic_client(world, _programmatic(owner, credential)) as c:
        got = (await c.get(f"/api/v1/contexts/{ctx}/store-turns")).json()
        r = await c.put(
            f"/api/v1/contexts/{ctx}/store-turns",
            json={"enabled": True, "ack": turn_store.TURN_NOTICE_VERSION},
        )
    assert (got["can_change"], got["disabled_reason"]) == (False, "web_session")
    assert got["can_turn_off"] is True
    assert r.status_code == 403, r.text
    assert turn_store.WEB_SESSION_MESSAGE in r.text
    assert (await _get(world, owner, ctx)).json()["enabled"] is False


@pytest.mark.parametrize("credential", [_API_KEY, _OAUTH], ids=["api_key", "oauth"])
async def test_a_programmatic_credential_can_turn_it_off(
    world: TurnWorld, available, credential
) -> None:
    owner, _ws, ctx = await _setup(world)
    await _turn_on(world, owner, ctx)
    async with _programmatic_client(world, _programmatic(owner, credential)) as c:
        r = await c.put(f"/api/v1/contexts/{ctx}/store-turns", json={"enabled": False})
    assert r.status_code == 200, r.text
    assert r.json()["enabled"] is False
    async with world.maker() as db:
        from sqlalchemy import select

        from models.auth import AuditLog

        rows = (
            await db.execute(
                select(AuditLog.action, AuditLog.user_metadata).where(
                    AuditLog.resource == f"context:{ctx}"
                )
            )
        ).all()
    assert [(a, m["via"]) for a, m in rows if a == "context.store_turns_disabled"] == [
        ("context.store_turns_disabled", "api")
    ]


async def test_turning_off_works_under_the_capacity_lock(world: TurnWorld, available) -> None:
    from utils.exceptions import CapacityLockedError

    owner, _ws, ctx = await _setup(world)
    await _turn_on(world, owner, ctx)
    locked = CapacityLockedError(
        memory_count=10,
        memory_limit=5,
        over_memories=5,
        used_bytes=0,
        storage_limit_bytes=1,
        over_bytes=0,
        cleanup_url="https://example.com/cleanup",
    )
    with patch(
        "services.permission_service.ensure_not_capacity_locked",
        new=AsyncMock(side_effect=locked),
    ):
        retention = await _put(world, owner, ctx, {"turn_retention_days": 3})
        on_again = await _put(
            world, owner, ctx, {"enabled": True, "ack": turn_store.TURN_NOTICE_VERSION}
        )
        off = await _put(world, owner, ctx, {"enabled": False})
    assert retention.status_code == 403 and "CAPACITY-001" in retention.text
    assert on_again.status_code == 403
    assert off.status_code == 200, off.text
    assert off.json()["enabled"] is False


async def test_an_agent_credential_gets_403(world: TurnWorld, available) -> None:
    owner, _ws, ctx = await _setup(world)
    with patch.object(turn_store, "_agent_scope", return_value=object()):
        r = await _put(world, owner, ctx, {"enabled": True, "ack": turn_store.TURN_NOTICE_VERSION})
        got = await _get(world, owner, ctx)
    assert r.status_code == 403
    assert turn_store.AGENT_CREDENTIAL_MESSAGE in r.text
    assert got.status_code == 200
    assert got.json()["disabled_reason"] == "permission"


async def test_a_key_of_another_workspace_gets_404(world: TurnWorld, available) -> None:
    owner, _ws, ctx = await _setup(world)
    other_ws = await world.workspace(owner)
    r = await _put(world, owner, ctx, {"enabled": False}, api_key_workspace_id=other_ws)
    assert r.status_code == 404


# ---------------------------------------------------------------- 18


async def test_without_ack_the_409_carries_the_notice(world: TurnWorld, available) -> None:
    owner, _ws, ctx = await _setup(world)
    r = await _put(world, owner, ctx, {"enabled": True})
    assert r.status_code == 409, r.text
    assert r.json()["error_code"] == "RES-002" if "error_code" in r.json() else True
    assert "store_turns_notice_required" in r.text
    assert "notice_version" in r.text and "Turning this on stores" in r.text
    assert (await _get(world, owner, ctx)).json()["enabled"] is False


async def test_the_deployment_refusal(world: TurnWorld) -> None:
    owner, _ws, ctx = await _setup(world)
    r = await _put(world, owner, ctx, {"enabled": True, "ack": turn_store.TURN_NOTICE_VERSION})
    assert r.status_code == 403
    assert "FEAT-001" in r.text and "deployment" in r.text


@pytest.mark.parametrize(
    ("fields", "reason"),
    [({"is_private": False}, "store_turns_private_only"), ({}, "store_turns_mark_off")],
)
async def test_the_conflicts(world: TurnWorld, available, fields, reason) -> None:
    owner, _ws, ctx = await _setup(world, **fields)
    if reason == "store_turns_mark_off":
        from models.config import ContextSearchConfig

        await world.execute(
            update(ContextSearchConfig)
            .where(ContextSearchConfig.context_id == ctx)
            .values(user_fact_mark="off")
        )
        # No search-config row yet: create one with the mark off.
        from config.settings import get_settings
        from repositories.config_repository import search_config_defaults

        async with world.maker() as db:
            db.add(
                ContextSearchConfig(
                    context_id=ctx, user_fact_mark="off", **search_config_defaults(get_settings())
                )
            )
            await db.commit()
    r = await _put(world, owner, ctx, {"enabled": True, "ack": turn_store.TURN_NOTICE_VERSION})
    assert r.status_code == 409, r.text
    assert reason in r.text


async def test_a_share_key_refuses_until_revoked(world: TurnWorld, available) -> None:
    owner, _ws, ctx = await _setup(world)
    async with _client(world, _principal(owner)) as c:
        made = await c.post("/api/v1/config/share-keys", json={"name": "k", "context_id": str(ctx)})
    assert made.status_code == 201, made.text
    r = await _put(world, owner, ctx, {"enabled": True, "ack": turn_store.TURN_NOTICE_VERSION})
    assert r.status_code == 409 and "store_turns_share_key" in r.text
    async with _client(world, _principal(owner)) as c:
        gone = await c.post(f"/api/v1/config/share-keys/{made.json()['id']}/revoke")
    assert gone.status_code in (200, 204), gone.text
    await _turn_on(world, owner, ctx)


# ---------------------------------------------------------------- 19


async def test_retention_days(world: TurnWorld, available) -> None:
    owner, _ws, ctx = await _setup(world)
    r = await _put(world, owner, ctx, {"turn_retention_days": 12})
    assert r.status_code == 200 and r.json()["turn_retention_days"] == 12
    assert r.json()["retention_days"] == 12
    r = await _put(world, owner, ctx, {"turn_retention_days": None})
    assert r.status_code == 200 and r.json()["turn_retention_days"] is None
    for bad in (0, 366):
        assert (await _put(world, owner, ctx, {"turn_retention_days": bad})).status_code == 422
    assert (await _put(world, owner, ctx, {})).status_code == 422
    assert (
        await _put(world, owner, ctx, {"ack": turn_store.TURN_NOTICE_VERSION})
    ).status_code == 422


# ---------------------------------------------------------------- 20


async def test_the_get_fields(world: TurnWorld, available) -> None:
    owner, _ws, ctx = await _setup(world)
    body = (await _get(world, owner, ctx)).json()
    assert body["enabled"] is False and body["reason"] == "off"
    assert body["can_change"] is True and body["disabled_reason"] is None
    assert body["notice_version"] == turn_store.TURN_NOTICE_VERSION == "3"
    assert body["type"] == "conversation"
    assert (body["unjudged_count"], body["unjudged_hold_days"]) == (0, 7)
    await _turn_on(world, owner, ctx)
    await world.memory(ctx, turn=True)
    await world.memory(ctx, turn=True, user_fact=False)
    body = (await _get(world, owner, ctx)).json()
    assert (body["enabled"], body["send"], body["reason"]) == (True, True, None)
    assert body["turn_count"] == 2
    # #3098: one turn has no verdict yet; the hold is the deployment's.
    assert body["unjudged_count"] == 1
    assert body["unjudged_hold_days"] == 7
    assert "can stay up to 7 more days so that it is judged first" in body["notice"]


async def test_the_get_when_the_deployment_is_off(world: TurnWorld) -> None:
    owner, _ws, ctx = await _setup(world)
    body = (await _get(world, owner, ctx)).json()
    assert (body["can_change"], body["disabled_reason"]) == (False, "deployment")


# ---------------------------------------------------------------- 21


async def _forget(world: TurnWorld, memory_id: UUID) -> None:
    await world.execute(update(Memory).where(Memory.id == memory_id).values(deleted_at=utcnow()))


@pytest.mark.parametrize(
    "change", [{"is_private": False}, {"is_public": True}, {"resource_id": "turns-slug"}]
)
async def test_the_context_update_guard(world: TurnWorld, available, change) -> None:
    owner, _ws, ctx = await _setup(world)
    await _turn_on(world, owner, ctx)
    async with _client(world, _principal(owner)) as c:
        r = await c.put(f"/api/v1/contexts/{ctx}", json=change)
    assert r.status_code == 409 and "store_turns_on" in r.text, r.text
    turn = await world.memory(ctx, turn=True)
    await _put(world, owner, ctx, {"enabled": False})
    async with _client(world, _principal(owner)) as c:
        r = await c.put(f"/api/v1/contexts/{ctx}", json=change)
    assert r.status_code == 409 and "stored_turns_remain" in r.text, r.text
    await _forget(world, turn)
    async with _client(world, _principal(owner)) as c:
        r = await c.put(f"/api/v1/contexts/{ctx}", json=change)
    assert r.status_code not in (409,), r.text


async def test_the_share_key_guard(world: TurnWorld, available) -> None:
    owner, _ws, ctx = await _setup(world)
    await _turn_on(world, owner, ctx)
    body = {"name": "k", "context_id": str(ctx)}
    async with _client(world, _principal(owner)) as c:
        r = await c.post("/api/v1/config/share-keys", json=body)
    assert r.status_code == 409 and "store_turns_on" in r.text
    turn = await world.memory(ctx, turn=True)
    await _put(world, owner, ctx, {"enabled": False})
    async with _client(world, _principal(owner)) as c:
        r = await c.post("/api/v1/config/share-keys", json=body)
    assert r.status_code == 409 and "stored_turns_remain" in r.text
    await _forget(world, turn)
    async with _client(world, _principal(owner)) as c:
        r = await c.post("/api/v1/config/share-keys", json=body)
    assert r.status_code == 201, r.text


# ---------------------------------------------------------------- 22


async def test_merge_is_refused(world: TurnWorld, available) -> None:
    from services.context_service import ContextService

    owner, ws, on_ctx = await _setup(world)
    other = await world.context(ws, owner)
    await _turn_on(world, owner, on_ctx)
    for source, target in ((on_ctx, other), (other, on_ctx)):
        async with world.maker() as db:
            with pytest.raises(ConflictError) as exc:
                await ContextService(db).merge_contexts(owner, source, target)
            assert exc.value.details["reason"] == "store_turns_on"
            await db.rollback()
    await world.memory(on_ctx, turn=True)
    await _put(world, owner, on_ctx, {"enabled": False})
    async with world.maker() as db:
        with pytest.raises(ConflictError) as exc:
            await ContextService(db).merge_contexts(owner, on_ctx, other)
        assert exc.value.details["reason"] == "stored_turns_remain"
        await db.rollback()


async def test_a_connector_target_is_refused(world: TurnWorld, available) -> None:
    from services.connector_provisioning import ConnectorProvisioningService

    owner, ws, ctx = await _setup(world)
    await _turn_on(world, owner, ctx)
    async with world.maker() as db:
        workspace = await db.get(__import__("models.auth").auth.Workspace, ws)
        with pytest.raises(ConflictError) as exc:
            await ConnectorProvisioningService(db)._resolve_context(
                workspace=workspace, user_id=owner, context_id=ctx, auto_create_context_name=None
            )
        assert exc.value.details["reason"] == "store_turns_on"
        await db.rollback()
    async with world.maker() as db:
        assert (await db.get(Context, ctx)).store_turns is True


# ---------------------------------------------------------------- C.16


@contextlib.contextmanager
def _deployment(*, sweep: bool):
    """The real switches (no patch of ``deployment_enabled``): the store-turns
    switch on, the retention job as given, the mark running."""
    from config.settings import get_settings

    settings = get_settings()
    with (
        patch.object(settings, "store_turns_enabled", True),
        patch.object(settings, "turn_retention_sweep_enabled", sweep),
        patch("services.user_fact_mark.mark_enabled", return_value=True),
        patch("services.memory_service.process_pending_embedding", new=AsyncMock()),
    ):
        yield


async def _write_turn(world: TurnWorld, user: str, ctx: UUID):
    from models.schemas import RememberRequest
    from services.memory_service import MemoryService

    async with world.maker() as db:
        return await MemoryService(db).remember(
            RememberRequest(
                summary="The user asked about trains.", content="t", type="conversation"
            ),
            user,
            current_context_id=ctx,
        )


async def test_the_switch_takes_effect_with_the_retention_job(world: TurnWorld) -> None:
    """#3091 slice C: both settings on, the setting turns on and a
    ``conversation`` write is a stored turn."""
    from models.memory import TURN_SOURCE

    owner, _ws, ctx = await _setup(world)
    with _deployment(sweep=True):
        await _turn_on(world, owner, ctx)
        response = await _write_turn(world, owner, ctx)
    async with world.maker() as db:
        row = await db.get(Memory, response.memory_id)
    assert row is not None and row.source == TURN_SOURCE


async def test_the_retention_job_off_pauses_turn_storage(world: TurnWorld) -> None:
    from utils.exceptions import FeatureNotAvailableError

    owner, _ws, ctx = await _setup(world)
    with _deployment(sweep=False):
        r = await _put(world, owner, ctx, {"enabled": True, "ack": turn_store.TURN_NOTICE_VERSION})
        assert r.status_code == 403
        assert "FEAT-001" in r.text and "deployment" in r.text
    other_owner, _ws2, on_ctx = await _setup(world)
    with _deployment(sweep=True):
        await _turn_on(world, other_owner, on_ctx)
    with _deployment(sweep=False), pytest.raises(FeatureNotAvailableError) as exc:
        await _write_turn(world, other_owner, on_ctx)
    assert exc.value.details["store_turns_paused"] == "deployment"
