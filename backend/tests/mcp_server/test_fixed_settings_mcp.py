"""The fixed context settings of a profile workspace: the MCP tools (#3395).

First what a standard workspace answers, with the statements of each call
(``cost`` is ``(statements, kind reads)``), then the same calls on a workspace
of a host profile. The handlers run on real PostgreSQL; ``setup_connector``
runs on a stand-in. REST and the services are in
``tests/integration/test_profile_workspace_fixed_settings_db.py``.
"""

from __future__ import annotations

import json
from typing import Any
from unittest.mock import ANY, AsyncMock, MagicMock, patch
from uuid import uuid4

import pytest
import pytest_asyncio
from sqlalchemy import update
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from mcp_server.tools.context import (
    _STORE_TURNS_OFF_MESSAGE,
    _UPDATABLE_CONTEXT_FIELDS,
    handle_create_context,
    handle_update_context,
)
from mcp_server.tools.resource import handle_setup_connector, handle_setup_resource
from models.auth import Context
from services.fixed_settings import FIXED_CONTEXT_SETTINGS
from tests.integration._fixed_settings import (
    EVERY_FEATURE,
    KIND_HELP,
    KINDS,
    NO_FEATURE,
    ROOM_WITHOUT_SHARED,
    Pair,
    Run,
    add_pick,
    add_token,
    assert_stopped_at_the_kind_read,
    changes_of,
    fixed_envelope,
    make_pair,
    plan_gate,
    run_tool,
    side_effects,
    stored,
    unique,
)
from tests.integration._slot_world import SlotWorld
from utils.exceptions import (
    ConflictError,
    FixedSettingError,
    MemoryCloudException,
    WorkspaceKindRestrictedError,
)

pytestmark = pytest.mark.asyncio(loop_scope="session")

