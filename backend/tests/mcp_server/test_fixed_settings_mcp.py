"""The fixed context settings of a profile workspace: the MCP tools (#3395).

First what a standard workspace answers, with the statements of each call
(``cost`` is ``(statements, kind reads)``), then the same calls on a workspace
of a host profile. The handlers run on real PostgreSQL; ``setup_connector``
runs on a stand-in. REST and the services are in
``tests/integration/test_profile_workspace_fixed_settings_db.py``.
"""

from __future__ import annotations

from typing import Any
from unittest.mock import ANY

import pytest
import pytest_asyncio
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from mcp_server.tools.context import (
    _STORE_TURNS_OFF_MESSAGE,
    handle_create_context,
    handle_update_context,
)
from mcp_server.tools.resource import handle_setup_resource
from tests.integration._fixed_settings import (
    EVERY_FEATURE,
    NO_FEATURE,
    ROOM_WITHOUT_SHARED,
    Pair,
    Run,
    make_pair,
    plan_gate,
    run_tool,
    side_effects,
    unique,
)
from tests.integration._slot_world import SlotWorld

pytestmark = pytest.mark.asyncio(loop_scope="session")

INVALID_RESOURCE_ID = {
    "status": "error",
    "error": "invalid_resource_id",
    "message": "resource_id must be lowercase alphanumeric, underscores, and hyphens only "
    "(max 255 chars).",
}
NULL_FLAG = {
    "status": "error",
    "error": "invalid_argument",
    "message": "is_public must be true or false, not null.",
    "argument": "is_public",
    "help": "Leave is_public out to keep its value.",
}
PERMISSION_DENIED = {
    "status": "error",
    "error": "permission_denied",
    "message": "Only workspace owners and admins can perform this operation.",
    "your_role": "member",
    "required_role": "owner or admin",
}
CONTEXT_LIMIT = {
    "status": "error",
    "error": "quota_exceeded",
    "message": "Context limit reached. Your S plan allows 1 context(s) per workspace.",
    "help": "Delete contexts that are no longer needed to make room.",
    "quota_type": "contexts",
    "gate": "quota",
    "current": 1,
    "limit": 1,
    "required_plan": "basic",
    "required_plan_display": "M",
    "current_plan": "free",
}


@pytest_asyncio.fixture(loop_scope="session")
async def slot_world(async_engine):
    world = SlotWorld(async_sessionmaker(async_engine, class_=AsyncSession, expire_on_commit=False))
    yield world
    await world.cleanup()


def plan_required(feature: str, plan: str, required: str, labels: tuple[str, str]) -> dict:
    own, needed = labels
    return {
        "status": "error",
        "error": "plan_required",
        "message": f"Feature '{feature}' not available on {own} plan.",
        **plan_gate(feature, plan, required, needed),
    }


# ------------------------------------------------------------- the calls


async def update_context(
    engine: Any, pair: Pair, kind: str, args: dict[str, Any], user_id: str | None = None
) -> Run:
    return await run_tool(
        engine,
        pair.maker,
        handle_update_context,
        {"context_id": str(pair.contexts[kind]), **args},
        user_id or pair.owner,
        pair.workspaces[kind],
    )


async def create_context(
    engine: Any, pair: Pair, kind: str, args: dict[str, Any], user_id: str | None = None
) -> Run:
    return await run_tool(
        engine,
        pair.maker,
        handle_create_context,
        {"name": "new-one", **args},
        user_id or pair.owner,
        pair.workspaces[kind],
    )


async def setup_resource(
    engine: Any, pair: Pair, kind: str, args: dict[str, Any], user_id: str | None = None
) -> Run:
    return await run_tool(
        engine,
        pair.maker,
        handle_setup_resource,
        {"name": "new-resource", **args},
        user_id or pair.owner,
        pair.workspaces[kind],
    )


def updated(pair: Pair, kind: str, field: str, note: str = "", **changed: Any) -> dict[str, Any]:
    context_id = pair.contexts[kind]
    name = f"fixed-{context_id.hex[:8]}"
    return {
        "status": "success",
        "message": f"Context '{name}' updated successfully.{note}",
        "updated_fields": [field],
        "context_id": str(context_id),
        "context_name": name,
        "context_display_name": None,
        "context_is_private": True,
        "context_is_locked": False,
        **changed,
    }


# ------------------------------------------------- a standard workspace


