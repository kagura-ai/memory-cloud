"""On the default host, a workspace of a host profile answers like a foreign one (#3423).

One account has a standard workspace and one of the profile ``second``; another
account has a workspace of its own. Each call names a workspace, a context or a
memory once of the profile and once of the other account: the answers are
equal, nothing is written and the current workspace stays. The account created
the context and wrote the memory, so the fallback to the owner of a workspace
is covered too. Real credentials through ``api.main.app`` (``_side_world``).
"""

from __future__ import annotations

import asyncio
import re
from collections.abc import AsyncIterator, Callable
from dataclasses import dataclass, replace
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock
from uuid import UUID, uuid4

import pytest
import pytest_asyncio
from sqlalchemy import delete, func, select, text, update

from api.routes import admin_sleep
from auth import management_grants
from auth.api_keys import APIKeyManager
from auth.host_profile_access import add_account_host_profile
from auth.observation_credentials import ObservationCredentialManager
from config.settings import get_settings
from models.auth import APIKey, Context, User, Workspace, WorkspaceMember, WorkspaceRole
from models.memory_access_event import MemoryAccessEvent
from models.sleep import SleepReport
from services import sync_authority
from services.context_service import ContextService
from services.memory_access_event_writer import record_memory_access_event
from services.memory_health_service import MemoryHealthService
from services.permission_service import PermissionService
from services.workspace_service import WorkspaceService
from services.workspace_side import request_side
from tests.auth._host_profiles import SECOND, use_profiles
from tests.integration._side_world import SECOND_URL, Place, SideWorld, side_world, tool_answer
from tests.integration._sign_in_pins import shapes
from tests.integration._slot_world import StatementRecorder
from utils.datetime import utcnow
from utils.exceptions import AuthorizationError, NotFoundException, WorkspaceKindRestrictedError

pytestmark = [pytest.mark.asyncio(loop_scope="session"), pytest.mark.timeout(120)]

KIND_READ = "SELECT workspaces.host_profile_id FROM workspaces WHERE workspaces.id = $1::UUID"


@dataclass
class Sides(SideWorld):
    profile: Place = None  # type: ignore[assignment]


@pytest_asyncio.fixture(loop_scope="session")
async def world(async_engine, monkeypatch) -> AsyncIterator[Sides]:
    use_profiles(monkeypatch, SECOND)
    async with side_world(async_engine, monkeypatch) as made:
        sides = Sides(**made.__dict__)
        sides.profile = await sides.place(sides.account, profile="second")
        yield sides


_ID = re.compile(r"\b[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}\b")


def _neutral(place: Place, response: Any) -> tuple[int, str]:
    body = place.named(response.text)
    return response.status_code, _ID.sub("<id>", body)


async def _rows(world: Sides, *places: Place) -> dict[str, list[Any]]:
    """Every column of what the places hold."""
    found = {}
    async with world.maker() as session:
        for table, column in (
            ("workspaces", "id"),
            ("workspace_members", "workspace_id"),
            ("contexts", "workspace_id"),
            ("memories", "workspace_id"),
            ("api_keys", "workspace_id"),
            ("observation_credentials", "workspace_id"),
            ("sync_authorizations", "workspace_id"),
        ):
            found[table] = list(
                await session.scalars(
                    text(
                        f"SELECT to_jsonb(t) FROM {table} t "  # noqa: S608 - fixed names
                        f"WHERE {column} = ANY(:ws) ORDER BY to_jsonb(t)::text"
                    ),
                    {"ws": [place.workspace for place in places]},
                )
            )
    return found


