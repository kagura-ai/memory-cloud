"""The fixed context settings of a profile workspace: REST and the services (#3395).

First what a standard workspace answers, with the statements of each path: the
check adds nothing to an answer, and one read of the workspace's kind
(``cost`` is ``(statements, kind reads)``) where a request names a value other
than the fixed one and the path holds no workspace row. Then the same calls on
a workspace of a host profile, written directly: no code path creates one.
On real PostgreSQL. The MCP tools are in
``tests/mcp_server/test_fixed_settings_mcp.py``.
"""

from __future__ import annotations

import inspect
from collections.abc import Awaitable
from types import MappingProxyType, SimpleNamespace
from typing import Any
from unittest.mock import ANY, AsyncMock
from uuid import UUID, uuid4

import httpx
import pytest
from fastapi import HTTPException
from sqlalchemy import func, select, update
from structlog.testing import capture_logs

from api.main import app
from api.routes import contexts as contexts_routes
from api.routes.public_mcp_endpoints import (
    PublicMcpEndpointCreate,
    publish_public_mcp_endpoint,
)
from auth.dependencies import require_session_auth
from db.base import get_db
from models.auth import Context, Workspace
from models.config import ContextSearchConfig
from models.public_mcp import PublicMcpEndpoint
from models.resource import Resource
from models.schemas import ContextSearchConfigUpdate
from repositories.config_repository import ContextSearchConfigRepository
from services import turn_store
from services.context_service import ContextService
from services.fixed_settings import FIXED_CONTEXT_SETTINGS
from services.sync_provisioning import create_sync_target
from tests.integration._fixed_settings import (
    EVERY_FEATURE,
    FIXED_MESSAGE,
    KINDS,
    NO_FEATURE,
    ROOM_WITHOUT_SHARED,
    Pair,
    Run,
    add_pick,
    add_token,
    assert_fixed_setting_error,
    assert_stopped_at_the_kind_read,
    changes_of,
    fixed_details,
    make_pair,
    measure,
    plan_gate,
    run,
    side_effects,
    stored,
    unique,
)
from tests.integration._kind_checks import KIND_READ, KindWorld, kind_world  # noqa: F401
from tests.integration._slot_world import SlotWorld
from tests.structlog_state import preserved_structlog_config
from utils.exceptions import (
    AuthorizationError,
    FeatureNotAvailableError,
    NotFoundException,
    QuotaExceededError,
    ValidationError,
)

pytestmark = pytest.mark.asyncio(loop_scope="session")

PUBLIC_GATE = plan_gate("public_contexts", "free", "promax", "XL")
SHARED_GATE = plan_gate("shared_contexts", "free", "pro", "L")
SHARED_GATE_M = {**SHARED_GATE, "current_plan": "basic"}


# ------------------------------------------------------------- the calls


def rest_update(pair: Pair, kind: str, body: dict[str, Any], user_id: str | None = None):
    async def call(db):
        return (
            await contexts_routes.update_context(
                pair.contexts[kind],
                contexts_routes.ContextUpdate(**body),
                {"user_id": user_id or pair.owner},
                ContextService(db),
                db,
            )
        ).model_dump()

    return call


def service_update(pair: Pair, kind: str, body: dict[str, Any], user_id: str | None = None):
    return lambda db: ContextService(db).update_context(
        user_id or pair.owner, pair.contexts[kind], **body
    )


def rest_create(pair: Pair, kind: str, body: dict[str, Any], user_id: str | None = None):
    async def call(db):
        return (
            await contexts_routes.create_context(
                contexts_routes.ContextCreate(name="new-one", **body),
                {
                    "user_id": user_id or pair.owner,
                    "current_workspace_id": pair.workspaces[kind],
                },
                ContextService(db),
            )
        ).model_dump()

    return call


def service_create(pair: Pair, kind: str, body: dict[str, Any], user_id: str | None = None):
    return lambda db: ContextService(db).create_context(
        pair.workspaces[kind], "new-one", created_by=user_id or pair.owner, **body
    )


async def run_feed_target(engine: Any, pair: Pair, kind: str) -> Run:
    """``create_sync_target`` as its caller calls it: with the loaded workspace row."""
    approval: Any = SimpleNamespace(
        public_name="Feed",
        public_description=None,
        public_usage_guide=None,
        authorized_by=pair.owner,
    )
    async with pair.maker() as db:
        workspace = await db.get_one(Workspace, pair.workspaces[kind])
        done = await measure(engine, lambda: create_sync_target(db, workspace, approval))
        await db.rollback()
    return done


