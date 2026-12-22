"""Operator-managed registration entries on PostgreSQL (#3298).

The admin routes over HTTP with a database session per request (so two writes
can run at once), through the real ``require_admin`` in ``service`` mode, and
the registration endpoint reading what they wrote: register, authorize,
exchange the code, refresh.

Run on a private database only (``REQUIRE_TEST_DATABASE=1 TEST_DATABASE_URL=...``).
"""

from __future__ import annotations

import asyncio
import re
import secrets
from collections.abc import AsyncIterator
from datetime import datetime, timedelta
from pathlib import Path
from unittest.mock import AsyncMock, patch
from urllib.parse import urlencode
from uuid import UUID, uuid4

import httpx
import pytest
import pytest_asyncio
from authlib.oauth2.rfc7636 import create_s256_code_challenge
from sqlalchemy import delete, event, func, select, text, update
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker
from structlog.testing import capture_logs

from api.main import app
from api.routes import oauth as oauth_routes
from auth.dependencies import get_current_user_optional
from auth.oauth_registration_clients import OPERATOR_REGISTERED_PROVIDER
from config.settings import get_settings
from db.base import get_db
from models.auth import AuditLog, OAuth2Client, User
from models.oauth_registration_client import (
    OAuthRegistrationClient,
    OAuthRegistrationClientUri,
)
from services import oauth_registration_client_service as service_module
from services.account_erasure_service import AccountErasureService
from services.user_deletion_service import delete_user_rows

from .test_account_erasure_integration import patched_external_stores  # noqa: F401 - fixture
from .test_oauth_deployment_client_flow_db import (  # noqa: F401 - fixtures
    _Browser,
    _consent,
    sync_factory,
    world,
)

pytestmark = [pytest.mark.asyncio(loop_scope="session"), pytest.mark.timeout(120)]

URL = "/api/v1/admin/oauth-registration-clients"
REGISTER = "/api/v1/oauth/register"
OPERATOR = "ops@example.com"
ACTOR = f"operator:{OPERATOR}"
ITEM_KEYS = {
    "id",
    "name",
    "redirect_uris",
    "enabled",
    "created_by",
    "updated_by",
    "created_at",
    "updated_at",
}


@pytest_asyncio.fixture(loop_scope="session")
async def maker(async_engine) -> async_sessionmaker[AsyncSession]:
    return async_sessionmaker(async_engine, class_=AsyncSession, expire_on_commit=False)


@pytest_asyncio.fixture(loop_scope="session")
async def api(maker, sync_factory, monkeypatch) -> AsyncIterator[httpx.AsyncClient]:  # noqa: F811
    """An operator console's client, on tables with no entry."""

    async def _db() -> AsyncIterator[AsyncSession]:
        async with maker() as session:
            yield session

    async def _clean() -> None:
        async with maker() as s:
            await s.execute(delete(OAuthRegistrationClient))
            await s.execute(
                delete(AuditLog).where(AuditLog.action.like("oauth_registration_client.%"))
            )
            await s.execute(
                delete(OAuth2Client).where(OAuth2Client.provider == OPERATOR_REGISTERED_PROVIDER)
            )
            await s.commit()

    token = secrets.token_hex(32)
    settings = get_settings()
    monkeypatch.setattr(settings, "system_admin_mode", "service")
    monkeypatch.setattr(settings, "system_admin_service_token", token)
    monkeypatch.setattr(settings, "system_admin_service_token_previous", "")
    monkeypatch.setattr(settings, "system_admin_service_allowed_cidrs", "")
    monkeypatch.setattr(oauth_routes, "increment_counter", AsyncMock(return_value=1))
    monkeypatch.setattr(oauth_routes, "get_sync_session", sync_factory)
    app.dependency_overrides[get_db] = _db
    await _clean()
    try:
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app),
            base_url="https://testserver",
            headers={"Authorization": f"Bearer {token}", "X-Operator-Email": OPERATOR},
        ) as client:
            yield client
    finally:
        app.dependency_overrides.pop(get_db, None)
        app.dependency_overrides.pop(get_current_user_optional, None)
        await _clean()


