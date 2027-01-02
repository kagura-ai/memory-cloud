"""Reading one's own data with a web session on an additional host profile.

Every request goes through ``api.main.app`` with real credentials and rows
(``_side_world``). The account has a standard workspace, which is its current
one, a workspace of the profile ``second`` and one of the profile ``third``;
another account has one of ``second`` too. All data is made up.
"""

from __future__ import annotations

import json
from collections.abc import AsyncIterator
from dataclasses import dataclass, replace
from datetime import datetime, timedelta
from typing import Any
from unittest.mock import AsyncMock
from uuid import UUID, uuid4

import httpx
import pytest
import pytest_asyncio
from sqlalchemy import delete, event, text, update
from sqlalchemy.exc import OperationalError

from auth.host_profile_access import add_account_host_profile
from auth.session import SESSION_COOKIE_NAME
from config.host_profiles import WorkspaceAllocation
from models.auth import Context, Workspace, WorkspaceMember
from models.measurement import Measurement
from models.memory import Memory
from services import quota_service
from services.memory_versions import record_edit, versioned_snapshot
from services.permission_service import PermissionService
from tests._tag_group_cases import CASES, ROWS
from tests.auth._host_profiles import SECOND, THIRD, use_profiles
from tests.integration._side_world import DEFAULT, Place, SideWorld, side_world, tool_answer
from utils.datetime import utcnow
from utils.exceptions import RedisError

pytestmark = [pytest.mark.asyncio(loop_scope="session"), pytest.mark.timeout(120)]

HERE = "https://second.example.org"
ISSUER = "https://issuer.second.example.org"
ALIAS = "https://alias.second.example.org"
THERE = "https://third.example.net"
#: Two origins, a further name, and a name of its own for the first context.
PROFILE = replace(
    SECOND,
    hosts=("second.example.org", "issuer.second.example.org", "alias.second.example.org"),
    oauth_issuer=ISSUER,
    workspace=WorkspaceAllocation(initial_context_name="notes"),
)
UNKNOWN = {"error": "HTTP-404", "message": "Not Found", "details": {}}
MINE = "msrc_" + "a" * 22
OTHER = "msrc_" + "b" * 22


@dataclass
class Reads(SideWorld):
    mine: Place = None  # type: ignore[assignment]
    #: The workspace of the account on the other additional profile.
    third: Place = None  # type: ignore[assignment]
    #: The workspace of another account on the same profile.
    theirs: Place = None  # type: ignore[assignment]

    def cookie(self, profile: str = "second", user: str = "") -> dict[str, str]:
        account = user or self.account
        sid = self.sessions.create_session(
            {
                "sub": account,
                "user_id": account,
                "email": f"{account}@example.com",
                "name": "A Person",
                "role": "user",
            },
            amr="pwd",
            host_profile=profile,
        )
        return {"cookie": f"{SESSION_COOKIE_NAME}={sid}"}

    async def send(
        self,
        method: str,
        path: str,
        headers: dict[str, str] | None = None,
        *,
        base: str = HERE,
        **kwargs: Any,
    ) -> httpx.Response:
        return await self.client.request(
            method,
            f"{base}/api/v1/{path}",
            headers=self.cookie() if headers is None else headers,
            **kwargs,
        )

    async def get(self, path: str, **params: Any) -> Any:
        """The body of a successful read with a session of the profile."""
        answer = await self.send("GET", path, params=params)
        assert answer.status_code == 200, answer.text
        return answer.json()

    async def measure(
        self, place: Place, value: float, at: datetime, *, metric: str = "weight", **fields: Any
    ) -> UUID:
        row = Measurement(
            id=uuid4(),
            context_id=place.context,
            memory_id=place.memory,
            metric=metric,
            value=value,
            measured_at=at,
            **fields,
        )
        async with self.maker() as session:
            session.add(row)
            await session.commit()
        return row.id


def _calls(place: Place) -> dict[str, tuple[str, str, dict[str, Any]]]:
    """The eight reads, those that take an id with the ones of ``place``."""
    context = f"contexts/{place.context}"
    return {
        "contexts": ("GET", "contexts", {}),
        "list": ("GET", "memory/list", {"params": {"context_id": str(place.context)}}),
        "reference": ("POST", "memory/reference", {"json": {"memory_id": str(place.memory)}}),
        "tags": ("GET", f"{context}/tags", {}),
        "measurements": ("GET", f"{context}/measurements", {}),
        "metrics": ("GET", f"{context}/measurements/metrics", {}),
        "series": (
            "GET",
            f"{context}/measurements/series",
            {"params": {"metric": "weight", "unit": "kg"}},
        ),
        "usage": ("GET", "workspace/usage/current", {}),
    }


READS = ["contexts", "list", "reference", "tags", "measurements", "metrics", "series", "usage"]
WITH_ID = [name for name in READS if name not in ("contexts", "usage")]


@pytest_asyncio.fixture(loop_scope="session")
async def world(async_engine, monkeypatch) -> AsyncIterator[Reads]:
    use_profiles(monkeypatch, PROFILE, THIRD)
    async with side_world(async_engine, monkeypatch) as made:
        reads = Reads(**made.__dict__)
        reads.mine = await reads.place(reads.account, profile="second")
        reads.third = await reads.place(reads.account, profile="third")
        reads.theirs = await reads.place(reads.other, profile="second")
        async with reads.maker() as session:
            for user, profile in (
                (reads.account, "second"),
                (reads.account, "third"),
                (reads.other, "second"),
            ):
                await add_account_host_profile(session, user, profile, via="operator")
            await session.commit()
        yield reads