Call = Callable[[Place, str], tuple[str, str, dict[str, Any] | None]]
#: (method, path, body) of one request that names a place; ``me`` is the account.
REST: dict[str, Call] = {
    "switch": lambda p, me: ("PUT", f"workspaces/{p.workspace}/switch", None),
    "workspace": lambda p, me: ("GET", f"workspaces/{p.workspace}", None),
    "rename": lambda p, me: ("PUT", f"workspaces/{p.workspace}", {"name": "renamed"}),
    "delete": lambda p, me: ("DELETE", f"workspaces/{p.workspace}", None),
    "members": lambda p, me: ("GET", f"workspaces/{p.workspace}/members", None),
    "add a member": lambda p, me: (
        "POST",
        f"workspaces/{p.workspace}/members",
        {"user_id": "nobody", "role": "member"},
    ),
    "remove a member": lambda p, me: ("DELETE", f"workspaces/{p.workspace}/members/{me}", None),
    "workspace stats": lambda p, me: ("GET", f"workspaces/{p.workspace}/stats", None),
    "contexts stats": lambda p, me: ("GET", f"workspaces/{p.workspace}/contexts/stats", None),
    "timeline": lambda p, me: ("GET", f"workspaces/{p.workspace}/memory-timeline", None),
    "context": lambda p, me: ("GET", f"contexts/{p.context}", None),
    "context stats": lambda p, me: ("GET", f"contexts/{p.context}/stats", None),
    "context tags": lambda p, me: ("GET", f"contexts/{p.context}/tags", None),
    "context rename": lambda p, me: ("PUT", f"contexts/{p.context}", {"name": "renamed"}),
    "context delete": lambda p, me: ("DELETE", f"contexts/{p.context}", None),
    "context members": lambda p, me: ("GET", f"contexts/{p.context}/members", None),
    "graph": lambda p, me: ("GET", f"graph/stats?context_id={p.context}", None),
    "recall": lambda p, me: (
        "POST",
        "memory/recall",
        {"query": "summary", "filters": {"context_id": str(p.context)}},
    ),
    "remember": lambda p, me: (
        "POST",
        "memory/remember",
        {
            "summary": "a new summary",
            "content": "c",
            "type": "note",
            "context": {"context_id": str(p.context)},
        },
    ),
    "pinned": lambda p, me: ("POST", "memory/pinned", {"context_id": str(p.context)}),
    "list": lambda p, me: ("GET", f"memory/list?context_id={p.context}", None),
    "reference": lambda p, me: ("POST", "memory/reference", {"memory_id": str(p.memory)}),
    "update": lambda p, me: ("PATCH", f"memory/{p.memory}", {"summary": "a changed summary"}),
    "revisions": lambda p, me: ("GET", f"memory/{p.memory}/revisions", None),
    "explore": lambda p, me: ("POST", "memory/explore", {"memory_id": str(p.memory)}),
    "forget": lambda p, me: ("POST", "memory/forget", {"memory_id": str(p.memory)}),
    "restore": lambda p, me: ("POST", f"memory/{p.memory}/restore", None),
}


async def _credential(world: Sides, kind: str) -> dict[str, str]:
    if kind == "session":
        return world.session()
    plain, _ = await world.key()
    return {"authorization": f"Bearer {plain}"}


async def _ask(
    world: Sides, name: str, place: Place, headers: dict[str, str], base: str = ""
) -> Any:
    method, path, body = REST[name](place, world.account)
    return await world.client.request(method, f"{base}/api/v1/{path}", json=body, headers=headers)


#: Routes of the web UI: they take a session only.
SESSION_ONLY = {
    "switch",
    "workspace",
    "rename",
    "delete",
    "workspace stats",
    "contexts stats",
    "timeline",
    "context members",
}


@pytest.mark.parametrize(
    ("name", "kind"),
    [(name, "session") for name in REST]
    + [(name, "global key") for name in REST if name not in SESSION_ONLY],
)
async def test_a_request_that_names_the_profile_answers_like_a_foreign_one(
    world: Sides, name: str, kind: str
) -> None:
    headers = await _credential(world, kind)
    before = await _rows(world, world.profile, world.foreign, world.standard)
    foreign = await _ask(world, name, world.foreign, headers)
    profile = await _ask(world, name, world.profile, headers)
    if name == "forget":  # answers what it deleted, nothing here
        assert foreign.json()["deleted_count"] == 0
    else:
        assert foreign.status_code in (403, 404), (foreign.status_code, foreign.text)
    assert _neutral(world.profile, profile) == _neutral(world.foreign, foreign)
    assert await _rows(world, world.profile, world.foreign, world.standard) == before
    assert await world.current_workspace() == world.standard.workspace


@pytest.mark.parametrize("name", ["workspace", "context", "recall", "reference", "switch"])
async def test_the_standard_workspace_of_the_account_still_answers(world: Sides, name: str) -> None:
    answer = await _ask(world, name, world.standard, world.session())
    assert answer.status_code == 200, answer.text