def _uri(path: str = "callback") -> str:
    return f"https://client-{uuid4().hex[:8]}.example.com/{path}"


def _body(**overrides) -> dict:
    return {"name": f"Example {uuid4().hex[:8]}", "redirect_uris": [_uri()], **overrides}


async def _create(api: httpx.AsyncClient, **overrides) -> dict:
    response = await api.post(URL, json=_body(**overrides))
    assert response.status_code == 201, response.text
    return response.json()


async def _register(api: httpx.AsyncClient, *uris: str, client_name: str = "Example"):
    # Unauthenticated: the admin credential never reaches this endpoint.
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="https://testserver"
    ) as anonymous:
        return await anonymous.post(
            REGISTER, json={"client_name": client_name, "redirect_uris": list(uris)}
        )


async def _audit(maker, entry_id: str) -> list[AuditLog]:
    async with maker() as s:
        return list(
            await s.scalars(
                select(AuditLog)
                .where(AuditLog.resource == f"oauth_registration_client:{entry_id}")
                .order_by(AuditLog.id)
            )
        )


def _conflict(response, reason: str, field: str) -> None:
    assert response.status_code == 409, response.text
    body = response.json()
    assert set(body) == {"error", "message", "details"}
    assert body["error"] == "RES-002"
    assert body["details"] == {"reason": reason, "field": field}
    assert body["message"].startswith(f"{field}: ")


# --- the admin routes ---------------------------------------------------------


async def test_create_list_change_delete(api, maker) -> None:
    uris = [_uri("b"), _uri("a?x=1"), _uri("c/")]
    with capture_logs() as logs:
        created = await _create(api, name="  Example Directory ", redirect_uris=uris)
    assert set(created) == ITEM_KEYS
    assert created["name"] == "Example Directory"
    assert created["redirect_uris"] == uris
    assert created["enabled"] is True
    assert created["created_by"] == created["updated_by"] == ACTOR
    assert created["created_at"].endswith("Z") and created["updated_at"].endswith("Z")
    entry_id = created["id"]
    [line] = [log for log in logs if log["event"] == "oauth_registration_client_created"]
    assert (line["actor"], line["entry_id"], line["entry_name"]) == (
        ACTOR,
        entry_id,
        "Example Directory",
    )

    listed = (await api.get(URL)).json()
    assert set(listed) == {"items", "total", "limit", "offset", "builtin"}
    assert (listed["items"], listed["total"]) == ([created], 1)
    assert [client["name"] for client in listed["builtin"]] == list(
        oauth_routes._DCR_ALLOWED_PROVIDERS
    )
    assert all(set(client) == {"name", "redirect_uris", "rule"} for client in listed["builtin"])

    # The whole list is replaced: one kept, one new, another order.
    replaced = [uris[2], _uri("new")]
    with capture_logs() as logs:
        response = await api.patch(
            f"{URL}/{entry_id}", json={"redirect_uris": replaced, "enabled": False}
        )
    assert response.status_code == 200, response.text
    changed = response.json()
    assert changed["redirect_uris"] == replaced
    assert changed["enabled"] is False
    assert changed["name"] == "Example Directory"
    assert changed["created_at"] == created["created_at"]
    assert changed["updated_at"] > created["updated_at"]
    [line] = [log for log in logs if log["event"] == "oauth_registration_client_updated"]
    assert line["changed_fields"] == ["redirect_uris", "enabled"]

    with capture_logs() as logs:
        gone = await api.delete(f"{URL}/{entry_id}")
    assert (gone.status_code, gone.content) == (204, b"")
    [line] = [log for log in logs if log["event"] == "oauth_registration_client_deleted"]
    assert (line["actor"], line["entry_id"], line["entry_name"]) == (
        ACTOR,
        entry_id,
        "Example Directory",
    )
    async with maker() as s:
        assert await s.scalar(select(func.count()).select_from(OAuthRegistrationClientUri)) == 0

    rows = await _audit(maker, entry_id)
    assert [(row.action, row.user_metadata) for row in rows] == [
        (
            "oauth_registration_client.created",
            {"name": "Example Directory", "enabled": True, "redirect_uris": uris},
        ),
        (
            "oauth_registration_client.updated",
            {
                "name": "Example Directory",
                "enabled": False,
                "redirect_uris": replaced,
                "changed_fields": ["redirect_uris", "enabled"],
            },
        ),
        (
            "oauth_registration_client.deleted",
            {"name": "Example Directory", "enabled": False, "redirect_uris": replaced},
        ),
    ]
    assert {(row.user_id, row.user_email) for row in rows} == {(ACTOR, ACTOR)}
    # The audit-log read answers them, newest first.
    read = await api.get(
        "/api/v1/admin/audit-logs",
        params={"action": [row.action for row in rows], "resource": rows[0].resource},
    )
    assert read.status_code == 200, read.text
    assert [entry["metadata"] for entry in read.json()["entries"]] == [
        row.user_metadata for row in reversed(rows)
    ]