# --- who may read, and where --------------------------------------------------------------------


@pytest.mark.parametrize("name", READS)
async def test_a_read_is_served_on_the_browser_host_only(world: Reads, name: str) -> None:
    method, path, sent = _calls(world.mine)[name]
    answer = await world.send(method, path, **sent)
    assert answer.status_code == 200, answer.text
    assert answer.headers["cache-control"] == "no-store"
    for base in (ISSUER, ALIAS):
        closed = await world.send(method, path, base=base, **sent)
        assert (closed.status_code, closed.json()) == (404, UNKNOWN)
    for wrong_method, wrong_path in (
        (method, f"{path}/"),
        ("DELETE", path),
        ("PUT", path),
        (method, path.replace("/", "//", 1) if "/" in path else f"/{path}"),
    ):
        closed = await world.send(wrong_method, wrong_path, **sent)
        assert (closed.status_code, closed.json()) == (404, UNKNOWN), (wrong_method, wrong_path)
    if str(world.mine.context) in path:
        another_spelling = path.replace(str(world.mine.context), str(world.mine.context).upper())
        closed = await world.send(method, another_spelling, **sent)
        assert (closed.status_code, closed.json()) == (404, UNKNOWN)


@pytest.mark.parametrize("name", READS)
async def test_only_a_live_session_of_this_host_is_a_credential(world: Reads, name: str) -> None:
    method, path, sent = _calls(world.mine)[name]
    key, _row = await world.key()
    bearers = [
        {"authorization": f"Bearer {key}"},
        {"authorization": f"Bearer {await world.token()}"},
        {
            "authorization": "Bearer "
            + await world.token(profile="second", resource=f"{ISSUER}/mcp")
        },
    ]
    refused: list[dict[str, str]] = [
        {},
        {"cookie": f"{SESSION_COOKIE_NAME}=not-a-session"},
        world.session(),
        world.cookie("third"),
        *bearers,
        # A bearer never falls back to the cookie sent along.
        *(bearer | world.cookie() for bearer in bearers),
    ]
    for headers in refused:
        answer = await world.send(method, path, headers, **sent)
        # The list of contexts says to an access token that it takes a session only.
        token = headers.get("authorization") in {b["authorization"] for b in bearers[1:]}
        expected = 403 if name == "contexts" and token else 401
        assert answer.status_code == expected, (headers.keys(), answer.text)
        assert answer.headers["cache-control"] == "no-store"
    # Nor is the session of the profile one elsewhere.
    for base in (DEFAULT, THERE):
        answer = await world.send(method, path, world.cookie(), base=base, **sent)
        assert answer.status_code == 401


async def test_an_authorization_header_of_another_form_is_no_credential(world: Reads) -> None:
    key, _row = await world.key()
    for value in ("Basic dTpw", f"bearer {key}", key):
        header = {"authorization": value}
        assert (await world.send("GET", "memory/list", header)).status_code == 401
        answer = await world.send("GET", "memory/list", header | world.cookie())
        assert answer.status_code == 200
        assert [item["id"] for item in answer.json()["memories"]] == [str(world.mine.memory)]


async def test_the_right_to_use_the_profile_is_asked_every_time(world: Reads, monkeypatch) -> None:
    cookie = world.cookie()
    assert (await world.send("GET", "contexts", cookie)).status_code == 200
    await world.rows.execute(
        text("DELETE FROM account_host_profiles WHERE user_id = :u AND host_profile = 'second'"),
        {"u": world.account},
    )
    for method, path, sent in _calls(world.mine).values():
        assert (await world.send(method, path, cookie, **sent)).status_code == 401
    monkeypatch.setattr(
        "auth.host_profile_access._account_rows", AsyncMock(side_effect=OSError("down"))
    )
    for method, path, sent in _calls(world.mine).values():
        answer = await world.send(method, path, cookie, **sent)
        assert (answer.status_code, answer.json()["error"]) == (503, "AUTH-304")


@pytest.mark.parametrize("name", WITH_ID)
async def test_an_id_from_elsewhere_is_an_unknown_one(world: Reads, name: str) -> None:
    nowhere = Place(uuid4(), uuid4(), uuid4())
    answers = []
    for place in (nowhere, world.standard, world.foreign, world.third, world.theirs):
        method, path, sent = _calls(place)[name]
        answer = await world.send(method, path, **sent)
        answers.append((answer.status_code, place.named(answer.text)))
    assert answers[0][0] == 404
    assert "Not Found" not in answers[0][1], "the route itself is closed"
    assert answers == [answers[0]] * 5


async def test_a_filter_from_elsewhere_finds_nothing(world: Reads) -> None:
    await world.rows.memory(world.standard.context, source_ref=OTHER, tags=["elsewhere"])
    await world.rows.memory(world.theirs.context, source_ref=OTHER, tags=["elsewhere"])
    for query in ({"source_ref": OTHER}, {"tags": "elsewhere"}):
        found = await world.get("memory/list", **query)
        assert found == {"memories": [], "total": 0, "has_more": False}
    everything = await world.get("memory/list")
    assert [item["id"] for item in everything["memories"]] == [str(world.mine.memory)]
    rows = await world.get(
        f"contexts/{world.mine.context}/measurements", memory_id=str(world.theirs.memory)
    )
    assert rows["measurements"] == []