TOOLS: dict[str, Callable[[Place], tuple[str, dict[str, Any]]]] = {
    "recall": lambda p: ("recall", {"query": "summary", "context_id": str(p.context)}),
    "remember": lambda p: (
        "remember",
        {"summary": "a new summary", "content": "c", "type": "note", "context_id": str(p.context)},
    ),
    "reference": lambda p: ("reference", {"memory_id": str(p.memory)}),
    "context info": lambda p: ("get_context_info", {"context_id": str(p.context)}),
    "list": lambda p: ("list_contexts", {"workspace_id": str(p.workspace)}),
    "new context": lambda p: (
        "create_context",
        {"name": "new-one", "workspace_id": str(p.workspace)},
    ),
    "update": lambda p: (
        "update_memory",
        {"memory_id": str(p.memory), "context_id": str(p.context), "summary": "a changed summary"},
    ),
    "forget": lambda p: (
        "forget",
        {"memory_id": str(p.memory), "context_id": str(p.context)},
    ),
}


@pytest.mark.parametrize("kind", ["oauth", "global key"])
@pytest.mark.parametrize("name", TOOLS)
async def test_a_tool_that_names_the_profile_answers_like_a_foreign_one(
    world: Sides, name: str, kind: str
) -> None:
    token = await world.token() if kind == "oauth" else (await world.key())[0]
    before = await _rows(world, world.profile, world.foreign, world.standard)
    tool, sent = TOOLS[name](world.foreign)
    foreign = await world.mcp(token, tool, sent)
    tool, sent = TOOLS[name](world.profile)
    profile = await world.mcp(token, tool, sent)
    assert tool_answer(foreign).get("status") != "success", foreign.text
    assert _neutral(world.profile, profile) == _neutral(world.foreign, foreign)
    assert await _rows(world, world.profile, world.foreign, world.standard) == before


@pytest.mark.parametrize("kind", ["oauth", "global key"])
async def test_the_profile_in_the_url_of_the_endpoint_is_refused(world: Sides, kind: str) -> None:
    token = await world.token() if kind == "oauth" else (await world.key())[0]
    answers = [
        _neutral(place, await world.mcp(token, path=f"/mcp/w/{place.workspace}"))
        for place in (world.profile, world.foreign)
    ]
    assert answers[0] == answers[1]
    assert answers[0][0] == 403
    own = await world.mcp(token, path=f"/mcp/w/{world.standard.workspace}")
    assert own.status_code == 200, own.text


async def test_the_lists_hold_the_standard_workspace_only(world: Sides) -> None:
    standard = str(world.standard.workspace)
    web = await world.client.get("/api/v1/workspaces", headers=world.session())
    assert [row["id"] for row in web.json()] == [standard]
    identity = await world.client.get("/api/v1/me/workspaces?limit=1")
    assert [row["workspace_id"] for row in identity.json()["workspaces"]] == [standard]
    assert identity.json()["next_cursor"] is None
    token = await world.token()
    listed = tool_answer(await world.mcp(token, "list_workspaces"))
    assert [row["id"] for row in listed["workspaces"]] == [standard]
    for place in (world.profile, world.foreign):
        access = await world.client.get(f"/api/v1/me/workspaces/{place.workspace}/access")
        assert (access.status_code, access.json()) == (404, {"error": "not_found"})


async def test_a_private_context_and_a_missing_membership_are_refused_too(world: Sides) -> None:
    """The creator and the author fall back to the owner of the workspace."""
    await world.rows.execute(
        update(Context).where(Context.id == world.profile.context).values(is_private=True)
    )
    await world.rows.execute(
        delete(WorkspaceMember).where(WorkspaceMember.workspace_id == world.profile.workspace)
    )
    headers = world.session()
    for name in ("context", "recall", "reference", "update", "forget"):
        profile = await _ask(world, name, world.profile, headers)
        foreign = await _ask(world, name, world.foreign, headers)
        assert _neutral(world.profile, profile) == _neutral(world.foreign, foreign), name
        assert profile.status_code in (403, 404) or profile.json()["deleted_count"] == 0, name