async def test_a_change_that_changes_nothing_writes_nothing(api, maker) -> None:
    created = await _create(api)
    for body in (
        {"name": created["name"]},
        {"name": f"  {created['name']} "},
        {"redirect_uris": created["redirect_uris"]},
        {"enabled": True},
        {key: created[key] for key in ("name", "redirect_uris", "enabled")},
    ):
        response = await api.patch(f"{URL}/{created['id']}", json=body)
        assert (response.status_code, response.json()) == (200, created), body
    assert len(await _audit(maker, created["id"])) == 1


async def test_a_name_may_change_its_case_only(api) -> None:
    created = await _create(api, name="Example Spelling")
    response = await api.patch(f"{URL}/{created['id']}", json={"name": "EXAMPLE spelling"})
    assert response.status_code == 200, response.text
    assert response.json()["name"] == "EXAMPLE spelling"


async def test_unknown_and_malformed_ids(api) -> None:
    missing = f"{URL}/{uuid4()}"
    for response in (await api.patch(missing, json={"enabled": False}), await api.delete(missing)):
        assert response.status_code == 404
        body = response.json()
        assert body["error"] == "RES-001"
        assert body["message"].startswith("OAuth registration client not found")
    bad = await api.patch(f"{URL}/not-a-uuid", json={"enabled": False})
    assert (bad.status_code, bad.json()["error"]) == (422, "VAL-001")


async def test_paging(api, maker) -> None:
    ids = [(await _create(api))["id"] for _ in range(5)]
    same = datetime(2031, 1, 1)
    async with maker() as s:
        # Three share a time: they come in id order, the newest first.
        await s.execute(
            update(OAuthRegistrationClient)
            .where(OAuthRegistrationClient.id.in_([UUID(i) for i in ids[:3]]))
            .values(created_at=same)
        )
        for index, entry_id in enumerate(ids[3:], start=1):
            await s.execute(
                update(OAuthRegistrationClient)
                .where(OAuthRegistrationClient.id == UUID(entry_id))
                .values(created_at=same + timedelta(days=index))
            )
        await s.commit()
    seen: list[str] = []
    for offset in (0, 2, 4, 6):
        body = (await api.get(URL, params={"limit": 2, "offset": offset})).json()
        assert (body["total"], body["limit"], body["offset"]) == (5, 2, offset)
        assert body["builtin"]
        seen += [item["id"] for item in body["items"]]
    assert seen == [ids[4], ids[3], *sorted(ids[:3])]

    assert (await api.get(URL)).json()["limit"] == 50
    assert (await api.get(URL, params={"limit": 200, "offset": 2**63 - 1})).status_code == 200
    for query in ("limit=0", "limit=201", "offset=-1", f"offset={2**63}"):
        refused = await api.get(f"{URL}?{query}")
        assert (refused.status_code, refused.json()["error"]) == (422, "VAL-001"), query