# ----------------------------------------------- the answers in full


def rest_answer(context_id: Any, workspace_id: UUID, owner: str, **changed: Any) -> dict[str, Any]:
    return {
        "feed_management_mode": None,
        "public_mcp_endpoint_live": False,
        "external_reranker_provider": None,
        "id": context_id,
        "workspace_id": workspace_id,
        "name": "new-one" if context_id is ANY else f"fixed-{context_id.hex[:8]}",
        "display_name": None,
        "description": None,
        "summary": None,
        "usage_guide": None,
        "is_default": False,
        "is_private": True,
        "is_public": False,
        "resource_id": None,
        "writes_paused": False,
        "is_locked": False,
        "store_turns": False,
        "sleep_mode": "skip",
        "created_by": owner,
        "created_by_name": None,
        "created_at": ANY,
        "updated_at": ANY,
        "use_rerank": None,
        "reranker_provider": None,
        "embedding_model": None,
        "embedding_dimensions": None,
        "member_count": None,
        "memory_count": 0,
        "last_activity_at": None,
        **changed,
    }


def row_answer(context_id: Any, workspace_id: UUID, owner: str, **changed: Any) -> dict[str, Any]:
    return {
        "id": context_id,
        "workspace_id": workspace_id,
        "name": "new-one" if context_id is ANY else f"fixed-{context_id.hex[:8]}",
        "display_name": None,
        "description": None,
        "summary": None,
        "usage_guide": None,
        "created_by": owner,
        "created_at": ANY,
        "updated_at": ANY,
        "deleted_at": None,
        "deleted_by": None,
        "last_used_at": ANY,
        "is_private": True,
        "is_public": False,
        "resource_id": None,
        "is_locked": False,
        "trust_tier": "trusted",
        "sleep_mode": "skip",
        "store_turns": False,
        "store_turns_changed_at": None,
        "store_turns_changed_by": None,
        "turn_retention_days": None,
        **changed,
    }


def assert_plan_refusal(answer: Any, details: dict[str, Any]) -> None:
    assert isinstance(answer, FeatureNotAvailableError), answer
    assert (answer.status_code, answer.error_code) == (403, "FEAT-001")
    label = {"free": "S", "basic": "M"}[details["current_plan"]]
    assert answer.message == f"Feature '{details['feature']}' not available on {label} plan."
    assert answer.details == details


def assert_context_limit(answer: Any) -> None:
    assert isinstance(answer, QuotaExceededError), answer
    assert (answer.status_code, answer.error_code) == (429, "QUOTA-001")
    assert answer.message == "Context limit reached. Your S plan allows 1 context(s) per workspace."
    assert answer.details == {
        "quota_type": "contexts",
        "gate": "quota",
        "current": 1,
        "limit": 1,
        "required_plan": "basic",
        "required_plan_display": "M",
        "current_plan": "free",
        "feature": None,
        "resets_at": None,
    }


# ------------------------------------------------- a standard workspace

SAVED = ["context_after_commit", "context_updated"]


@pytest.mark.parametrize(
    ("plan", "body", "changed", "events", "cost"),
    [
        (NO_FEATURE, {"display_name": "x"}, {"display_name": "x"}, [], (9, 0)),
        (NO_FEATURE, {"is_private": True}, {}, [], (7, 0)),
        (NO_FEATURE, {"is_public": False}, {}, ["setting_is_public"], (7, 0)),
        (EVERY_FEATURE, {"is_public": True}, {"is_public": True}, ["setting_is_public"], (16, 1)),
        (
            EVERY_FEATURE,
            {"is_public": True, "resource_id": "slug"},
            {"is_public": True, "resource_id": "slug"},
            ["setting_is_public", "setting_resource_id"],
            (27, 1),
        ),
        (
            EVERY_FEATURE,
            {"is_private": False},
            {"is_private": False},
            ["context_privacy_updated"],
            (21, 1),
        ),
    ],
)
async def test_rest_update_of_a_standard_workspace(
    slot_world: SlotWorld,
    async_engine,
    plan: str,
    body: dict[str, Any],
    changed: dict[str, Any],
    events: list[str],
    cost: tuple[int, int],
) -> None:
    pair = await make_pair(slot_world, plan)
    body = unique(body)
    if "resource_id" in body:
        changed = {**changed, "resource_id": body["resource_id"]}
    done = await run(async_engine, pair.maker, rest_update(pair, "standard", body))
    assert done.answer == rest_answer(
        pair.contexts["standard"], pair.workspaces["standard"], pair.owner, **changed
    )
    assert done.events == [
        "update_context_request_received",
        *events,
        *SAVED,
        "context_updated_api",
    ]
    assert done.cost == cost