async def test_an_internal_check_over_all_memories_leaves_the_profile_out(world: Sides) -> None:
    async def _reached() -> set[UUID]:
        from models.memory import Memory
        from services.permission_service import reachable_memory_filter

        async with world.maker() as db:
            return set(
                await db.scalars(
                    select(Memory.id).where(await reachable_memory_filter(db, world.account))
                )
            )

    assert {world.standard.memory, world.profile.memory} <= await _reached()
    with request_side("default"):
        reached = await _reached()
    assert world.standard.memory in reached and world.profile.memory not in reached


# --- the current workspace -------------------------------------------------


async def test_a_current_workspace_of_the_profile_reads_as_none(world: Sides) -> None:
    """Each answer equals that of an account with no current workspace."""
    token = await world.token()
    plain, _ = await world.key()
    key = {"authorization": f"Bearer {plain}"}

    async def _answers() -> list[Any]:
        found: list[Any] = []
        for headers in (world.session(), key):
            for path in ("contexts", "workspace/stats", "workspace/usage/current"):
                answer = await world.client.get(f"/api/v1/{path}", headers=headers)
                found.append((path, _neutral(world.profile, answer)))
        me = await world.client.get("/api/v1/auth/me", headers=world.session())
        found.append(me.json().get("current_workspace_id"))
        for tool in ("list_contexts", "list_workspaces"):
            answer = await world.mcp(token, tool)
            found.append((tool, _neutral(world.profile, answer)))
        return found

    await world.select_workspace(world.profile.workspace)
    profile = await _answers()
    assert await world.current_workspace() == world.profile.workspace
    await world.select_workspace(None)
    assert profile == await _answers()
    assert None in profile


async def test_the_services_read_such_a_current_workspace_as_none(world: Sides) -> None:
    await world.select_workspace(world.profile.workspace)
    for side, expected in (("default", None), (None, world.profile.workspace)):
        async with world.maker() as db:
            with request_side(side):
                found = await ContextService(db)._get_user_current_workspace_id(world.account)
        assert found == expected, side


async def test_a_new_standard_workspace_becomes_the_current_one(world: Sides) -> None:
    await world.select_workspace(world.profile.workspace)
    await world.rows.execute(
        update(Workspace)
        .where(Workspace.id == world.standard.workspace)
        .values(deleted_at=utcnow())
    )
    with request_side("default"):
        async with world.maker() as db:
            made = await WorkspaceService(db).create_workspace("second try", world.account)
            made_id = made.id
    assert await world.current_workspace() == made_id


async def _sign_in(world: Sides) -> UUID | None:
    async with world.maker() as db:
        made = await WorkspaceService(db).ensure_personal_workspace(
            world.account, f"{world.account}@example.com"
        )
        return made.id if made else None


async def _standard(world: Sides, *, live: bool | None = None) -> list[UUID]:
    conditions = [
        Workspace.owner_user_id == world.account,
        Workspace.host_profile_id.is_(None),
    ]
    if live:
        conditions.append(Workspace.deleted_at.is_(None))
    async with world.maker() as session:
        return list(await session.scalars(select(Workspace.id).where(*conditions)))


@pytest.mark.parametrize("history", ["live", "never", "deleted"])
@pytest.mark.parametrize("listed", [True, False])
async def test_the_next_sign_in_replaces_it(
    world: Sides, monkeypatch, history: str, listed: bool
) -> None:
    """Whatever the setting says: the rule is about the row."""
    await world.select_workspace(world.profile.workspace)
    if history == "deleted":
        await world.rows.execute(
            update(Workspace)
            .where(Workspace.id == world.standard.workspace)
            .values(deleted_at=utcnow())
        )
    elif history == "never":
        await world.rows.execute(delete(Workspace).where(Workspace.id == world.standard.workspace))
    if not listed:
        use_profiles(monkeypatch)
    answers = await asyncio.gather(_sign_in(world), _sign_in(world))
    current = await world.current_workspace()
    live = await _standard(world, live=True)
    if history == "deleted":
        assert (current, live, answers) == (None, [], [None, None])
        return
    assert live == [current]
    assert set(answers) <= {current, None} and current in answers
    if history == "live":
        assert current == world.standard.workspace


# --- the host of the profile -----------------------------------------------


