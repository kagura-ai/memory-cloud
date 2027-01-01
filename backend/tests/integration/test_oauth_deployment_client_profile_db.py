"""A deployment-defined OAuth client of a host profile, on PostgreSQL (#3406).

The start-up sync writes the ``host_profile`` of an entry like any other
field, and a client whose entry names another profile is an unknown one from
then on, while the rows it issued stay as they are. The literals compared with
are those of ``test_oauth_client_profile_pins_db.py``.

Run on a private database only (``REQUIRE_TEST_DATABASE=1 TEST_DATABASE_URL=...``).
"""

from __future__ import annotations

import json
import secrets
from collections.abc import AsyncIterator
from typing import Any
from uuid import uuid4

import pytest
import pytest_asyncio
from sqlalchemy import delete, select, text
from structlog.testing import capture_logs

import services.oauth_deployment_clients as client_sync
from auth.oauth_client_profile import load_registered_scope
from config.settings import get_settings
from models.auth import OAuth2Client
from tests.auth._host_profiles import LISTED, use_profiles
from tests.integration._oauth_profile_pins import (
    CALLBACK,
    MEMORY_SCOPE,
    REST_PATH,
    UNKNOWN_CLIENT,
    VERIFIER,
    BothEngines,
    Recorded,
    World,
)
from tests.integration._sign_in_pins import shapes
from tests.integration.test_oauth_client_profile_pins_db import (
    CASES,
    SYNC_CHANGED,
    SYNC_FIRST,
    SYNC_NOTHING,
    SYNC_UNCHANGED,
    Clients,
    client_row,
    clients,
    configure,
    deployment_entry,
    expected,
    start,
    sync_id,
    world,
)

pytestmark = [pytest.mark.asyncio(loop_scope="session"), pytest.mark.timeout(120)]

#: Shared fixtures.
__all__ = ["clients", "sync_id", "world"]


@pytest.fixture(autouse=True)
def _one_listed_entry(monkeypatch: pytest.MonkeyPatch) -> None:
    use_profiles(monkeypatch, LISTED)


async def _start(world: World, monkeypatch, *entries: dict[str, Any]) -> tuple[list[str], Any]:
    """One start-up sync of ``entries``: its statement shapes and its one result."""
    configure(monkeypatch, *entries)
    statements, (result,) = await start(world, monkeypatch)
    return statements, result


async def _stored(world: World, client_id: str) -> dict[str, Any]:
    row = await client_row(world, client_id)
    assert row is not None
    return row


# --- the start-up sync ---------------------------------------------------------------------------


async def test_a_new_client_is_stored_with_its_profile(
    world: World, sync_id: str, monkeypatch
) -> None:
    entry = deployment_entry(sync_id, secrets.token_urlsafe(32), host_profile="listed")

    statements, result = await _start(world, monkeypatch, entry)
    assert statements == SYNC_FIRST
    assert (result.created, result.updated) == ((sync_id,), {})
    first = await _stored(world, sync_id)
    assert first["host_profile"] == "listed"

    statements, result = await _start(world, monkeypatch, entry)
    assert statements == SYNC_UNCHANGED
    assert (result.created, result.updated) == ((), {})
    assert await _stored(world, sync_id) == first


async def test_the_key_set_and_removed_later_is_one_changed_field(
    world: World, sync_id: str, monkeypatch
) -> None:
    entry = deployment_entry(sync_id, secrets.token_urlsafe(32))
    await _start(world, monkeypatch, entry)
    before = await _stored(world, sync_id)
    assert (before["host_profile"], before["updated_at"]) == (None, None)

    with capture_logs() as logs:
        statements, result = await _start(world, monkeypatch, {**entry, "host_profile": "listed"})
    assert statements == SYNC_CHANGED
    assert (result.created, result.updated) == ((), {sync_id: ("host_profile",)})
    assert logs == [
        {
            "event": "oauth_deployment_client_updated",
            "client_id": sync_id,
            "fields": ["host_profile"],
            "log_level": "info",
        }
    ]
    parked = await _stored(world, sync_id)
    assert parked["updated_at"] is not None
    assert parked == {**before, "host_profile": "listed", "updated_at": parked["updated_at"]}

    statements, result = await _start(world, monkeypatch, entry)
    assert statements == SYNC_CHANGED
    assert result.updated == {sync_id: ("host_profile",)}
    assert (await _stored(world, sync_id))["host_profile"] is None


async def test_the_row_of_a_removed_entry_keeps_its_profile(
    world: World, sync_id: str, monkeypatch
) -> None:
    entry = deployment_entry(sync_id, secrets.token_urlsafe(32), host_profile="listed")
    await _start(world, monkeypatch, entry)
    before = await _stored(world, sync_id)

    configure(monkeypatch)
    assert await start(world, monkeypatch) == (SYNC_NOTHING, [])
    assert await _stored(world, sync_id) == before
    assert before["host_profile"] == "listed"


async def test_the_profile_is_reported_after_the_other_fields(
    world: World, sync_id: str, monkeypatch
) -> None:
    entry = deployment_entry(sync_id, secrets.token_urlsafe(32))
    await _start(world, monkeypatch, entry)
    changed = {
        **entry,
        "client_name": "Renamed Connector",
        "scope": "memory:read",
        "host_profile": "listed",
    }
    statements, result = await _start(world, monkeypatch, changed)
    assert statements == SYNC_CHANGED
    assert result.updated == {sync_id: ("client_name", "scope", "host_profile")}


# --- a client whose profile changed ---------------------------------------------------------------