@pytest.mark.parametrize(
    ("body", "gate", "cost"),
    [({"is_public": True}, PUBLIC_GATE, (9, 1)), ({"is_private": False}, SHARED_GATE, (9, 1))],
)
async def test_rest_update_of_a_standard_workspace_without_the_feature(
    slot_world: SlotWorld,
    async_engine,
    body: dict[str, Any],
    gate: dict[str, Any],
    cost: tuple[int, int],
) -> None:
    pair = await make_pair(slot_world, NO_FEATURE)
    done = await run(async_engine, pair.maker, rest_update(pair, "standard", body))
    assert_plan_refusal(done.answer, gate)
    assert done.events == ["update_context_request_received"]
    assert done.cost == cost


@pytest.mark.parametrize(
    ("body", "events", "cost"),
    [
        ({"is_public": True}, ["setting_is_public"], (8, 1)),
        ({"resource_id": "slug"}, ["setting_resource_id"], (18, 1)),
        ({"is_private": False}, ["context_privacy_updated"], (13, 1)),
        ({"display_name": "x"}, [], (7, 0)),
    ],
)
async def test_the_update_service_alone_on_a_standard_workspace(
    slot_world: SlotWorld,
    async_engine,
    body: dict[str, Any],
    events: list[str],
    cost: tuple[int, int],
) -> None:
    pair = await make_pair(slot_world, EVERY_FEATURE)
    body = unique(body)
    done = await run(async_engine, pair.maker, service_update(pair, "standard", body))
    assert done.answer == row_answer(
        pair.contexts["standard"], pair.workspaces["standard"], pair.owner, **body
    )
    assert done.events == [*events, *SAVED]
    assert done.cost == cost


CREATED = ["context_created", "context_search_config_created"]


@pytest.mark.parametrize("is_private", [True, False])
async def test_creation_in_a_standard_workspace(
    slot_world: SlotWorld, async_engine, is_private: bool
) -> None:
    pair = await make_pair(slot_world, EVERY_FEATURE)
    body = {"is_private": is_private}
    expected = (ANY, pair.workspaces["standard"], pair.owner)
    with side_effects():
        done = await run(async_engine, pair.maker, service_create(pair, "standard", body))
    assert done.answer == row_answer(*expected, display_name="new-one", is_private=is_private)
    assert done.events == CREATED
    assert done.cost == (8, 0)

    pair = await make_pair(slot_world, EVERY_FEATURE)
    expected = (ANY, pair.workspaces["standard"], pair.owner)
    with side_effects():
        done = await run(async_engine, pair.maker, rest_create(pair, "standard", body))
    assert done.answer == rest_answer(
        *expected,
        display_name="new-one",
        is_private=is_private,
        embedding_model=ANY,
        embedding_dimensions=ANY,
    )
    assert done.events == [*CREATED, "context_created_api"]
    assert done.cost == ((11, 0) if is_private else (12, 0))


async def test_a_shared_context_in_a_standard_workspace_without_the_feature(
    slot_world: SlotWorld, async_engine
) -> None:
    pair = await make_pair(slot_world, ROOM_WITHOUT_SHARED)
    for create in (service_create, rest_create):
        done = await run(async_engine, pair.maker, create(pair, "standard", {"is_private": False}))
        assert_plan_refusal(done.answer, SHARED_GATE_M)
        assert done.events == []
        assert done.cost == (3, 0)


async def test_a_feed_target_in_a_standard_workspace_without_the_feature(
    slot_world: SlotWorld, async_engine
) -> None:
    pair = await make_pair(slot_world, NO_FEATURE)
    done = await run_feed_target(async_engine, pair, "standard")
    assert_plan_refusal(done.answer, plan_gate("resources", "free", "promax", "XL"))
    assert done.cost == (0, 0)


async def test_the_turn_storage_setters_on_a_standard_workspace(
    slot_world: SlotWorld, async_engine
) -> None:
    pair = await make_pair(slot_world, NO_FEATURE, store_turns=True)
    context_id = pair.contexts["standard"]

    def turns(enabled: bool):
        return lambda db: turn_store.set_store_turns(
            db,
            context_id,
            user_id=pair.owner,
            enabled=enabled,
            ack=None,
            via="web",
            authorised_creator=pair.owner,
            web_session=True,
        )

    same = await run(async_engine, pair.maker, turns(True))
    assert same.answer == turn_store.SetResult(changed=False)
    assert (same.events, same.cost) == ([], (3, 0))
    off = await run(async_engine, pair.maker, turns(False))
    assert off.answer == turn_store.SetResult(changed=True)
    assert (off.events, off.cost) == (["store_turns_changed"], (5, 0))
    days = await run(
        async_engine,
        pair.maker,
        lambda db: turn_store.set_turn_retention_days(
            db, context_id, user_id=pair.owner, days=30, via="web"
        ),
    )
    assert days.answer is True
    assert (days.events, days.cost) == (["turn_retention_changed"], (5, 0))