async def test_a_membership_in_another_workspace_of_the_profile_opens_nothing(
    world: Reads,
) -> None:
    """The reads stay in the account's own workspace, not in all it is a member of."""
    await world.rows.member(world.theirs.workspace, world.account, role="admin")
    await world.rows.memory(
        world.theirs.context, user_id=world.account, source_ref=OTHER, tags=["elsewhere"]
    )
    await world.measure(world.theirs, 70, utcnow() - timedelta(hours=1), unit="kg")
    nowhere = Place(uuid4(), uuid4(), uuid4())
    for name in WITH_ID:
        answers = []
        for place in (nowhere, world.theirs):
            method, path, sent = _calls(place)[name]
            answer = await world.send(method, path, **sent)
            answers.append((answer.status_code, place.named(answer.text)))
        assert answers[0][0] == 404
        assert answers[1] == answers[0], name
    everything = await world.get("memory/list")
    assert [item["id"] for item in everything["memories"]] == [str(world.mine.memory)]
    assert everything["total"] == 1
    contexts = await world.get("contexts")
    assert [item["id"] for item in contexts["contexts"]] == [str(world.mine.context)]
    usage = await world.get("workspace/usage/current")
    assert usage["workspace_id"] == str(world.mine.workspace)
    assert (_meters(usage)["memories"][0], _meters(usage)["contexts"][0]) == (1, 1)


@pytest.mark.parametrize("gone", ["deleted", "no-owner-membership"])
@pytest.mark.parametrize("name", READS)
async def test_without_a_workspace_of_the_profile_nothing_is_read(
    world: Reads, name: str, gone: str
) -> None:
    if gone == "deleted":
        statement: Any = (
            update(Workspace)
            .where(Workspace.id == world.mine.workspace)
            .values(deleted_at=utcnow())
        )
    else:
        statement = delete(WorkspaceMember).where(
            WorkspaceMember.workspace_id == world.mine.workspace
        )
    await world.rows.execute(statement)
    for place in (world.mine, world.standard):
        method, path, sent = _calls(place)[name]
        answer = await world.send(method, path, **sent)
        assert (answer.status_code, answer.json()["error"]) == (404, "RES-001")
        assert answer.headers["cache-control"] == "no-store"
    bare = await world.send("GET", "memory/list")
    assert bare.status_code == 404
    assert await world.current_workspace() == world.standard.workspace


async def test_no_answer_carries_the_account_or_its_address(world: Reads) -> None:
    await world.rows.execute(
        update(Memory)
        .where(Memory.id == world.mine.memory)
        .values(
            details={"external_id": "ext-1", "observed_at": "2030-01-01"},
            context={"channel": "channel-1"},
            source_uri="https://source.example.test/1",
            tags=["a"],
        )
    )
    await world.measure(world.mine, 70, utcnow() - timedelta(hours=1), unit="kg")
    for name, (method, path, sent) in _calls(world.mine).items():
        answer = await world.send(method, path, **sent)
        assert answer.status_code == 200, answer.text
        body = answer.text
        for hidden in (
            world.account,
            "@example.com",
            "ext-1",
            "channel-1",
            "source.example.test",
            str(world.standard.workspace),
        ):
            assert hidden not in body, (name, hidden)


async def test_the_limits_are_those_of_the_workspace_of_the_profile(world: Reads) -> None:
    await world.rows.execute(
        update(Workspace).where(Workspace.id == world.mine.workspace).values(plan_name="free")
    )
    answer = await world.send("GET", "memory/list")
    assert answer.status_code == 200
    assert answer.headers["x-ratelimit-limit"] == "100"
    day = utcnow().date().isoformat()
    await world.redis.set(f"quota:ws:{world.mine.workspace}:mcp:{day}", 10**6)
    refused = await world.send("GET", "memory/list")
    assert (refused.status_code, refused.json()["error"]) == (429, "QUOTA-001")
    assert int(refused.headers["retry-after"]) > 0
    assert refused.headers["cache-control"] == "no-store"


# --- the contexts -------------------------------------------------------------------------------


async def _beside(world: Reads, **context: Any) -> Place:
    """Another context of the person in the workspace of the profile, with a memory."""
    made = await world.rows.context(world.mine.workspace, world.account, **context)
    memory = await world.rows.memory(made, source_ref=OTHER, tags=["beside"])
    return Place(world.mine.workspace, made, memory)


async def test_the_one_context_of_the_profile(world: Reads) -> None:
    """The first one the workspace held: neither a later one with the configured
    name nor one named ``default`` is listed."""
    created = datetime(2030, 1, 1)
    await world.rows.execute(
        update(Context).where(Context.id == world.mine.context).values(created_at=created)
    )
    for days, name in enumerate(("default", "notes", "empty"), start=1):
        await _beside(world, name=name, created_at=created + timedelta(days=days))
    body = await world.get("contexts")
    (found,) = body["contexts"]
    assert body["total"] == 1
    assert set(found) == {
        "id",
        "name",
        "display_name",
        "description",
        "is_default",
        "memory_count",
        "created_at",
        "last_activity_at",
    }
    assert (found["id"], found["is_default"]) == (str(world.mine.context), True)
    assert (found["memory_count"], found["created_at"]) == (1, "2030-01-01T00:00:00Z")

    await world.rows.execute(delete(Memory).where(Memory.id == world.mine.memory))
    (empty,) = (await world.get("contexts"))["contexts"]
    assert (empty["memory_count"], empty["last_activity_at"]) == (0, None)


@pytest.mark.parametrize("name", WITH_ID)
async def test_another_context_of_the_workspace_is_an_unknown_one(world: Reads, name: str) -> None:
    beside = await _beside(world)
    await world.measure(beside, 70, utcnow() - timedelta(hours=1), unit="kg")
    answers = []
    for place in (Place(uuid4(), uuid4(), uuid4()), beside):
        method, path, sent = _calls(place)[name]
        answer = await world.send(method, path, **sent)
        answers.append((answer.status_code, place.named(answer.text)))
    assert answers[0][0] == 404
    assert answers[1] == answers[0]