async def test_on_the_host_of_the_profile_only_its_workspace_is_found(world: Sides) -> None:
    async with world.maker() as session:
        await add_account_host_profile(session, world.account, "second", via="operator")
        await session.commit()
    token = await world.token(profile="second", resource=f"{SECOND_URL}/mcp")

    async def _read(place: Place) -> dict[str, Any]:
        sent = {"memory_id": str(place.memory)}
        return tool_answer(await world.mcp(token, "read_memory", sent, base=SECOND_URL))

    assert (await world.mcp(token, base=SECOND_URL)).status_code == 200
    assert (await _read(world.profile))["status"] == "success"
    outside = [await _read(place) for place in (world.standard, world.foreign)]
    assert outside[0]["status"] == "error"
    for answer in outside:
        answer.pop("correlation_id", None)
    assert outside[0] == outside[1]


# --- the setting -----------------------------------------------------------


@pytest.mark.parametrize("name", ["switch", "context", "recall", "reference", "update", "forget"])
@pytest.mark.parametrize("setting", ["disabled", "emptied"])
async def test_the_answers_without_an_enabled_profile(
    world: Sides, monkeypatch, name: str, setting: str
) -> None:
    """Every path ends in a check of the loaded row, so an emptied setting opens
    no content; a disabled entry changes nothing at all."""
    use_profiles(monkeypatch, *([replace(SECOND, enabled=False)] if setting == "disabled" else []))
    headers = world.session()
    profile = await _ask(world, name, world.profile, headers)
    foreign = await _ask(world, name, world.foreign, headers)
    if setting == "disabled" or name in ("switch", "recall"):
        assert _neutral(world.profile, profile) == _neutral(world.foreign, foreign)


async def test_without_a_side_nothing_is_refused(world: Sides) -> None:
    """A worker or a command calls the services directly."""
    async with world.maker() as db:
        permissions = PermissionService(db)
        await permissions.check_workspace_access(world.account, world.profile.workspace)
        assert await permissions.is_workspace_member(world.account, world.profile.workspace)
        context = await ContextService(db).get_context(world.account, world.profile.context)
        assert context.id == world.profile.context
        listed = await WorkspaceService(db).list_user_workspaces(world.account)
        assert {row.id for row in listed} == {world.standard.workspace, world.profile.workspace}
    with request_side("default"):
        async with world.maker() as db:
            permissions = PermissionService(db)
            with pytest.raises(AuthorizationError) as refused:
                await permissions.check_workspace_access(world.account, world.profile.workspace)
            assert refused.value.reason == "not_a_member"
            assert not await permissions.is_workspace_member(world.account, world.profile.workspace)
            with pytest.raises(NotFoundException):
                await ContextService(db).get_context(world.account, world.profile.context)


async def test_a_session_reads_the_kind_of_a_workspace_once(world: Sides) -> None:
    with request_side("default"), StatementRecorder(world.engine) as recorder:
        async with world.maker() as db:
            service = ContextService(db)
            for _ in range(2):
                await service.get_context(world.account, world.standard.context)
    assert recorder.statements.count(KIND_READ) == 1


# --- credentials that carry their workspace ---------------------------------


def _bound(world: Sides, kind: str) -> dict[str, Any]:
    return {
        "scoped": {"workspace_id": world.profile.workspace},
        "bound": {"bound_context_id": world.profile.context},
        "default context": {"default_context_id": world.profile.context},
    }[kind]


async def _stored_key(world: Sides, monkeypatch, kind: str) -> tuple[str, APIKey]:
    """A key made before the setting listed a profile."""
    await world.rows.execute(
        update(Context).where(Context.id == world.profile.context).values(is_public=True)
    )
    use_profiles(monkeypatch)
    made = await world.key(**_bound(world, kind))
    use_profiles(monkeypatch, SECOND)
    return made