INVALID_RESOURCE_ID = {
    "status": "error",
    "error": "invalid_resource_id",
    "message": "resource_id must be lowercase alphanumeric, underscores, and hyphens only "
    "(max 255 chars).",
}
NOT_A_BOOLEAN = {
    "status": "error",
    "error": "invalid_argument",
    "message": "is_public must be true or false.",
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
        (EVERY_FEATURE, {"is_public": True}, {}, (17, 1)),
        (EVERY_FEATURE, {"resource_id": "slug"}, {}, (26, 1)),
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
        ({"is_public": None}, NOT_A_BOOLEAN, (7, 0)),
        (
            {"is_public": True},
            plan_required("public_contexts", "free", "promax", ("S", "XL")),
            (14, 1),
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
    assert (done.events, done.cost) == (["resource_token_created"], (28, 1))


async def test_setup_resource_refusals_in_a_standard_workspace(
    slot_world: SlotWorld, async_engine
) -> None:
    pair = await make_pair(slot_world, NO_FEATURE)
    done = await setup_resource(async_engine, pair, "standard", unique({"resource_id": "slug"}))
    assert done.answer == plan_required("resources", "free", "promax", ("S", "XL"))
    assert (done.events, done.cost) == ([], (6, 1))

    member = await slot_world.user("member")
    pair = await make_pair(slot_world, EVERY_FEATURE, members={member: "member"})
    done = await setup_resource(
        async_engine, pair, "standard", unique({"resource_id": "slug"}), member
    )
    assert done.answer == PERMISSION_DENIED
    assert (done.events, done.cost) == ([], (3, 0))


# ------------------------------------------ a profile workspace: update_context

UPDATE_CELLS = [
    pytest.param({name: value}, id=name) for name, value in changes_of(_UPDATABLE_CONTEXT_FIELDS)
]


async def test_update_context_takes_every_fixed_setting_but_is_private() -> None:
    names = {name for cell in UPDATE_CELLS for name in cell.values[0]}
    assert names == set(FIXED_CONTEXT_SETTINGS) - {"is_private"}


@pytest.mark.parametrize("plan", [NO_FEATURE, EVERY_FEATURE])
@pytest.mark.parametrize("change", UPDATE_CELLS)
async def test_update_context_to_another_value_is_refused(
    slot_world: SlotWorld, async_engine, change: dict[str, Any], plan: str
) -> None:
    pair = await make_pair(slot_world, plan)
    await add_pick(pair, "profile")
    before = await stored(pair.maker, pair.workspaces["profile"])
    with side_effects() as effects:
        done = await update_context(async_engine, pair, "profile", change)
    assert done.answer == fixed_envelope(*change)
    assert_stopped_at_the_kind_read(done)
    assert done.events == ["mcp_tool_refused"]
    assert effects.ran() == []
    assert await stored(pair.maker, pair.workspaces["profile"]) == before


async def test_one_refused_value_refuses_the_whole_call(
    slot_world: SlotWorld, async_engine
) -> None:
    """``store_turns`` is written before the other fields: it stays on too."""
    pair = await make_pair(slot_world, EVERY_FEATURE, store_turns=True)
    before = await stored(pair.maker, pair.workspaces["profile"])
    assert before["contexts"][0]["store_turns"] is True
    change = dict(changes_of(_UPDATABLE_CONTEXT_FIELDS))
    with side_effects() as effects:
        done = await update_context(
            async_engine,
            pair,
            "profile",
            {"display_name": "Not applied", "store_turns": False, **change},
        )
    assert done.answer == fixed_envelope(*change)
    assert effects.ran() == []
    assert await stored(pair.maker, pair.workspaces["profile"]) == before


async def test_a_refused_resource_id_revokes_no_token(slot_world: SlotWorld, async_engine) -> None:
    """A public context with a resource ID in a profile workspace: a state only
    a direct write creates. Unpublishing it still works."""
    slug = f"old-{uuid4().hex[:8]}"
    pair = await make_pair(slot_world, EVERY_FEATURE)
    async with pair.maker() as db:
        await db.execute(
            update(Context)
            .where(Context.id == pair.contexts["profile"])
            .values(is_public=True, resource_id=slug)
        )
        await db.commit()
    await add_token(pair, "profile", slug)
    before = await stored(pair.maker, pair.workspaces["profile"])
    done = await update_context(async_engine, pair, "profile", unique({"resource_id": "new"}))
    assert done.answer == fixed_envelope("resource_id")
    assert await stored(pair.maker, pair.workspaces["profile"]) == before
    assert [active for _, active in before["tokens"]] == [True]

    done = await update_context(async_engine, pair, "profile", {"is_public": False})
    assert done.answer["status"] == "success"
    after = await stored(pair.maker, pair.workspaces["profile"])
    assert [active for _, active in after["tokens"]] == [False]
    (row,) = after["contexts"]
    assert (row["is_public"], row["resource_id"]) == (False, None)


@pytest.mark.parametrize("change", UPDATE_CELLS)
async def test_update_context_answers_access_first(
    slot_world: SlotWorld, async_engine, change: dict[str, Any]
) -> None:
    outsider, viewer = await slot_world.user("outsider"), await slot_world.user("viewer")
    # Shared by a direct write: the viewer can read the context, not change it.
    pair = await make_pair(slot_world, EVERY_FEATURE, members={viewer: "viewer"}, is_private=False)
    for user_id, error in ((outsider, "context_not_found"), (viewer, "permission_denied")):
        done = await update_context(async_engine, pair, "profile", change, user_id)
        assert done.answer["error"] == error
        assert done.kind_reads == []


# Each non-fixed field with a value the owner may set over MCP.
OTHER_FIELDS = {
    "display_name": "New name",
    "description": "New description",
    "summary": "New summary",
    "usage_guide": "New guide",
    "is_locked": True,
    "store_turns": False,
}


async def test_the_fixed_values_and_the_other_fields_pass(
    slot_world: SlotWorld, async_engine
) -> None:
    fixed = {k: v for k, v in FIXED_CONTEXT_SETTINGS.items() if k in _UPDATABLE_CONTEXT_FIELDS}
    assert set(OTHER_FIELDS) | set(fixed) == set(_UPDATABLE_CONTEXT_FIELDS)
    pair = await make_pair(slot_world, NO_FEATURE)
    calls = [{name: value} for name, value in {**fixed, **OTHER_FIELDS}.items()]
    for args in [*calls, {**fixed, "display_name": "With the fixed values"}]:
        done = await update_context(async_engine, pair, "profile", args)
        assert done.answer["status"] == "success", (args, done.answer)
        assert set(done.answer["updated_fields"]) == set(args)
        assert done.kind_reads == []
    (row,) = (await stored(pair.maker, pair.workspaces["profile"]))["contexts"]
    assert {name: row[name] for name in fixed} == fixed
    assert row["display_name"] == "With the fixed values"
    assert row["is_locked"] is True


@pytest.mark.parametrize(
    ("args", "answer"),
    [({"resource_id": ""}, INVALID_RESOURCE_ID), ({"is_public": None}, NOT_A_BOOLEAN)],
)
async def test_an_argument_without_a_value_keeps_its_answer(
    slot_world: SlotWorld, async_engine, args: dict[str, Any], answer: dict[str, Any]
) -> None:
    """The answer of a standard workspace, never the rule of the kind."""
    pair = await make_pair(slot_world, NO_FEATURE)
    done = await update_context(async_engine, pair, "profile", args)
    assert done.answer == answer
    assert done.kind_reads == []


# ------------------------------------------ a profile workspace: create_context


@pytest.mark.parametrize("plan", [ROOM_WITHOUT_SHARED, EVERY_FEATURE])
async def test_create_context_shared_is_refused(
    slot_world: SlotWorld, async_engine, plan: str
) -> None:
    pair = await make_pair(slot_world, plan)
    before = await stored(pair.maker, pair.workspaces["profile"])
    with side_effects() as effects:
        done = await create_context(async_engine, pair, "profile", {"is_private": False})
    assert done.answer == fixed_envelope("is_private")
    assert (done.writes, done.cost) == ([], (7, 0))
    assert done.events == ["mcp_tool_refused"]
    assert effects.ran() == []
    assert effects.slot.await_count == 0
    assert await stored(pair.maker, pair.workspaces["profile"]) == before


async def test_create_context_private_works(slot_world: SlotWorld, async_engine) -> None:
    pair = await make_pair(slot_world, ROOM_WITHOUT_SHARED)
    with side_effects():
        done = await create_context(async_engine, pair, "profile", {"is_private": True})
    assert (done.answer["status"], done.answer["context_is_private"]) == ("success", True)
    assert done.kind_reads == []


async def test_the_context_limit_answers_first(slot_world: SlotWorld, async_engine) -> None:
    pair = await make_pair(slot_world, NO_FEATURE)
    for kind in KINDS:
        done = await create_context(async_engine, pair, kind, {"is_private": False})
        assert done.answer == CONTEXT_LIMIT
        assert (done.events, done.cost) == (["context_creation_denied"], (3, 0))


async def test_create_context_answers_the_role_first(slot_world: SlotWorld, async_engine) -> None:
    member = await slot_world.user("member")
    pair = await make_pair(slot_world, EVERY_FEATURE, members={member: "member"})
    done = await create_context(async_engine, pair, "profile", {"is_private": False}, member)
    assert done.answer == {
        "status": "error",
        "error": "permission_denied",
        "message": "Only workspace owners and admins can create contexts.",
        "your_role": "member",
        "required_role": "owner or admin",
    }
    assert done.kind_reads == []


# --------------------------------------------- a profile workspace: setup_resource


@pytest.mark.parametrize("plan", [NO_FEATURE, EVERY_FEATURE])
async def test_setup_resource_is_refused(slot_world: SlotWorld, async_engine, plan: str) -> None:
    pair = await make_pair(slot_world, plan)
    before = await stored(pair.maker, pair.workspaces["profile"])
    with side_effects() as effects:
        done = await setup_resource(async_engine, pair, "profile", unique({"resource_id": "new"}))
    assert done.answer == fixed_envelope(*FIXED_CONTEXT_SETTINGS)
    assert_stopped_at_the_kind_read(done)
    assert done.events == ["mcp_tool_refused"]
    assert effects.ran() == []
    assert await stored(pair.maker, pair.workspaces["profile"]) == before


async def test_setup_resource_answers_the_kind_before_the_name_and_the_resource_id(
    slot_world: SlotWorld, async_engine
) -> None:
    taken = f"taken-{uuid4().hex[:8]}"
    pair = await make_pair(slot_world, EVERY_FEATURE)
    async with pair.maker() as db:
        await db.execute(
            update(Context)
            .where(Context.id == pair.contexts["standard"])
            .values(is_public=True, resource_id=taken)
        )
        await db.commit()
    for args in (
        {"name": "Not A Valid Name", "resource_id": f"free-{uuid4().hex[:8]}"},
        {"resource_id": taken},
    ):
        done = await setup_resource(async_engine, pair, "profile", args)
        assert done.answer == fixed_envelope(*FIXED_CONTEXT_SETTINGS)


async def test_setup_resource_answers_the_role_first(slot_world: SlotWorld, async_engine) -> None:
    member = await slot_world.user("member")
    pair = await make_pair(slot_world, EVERY_FEATURE, members={member: "member"})
    done = await setup_resource(
        async_engine, pair, "profile", unique({"resource_id": "new"}), member
    )
    assert done.answer == PERMISSION_DENIED
    assert (done.events, done.cost) == ([], (3, 0))


# ------------------------------------------ setup_connector, without a database


@pytest.mark.parametrize(
    ("raised", "answer"),
    [
        (
            WorkspaceKindRestrictedError("connector_create"),
            {
                "status": "error",
                "error": "conflict",
                "message": "This operation is not available in a workspace of a host profile.",
                "help": KIND_HELP,
                "reason": "workspace_kind",
                "action": "connector_create",
            },
        ),
        (FixedSettingError(["is_public"]), fixed_envelope("is_public")),
        (
            ConflictError("Something else", detail="kept"),
            {
                "status": "error",
                "error": "RES-002",
                "message": "Something else",
                "detail": "kept",
            },
        ),
    ],
)
async def test_setup_connector_answers_a_rule_of_the_kind_as_a_conflict(
    raised: MemoryCloudException, answer: dict[str, Any]
) -> None:
    """The connector service's refusal keeps no REST code; another 409 does."""
    db = AsyncMock()

    async def get_db():
        yield db

    service = MagicMock(provision_connector=AsyncMock(side_effect=raised))
    with (
        patch("db.base.get_db", new=get_db),
        patch(
            "mcp_server.tools.resource._check_owner_admin_role", new=AsyncMock(return_value=None)
        ),
        patch("mcp_server.tools.resource._log_tool_usage", new=AsyncMock()) as usage,
        patch("services.worker_app_identity.WorkerAppIdentityService") as identity,
        patch("services.connector_provisioning.ConnectorProvisioningService", return_value=service),
    ):
        identity.return_value.get_identity = AsyncMock(return_value=None)
        result = await handle_setup_connector(
            {"connector_type": "slack", "resource_id": "slack_general"}, "user-1", uuid4()
        )
    assert json.loads(result[0].text) == answer
    db.rollback.assert_awaited_once()
    assert usage.await_args is not None
    assert usage.await_args.args[2] == "setup_connector"
    assert usage.await_args.args[4] == 409