async def test_a_list_that_names_no_context_answers_the_one_context(world: Reads) -> None:
    await _beside(world)
    bare = await world.get("memory/list")
    assert [item["id"] for item in bare["memories"]] == [str(world.mine.memory)]
    assert bare == await world.get("memory/list", context_id=str(world.mine.context))
    assert (await world.get("memory/list", tags="beside"))["total"] == 0


@pytest.mark.parametrize("state", ["removed", "never-held", "not-reached"])
async def test_without_the_one_context_no_other_is_read(world: Reads, state: str) -> None:
    mine = Context.id == world.mine.context
    places = [world.mine]
    if state == "never-held":
        await world.rows.execute(delete(Memory).where(Memory.id == world.mine.memory))
        await world.rows.execute(delete(Context).where(mine))
    else:
        places.append(await _beside(world, name="notes"))
        gone: dict[str, Any] = {"deleted_at": utcnow()}
        if state == "not-reached":  # private to another person
            gone = {"is_private": True, "created_by": world.other}
        await world.rows.execute(update(Context).where(mine).values(**gone))
    assert await world.get("contexts") == {"contexts": [], "total": 0}
    bare = await world.send("GET", "memory/list")
    assert (bare.status_code, bare.json()["error"]) == (404, "RES-001")
    for place in places:
        for name in WITH_ID:
            method, path, sent = _calls(place)[name]
            answer = await world.send(method, path, **sent)
            assert answer.status_code == 404, (name, answer.text)
            assert answer.headers["cache-control"] == "no-store"


async def test_the_browser_and_a_connection_work_in_the_same_context(
    world: Reads, monkeypatch
) -> None:
    """Also when a newer context has the configured name."""
    await _beside(world, name="notes")
    (shown,) = (await world.get("contexts"))["contexts"]
    token = await world.token(profile="second", resource=f"{ISSUER}/mcp")
    stored = tool_answer(
        await world.mcp(
            token, "append_memory", {"content": "text", "idempotency_key": "k"}, base=ISSUER
        )
    )
    assert stored["status"] == "success"
    opened = await world.send("POST", "memory/reference", json={"memory_id": stored["memory_id"]})
    assert (opened.status_code, opened.json()["content"]) == (200, "text")
    listed = await world.get("memory/list")
    assert {item["context_id"] for item in listed["memories"]} == {shown["id"]}
    assert stored["memory_id"] in {item["id"] for item in listed["memories"]}


async def test_a_failed_lookup_is_no_empty_list(world: Reads, monkeypatch) -> None:
    monkeypatch.setattr(
        PermissionService,
        "get_accessible_contexts",
        AsyncMock(side_effect=OperationalError("x", {}, Exception("down"))),
    )
    answer = await world.send("GET", "contexts")
    assert (answer.status_code, answer.json()["error"]) == (503, "DB-002")
    assert answer.headers["retry-after"]


#: What each read asks the database through, after the credential was accepted.
LOOKUPS = {
    "contexts": "services.permission_service.PermissionService.get_accessible_contexts",
    "list": "api.routes.memory.count_measurements_by_memory",
    "reference": "services.memory_service.MemoryService.reference",
    "tags": "services.context_service.ContextService.aggregate_tags",
    "measurements": "services.measurement_service.MeasurementService.list_observations",
    "metrics": "services.measurement_service.MeasurementService.list_metrics",
    "series": "services.measurement_service.MeasurementService.recall_series",
    "usage": "api.routes.workspace.count_live_memories",
}


@pytest.mark.parametrize(
    "error",
    [OperationalError("x", {}, Exception("down")), ConnectionRefusedError("down")],
    ids=["statement", "connection"],
)
@pytest.mark.parametrize("name", READS)
async def test_an_unreadable_database_is_503_on_every_read(
    world: Reads, monkeypatch, name: str, error: Exception
) -> None:
    monkeypatch.setattr(LOOKUPS[name], AsyncMock(side_effect=error))
    method, path, sent = _calls(world.mine)[name]
    if name == "list":
        sent = {}
    answer = await world.send(method, path, **sent)
    assert (answer.status_code, answer.json()["error"]) == (503, "DB-002"), answer.text
    assert answer.headers["retry-after"]
    assert answer.headers["cache-control"] == "no-store"


@pytest.mark.parametrize("name", ["contexts", *WITH_ID])
async def test_a_context_that_cannot_be_looked_up_is_503(
    world: Reads, monkeypatch, name: str
) -> None:
    monkeypatch.setattr(
        "services.profile_workspace._pick_context",
        AsyncMock(side_effect=OperationalError("x", {}, Exception("down"))),
    )
    method, path, sent = _calls(world.mine)[name]
    answer = await world.send(method, path, **sent)
    assert (answer.status_code, answer.json()["error"]) == (503, "DB-002"), answer.text
    # The default host does not ask for it.
    method, path, sent = _calls(world.standard)[name]
    there = await world.send(method, path, world.session(), base=DEFAULT, **sent)
    assert there.status_code == 200