@pytest.mark.parametrize(
    ("plan", "args", "changed", "cost"),
    [
        (NO_FEATURE, {"display_name": "x"}, {"context_display_name": "x"}, (10, 0)),
        (NO_FEATURE, {"is_public": False}, {}, (8, 0)),
        (NO_FEATURE, {"resource_id": None}, {}, (8, 0)),
        (NO_FEATURE, {"store_turns": False}, {"note": _STORE_TURNS_OFF_MESSAGE}, (8, 0)),
        (EVERY_FEATURE, {"is_public": True}, {}, (16, 0)),
        (EVERY_FEATURE, {"resource_id": "slug"}, {}, (25, 0)),
    ],
)
async def test_update_context_in_a_standard_workspace(
    slot_world: SlotWorld,
    async_engine,
    plan: str,
    args: dict[str, Any],
    changed: dict[str, Any],
    cost: tuple[int, int],
) -> None:
    pair = await make_pair(slot_world, plan)
    done = await update_context(async_engine, pair, "standard", unique(args))
    (field,) = args
    assert done.answer == updated(pair, "standard", field, **changed)
    assert (done.events, done.cost) == ([], cost)


@pytest.mark.parametrize(
    ("args", "answer", "cost"),
    [
        ({"resource_id": ""}, INVALID_RESOURCE_ID, (7, 0)),
        ({"is_public": None}, NULL_FLAG, (0, 0)),
        (
            {"is_public": True},
            plan_required("public_contexts", "free", "promax", ("S", "XL")),
            (13, 0),
        ),
    ],
)
async def test_update_context_refusals_in_a_standard_workspace(
    slot_world: SlotWorld,
    async_engine,
    args: dict[str, Any],
    answer: dict[str, Any],
    cost: tuple[int, int],
) -> None:
    pair = await make_pair(slot_world, NO_FEATURE)
    done = await update_context(async_engine, pair, "standard", args)
    assert done.answer == answer
    assert (done.events, done.cost) == ([], cost)


@pytest.mark.parametrize("is_private", [True, False])
async def test_create_context_in_a_standard_workspace(
    slot_world: SlotWorld, async_engine, is_private: bool
) -> None:
    pair = await make_pair(slot_world, EVERY_FEATURE)
    workspace_id = pair.workspaces["standard"]
    with side_effects():
        done = await create_context(async_engine, pair, "standard", {"is_private": is_private})
    assert done.answer == {
        "status": "success",
        "message": "Context 'new-one' created successfully.",
        "context_id": ANY,
        "context_name": "new-one",
        "context_display_name": "new-one",
        "context_is_private": is_private,
        "context_is_locked": False,
        "workspace": {"id": str(workspace_id), "name": f"slots-{workspace_id.hex[:8]}"},
    }
    assert done.events == ["context_created", "context_search_config_created"]
    assert done.cost == (12, 0)


async def test_create_context_shared_in_a_standard_workspace_without_the_feature(
    slot_world: SlotWorld, async_engine
) -> None:
    pair = await make_pair(slot_world, ROOM_WITHOUT_SHARED)
    done = await create_context(async_engine, pair, "standard", {"is_private": False})
    assert done.answer == plan_required("shared_contexts", "basic", "pro", ("M", "L"))
    assert (done.events, done.cost) == ([], (7, 0))


async def test_setup_resource_in_a_standard_workspace(slot_world: SlotWorld, async_engine) -> None:
    pair = await make_pair(slot_world, EVERY_FEATURE)
    args = unique({"resource_id": "slug"})
    done = await setup_resource(async_engine, pair, "standard", args)
    assert done.answer == {
        "status": "success",
        "message": f"Resource '{args['resource_id']}' set up successfully.",
        "context_id": ANY,
        "context_name": "new-resource",
        "resource_id": args["resource_id"],
        "token": ANY,
        "token_id": ANY,
        "warning": "Save this token — it will not be shown again.",
    }
    assert (done.events, done.cost) == (["resource_token_created"], (27, 0))


async def test_setup_resource_refusals_in_a_standard_workspace(
    slot_world: SlotWorld, async_engine
) -> None:
    pair = await make_pair(slot_world, NO_FEATURE)
    done = await setup_resource(async_engine, pair, "standard", unique({"resource_id": "slug"}))
    assert done.answer == plan_required("resources", "free", "promax", ("S", "XL"))
    assert (done.events, done.cost) == ([], (5, 0))

    member = await slot_world.user("member")
    pair = await make_pair(slot_world, EVERY_FEATURE, members={member: "member"})
    done = await setup_resource(
        async_engine, pair, "standard", unique({"resource_id": "slug"}), member
    )
    assert done.answer == PERMISSION_DENIED
    assert (done.events, done.cost) == ([], (3, 0))