CONFIG_UPDATE = {
    "semantic_weight": 0.7,
    "bm25_weight": 0.3,
    "fetch_factor": 4,
    "use_rerank": False,
    "reranker_provider": "voyage",
    "reranker_model": "rerank-2",
    "reinforce_enabled": False,
    "reinforce_max_boost": 0.1,
    "reinforce_require_host_arbitration": True,
    "fusion": "rrf",
    "user_facts_lane": True,
}
CONFIG_DEFAULTS = {
    "semantic_weight": 0.6,
    "bm25_weight": 0.4,
    "fetch_factor": 3,
    "use_rerank": False,
    "reranker_provider": "voyage",
    "reranker_model": "rerank-3-lite",
    "reinforce_enabled": True,
    "reinforce_max_boost": 0.15,
    "reinforce_require_host_arbitration": False,
    "fusion": "auto",
    "user_facts_lane": False,
}


def config_call(context_id: UUID, body: dict[str, Any] | None):
    """The repository's ``update`` with ``body``, or its reset without one."""

    async def call(db):
        repo = ContextSearchConfigRepository(db)
        if body is None:
            config = await repo.reset_to_default(context_id)
        else:
            config = await repo.update(context_id, ContextSearchConfigUpdate(**body))
        return {name: _plain(getattr(config, name)) for name in CONFIG_UPDATE}

    return call


def _plain(value: Any) -> Any:
    return value if isinstance(value, bool | int | str) or value is None else float(value)


async def add_configs(pair: Pair) -> None:
    async with pair.maker() as db:
        for context_id in pair.contexts.values():
            await ContextSearchConfigRepository(db).create_or_get(context_id)


async def test_the_search_config_of_a_standard_workspace(
    slot_world: SlotWorld, async_engine
) -> None:
    pair = await make_pair(slot_world, NO_FEATURE)
    await add_configs(pair)
    context_id = pair.contexts["standard"]
    saved = await run(async_engine, pair.maker, config_call(context_id, CONFIG_UPDATE))
    assert saved.answer == CONFIG_UPDATE
    assert (saved.events, saved.cost) == (["config_updated"], (5, 0))
    reset = await run(async_engine, pair.maker, config_call(context_id, None))
    assert reset.answer == CONFIG_DEFAULTS
    assert reset.events == ["config_resetting", "config_updated", "config_reset_complete"]
    assert reset.cost == (8, 0)


# ------------------------------------- a profile workspace: context updates

UPDATES = {
    "rest": (rest_update, contexts_routes.ContextUpdate.model_fields),
    "service": (service_update, inspect.signature(ContextService.update_context).parameters),
}
UPDATE_CELLS = [
    pytest.param(entry, {name: value}, id=f"{entry}-{name}")
    for entry, (_, names) in UPDATES.items()
    for name, value in changes_of(names)
]


async def test_every_fixed_setting_is_covered_by_an_update_entry() -> None:
    assert {name for cell in UPDATE_CELLS for name in cell.values[1]} == set(FIXED_CONTEXT_SETTINGS)


@pytest.mark.parametrize("plan", [NO_FEATURE, EVERY_FEATURE])
@pytest.mark.parametrize(("entry", "change"), UPDATE_CELLS)
async def test_an_update_to_another_value_is_refused(
    slot_world: SlotWorld, async_engine, entry: str, change: dict[str, Any], plan: str
) -> None:
    pair = await make_pair(slot_world, plan)
    before = await stored(pair.maker, pair.workspaces["profile"])
    with side_effects() as effects:
        done = await run(async_engine, pair.maker, UPDATES[entry][0](pair, "profile", change))
    assert_fixed_setting_error(done.answer, *change)
    assert_stopped_at_the_kind_read(done)
    assert done.events == (["update_context_request_received"] if entry == "rest" else [])
    assert effects.ran() == []
    assert await stored(pair.maker, pair.workspaces["profile"]) == before