@pytest.mark.parametrize("name", ["list", "measurements", "metrics", "series", "usage"])
async def test_the_other_failures_stay_500(world: Reads, monkeypatch, name: str) -> None:
    """A failure that is not of the database, and any failure on the default host."""
    lookup = AsyncMock(side_effect=RuntimeError("bug"))
    monkeypatch.setattr(LOOKUPS[name], lookup)
    method, path, sent = _calls(world.mine)[name]
    here = await world.send(method, path, **({} if name == "list" else sent))
    assert (here.status_code, here.json()["error"]) == (500, "HTTP-500")
    lookup.side_effect = OperationalError("x", {}, Exception("down"))
    method, path, sent = _calls(world.standard)[name]
    sent = {} if name == "list" else sent
    there = await world.send(method, path, world.session(), base=DEFAULT, **sent)
    assert (there.status_code, there.json()["error"]) == (500, "HTTP-500")
    assert there.json()["message"] == here.json()["message"]


# --- one memory ---------------------------------------------------------------------------------

USE = "access_count, reference_count, last_used_at, first_delivered_at, last_delivered_at, updated_at, importance"


async def _use(world: Reads, memory: UUID) -> tuple[Any, ...]:
    async with world.maker() as session:
        found = await session.execute(
            text(f"SELECT {USE} FROM memories WHERE id = :id"),  # noqa: S608 - fixed names
            {"id": memory},
        )
        return tuple(found.one())


@pytest.mark.parametrize("asked", [{}, {"record_access": True}, {"record_access": False}])
async def test_opening_a_memory_records_no_use_of_it(world: Reads, asked: dict[str, bool]) -> None:
    before = await _use(world, world.mine.memory)
    for version in ({}, {"version": 1}):
        answer = await world.send(
            "POST",
            "memory/reference",
            json={"memory_id": str(world.mine.memory), **asked, **version},
        )
        assert answer.status_code == 200, answer.text
        assert set(answer.json()) == {
            "memory_id",
            "summary",
            "context_summary",
            "content",
            "type",
            "tags",
            "importance",
            "created_at",
            "updated_at",
            "observed_at",
            "source_ref",
            "version",
            "historical",
            "unavailable_fields",
        }
        assert answer.json()["content"] == "c"
    assert await _use(world, world.mine.memory) == before


@pytest.mark.parametrize("asked", [{}, {"record_access": True}])
async def test_an_earlier_version_is_read_without_a_use_too(
    world: Reads, asked: dict[str, bool]
) -> None:
    async with world.maker() as session:
        memory = await session.get_one(Memory, world.mine.memory)
        before_edit = versioned_snapshot(memory)
        memory.content = "edited"
        memory.details = {"external_id": "ext-1"}
        memory.updated_at = utcnow()
        assert record_edit(session, memory, before_edit, actor_user_id=world.account)
        await session.commit()
    before = await _use(world, world.mine.memory)
    bodies = []
    for version in ({"version": 1}, {"version": 2}, {}):
        answer = await world.send(
            "POST",
            "memory/reference",
            json={"memory_id": str(world.mine.memory), **asked, **version},
        )
        assert answer.status_code == 200, answer.text
        bodies.append(answer.json())
    assert [(b["content"], b["version"], b["historical"]) for b in bodies] == [
        ("c", 1, True),
        ("edited", 2, False),
        ("edited", 2, False),
    ]
    assert set(bodies[0]) == set(bodies[1])
    assert bodies[0]["unavailable_fields"] is None
    assert await _use(world, world.mine.memory) == before

    # A field whose value at that version was erased is named, not shown as empty.
    await world.rows.execute(
        text(
            "UPDATE memory_revisions SET prior = (prior - 'details')"
            " || jsonb_build_object('erased', jsonb_build_array('details'))"
            " WHERE memory_id = :id AND version = 2"
        ),
        {"id": world.mine.memory},
    )
    answer = await world.send(
        "POST", "memory/reference", json={"memory_id": str(world.mine.memory), "version": 1}
    )
    assert answer.json()["unavailable_fields"] == ["details"]


async def test_the_default_host_records_the_use_as_before(world: Reads) -> None:
    before = await _use(world, world.standard.memory)
    sent = {"memory_id": str(world.standard.memory)}
    answer = await world.send("POST", "memory/reference", world.session(), base=DEFAULT, json=sent)
    assert answer.status_code == 200
    assert {"details", "client", "outgoing_links"} <= set(answer.json())
    after = await _use(world, world.standard.memory)
    assert after[:2] == (before[0] + 1, before[1] + 1)


# --- the list -----------------------------------------------------------------------------------


async def test_the_pages_of_the_list_neither_repeat_nor_skip(world: Reads) -> None:
    same = datetime(2030, 1, 1, 12)
    made = {
        str(
            await world.rows.memory(
                world.mine.context, created_at=same, tags=["a", "b"], source_ref=MINE
            )
        )
        for _ in range(5)
    }
    await world.rows.memory(world.mine.context, created_at=same, tags=["a"], source_ref=MINE)
    query = {
        "context_id": str(world.mine.context),
        "tags": ["a", "b"],
        "tags_match": "all",
        "source_ref": MINE,
        "limit": 2,
    }
    seen: list[str] = []
    for offset, more in ((0, True), (2, True), (4, False)):
        page = await world.get("memory/list", **query, offset=offset)
        assert (page["total"], page["has_more"]) == (5, more)
        seen += [item["id"] for item in page["memories"]]
    assert len(seen) == 5
    assert set(seen) == made


