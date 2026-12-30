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

from types import SimpleNamespace
from typing import Any
from unittest.mock import ANY
from uuid import UUID, uuid4

import pytest
from sqlalchemy import func, select

from api.routes import contexts as contexts_routes
from api.routes.public_mcp_endpoints import (
    PublicMcpEndpointCreate,
    publish_public_mcp_endpoint,
)
from models.auth import Workspace
from models.public_mcp import PublicMcpEndpoint
from models.resource import Resource
from models.schemas import ContextSearchConfigUpdate
from repositories.config_repository import ContextSearchConfigRepository
from services import turn_store
from services.context_service import ContextService
from services.sync_provisioning import create_sync_target
from tests.integration._fixed_settings import (
    EVERY_FEATURE,
    NO_FEATURE,
    ROOM_WITHOUT_SHARED,
    Pair,
    Run,
    make_pair,
    measure,
    plan_gate,
    run,
    side_effects,
    unique,
)
from tests.integration._kind_checks import KindWorld, kind_world  # noqa: F401
from tests.integration._slot_world import SlotWorld
from utils.exceptions import FeatureNotAvailableError, NotFoundException, QuotaExceededError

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
        (EVERY_FEATURE, {"is_public": True}, {"is_public": True}, ["setting_is_public"], (15, 0)),
        (
            EVERY_FEATURE,
            {"is_public": True, "resource_id": "slug"},
            {"is_public": True, "resource_id": "slug"},
            ["setting_is_public", "setting_resource_id"],
            (26, 0),
        ),
        (
            EVERY_FEATURE,
            {"is_private": False},
            {"is_private": False},
            ["context_privacy_updated"],
            (20, 0),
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
    [({"is_public": True}, PUBLIC_GATE, (8, 0)), ({"is_private": False}, SHARED_GATE, (8, 0))],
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
        ({"is_public": True}, ["setting_is_public"], (7, 0)),
        ({"resource_id": "slug"}, ["setting_resource_id"], (17, 0)),
        ({"is_private": False}, ["context_privacy_updated"], (12, 0)),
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
    "reranker_model": "rerank-2",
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
