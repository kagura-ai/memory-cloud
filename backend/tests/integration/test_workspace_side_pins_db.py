"""Statements and answers on standard workspaces with no host profile, as literals (#3423).

Recorded before a workspace was bound to the host of its profile, and not
edited to follow a change. ``HOST_PROFILES`` is empty. Each row holds the
status, the body with the ids of the run named and the shapes of the SQL
statements in order. ``KIND_STATEMENTS`` counts those that look at the kind of
a workspace: none, except where a path always had one.
"""

from __future__ import annotations

import json
import re
from collections.abc import AsyncIterator, Awaitable, Callable
from typing import Any
from uuid import UUID

import pytest
import pytest_asyncio
from sqlalchemy import update

from auth.api_keys import APIKeyManager, bound_key_owner_holds_context_workspace
from auth.observation_credentials import ObservationCredentialManager
from models.auth import Context
from services.workspace_service import WorkspaceService
from tests.auth._host_profiles import use_profiles
from tests.integration._side_world import SideWorld, side_world
from tests.integration._sign_in_pins import shapes
from tests.integration._slot_world import StatementRecorder

pytestmark = [pytest.mark.asyncio(loop_scope="session"), pytest.mark.timeout(60)]


@pytest_asyncio.fixture(loop_scope="session")
async def world(async_engine, monkeypatch) -> AsyncIterator[SideWorld]:
    use_profiles(monkeypatch)
    async with side_world(async_engine, monkeypatch) as made:
        yield made


Path = Callable[[SideWorld], Awaitable[Callable[[], Awaitable[Any]]]]
Seen = tuple[Any, list[str]]
PATHS: dict[str, Path] = {}

_KIND_TEST = re.compile(r"workspaces(_\d+)?\.host_profile_id (IS|=)")
_TIME = re.compile(r"\d{4}-\d\d-\d\dT[\d:.]+Z?")
_VERSION = re.compile(r'"version": ?"[^"]+"')
_NAME = re.compile(r"\bturns[-_][0-9a-f]{8}\b")
_UUID = re.compile(r"\b[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}\b")


def path(name: str) -> Callable[[Path], Path]:
    """Register ``prepare``: it sets a path up and returns the call to record."""

    def _add(prepare: Path) -> Path:
        PATHS[name] = prepare
        return prepare

    return _add


def _named(world: SideWorld, text: str) -> str:
    for place, label in ((world.standard, "own"), (world.foreign, "foreign")):
        text = place.named(text).replace("<workspace>", f"<{label}>")
    text = text.replace(world.account, "<account>").replace(world.other, "<other>")
    text = _VERSION.sub('"version": "<version>"', text)
    return _UUID.sub("<uuid>", _NAME.sub("<name>", _TIME.sub("<time>", text)))


def _answer(world: SideWorld, answer: Any) -> Any:
    """Status and named body of a response; the text of a tool's answer as its object."""
    if not hasattr(answer, "status_code"):
        return answer
    body = json.loads(_named(world, answer.text))
    if isinstance(body, dict) and "content" in (body.get("result") or {}):
        body = json.loads(body["result"]["content"][0]["text"])
    return answer.status_code, body


def _rest(method: str, url: str, *, signed_in: bool = True, place: str = "standard") -> Path:
    async def _prepare(world: SideWorld) -> Callable[[], Awaitable[Any]]:
        headers = world.session() if signed_in else {}
        target = url.format(ws=getattr(world, place).workspace)
        return lambda: world.client.request(method, target, headers=headers)

    return _prepare


for _place in ("standard", "foreign"):
    PATHS[f"switch, {_place}"] = _rest("PUT", "/api/v1/workspaces/{ws}/switch", place=_place)
    PATHS[f"access, {_place}"] = _rest(
        "GET", "/api/v1/me/workspaces/{ws}/access", signed_in=False, place=_place
    )
PATHS["workspaces"] = _rest("GET", "/api/v1/workspaces")
PATHS["workspaces of the identity"] = _rest("GET", "/api/v1/me/workspaces", signed_in=False)


@path("mcp, list_workspaces")
async def _mcp_list(world: SideWorld) -> Callable[[], Awaitable[Any]]:
    token = await world.token()
    return lambda: world.mcp(token, "list_workspaces")


@path("mcp, the current workspace")
async def _mcp_current(world: SideWorld) -> Callable[[], Awaitable[Any]]:
    token = await world.token()
    return lambda: world.mcp(token)


@path("mcp, own workspace in the URL")
async def _mcp_own(world: SideWorld) -> Callable[[], Awaitable[Any]]:
    token = await world.token()
    return lambda: world.mcp(token, path=f"/mcp/w/{world.standard.workspace}")


@path("mcp, foreign workspace in the URL")
async def _mcp_foreign(world: SideWorld) -> Callable[[], Awaitable[Any]]:
    token = await world.token()
    return lambda: world.mcp(token, path=f"/mcp/w/{world.foreign.workspace}")