async def test_the_three_kinds_of_time_stay_apart(world: Reads) -> None:
    """Saved on the 2nd, said on the 1st, about the 3rd to the 4th."""
    rows = {
        "first": (datetime(2030, 1, 2, 0, 0), {"observed_at": "2030-01-01"}),
        "last": (
            datetime(2030, 1, 2, 23, 59, 59),
            {"event_start": "2030-01-03", "event_end": "2030-01-04"},
        ),
        "next": (datetime(2030, 1, 3, 0, 0), {"observed_at": "2030-01-01T23:30:00Z"}),
    }
    ids = {
        str(await world.rows.memory(world.mine.context, created_at=at, details=details)): name
        for name, (at, details) in rows.items()
    }

    async def found(**bounds: str) -> set[str]:
        body = await world.get("memory/list", context_id=str(world.mine.context), **bounds)
        assert body["total"] == len(body["memories"])
        return {ids[item["id"]] for item in body["memories"]}

    # The start is in, the end is out.
    assert await found(created_after="2030-01-02", created_before="2030-01-03") == {
        "first",
        "last",
    }
    assert await found(
        created_after="2030-01-02T23:00:00Z", created_before="2030-01-03T01:00:00Z"
    ) == {
        "last",
        "next",
    }
    # Without an observed date a memory matches no observed bound.
    assert await found(observed_after="2030-01-01", observed_before="2030-01-02") == {
        "first",
        "next",
    }
    assert await found(observed_after="2030-01-02", observed_before="2031-01-01") == set()
    # An event counts on each of its days and on no other.
    assert await found(event_after="2030-01-04", event_before="2030-01-05") == {"last"}
    assert await found(event_after="2030-01-02", event_before="2030-01-03") == set()
    assert await found(event_after="2030-01-05", event_before="2030-01-06") == set()


async def test_the_fields_of_a_listed_memory(world: Reads) -> None:
    await world.measure(world.mine, 70, utcnow(), unit="kg")
    await world.measure(world.mine, 5, utcnow())
    (item,) = (await world.get("memory/list"))["memories"]
    assert item["context_id"] == str(world.mine.context)
    assert (item["tags"], item["source_ref"]) == ([], "unknown")
    assert (item["measurement_count"], item["delivery_mode"]) == (2, "on_recall")


async def test_the_tags_are_counted_in_their_context(world: Reads) -> None:
    for tags in (["a"], ["a", "b"]):
        await world.rows.memory(world.mine.context, tags=tags)
    await world.rows.memory(world.theirs.context, tags=["a", "c"])
    body = await world.get(f"contexts/{world.mine.context}/tags")
    assert [(row["tag"], row["count"]) for row in body["tags"]] == [("a", 2), ("b", 1)]


# --- the measurements ---------------------------------------------------------------------------


async def test_units_are_never_mixed(world: Reads) -> None:
    at = datetime(2030, 1, 1, 12)
    for value, unit in ((70, "kg"), (72, "kg"), (154, "lb"), (3, None)):
        await world.measure(world.mine, value, at, unit=unit)
    base = f"contexts/{world.mine.context}/measurements"
    metrics = (await world.get(f"{base}/metrics"))["metrics"]
    assert [(row["unit"], row["count"]) for row in metrics] == [(None, 1), ("kg", 2), ("lb", 1)]
    window = {"metric": "weight", "start": "2030-01-01", "end": "2030-01-02"}
    for select, value, count in (
        ({"unit": "kg"}, 71, 2),
        ({"unit": "lb"}, 154, 1),
        ({"unit_mode": "unitless"}, 3, 1),
    ):
        (bucket,) = (await world.get(f"{base}/series", **window, **select))["series"]
        assert (bucket["value"], bucket["count"]) == (value, count)
    for select in ({}, {"unit_mode": "all"}):
        answer = await world.send("GET", f"{base}/series", params=window | select)
        assert (answer.status_code, answer.json()["error"]) == (422, "VAL-001")
        assert answer.headers["cache-control"] == "no-store"
    standard = f"contexts/{world.standard.context}/measurements/series"
    await world.measure(world.standard, 1, at, unit="kg")
    mixed = await world.send("GET", standard, world.session(), base=DEFAULT, params=window)
    assert (mixed.status_code, mixed.json()["unit_mode"]) == (200, "all")


async def test_the_pages_of_the_measurements(world: Reads) -> None:
    at = datetime(2030, 1, 1, 12)
    made = {str(await world.measure(world.mine, n, at, unit="kg")) for n in range(3)}
    made.add(str(await world.measure(world.mine, 9, datetime(2030, 1, 1), unit="kg")))
    await world.measure(world.mine, 10, datetime(2030, 1, 2), unit="kg")
    base = f"contexts/{world.mine.context}/measurements"
    query = {"start": "2030-01-01", "end": "2030-01-02", "limit": 2}
    first = await world.get(base, **query)
    assert (first["has_more"], first["count"]) == (True, 2)
    cursor = first["next_cursor"]
    second = await world.get(base, **query, cursor=cursor)
    assert second["has_more"] is False
    rows = first["measurements"] + second["measurements"]
    assert len(rows) == 4
    assert {row["id"] for row in rows} == made
    assert {row["memory_id"] for row in rows} == {str(world.mine.memory)}

    # A cursor belongs to its context and filters, and grants nothing.
    for changed, status in (({"limit": 1}, 200), ({"metric": "other"}, 422)):
        answer = await world.send("GET", base, params={**query, "cursor": cursor, **changed})
        assert answer.status_code == status
    another = await world.rows.context(world.mine.workspace, world.account)
    for context in (another, world.theirs.context):
        answer = await world.send(
            "GET", f"contexts/{context}/measurements", params={**query, "cursor": cursor}
        )
        assert answer.status_code == 404