@pytest.mark.parametrize("kind", ["scoped", "bound"])
async def test_a_stored_key_of_the_profile_no_longer_works(
    world: Sides, monkeypatch, kind: str
) -> None:
    plain, row = await _stored_key(world, monkeypatch, kind)
    carried = {"authorization": f"Bearer {plain}"}
    if kind == "scoped":
        sent = {"memory_id": str(world.profile.memory)}
        answer = await world.client.post("/api/v1/memory/reference", json=sent, headers=carried)
        assert (await world.mcp(plain)).status_code == 401
    else:
        path = f"/api/v1/public/{world.profile.context}/search"
        answer = await world.client.post(path, json={"query": "summary"}, headers=carried)
    assert answer.status_code == 401, answer.text

    headers = world.session()
    listed = await world.client.get("/api/v1/config/api-keys", headers=headers)
    public_id = {item["name"]: item["id"] for item in listed.json()}[row.name]
    rotated = await world.client.post(
        f"/api/v1/config/api-keys/{public_id}/regenerate", headers=headers
    )
    assert rotated.status_code == 404, rotated.text
    async with world.maker() as db:
        manager = APIKeyManager(db)
        await manager.hide_key(row.id, world.account)
        assert await manager.revoke_key(row.name, world.account)
        await db.commit()
    removed = await world.client.delete(f"/api/v1/config/api-keys/{public_id}", headers=headers)
    assert removed.status_code in (200, 204), removed.text


@pytest.mark.parametrize("kind", ["scoped", "bound", "default context"])
async def test_no_key_is_made_for_the_profile(world: Sides, kind: str) -> None:
    await world.rows.execute(
        update(Context).where(Context.id == world.profile.context).values(is_public=True)
    )
    async with world.maker() as db:
        with pytest.raises(WorkspaceKindRestrictedError) as refused:
            await APIKeyManager(db).create_key(
                name="refused", user_id=world.account, **_bound(world, kind)
            )
        assert refused.value.details["action"] == "api_key_create"
        await db.commit()
        made = await db.scalar(
            select(func.count()).select_from(APIKey).where(APIKey.user_id == world.account)
        )
        assert made == 0


async def test_a_key_with_such_a_default_context_answers_like_a_foreign_one(world: Sides) -> None:
    answers = []
    for place in (world.profile, world.foreign):
        answer = await world.client.post(
            "/api/v1/config/api-keys",
            json={"name": "k", "default_context_id": str(place.context)},
            headers=world.session(),
        )
        answers.append(_neutral(place, answer))
    assert answers[0] == answers[1] and answers[0][0] == 404


async def _observe(world: Sides, place: Place) -> tuple[UUID, str]:
    async with world.maker() as db:
        row, secret = await ObservationCredentialManager(db).create(
            place.workspace, name="o", resource_pk=None, ttl_days=None, created_by=world.account
        )
        await db.commit()
        return row.id, secret


async def test_an_observation_credential_of_the_profile(world: Sides, monkeypatch) -> None:
    monkeypatch.setattr(get_settings(), "observability_api_enabled", True)
    _, stored = await _observe(world, world.profile)
    _, standard = await _observe(world, world.standard)

    async def _use(secret: str) -> int:
        answer = await world.client.get(
            "/api/v1/observability/capabilities", headers={"authorization": f"Bearer {secret}"}
        )
        return answer.status_code

    assert await _use(stored) == 401
    assert await _use(standard) == 200
    use_profiles(monkeypatch)
    assert await _use(stored) == 200


# --- parts that ask no member through the routes above ----------------------


async def test_synchronization_of_an_owner(world: Sides, monkeypatch) -> None:
    principal = SimpleNamespace(
        user_id=world.account, client_id="c", token_hash="t", scope="s", assert_live=lambda: None
    )
    monkeypatch.setattr(sync_authority, "load_sync_identity", AsyncMock(return_value=principal))

    async def _enter(place: Place, who: Any) -> UUID:
        async with world.maker() as db:
            async with sync_authority.sync_authority(db, place.workspace, who) as authority:
                return authority.workspace.id

    with request_side("default"):
        with pytest.raises(NotFoundException) as refused:
            await _enter(world.profile, principal)
        with pytest.raises(NotFoundException) as foreign:
            await _enter(world.foreign, principal)
        assert str(refused.value) == str(foreign.value)
        # The internal service acts for no member.
        assert await _enter(world.profile, None) == world.profile.workspace
    assert await _enter(world.profile, principal) == world.profile.workspace