@pytest.mark.parametrize(
    ("change", "loc"),
    [
        ({"name": ""}, ["body", "name"]),
        ({"name": "   "}, ["body", "name"]),
        ({"name": "a" * 101}, ["body", "name"]),
        ({"name": "a\x00b"}, ["body", "name"]),
        ({"name": "a\u200bb"}, ["body", "name"]),
        ({"name": None}, ["body", "name"]),
        ({"name": 1}, ["body", "name"]),
        ({"redirect_uris": []}, ["body", "redirect_uris"]),
        ({"redirect_uris": None}, ["body", "redirect_uris"]),
        ({"redirect_uris": "https://client.example.com/cb"}, ["body", "redirect_uris"]),
        (
            {"redirect_uris": [f"https://client.example.com/{i}" for i in range(11)]},
            ["body", "redirect_uris"],
        ),
        ({"redirect_uris": ["https://client.example.com/cb"] * 2}, ["body", "redirect_uris"]),
        (
            {"redirect_uris": ["https://client.example.com/a", "http://client.example.com/b"]},
            ["body", "redirect_uris", 1],
        ),
        ({"redirect_uris": ["https://client.example.com/\x00"]}, ["body", "redirect_uris", 0]),
        ({"redirect_uris": ["https://u@client.example.com/"]}, ["body", "redirect_uris", 0]),
        ({"redirect_uris": ["https://client.example.com/*"]}, ["body", "redirect_uris", 0]),
        ({"redirect_uris": ["https://client.example.com/#a"]}, ["body", "redirect_uris", 0]),
        ({"enabled": None}, ["body", "enabled"]),
        ({"enabled": "true"}, ["body", "enabled"]),
        ({"other": 1}, ["body", "other"]),
    ],
)
async def test_an_invalid_field_is_422_on_create_and_change(api, change, loc) -> None:
    created = await _create(api)
    for response in (
        await api.post(URL, json=_body(**change)),
        await api.patch(f"{URL}/{created['id']}", json=change),
    ):
        assert response.status_code == 422, response.text
        body = response.json()
        assert body["error"] == "VAL-001"
        [error] = body["details"]["errors"]
        assert set(error) == {"loc", "msg", "type"}
        assert error["loc"] == loc
    assert (await api.get(URL)).json()["items"] == [created]


async def test_a_change_needs_a_field(api) -> None:
    created = await _create(api)
    response = await api.patch(f"{URL}/{created['id']}", json={})
    assert (response.status_code, response.json()["error"]) == (422, "VAL-001")


async def test_collisions(api, monkeypatch) -> None:
    configured = "https://oauth-redirect.googleusercontent.com/r/example-app"
    monkeypatch.setattr(get_settings(), "google_connected_apps_redirect_uris", configured)
    first = await _create(api, name="Example One")
    second = await _create(api, name="Example Two")
    patch_url = f"{URL}/{second['id']}"

    for name in ("example  ONE", "Example One"):
        for response in (
            await api.post(URL, json=_body(name=name)),
            await api.patch(patch_url, json={"name": name}),
        ):
            _conflict(response, "duplicate_name", "name")
    uris = [_uri(), first["redirect_uris"][0]]
    for response in (
        await api.post(URL, json=_body(redirect_uris=uris)),
        await api.patch(patch_url, json={"redirect_uris": uris}),
    ):
        _conflict(response, "duplicate_redirect_uri", "redirect_uris")
    for name in ("Claude", "google connected apps", "operator_registered"):
        for response in (
            await api.post(URL, json=_body(name=name)),
            await api.patch(patch_url, json={"name": name}),
        ):
            _conflict(response, "builtin_collision", "name")
    for uri in (
        "https://claude.ai/cb",
        "https://sub.CLAUDE.ai/cb",
        "https://grok.com/connectors-oauth-exchange-code/",
        "https://oauth-redirect.googleusercontent.com/r/user_bound_custom-mcp-a",
        configured,
    ):
        for response in (
            await api.post(URL, json=_body(redirect_uris=[_uri(), uri])),
            await api.patch(patch_url, json={"redirect_uris": [uri]}),
        ):
            _conflict(response, "builtin_collision", "redirect_uris")
    assert [item["id"] for item in (await api.get(URL)).json()["items"]] == [
        second["id"],
        first["id"],
    ]
    # An id nobody has is a 404, whatever the change asks for.
    unknown = await api.patch(f"{URL}/{uuid4()}", json={"name": "Claude"})
    assert unknown.status_code == 404