@pytest.mark.parametrize("kind", ["measurements", "measurements/metrics"])
async def test_a_cursor_of_another_side_opens_no_page(world: Reads, kind: str) -> None:
    at = datetime(2030, 1, 1, 12)
    for place in (world.mine, world.standard, world.third):
        for unit in ("kg", "lb", None):
            await world.measure(place, 1, at, unit=unit)
    sides = {
        "mine": (world.mine, HERE, world.cookie()),
        "standard": (world.standard, DEFAULT, world.session()),
        "third": (world.third, THERE, world.cookie("third")),
    }

    async def page(side: str, cursor: str | None = None, of: Place | None = None) -> httpx.Response:
        place, base, headers = sides[side]
        params = {"limit": 1} | ({"cursor": cursor} if cursor else {})
        path = f"contexts/{(of or place).context}/{kind}"
        return await world.send("GET", path, headers, base=base, params=params)

    cursors = {side: (await page(side)).json()["next_cursor"] for side in sides}
    assert all(cursors.values())
    for side in ("standard", "third"):
        refused = await page("mine", cursors[side])
        assert (refused.status_code, refused.json()["error"]) == (422, "VAL-001")
        # The cursor does not open the context it was made for either.
        assert (await page("mine", cursors[side], of=sides[side][0])).status_code == 404

    # Page by page every row comes once.
    seen, cursor = [], None
    while True:
        body = (await page("mine", cursor)).json()
        seen += [row["unit"] for row in body[kind.rsplit("/", 1)[-1]]]
        cursor = body["next_cursor"]
        if not body["has_more"]:
            break
    assert len(seen) == 3
    assert set(seen) == {"kg", "lb", None}


# --- tag groups ---------------------------------------------------------------------------------


async def _tagged(world: Reads, place: Place) -> dict[str, str]:
    """One measured memory per row of the shared data; its label by memory id."""
    labels = {}
    for label, tags in ROWS.items():
        memory = await world.rows.memory(place.context, tags=tags or [])
        await world.measure(replace(place, memory=memory), 1, datetime(2030, 1, 1), metric=label)
        labels[str(memory)] = label
    return labels


async def test_tag_groups_select_what_they_select_on_the_default_host(world: Reads) -> None:
    """In the one context: the same rows lie beside it and in the other workspaces."""
    mine = await _tagged(world, world.mine)
    standard = await _tagged(world, world.standard)
    beside = await _beside(world)
    for place in (beside, world.theirs, world.third):
        await _tagged(world, place)
    for place, labels, base, headers in (
        (world.mine, mine, HERE, world.cookie()),
        (world.standard, standard, DEFAULT, world.session()),
    ):
        measurements = f"contexts/{place.context}/measurements"

        async def read(path: str, base=base, headers=headers, **params: Any) -> Any:
            answer = await world.send("GET", path, headers, base=base, params=params)
            assert answer.status_code == 200, answer.text
            return answer.json()

        for case, (groups, expected) in CASES.items():
            sent = {"tag_groups": json.dumps(groups), "limit": 100}
            listed = await read("memory/list", context_id=str(place.context), **sent)
            # Lists, not sets: a row shown twice would fail. An unknown id is a KeyError.
            assert sorted(labels[row["id"]] for row in listed["memories"]) == sorted(expected), case
            assert (listed["total"], listed["has_more"]) == (len(expected), False)
            rows = (await read(measurements, **sent))["measurements"]
            assert sorted(labels[row["memory_id"]] for row in rows) == sorted(expected), case
            metrics = (await read(f"{measurements}/metrics", **sent))["metrics"]
            found = [(row["metric"], row["count"]) for row in metrics]
            assert found == [(label, 1) for label in sorted(expected)], case
    # Without a context the list of the profile is the one context too.
    bare = await world.get("memory/list", tag_groups='[["A","B"],["C"],["D"]]')
    assert {mine[row["id"]] for row in bare["memories"]} == {"ACD", "BCD", "ABCD"}
    assert bare["total"] == 3


@pytest.mark.parametrize("name", ["list", "measurements", "metrics"])
async def test_tag_groups_open_no_other_context(world: Reads, name: str) -> None:
    """Nor does a malformed value tell a context from an unknown one."""
    beside = await _beside(world)
    for value in ('[["beside"]]', "[["):
        answers = []
        for place in (Place(uuid4(), uuid4(), uuid4()), beside, world.theirs, world.standard):
            method, path, sent = _calls(place)[name]
            params = {**sent.get("params", {}), "tag_groups": value}
            answer = await world.send(method, path, params=params)
            answers.append((answer.status_code, place.named(answer.text)))
        assert answers[0][0] == 404
        assert answers == [answers[0]] * 4


@pytest.mark.parametrize("name", ["list", "measurements", "metrics"])
async def test_refused_tag_groups_are_refused_as_on_the_default_host(
    world: Reads, name: str
) -> None:
    refused: list[dict[str, Any]] = [
        {"tag_groups": ""},
        {"tag_groups": "[["},
        {"tag_groups": "[]"},
        {"tag_groups": '[["A"],[]]'},
        {"tag_groups": '[["A"],[" "]]'},
        {"tag_groups": ['[["A"]]', '[["B"]]']},
        {"tag_groups": '[["A"]]', "tags": "A"},
        {"tag_groups": '[["A"]]', "tags_match": "any"},
    ]
    for query in refused:
        answers = []
        for place, base, headers in (
            (world.mine, HERE, world.cookie()),
            (world.standard, DEFAULT, world.session()),
        ):
            method, path, sent = _calls(place)[name]
            params = {**sent.get("params", {}), **query}
            answer = await world.send(method, path, headers, base=base, params=params)
            answers.append((answer.status_code, answer.json()))
        assert (answers[0][0], answers[0][1]["error"]) == (422, "VAL-001"), query
        assert answers[0] == answers[1], query