async def test_the_watched_side_effects_run_in_a_standard_workspace(
    slot_world: SlotWorld, async_engine
) -> None:
    """The control of the case above: the watch sees what a refusal must not do."""
    pair = await make_pair(slot_world, EVERY_FEATURE)
    with side_effects() as effects:
        await run(
            async_engine, pair.maker, rest_update(pair, "standard", unique({"resource_id": "new"}))
        )
    assert effects.ran() == ["refuse_if_turns", "withdraw", "upsert_resource"]


@pytest.mark.parametrize("entry", UPDATES)
async def test_one_refused_value_refuses_the_whole_update(
    slot_world: SlotWorld, async_engine, entry: str
) -> None:
    pair = await make_pair(slot_world, EVERY_FEATURE)
    before = await stored(pair.maker, pair.workspaces["profile"])
    change = {"display_name": "Not applied", **dict(changes_of(FIXED_CONTEXT_SETTINGS))}
    done = await run(async_engine, pair.maker, UPDATES[entry][0](pair, "profile", change))
    assert_fixed_setting_error(done.answer, *FIXED_CONTEXT_SETTINGS)
    assert await stored(pair.maker, pair.workspaces["profile"]) == before


async def test_the_rest_answer_of_a_refused_update(slot_world: SlotWorld) -> None:
    """Over HTTP: the body the registered handler gives, and its one log line."""
    pair = await make_pair(slot_world, NO_FEATURE)
    async with pair.maker() as db:
        app.dependency_overrides[get_db] = lambda: db
        app.dependency_overrides[require_session_auth] = lambda: {
            "user_id": pair.owner,
            "current_workspace_id": pair.workspaces["profile"],
        }
        try:
            with preserved_structlog_config(), capture_logs() as logs:
                async with httpx.AsyncClient(
                    transport=httpx.ASGITransport(app=app), base_url="http://testserver"
                ) as client:
                    response = await client.put(
                        f"/api/v1/contexts/{pair.contexts['profile']}", json={"is_public": True}
                    )
        finally:
            del app.dependency_overrides[get_db], app.dependency_overrides[require_session_auth]
    assert response.status_code == 409
    assert response.json() == {
        "error": "WS-KIND-002",
        "message": FIXED_MESSAGE,
        "details": fixed_details("is_public"),
    }
    refusals = [entry for entry in logs if entry["event"] == "exception_occurred"]
    assert [(entry["log_level"], entry["error"]) for entry in refusals] == [
        ("warning", "WS-KIND-002")
    ]


@pytest.mark.parametrize("entry", UPDATES)
async def test_a_refused_resource_id_revokes_no_token(
    slot_world: SlotWorld, async_engine, entry: str
) -> None:
    """A public context with a resource ID in a profile workspace: a state only
    a direct write creates. Unpublishing it still works."""
    pair = await make_pair(slot_world, EVERY_FEATURE)
    slug = f"old-{uuid4().hex[:8]}"
    async with pair.maker() as db:
        await db.execute(
            update(Context)
            .where(Context.id == pair.contexts["profile"])
            .values(is_public=True, resource_id=slug)
        )
        await db.commit()
    await add_token(pair, "profile", slug)
    before = await stored(pair.maker, pair.workspaces["profile"])
    assert [active for _, active in before["tokens"]] == [True]

    call = UPDATES[entry][0]
    done = await run(
        async_engine, pair.maker, call(pair, "profile", unique({"resource_id": "new"}))
    )
    assert_fixed_setting_error(done.answer, "resource_id")
    assert await stored(pair.maker, pair.workspaces["profile"]) == before

    done = await run(async_engine, pair.maker, call(pair, "profile", {"is_public": False}))
    assert (done.answer["is_public"], done.answer["resource_id"]) == (False, None)
    after = await stored(pair.maker, pair.workspaces["profile"])
    assert [active for _, active in after["tokens"]] == [False]


@pytest.mark.parametrize(("entry", "change"), UPDATE_CELLS)
async def test_a_refused_update_withdraws_no_lane_pick(
    slot_world: SlotWorld, async_engine, entry: str, change: dict[str, Any]
) -> None:
    pair = await make_pair(slot_world, EVERY_FEATURE)
    await add_pick(pair, "profile")
    before = await stored(pair.maker, pair.workspaces["profile"])
    assert [state for _, state in before["picks"]] == ["picked"]
    done = await run(async_engine, pair.maker, UPDATES[entry][0](pair, "profile", change))
    assert_fixed_setting_error(done.answer, *change)
    assert await stored(pair.maker, pair.workspaces["profile"]) == before