@pytest.mark.parametrize(
    ("shared", "reason", "field"),
    [
        ({"name": "Example Race"}, "duplicate_name", "name"),
        (
            {"redirect_uris": ["https://race.example.com/cb"]},
            "duplicate_redirect_uri",
            "redirect_uris",
        ),
    ],
)
@pytest.mark.parametrize("locked", [True, False], ids=["write-lock", "constraint-only"])
async def test_concurrent_duplicates_leave_one_entry(
    api, monkeypatch, shared, reason, field, locked
) -> None:
    if not locked:
        # What the constraints alone decide: no write lock, and no check that
        # could see the other entry first.
        monkeypatch.setattr(service_module, "_WRITE_LOCK_SQL", text("SELECT 1"))
        monkeypatch.setattr(
            service_module.OAuthRegistrationClientService, "_refuse_duplicates", AsyncMock()
        )
    responses = await asyncio.gather(*(api.post(URL, json=_body(**shared)) for _ in range(5)))
    assert sorted(r.status_code for r in responses) == [201, 409, 409, 409, 409]
    for response in responses:
        if response.status_code == 409:
            _conflict(response, reason, field)
    assert (await api.get(URL)).json()["total"] == 1


async def test_two_entries_changing_places_at_once_never_fail_with_a_500(api) -> None:
    a, b = await _create(api), await _create(api)
    responses = await asyncio.gather(
        api.patch(f"{URL}/{a['id']}", json={"redirect_uris": b["redirect_uris"]}),
        api.patch(f"{URL}/{b['id']}", json={"redirect_uris": a["redirect_uris"]}),
    )
    assert {r.status_code for r in responses} <= {200, 409}


async def test_the_session_admin_is_recorded_and_others_are_refused(
    api, maker, monkeypatch, acting_accounts
) -> None:
    monkeypatch.setattr(get_settings(), "system_admin_mode", "session")
    principal = {"user_id": "admin-3298", "email": "admin-3298@example.com", "role": "admin"}
    await acting_accounts("admin-3298")
    app.dependency_overrides[get_current_user_optional] = lambda: dict(principal)
    created = await _create(api)
    assert created["created_by"] == created["updated_by"] == "admin-3298"
    [row] = await _audit(maker, created["id"])
    assert (row.user_id, row.user_email) == ("admin-3298", "admin-3298@example.com")

    principal["role"] = "user"
    assert (await api.post(URL, json=_body())).status_code == 403
    app.dependency_overrides[get_current_user_optional] = lambda: None
    assert (await api.get(URL)).status_code == 401
    monkeypatch.setattr(get_settings(), "system_admin_mode", "off")
    hidden = await api.get(URL)
    assert (hidden.status_code, hidden.json()) == (
        404,
        {"error": "HTTP-404", "message": "Not Found", "details": {}},
    )