async def test_a_connection_lists_by_tag_groups_in_the_one_context(world: Reads) -> None:
    mine = await _tagged(world, world.mine)
    beside = await _beside(world)
    for place in (beside, world.standard, world.theirs):
        await _tagged(world, place)
    token = await world.token(profile="second", resource=f"{ISSUER}/mcp")

    async def listed(**args: Any) -> dict[str, Any]:
        return tool_answer(await world.mcp(token, "list_memories", args, base=ISSUER))

    for case, (groups, expected) in CASES.items():
        found = await listed(tag_groups=groups, limit=100)
        labels = sorted(mine[row["memory_id"]] for row in found["memories"])
        assert (labels, found["total"]) == (sorted(expected), len(expected)), case
    for context in (beside.context, world.standard.context, uuid4()):
        answer = await listed(tag_groups=[["A"]], context_id=str(context))
        assert answer["error"] == "context_not_found"


# --- the usage ----------------------------------------------------------------------------------


def _meters(body: dict[str, Any]) -> dict[str, tuple[Any, Any]]:
    return {meter["id"]: (meter["used"], meter["limit"]) for meter in body["quota_usage"]}


async def test_the_usage_of_the_workspace_of_the_profile(world: Reads, monkeypatch) -> None:
    await world.rows.execute(
        update(Workspace).where(Workspace.id == world.mine.workspace).values(plan_name="free")
    )
    body = await world.get("workspace/usage/current")
    assert set(body) == {"workspace_id", "quota_usage"}
    assert body["workspace_id"] == str(world.mine.workspace)
    assert [set(meter) for meter in body["quota_usage"]] == [
        {"id", "used", "limit", "unit", "period"}
    ] * 3
    assert _meters(body) == {
        "memories": (1, 1000),
        "memories_daily": (0, 50),
        "contexts": (1, 1),
    }

    # The day is the one of UTC.
    now = datetime(2030, 1, 1, 23, 59, 59)
    monkeypatch.setattr("api.routes.workspace.utcnow", lambda: now)
    monkeypatch.setattr(quota_service, "utcnow", lambda: now)
    await world.redis.set(f"quota:workspace:{world.mine.workspace}:memories:2030-01-01", 7)
    assert _meters(await world.get("workspace/usage/current"))["memories_daily"] == (7, 50)
    now += timedelta(seconds=1)
    assert _meters(await world.get("workspace/usage/current"))["memories_daily"] == (0, 50)


async def test_the_usage_counts_the_whole_workspace(world: Reads) -> None:
    """Like the limits beside it, so it can be more than the one context shows."""
    await _beside(world)
    (shown,) = (await world.get("contexts"))["contexts"]
    assert shown["memory_count"] == 1
    found = _meters(await world.get("workspace/usage/current"))
    assert (found["memories"][0], found["contexts"][0]) == (2, 2)


async def test_zero_unlimited_and_unavailable_are_three_answers(world: Reads, monkeypatch) -> None:
    monkeypatch.setattr(Workspace, "effective_max_contexts", 999999)
    monkeypatch.setattr(quota_service, "read_counter", AsyncMock(side_effect=RedisError("down")))
    found = _meters(await world.get("workspace/usage/current"))
    assert found["contexts"] == (1, None)
    assert found["memories_daily"] == (None, 2000)
    await world.rows.execute(
        update(Workspace)
        .where(Workspace.id == world.mine.workspace)
        .values(plan_name="free", addon_memories_per_day_bonus=-50)
    )
    assert _meters(await world.get("workspace/usage/current"))["memories_daily"] == (None, 0)


async def test_the_usage_runs_nothing_about_the_account(world: Reads, async_engine) -> None:
    statements: list[str] = []

    def record(_conn, _cursor, statement, *_rest) -> None:
        statements.append(statement)

    event.listen(async_engine.sync_engine, "before_cursor_execute", record)
    try:
        await world.get("workspace/usage/current")
    finally:
        event.remove(async_engine.sync_engine, "before_cursor_execute", record)
    assert statements
    for table in ("usage_stats", "workspace_invitations", "resource_tokens"):
        assert not [s for s in statements if f"FROM {table}" in s], table


async def test_the_default_host_still_reads_every_context(world: Reads) -> None:
    """The rule of the one context is the one of an additional profile."""
    later = await world.rows.context(world.standard.workspace, world.account, name="notes")
    beside = Place(world.standard.workspace, later, await world.rows.memory(later))
    contexts = await world.send("GET", "contexts", world.session(), base=DEFAULT)
    listed = {item["id"] for item in contexts.json()["contexts"]}
    assert {str(world.standard.context), str(later)} <= listed
    bare = await world.send("GET", "memory/list", world.session(), base=DEFAULT)
    found = {item["id"] for item in bare.json()["memories"]}
    assert {str(world.standard.memory), str(beside.memory)} <= found
    for name in WITH_ID:
        method, path, sent = _calls(beside)[name]
        answer = await world.send(method, path, world.session(), base=DEFAULT, **sent)
        assert answer.status_code == 200, (name, answer.text)


async def test_the_default_host_answers_as_without_a_profile(world: Reads, monkeypatch) -> None:
    async def answers() -> list[tuple[int, set[str], str | None]]:
        found = []
        for method, path, sent in _calls(world.standard).values():
            answer = await world.send(method, path, world.session(), base=DEFAULT, **sent)
            found.append(
                (answer.status_code, set(answer.json()), answer.headers.get("cache-control"))
            )
        return found

    enabled = await answers()
    use_profiles(monkeypatch)
    assert await answers() == enabled
    assert {(status, cache) for status, _keys, cache in enabled} == {(200, None)}