async def test_a_management_grant_of_the_profile(world: Sides) -> None:
    await world.rows.execute(
        update(Workspace).where(Workspace.id == world.profile.workspace).values(plan_name="promax")
    )
    grant = SimpleNamespace(
        workspace_id=world.profile.workspace,
        created_by=world.account,
        resource_pk=uuid4(),
        context_id=world.profile.context,
        endpoint_id=uuid4(),
    )

    async def _message() -> str:
        async with world.maker() as db:
            with pytest.raises(AuthorizationError) as refused:
                await management_grants.current_binding(db, grant)  # type: ignore[arg-type]
            return refused.value.message

    with request_side("default"):
        assert await _message() == "Resource management unavailable"
    assert await _message() == "Resource binding changed"


async def test_the_health_of_the_memories_leaves_the_profile_out(world: Sides) -> None:
    async def _scope() -> str:
        async with world.maker() as db:
            return str(await MemoryHealthService(db)._resolve_caller_scope(world.account))

    assert str(world.profile.workspace) in await _scope()
    with request_side("default"):
        scope = await _scope()
    assert str(world.profile.workspace) not in scope
    assert str(world.standard.workspace) in scope


@pytest.mark.parametrize("side", ["default", None])
async def test_an_audit_row_falls_back_to_a_current_workspace_in_scope(
    world: Sides, side: str | None
) -> None:
    async def _written(place: Place) -> int:
        await world.select_workspace(place.workspace)
        with request_side(side):
            await record_memory_access_event(
                user_id=world.account,
                principal_type="session",
                operation="reference",
                outcome="denied",
                surface="rest",
                require_live_user=True,
            )
        async with world.maker() as db:
            return await db.scalar(
                select(func.count())
                .select_from(MemoryAccessEvent)
                .where(MemoryAccessEvent.workspace_id == place.workspace)
            )

    assert await _written(world.standard) == 1
    assert await _written(world.profile) == (0 if side else 1)


async def test_a_batch_an_administrator_starts_does_not_look_at_the_side(world: Sides) -> None:
    """The task keeps the side of the request that started it."""

    async def _run(side: str | None) -> tuple[Any, ...]:
        report_id = uuid4()
        async with world.maker() as db:
            db.add(
                SleepReport(
                    id=report_id,
                    user_id=world.account,
                    workspace_id=str(world.profile.workspace),
                    context_id=str(world.profile.context),
                    status="running",
                )
            )
            await db.commit()
        job = (report_id, str(world.profile.workspace), str(world.profile.context))
        with StatementRecorder(world.engine) as recorder:
            with request_side(side):
                admin_sleep._start_sleep_batch([job], world.account)
            await asyncio.gather(*admin_sleep._IN_FLIGHT_BATCHES)
        async with world.maker() as db:
            report = await db.get(SleepReport, report_id)
            assert report is not None
            outcome = (report.status, report.error_message)
            await db.delete(report)
            await db.commit()
        return (*outcome, set(shapes(recorder.statements)))

    with_side, without = await _run("default"), await _run(None)
    assert with_side == without
    assert with_side[0] == "completed"


async def test_an_administrator_still_meets_the_kind(world: Sides, monkeypatch) -> None:
    """The refusal of an operation is the one that names the kind."""
    admin = await world.rows.user("adm")
    await world.rows.execute(update(User).where(User.user_id == admin).values(role="admin"))
    async with world.maker() as db:
        service = WorkspaceService(db)
        with request_side("default"), pytest.raises(WorkspaceKindRestrictedError) as refused:
            await service.add_member(
                workspace_id=world.profile.workspace,
                user_id=admin,
                role=WorkspaceRole.MEMBER,
                invited_by=admin,
            )
    assert refused.value.details["action"] == "member_add"


async def test_the_view_of_an_administrator_keeps_the_contexts(world: Sides) -> None:
    """What the account has is shown whole, whatever the host."""
    admin = await world.rows.user("adm")
    await world.rows.execute(update(User).where(User.user_id == admin).values(role="admin"))
    sid = world.sessions.create_session(
        {
            "sub": admin,
            "user_id": admin,
            "email": f"{admin}@example.com",
            "name": "A",
            "role": "admin",
        },
        amr="pwd",
    )
    from auth.session import SESSION_COOKIE_NAME

    answer = await world.client.get(
        f"/api/v1/admin/users/{world.account}", headers={"cookie": f"{SESSION_COOKIE_NAME}={sid}"}
    )
    assert answer.status_code == 200, answer.text
    for place in (world.standard, world.profile):
        assert str(place.workspace) in answer.text
        assert str(place.context) in answer.text