@pytest.mark.usefixtures("patched_external_stores")
@pytest.mark.parametrize("how", ["erasure", "admin_delete"])
async def test_removing_an_admin_account_clears_the_actor_columns(api, maker, how) -> None:
    gone = f"admin-gone-{uuid4().hex[:8]}"
    async with maker() as s:
        s.add(User(user_id=gone, email=f"{gone}@example.com", role="admin"))
        await s.commit()
    both, updated, other = [await _create(api) for _ in range(3)]
    async with maker() as s:
        for entry, values in (
            (both, {"created_by": gone, "updated_by": gone}),
            (updated, {"updated_by": gone}),
        ):
            await s.execute(
                update(OAuthRegistrationClient)
                .where(OAuthRegistrationClient.id == UUID(entry["id"]))
                .values(**values)
            )
        await s.commit()
    async with maker() as s:
        if how == "erasure":
            subject = await s.scalar(select(User).where(User.user_id == gone))
            erased = await AccountErasureService(s)._delete_postgres(subject)
            assert erased.counts["oauth_registration_clients_cleared"] == 2
        else:
            await delete_user_rows(s, gone)
            await s.commit()
    items = {item["id"]: item for item in (await api.get(URL)).json()["items"]}
    assert items[both["id"]] == {**both, "created_by": None, "updated_by": None}
    assert items[updated["id"]] == {**updated, "updated_by": None}
    assert items[other["id"]] == other


# --- registration -------------------------------------------------------------


async def test_a_listed_uri_registers_and_a_one_character_difference_does_not(api, maker) -> None:
    uri = "https://client.example.com:8443/oauth/callback?tenant=a"
    before = await _register(api, uri)
    assert before.status_code == 400
    assert before.json()["error"] == "invalid_client_metadata"

    entry = await _create(api, name="Example Hidden Name", redirect_uris=[uri])
    after = await _register(api, uri, client_name="Example MCP")
    assert after.status_code == 201, after.text
    body = after.json()
    assert body["redirect_uris"] == [uri]
    assert body["provider"] == OPERATOR_REGISTERED_PROVIDER
    assert body["client_name"] == "Example MCP"
    assert body["token_endpoint_auth_method"] == "none"
    assert "client_secret" not in body

    variants = [uri[:i] + uri[i + 1 :] for i in range(len(uri))]
    variants += [uri[:i] + ("b" if uri[i] == "a" else "a") + uri[i + 1 :] for i in range(len(uri))]
    variants += [uri + c for c in ("/", "a", "&", "%20", "#", " ", "\n", "\x00", "*")]
    variants += [uri.replace("client", "Client"), uri.replace("https", "HTTPS")]
    variants = sorted({v for v in variants if v != uri})
    for start in range(0, len(variants), 100):
        refused = await _register(api, *variants[start : start + 100])
        assert refused.status_code == 400, refused.text
        assert refused.json()["error"] == "invalid_client_metadata"
        assert "Example Hidden Name" not in refused.text
        assert "client.example.com" not in refused.text
        assert "An operator of this server can allow other clients." in refused.text

    # A variant next to the listed URI is left out, in the request's order.
    mixed = await _register(api, uri + "/", uri)
    assert mixed.json()["redirect_uris"] == [uri]

    # A rename changes no client; disabling and deleting stop registrations only.
    renamed = await api.patch(f"{URL}/{entry['id']}", json={"name": "Example Renamed"})
    assert renamed.status_code == 200
    for change in ("disable", "enable", "delete"):
        if change == "delete":
            assert (await api.delete(f"{URL}/{entry['id']}")).status_code == 204
        else:
            await api.patch(f"{URL}/{entry['id']}", json={"enabled": change == "enable"})
        again = await _register(api, uri)
        assert again.status_code == (201 if change == "enable" else 400), change
    async with maker() as s:
        stored = await s.scalar(
            select(OAuth2Client).where(OAuth2Client.client_id == body["client_id"])
        )
    assert stored.provider == OPERATOR_REGISTERED_PROVIDER
    assert stored.redirect_uris == [uri]