def _bound(world: SideWorld) -> dict[str, dict[str, Any]]:
    return {
        "global": {},
        "scoped": {"workspace_id": world.standard.workspace},
        "bound": {"bound_context_id": world.standard.context},
        "with a default": {"default_context_id": world.standard.context},
    }


def _create_key(kind: str) -> Path:
    async def _prepare(world: SideWorld) -> Callable[[], Awaitable[Any]]:
        await _publish(world)

        async def _call() -> str:
            async with world.maker() as db:
                await APIKeyManager(db).create_key(
                    name="pin", user_id=world.account, **_bound(world)[kind]
                )
                await db.rollback()
            return "created"

        return _call

    return _prepare


def _verify_key(kind: str) -> Path:
    async def _prepare(world: SideWorld) -> Callable[[], Awaitable[Any]]:
        await _publish(world)
        plain, _ = await world.key(**_bound(world)[kind])

        async def _call() -> Any:
            async with world.maker() as db:
                verified = await APIKeyManager(db).verify_key(plain)
                await db.rollback()
            assert verified is not None
            return (
                verified.workspace_id == world.standard.workspace,
                verified.bound_context_id == world.standard.context,
            )

        return _call

    return _prepare


for _kind in ("global", "scoped", "bound", "with a default"):
    PATHS[f"create a key, {_kind}"] = _create_key(_kind)
    PATHS[f"verify a key, {_kind}"] = _verify_key(_kind)


async def _publish(world: SideWorld) -> None:
    await world.rows.execute(
        update(Context).where(Context.id == world.standard.context).values(is_public=True)
    )


@path("verify the owner of a bound key")
async def _bound_owner(world: SideWorld) -> Callable[[], Awaitable[Any]]:
    async def _call() -> bool:
        async with world.maker() as db:
            return await bound_key_owner_holds_context_workspace(
                db, user_id=world.account, context_id=world.standard.context
            )

    return _call


@path("verify an observation credential")
async def _observe(world: SideWorld) -> Callable[[], Awaitable[Any]]:
    async with world.maker() as db:
        _, secret = await ObservationCredentialManager(db).create(
            world.standard.workspace,
            name="pin",
            resource_pk=None,
            ttl_days=None,
            created_by=world.account,
        )
        await db.commit()

    async def _call() -> Any:
        async with world.maker() as db:
            scope = await ObservationCredentialManager(db).verify(secret)
            await db.rollback()
        assert scope is not None
        return scope.workspace_id == world.standard.workspace, scope.kind

    return _call


def _create_workspace(current: bool) -> Path:
    """The answer: whether the new workspace is the current one afterwards."""

    async def _prepare(world: SideWorld) -> Callable[[], Awaitable[Any]]:
        if not current:
            await world.select_workspace(None)

        async def _call() -> UUID:
            async with world.maker() as db:
                made = await WorkspaceService(db).create_workspace("pin", world.account)
                return made.id

        return _call

    return _prepare


PATHS["create a workspace beside a current one"] = _create_workspace(True)
PATHS["create a workspace without a current one"] = _create_workspace(False)
# The pending referral grants go to the oldest standard workspace of the owner.
KIND_STATEMENTS = {
    "create a workspace beside a current one": 1,
    "create a workspace without a current one": 1,
}


@path("sign-in with a live current workspace")
async def _sign_in(world: SideWorld) -> Callable[[], Awaitable[Any]]:
    async def _call() -> Any:
        async with world.maker() as db:
            return await WorkspaceService(db).ensure_personal_workspace(
                world.account, f"{world.account}@example.com"
            )

    return _call


async def _record(world: SideWorld, name: str) -> Seen:
    call = await PATHS[name](world)
    with StatementRecorder(world.engine) as recorder:
        answer = await call()
    asking = [
        statement
        for statement in recorder.statements
        if _KIND_TEST.search(statement)
        or statement.startswith("SELECT workspaces.host_profile_id FROM")
    ]
    assert len(asking) == KIND_STATEMENTS.get(name, 0), asking
    if isinstance(answer, UUID):
        answer = await world.current_workspace() == answer
    return _answer(world, answer), shapes(recorder.statements)