@pytest.mark.parametrize(("entry", "change"), UPDATE_CELLS)
async def test_a_caller_without_access_gets_the_access_answer(
    slot_world: SlotWorld, async_engine, entry: str, change: dict[str, Any]
) -> None:
    outsider, viewer = await slot_world.user("outsider"), await slot_world.user("viewer")
    # Shared by a direct write: the viewer can read the context, not change it.
    pair = await make_pair(slot_world, EVERY_FEATURE, members={viewer: "viewer"}, is_private=False)
    call = UPDATES[entry][0]
    done = await run(async_engine, pair.maker, call(pair, "profile", change, outsider))
    assert isinstance(done.answer, NotFoundException)
    assert done.kind_reads == []
    if entry == "rest":  # the service leaves the owner check to the route
        done = await run(async_engine, pair.maker, call(pair, "profile", change, viewer))
        assert isinstance(done.answer, AuthorizationError)
        assert done.kind_reads == []


# Each non-fixed field the updates take, with a value other than the stored one.
OTHER_FIELDS = {
    "display_name": "New name",
    "description": "New description",
    "summary": "New summary",
    "usage_guide": "New guide",
    "is_locked": True,
    "sleep_mode": "skip",
}


async def test_the_other_fields_are_every_other_field() -> None:
    assert set(OTHER_FIELDS) | set(FIXED_CONTEXT_SETTINGS) == set(
        contexts_routes.ContextUpdate.model_fields
    )


@pytest.mark.parametrize("entry", UPDATES)
async def test_the_fixed_values_and_the_other_settings_pass(
    slot_world: SlotWorld, async_engine, entry: str
) -> None:
    pair = await make_pair(slot_world, NO_FEATURE)
    fixed = [{name: value} for name, value in FIXED_CONTEXT_SETTINGS.items()]
    other = [{name: value} for name, value in OTHER_FIELDS.items()]
    both = [{**FIXED_CONTEXT_SETTINGS, "display_name": "With the fixed values"}]
    for body in fixed + other + both:
        done = await run(async_engine, pair.maker, UPDATES[entry][0](pair, "profile", body))
        assert not isinstance(done.answer, Exception), (body, done.answer)
        assert {name: done.answer[name] for name in body} == body
        assert done.kind_reads == []
    (row,) = (await stored(pair.maker, pair.workspaces["profile"]))["contexts"]
    assert {name: row[name] for name in FIXED_CONTEXT_SETTINGS} == dict(FIXED_CONTEXT_SETTINGS)
    assert row["display_name"] == "With the fixed values"


# ------------------------------------ a profile workspace: context creation

CREATES = {
    "service": (service_create, inspect.signature(ContextService.create_context).parameters),
    "rest": (rest_create, contexts_routes.ContextCreate.model_fields),
}
CREATE_CELLS = [
    pytest.param(entry, {name: value}, id=f"{entry}-{name}")
    for entry, (_, names) in CREATES.items()
    for name, value in changes_of(names)
]


@pytest.mark.parametrize("plan", [ROOM_WITHOUT_SHARED, EVERY_FEATURE])
@pytest.mark.parametrize(("entry", "body"), CREATE_CELLS)
async def test_a_creation_with_another_value_is_refused(
    slot_world: SlotWorld, async_engine, entry: str, body: dict[str, Any], plan: str
) -> None:
    pair = await make_pair(slot_world, plan)
    before = await stored(pair.maker, pair.workspaces["profile"])
    with side_effects() as effects:
        done = await run(async_engine, pair.maker, CREATES[entry][0](pair, "profile", body))
    assert_fixed_setting_error(done.answer, *body)
    assert (done.writes, done.events) == ([], [])
    # Service: creator, workspace, membership. Route: two for the quota, workspace.
    assert done.cost == (3, 0)
    assert effects.ran() == []
    assert effects.slot.await_count == 0
    assert await stored(pair.maker, pair.workspaces["profile"]) == before


@pytest.mark.parametrize("entry", CREATES)
async def test_a_private_context_is_created_in_a_profile_workspace(
    slot_world: SlotWorld, async_engine, entry: str
) -> None:
    pair = await make_pair(slot_world, ROOM_WITHOUT_SHARED)
    with side_effects():
        done = await run(
            async_engine, pair.maker, CREATES[entry][0](pair, "profile", {"is_private": True})
        )
    assert done.answer["is_private"] is True
    assert done.kind_reads == []
    assert len((await stored(pair.maker, pair.workspaces["profile"]))["contexts"]) == 2