async def test_builtin_clients_come_first_and_keep_their_rules(api, monkeypatch) -> None:
    uri = _uri()
    await _create(api, redirect_uris=[uri])
    claude = "https://claude.ai/api/mcp/auth_callback"
    for uris, provider in (((claude, uri), "claude"), ((uri, claude), "operator_registered")):
        body = (await _register(api, *uris)).json()
        assert body["redirect_uris"] == list(uris)
        assert body["provider"] == provider

    # A list the built-in clients accept as Google connected apps stays that
    # client: an entry never costs it its own callback, in either order.
    configured = "https://oauth-redirect.googleusercontent.com/r/example-app"
    monkeypatch.setattr(get_settings(), "google_connected_apps_redirect_uris", configured)
    for uris in ((configured, uri), (uri, configured)):
        body = (await _register(api, *uris)).json()
        assert (body["redirect_uris"], body["provider"]) == ([configured], "google_connected_apps")
    # Next to another built-in callback it is dropped, as without an entry.
    body = (await _register(api, configured, claude, uri)).json()
    assert (body["redirect_uris"], body["provider"]) == ([claude, uri], "claude")
    assert (await _register(api, configured)).json()["provider"] == "google_connected_apps"


async def test_the_documented_sql_finds_and_removes_every_client_of_an_entry(api, maker) -> None:
    """The statements in docs/deployment.md, run as written.

    The stored provider is that of the first accepted URI, so a client that also
    sent a built-in client's URI is found by the redirect URI it stored.
    """
    guide = Path(__file__).resolve().parents[3] / "docs" / "deployment.md"
    section = guide.read_text(encoding="utf-8").split("**Removing a registered client.**", 1)[1]
    block = re.search(r"```sql\n(.*?)```", section, re.S)
    assert block is not None
    find, remove = (part.strip() for part in block.group(1).split(";") if part.strip())

    uri, other = _uri(), _uri()
    await _create(api, redirect_uris=[uri, other])
    claude = "https://claude.ai/api/mcp/auth_callback"
    first = (await _register(api, uri)).json()
    mixed = (await _register(api, claude, uri)).json()
    assert (first["provider"], mixed["provider"]) == (OPERATOR_REGISTERED_PROVIDER, "claude")
    # None lists the URI: another of the entry's URIs, the URI with a suffix, a
    # built-in client, and a stored value PostgreSQL cannot read as jsonb.
    longer = f"{uri}x"
    await _create(api, name="Longer", redirect_uris=[longer])
    unreadable = "https://claude.ai/a\x00b"
    kept = [
        (await _register(api, sent)).json()["client_id"]
        for sent in (other, longer, claude, unreadable)
    ]
    ids = {first["client_id"], mixed["client_id"]}

    find = find.replace("https://client.example.com/oauth/callback", uri)
    async with maker() as s:
        connection = await s.connection()
        found = (await connection.exec_driver_sql(find)).mappings().all()
        assert {row["client_id"] for row in found} == ids
        for client_id in ids:
            removed = await connection.exec_driver_sql(remove.replace("<client id>", client_id))
            assert removed.rowcount == 1
        assert not (await connection.exec_driver_sql(find)).all()
        left = await s.scalars(
            select(OAuth2Client.client_id).where(OAuth2Client.client_id.in_([*ids, *kept]))
        )
        assert set(left) == set(kept)
        await s.execute(delete(OAuth2Client).where(OAuth2Client.client_id.in_(kept)))
        await s.commit()