EXPECTED: dict[str, Seen] = {
    "switch, standard": (
        (200, {"status": "ok", "workspace_id": "<own>"}),
        ["SELECT workspaces", "SELECT workspaces", "SELECT workspace_members", "SELECT users"],
    ),
    "access, standard": (
        (
            200,
            {
                "resource": None,
                "subject": "<account>",
                "workspace_id": "<own>",
                "workspace_permissions": {"billing.manage": True, "usage.read": True},
                "workspace_role": "owner",
            },
        ),
        ["SELECT workspaces", "SELECT workspace_members", "SELECT workspaces"],
    ),
    "switch, foreign": (
        (403, {"details": {}, "error": "AUTH-101", "message": "Insufficient permissions"}),
        ["SELECT workspaces", "SELECT workspaces", "SELECT workspace_members"],
    ),
    "access, foreign": (
        (404, {"error": "not_found"}),
        ["SELECT workspaces", "SELECT workspace_members"],
    ),
    "workspaces": (
        (
            200,
            [
                {
                    "analyses_enabled": False,
                    "context_count": 1,
                    "created_at": "<time>",
                    "current_user_role": "owner",
                    "description": None,
                    "id": "<own>",
                    "kind": "standard",
                    "max_contexts": 20,
                    "member_count": 1,
                    "name": "<name>",
                    "owner_user_id": "<account>",
                    "plan_name": "pro",
                    "slot_suspended": False,
                }
            ],
        ),
        [
            "SELECT workspaces",
            "SELECT workspaces",
            "SELECT contexts",
            "SELECT workspace_members",
            "SELECT memories",
            "SELECT workspace_members",
        ],
    ),
    "workspaces of the identity": (
        (
            200,
            {
                "next_cursor": None,
                "subject": "<account>",
                "workspaces": [
                    {"name": "<name>", "workspace_id": "<own>", "workspace_role": "owner"}
                ],
            },
        ),
        ["SELECT workspaces"],
    ),
    "mcp, list_workspaces": (
        (
            200,
            {
                "status": "success",
                "total": 1,
                "workspaces": [
                    {
                        "current": True,
                        "id": "<own>",
                        "name": "<name>",
                        "role": "owner",
                        "usable": True,
                    }
                ],
            },
        ),
        [
            "SELECT oauth_tokens",
            "SELECT oauth_grant_settings",
            "SELECT users",
            "SELECT workspaces",
            "INSERT usage_stats",
        ],
    ),
    "mcp, the current workspace": (
        (
            200,
            {
                "id": 4,
                "jsonrpc": "2.0",
                "result": {
                    "_meta": {
                        "io.modelcontextprotocol/serverInfo": {
                            "name": "kagura-memory-cloud",
                            "version": "<version>",
                        }
                    },
                    "resultType": "complete",
                },
            },
        ),
        ["SELECT oauth_tokens", "SELECT oauth_grant_settings", "SELECT users"],
    ),
    "mcp, own workspace in the URL": (
        (
            200,
            {
                "id": 4,
                "jsonrpc": "2.0",
                "result": {
                    "_meta": {
                        "io.modelcontextprotocol/serverInfo": {
                            "name": "kagura-memory-cloud",
                            "version": "<version>",
                        }
                    },
                    "resultType": "complete",
                },
            },
        ),
        [
            "SELECT oauth_tokens",
            "SELECT oauth_grant_settings",
            "SELECT users",
            "SELECT workspace_members",
        ],
    ),
    "mcp, foreign workspace in the URL": (
        (
            403,
            {
                "error": "access_denied",
                "error_description": "You are not a member of this workspace.",
            },
        ),
        [
            "SELECT oauth_tokens",
            "SELECT oauth_grant_settings",
            "SELECT users",
            "SELECT workspace_members",
        ],
    ),
    "create a key, global": ("created", ["SELECT api_keys", "INSERT api_keys"]),
    "verify a key, global": ((False, False), ["SELECT api_keys", "UPDATE api_keys"]),
    "create a key, scoped": ("created", ["SELECT api_keys", "INSERT api_keys"]),
    "verify a key, scoped": (
        (True, False),
        ["SELECT api_keys", "SELECT workspaces", "UPDATE api_keys"],
    ),
    "create a key, bound": ("created", ["SELECT contexts", "SELECT api_keys", "INSERT api_keys"]),
    "verify a key, bound": ((False, True), ["SELECT api_keys", "UPDATE api_keys"]),
    "create a key, with a default": ("created", ["SELECT api_keys", "INSERT api_keys"]),
    "verify a key, with a default": ((False, False), ["SELECT api_keys", "UPDATE api_keys"]),
    "verify the owner of a bound key": (True, ["SELECT contexts"]),
    "verify an observation credential": (
        (True, "workspace"),
        ["SELECT observation_credentials", "UPDATE observation_credentials"],
    ),
    "create a workspace beside a current one": (
        False,
        [
            "SELECT users FOR UPDATE",
            "INSERT workspaces",
            "INSERT workspace_members",
            "SELECT users",
            "SELECT workspaces",
            "SELECT workspaces",
            "SELECT referral_grants",
        ],
    ),
    "create a workspace without a current one": (
        True,
        [
            "SELECT users FOR UPDATE",
            "INSERT workspaces",
            "INSERT workspace_members",
            "SELECT users",
            "UPDATE users",
            "SELECT workspaces",
            "SELECT workspaces",
            "SELECT referral_grants",
        ],
    ),
    "sign-in with a live current workspace": (None, ["SELECT users"]),
}


@pytest.mark.parametrize("name", PATHS)
async def test_a_path_on_a_standard_workspace(world: SideWorld, name: str) -> None:
    assert await _record(world, name) == EXPECTED[name]