async def test_the_context_limit_answers_first_over_rest(
    slot_world: SlotWorld, async_engine
) -> None:
    """At the plan's context limit the route has loaded no workspace row yet:
    the quota refusal comes first. The service has no quota check of its own."""
    pair = await make_pair(slot_world, NO_FEATURE)
    body = {"is_private": False}
    for kind in KINDS:
        done = await run(async_engine, pair.maker, rest_create(pair, kind, body))
        assert_context_limit(done.answer)
        assert (done.events, done.cost) == (["context_creation_denied"], (2, 0))
    done = await run(async_engine, pair.maker, service_create(pair, "profile", body))
    assert_fixed_setting_error(done.answer, "is_private")


async def test_a_member_who_may_not_create_gets_the_role_answer(
    slot_world: SlotWorld, async_engine
) -> None:
    """In the service. The route checks the fixed setting where its plan gate
    stands, before the service looks at the role."""
    member = await slot_world.user("member")
    pair = await make_pair(slot_world, EVERY_FEATURE, members={member: "member"})
    body = {"is_private": False}
    message = "Only workspace owners and admins can create contexts."
    for kind in KINDS:
        done = await run(async_engine, pair.maker, service_create(pair, kind, body, member))
        assert isinstance(done.answer, ValidationError)
        assert done.answer.message == message
    done = await run(async_engine, pair.maker, rest_create(pair, "standard", body, member))
    assert isinstance(done.answer, HTTPException)
    assert (done.answer.status_code, done.answer.detail) == (400, message)
    done = await run(async_engine, pair.maker, rest_create(pair, "profile", body, member))
    assert_fixed_setting_error(done.answer, "is_private")


# ---------------------------------- a profile workspace: the target of a feed


@pytest.mark.parametrize("plan", [NO_FEATURE, EVERY_FEATURE])
async def test_a_feed_target_is_refused(slot_world: SlotWorld, async_engine, plan: str) -> None:
    """Behind the refusal of the feed's set-up: the caller holds its locks here."""
    pair = await make_pair(slot_world, plan)
    before = await stored(pair.maker, pair.workspaces["profile"])
    done = await run_feed_target(async_engine, pair, "profile")
    assert_fixed_setting_error(done.answer, *FIXED_CONTEXT_SETTINGS)
    assert (done.statements, done.events) == ([], [])
    assert await stored(pair.maker, pair.workspaces["profile"]) == before


# ----------------------------------- writers of settings not fixed today


def fix_only(monkeypatch: pytest.MonkeyPatch, name: str, value: Any) -> None:
    """A table with one row that this release does not have."""
    monkeypatch.setattr(
        "services.fixed_settings.FIXED_CONTEXT_SETTINGS", MappingProxyType({name: value})
    )


def store_turns_call(pair: Pair, kind: str, enabled: bool):
    return lambda db: _committed(
        db,
        turn_store.set_store_turns(
            db,
            pair.contexts[kind],
            user_id=pair.owner,
            enabled=enabled,
            ack=turn_store.TURN_NOTICE_VERSION,
            via="web",
            authorised_creator=pair.owner,
            web_session=True,
        ),
    )


def retention_call(pair: Pair, kind: str, days: int | None):
    return lambda db: _committed(
        db,
        turn_store.set_turn_retention_days(
            db, pair.contexts[kind], user_id=pair.owner, days=days, via="web"
        ),
    )


async def _committed(db: Any, setter: Awaitable[Any]) -> Any:
    """The setters leave the commit to their caller."""
    done = await setter
    await db.commit()
    return done


async def test_a_fixed_store_turns_would_be_refused(
    slot_world: SlotWorld, async_engine, monkeypatch: pytest.MonkeyPatch
) -> None:
    fix_only(monkeypatch, "store_turns", False)
    monkeypatch.setattr(turn_store, "validate_target", AsyncMock())
    pair = await make_pair(slot_world, NO_FEATURE)
    before = await stored(pair.maker, pair.workspaces["profile"])
    done = await run(async_engine, pair.maker, store_turns_call(pair, "profile", True))
    assert_fixed_setting_error(done.answer, "store_turns")
    assert_stopped_at_the_kind_read(done)
    assert await stored(pair.maker, pair.workspaces["profile"]) == before

    done = await run(async_engine, pair.maker, store_turns_call(pair, "standard", True))
    assert done.answer.changed is True
    assert done.kind_reads == [KIND_READ]
    for kind, changed in (("profile", False), ("standard", True)):
        done = await run(async_engine, pair.maker, store_turns_call(pair, kind, False))
        assert done.answer == turn_store.SetResult(changed=changed)
        assert done.kind_reads == []