async def test_one_query_for_every_candidate_and_none_for_a_builtin(api, sync_factory) -> None:  # noqa: F811
    listed = [_uri() for _ in range(3)]
    await _create(api, redirect_uris=listed)
    engine = sync_factory.kw["bind"]
    reads: list[str] = []

    def _seen(conn, cursor, statement, parameters, context, executemany) -> None:
        if "oauth_registration_client" in statement:
            reads.append(statement)

    event.listen(engine, "before_cursor_execute", _seen)
    try:
        response = await _register(api, *listed, *(_uri() for _ in range(5)))
        assert response.json()["redirect_uris"] == listed
        assert len(reads) == 1
        await _register(api, "https://claude.ai/cb", "http://localhost/cb", client_name="Claude")
        # No entry can hold these: they are refused without a read.
        await _register(api, "http://client.example.com/cb", "not a uri")
        with patch.object(oauth_routes, "increment_counter", AsyncMock(return_value=6)):
            assert (await _register(api, listed[0])).status_code == 429
        assert len(reads) == 1
    finally:
        event.remove(engine, "before_cursor_execute", _seen)


@pytest.mark.parametrize("removed", ["disable", "delete"])
async def test_register_authorize_exchange_refresh(
    api,
    world,  # noqa: F811
    sync_factory,  # noqa: F811
    monkeypatch,
    removed,
) -> None:
    uri = "https://connect.client.example.com/oauth/callback?source=directory"
    entry = await _create(api, redirect_uris=[uri])
    registered = await _register(api, uri, client_name="Example MCP Directory")
    assert registered.status_code == 201, registered.text
    client_id = registered.json()["client_id"]

    def _connect(browser: _Browser) -> dict:
        verifier = secrets.token_urlsafe(48)
        params = {
            "response_type": "code",
            "client_id": client_id,
            "redirect_uri": uri,
            "state": "client-state",
            "scope": "memory:read",
            "code_challenge": create_s256_code_challenge(verifier),
            "code_challenge_method": "S256",
        }
        page = browser.get(f"/api/v1/oauth/authorize?{urlencode(params)}")
        assert page.status_code == 200, page.text[:300]
        assert "Example MCP Directory" in page.text
        # The consent page names the host the user is sent to.
        assert '<strong class="redirect-host">connect.client.example.com</strong>' in page.text

        approved = _consent(browser, params)
        assert approved.status_code == 303, approved.text[:300]
        location = httpx.URL(approved.headers["location"])
        assert str(location).startswith(uri + "&")
        assert location.params["state"] == "client-state"

        other = _consent(browser, {**params, "redirect_uri": uri + "a"})
        assert other.status_code == 400

        token = browser.post(
            "/api/v1/oauth/token",
            data={
                "grant_type": "authorization_code",
                "client_id": client_id,
                "code": location.params["code"],
                "redirect_uri": uri,
                "code_verifier": verifier,
            },
        )
        assert token.status_code == 200, token.text
        return token.json()

    def _refresh(browser: _Browser, refresh_token: str):
        return browser.post(
            "/api/v1/oauth/token",
            data={
                "grant_type": "refresh_token",
                "client_id": client_id,
                "refresh_token": refresh_token,
            },
        )

    with _Browser(world.a, sync_factory, monkeypatch, []) as browser:
        tokens = await asyncio.to_thread(_connect, browser)
        rotated = await asyncio.to_thread(_refresh, browser, tokens["refresh_token"])
        assert rotated.status_code == 200, rotated.text
        # No special case: the refresh token rotates and the old one is spent.
        assert rotated.json()["refresh_token"] != tokens["refresh_token"]
        spent = await asyncio.to_thread(_refresh, browser, tokens["refresh_token"])
        assert spent.status_code == 400

        if removed == "disable":
            await api.patch(f"{URL}/{entry['id']}", json={"enabled": False})
        else:
            await api.delete(f"{URL}/{entry['id']}")
        assert (await _register(api, uri)).status_code == 400
        # The registered client and its tokens keep working.
        kept = await asyncio.to_thread(_refresh, browser, rotated.json()["refresh_token"])
        assert kept.status_code == 200, kept.text
        assert (await asyncio.to_thread(_connect, browser))["access_token"]