async def _grant_rows(world: World, client_id: str) -> dict[str, list[dict[str, Any]]]:
    """The codes and tokens of a client, column by column."""
    async with world.maker() as session:
        return {
            table: [
                dict(row)
                for row in (
                    await session.execute(
                        text(f"SELECT * FROM {table} WHERE client_id = :id ORDER BY id"),
                        {"id": client_id},
                    )
                ).mappings()
            ]
            for table in ("oauth_authorization_codes", "oauth_tokens")
        }


async def test_a_client_that_changed_its_profile_is_unknown_on_the_previous_one(
    clients: Clients, monkeypatch
) -> None:
    world = clients.world
    credentials = {"client_id": clients.deployment, "client_secret": clients.deployment_secret}

    async def code() -> str:
        known = set(world.names)
        await world.record("POST", world.authorize_url(clients.deployment), **world.consent_form())
        (issued,) = [
            real
            for real, name in world.names.items()
            if real not in known and name.startswith("<code:")
        ]
        return issued

    def code_form(value: str) -> dict[str, str]:
        return {
            "grant_type": "authorization_code",
            "code": value,
            "redirect_uri": CALLBACK,
            "code_verifier": VERIFIER,
        }

    issued = await world.request(
        "POST", "/api/v1/oauth/token", data={**code_form(await code()), **credentials}
    )
    assert issued.status_code == 200, issued.text
    tokens = issued.json()
    unused = await code()
    requests = {
        "code": ("token", code_form(unused)),
        "refresh": (
            "token",
            {"grant_type": "refresh_token", "refresh_token": tokens["refresh_token"]},
        ),
        "revoke": ("revoke", {"token": tokens["refresh_token"]}),
        "introspect": ("introspect", {"token": tokens["access_token"]}),
    }

    async def send(name: str, client_id: str) -> Recorded:
        path, form = requests[name]
        return await world.record(
            "POST",
            f"/api/v1/oauth/{path}",
            data={**form, **credentials, "client_id": client_id},
        )

    async def call() -> Recorded:
        bearer = {"authorization": f"Bearer {tokens['access_token']}"}
        return await world.record("GET", REST_PATH, headers=bearer)

    called = await call()
    before = await _grant_rows(world, clients.deployment)
    assert {table: len(rows) for table, rows in before.items()} == {
        "oauth_authorization_codes": 1,
        "oauth_tokens": 1,
    }

    entry = deployment_entry(clients.deployment, clients.deployment_secret, host_profile="listed")
    _, result = await _start(world, monkeypatch, entry)
    assert result.updated == {clients.deployment: ("host_profile",)}

    for name in requests:
        answer = await send(name, clients.deployment)
        assert answer == await send(name, UNKNOWN_CLIENT), name
        assert answer.status in (400, 401), name
        assert answer.body["error"] == "invalid_client", name
        assert answer.statements == ["SELECT oauth_clients"], name

    # An access token issued before is accepted until it expires.
    assert await call() == called
    assert await _grant_rows(world, clients.deployment) == before


# --- the registered scope ---------------------------------------------------------------------------


async def test_the_registered_scope_is_one_read_without_a_lock(clients: Clients) -> None:
    world = clients.world
    async with world.maker() as session:
        row = (
            await session.execute(
                select(OAuth2Client).where(OAuth2Client.client_id == clients.foreign)
            )
        ).scalar_one()
        row.host_profile = "second"
        await session.commit()

    async def read(client_id: str) -> tuple[str | None, list[str]]:
        async with world.maker() as session:
            with BothEngines(*world.engines) as recorder:
                try:
                    scope = await load_registered_scope(session, client_id, host_profile="default")
                except LookupError:
                    scope = "refused"
        return scope, shapes(recorder.statements)

    one_read = ["SELECT oauth_clients"]
    assert await read(clients.own) == (MEMORY_SCOPE, one_read)
    assert await read(UNKNOWN_CLIENT) == (None, one_read)
    assert await read(clients.foreign) == ("refused", one_read)


# --- the clients that stay ------------------------------------------------------------------------------


@pytest_asyncio.fixture(loop_scope="session")
async def parked(clients: Clients, monkeypatch) -> AsyncIterator[str]:
    """One more configured client, whose entry names the listed profile."""
    world = clients.world
    client_id = f"parked-{uuid4().hex[:12]}"
    configured = json.loads(get_settings().oauth_deployment_clients)
    configure(
        monkeypatch,
        *configured,
        deployment_entry(client_id, secrets.token_urlsafe(32), host_profile="listed"),
    )
    await client_sync.sync_deployment_clients_at_startup(world.maker)
    yield client_id
    async with world.maker() as session:
        await session.execute(delete(OAuth2Client).where(OAuth2Client.client_id == client_id))
        await session.commit()


@pytest.mark.parametrize("case", sorted(CASES))
async def test_the_other_clients_are_answered_as_recorded(
    clients: Clients, parked: str, case: str
) -> None:
    assert await CASES[case](clients) == expected("listed", case)
    assert (await _stored(clients.world, parked))["host_profile"] == "listed"


@pytest.mark.parametrize("case", ["CREATED", "REGISTERED"])
async def test_a_created_and_a_registered_client_store_no_profile(
    clients: Clients, parked: str, case: str
) -> None:
    recorded = await CASES[case](clients)
    assert recorded.statements == expected("listed", case).statements
    (client_id,) = clients.created
    async with clients.world.maker() as session:
        stored = await session.execute(
            text("SELECT host_profile_id FROM oauth_clients WHERE client_id = :id"),
            {"id": client_id},
        )
        assert stored.all() == [(None,)]