async def test_a_fixed_retention_period_would_be_refused(
    slot_world: SlotWorld, async_engine, monkeypatch: pytest.MonkeyPatch
) -> None:
    fix_only(monkeypatch, "turn_retention_days", None)
    pair = await make_pair(slot_world, NO_FEATURE)
    before = await stored(pair.maker, pair.workspaces["profile"])
    done = await run(async_engine, pair.maker, retention_call(pair, "profile", 30))
    assert_fixed_setting_error(done.answer, "turn_retention_days")
    assert_stopped_at_the_kind_read(done)
    assert await stored(pair.maker, pair.workspaces["profile"]) == before

    done = await run(async_engine, pair.maker, retention_call(pair, "standard", 30))
    assert (done.answer, done.kind_reads) == (True, [KIND_READ])
    for kind, changed in (("profile", False), ("standard", True)):
        done = await run(async_engine, pair.maker, retention_call(pair, kind, None))
        assert (done.answer, done.kind_reads) == (changed, [])


async def test_a_fixed_search_setting_would_be_refused(
    slot_world: SlotWorld, async_engine, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The reset sends its default through the same update: it is refused too."""
    fix_only(monkeypatch, "fetch_factor", 5)
    pair = await make_pair(slot_world, NO_FEATURE)
    await add_configs(pair)
    fixed = {**CONFIG_UPDATE, "fetch_factor": 5}

    async def config(kind: str) -> dict[str, Any]:
        async with pair.maker() as db:
            row = await ContextSearchConfigRepository(db).get_by_context(pair.contexts[kind])
            return {c.key: getattr(row, c.key) for c in ContextSearchConfig.__table__.columns}

    for body in (CONFIG_UPDATE, None):
        before = await config("profile")
        done = await run(async_engine, pair.maker, config_call(pair.contexts["profile"], body))
        assert_fixed_setting_error(done.answer, "fetch_factor")
        assert_stopped_at_the_kind_read(done)
        assert await config("profile") == before
        done = await run(async_engine, pair.maker, config_call(pair.contexts["standard"], body))
        assert done.answer == (body or CONFIG_DEFAULTS)
        assert done.kind_reads == [KIND_READ]
    for kind in KINDS:
        done = await run(async_engine, pair.maker, config_call(pair.contexts[kind], fixed))
        assert (done.answer, done.kind_reads) == (fixed, [])


async def test_these_writers_work_in_a_profile_workspace_today(
    slot_world: SlotWorld, async_engine, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(turn_store, "validate_target", AsyncMock())
    pair = await make_pair(slot_world, NO_FEATURE)
    await add_configs(pair)
    context_id = pair.contexts["profile"]
    for call, answer in (
        (retention_call(pair, "profile", 30), True),
        (config_call(context_id, CONFIG_UPDATE), CONFIG_UPDATE),
        (config_call(context_id, None), CONFIG_DEFAULTS),
        (
            store_turns_call(pair, "profile", True),
            turn_store.SetResult(changed=True, lane_turned_on=True),
        ),
        (store_turns_call(pair, "profile", False), turn_store.SetResult(changed=True)),
    ):
        done = await run(async_engine, pair.maker, call)
        assert (done.answer, done.kind_reads) == (answer, [])


# ----------------------------------------- publication: no check of its own


async def test_publication_answers_not_found_in_either_workspace(
    kind_world: KindWorld,  # noqa: F811
    async_engine,
) -> None:
    """A public endpoint needs a resource and a public context, and a profile
    workspace can hold neither: the existing not-found is the answer."""
    slug = f"publish-{uuid4().hex[:8]}"
    for workspace_id in (kind_world.standard, kind_world.profile):
        done = await run(
            async_engine,
            kind_world.maker,
            lambda db, workspace_id=workspace_id: publish_public_mcp_endpoint(
                PublicMcpEndpointCreate(public_name="Public"),
                (kind_world.owner, workspace_id),
                slug,
                db,
            ),
        )
        assert isinstance(done.answer, NotFoundException)
        assert (done.answer.status_code, done.answer.error_code) == (404, "RES-001")
        assert done.answer.message == f"Resource not found: {slug}"
        assert (done.writes, done.cost) == ([], (1, 0))
        async with kind_world.maker() as db:
            for model in (PublicMcpEndpoint, Resource):
                rows = select(func.count()).select_from(model)
                assert await db.scalar(rows.where(model.workspace_id == workspace_id)) == 0
