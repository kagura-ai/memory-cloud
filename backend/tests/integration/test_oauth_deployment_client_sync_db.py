"""The startup sync of deployment-defined OAuth clients, on PostgreSQL (#3262).

Pins the system row it writes, that an unchanged restart and a secret
rotation write nothing, that a real change updates only what differs, that a
configured id held by another client refuses the whole run, that concurrent
starts give one row, and that with nothing configured no session is opened.
"""

from __future__ import annotations

import asyncio
import hashlib
import json
import secrets
from collections.abc import AsyncIterator
from types import SimpleNamespace
from uuid import uuid4

import pytest
import pytest_asyncio
from sqlalchemy import delete, select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from auth.deployment_clients import DEPLOYMENT_PROVIDER, DEPLOYMENT_SECRET_PLACEHOLDER
from config.oauth_deployment_clients import parse_deployment_clients
from config.settings import get_settings
from models.auth import OAuth2Client, User, Workspace
from services.oauth_deployment_clients import (
    DeploymentClientCollision,
    sync_deployment_clients,
    sync_deployment_clients_at_startup,
)

pytestmark = pytest.mark.asyncio(loop_scope="session")

CALLBACK = "https://client.example/callback"


def _digest(secret: str) -> str:
    return hashlib.sha256(secret.encode()).hexdigest()


def _entry(client_id: str, **overrides) -> dict:
    entry = {
        "client_id": client_id,
        "client_name": "Example Connector",
        "redirect_uris": [CALLBACK],
        "client_secret_sha256": _digest(secrets.token_urlsafe(32)),
    }
    entry.update(overrides)
    return entry


def _parsed(*entries: dict):
    return parse_deployment_clients(json.dumps(list(entries)))


@pytest_asyncio.fixture(loop_scope="session")
async def world(async_engine) -> AsyncIterator[SimpleNamespace]:
    factory = async_sessionmaker(async_engine, class_=AsyncSession, expire_on_commit=False)
    tag = uuid4().hex[:8]
    ids = SimpleNamespace(one=f"dep-one-{tag}", two=f"dep-two-{tag}", owner=f"dep-owner-{tag}")
    yield SimpleNamespace(factory=factory, tag=tag, **vars(ids))
    async with factory() as s:
        await s.execute(delete(OAuth2Client).where(OAuth2Client.client_id.like(f"%-{tag}")))
        await s.execute(delete(Workspace).where(Workspace.owner_user_id == ids.owner))
        await s.execute(delete(User).where(User.user_id == ids.owner))
        await s.commit()


async def _sync(world, entries) -> object:
    async with world.factory() as s, s.begin():
        return await sync_deployment_clients(s, entries)


async def _row(world, client_id: str) -> OAuth2Client | None:
    async with world.factory() as s:
        return (
            await s.execute(select(OAuth2Client).where(OAuth2Client.client_id == client_id))
        ).scalar_one_or_none()


async def test_the_created_row_is_a_marked_system_row(world):
    entry = _entry(world.one, token_endpoint_auth_method="client_secret_basic")
    result = await _sync(world, _parsed(entry))
    assert result.created == (world.one,)

    row = await _row(world, world.one)
    assert row is not None
    assert row.owner_id is None
    assert row.workspace_id is None
    assert row.provider == DEPLOYMENT_PROVIDER
    assert row.client_secret_hash == DEPLOYMENT_SECRET_PLACEHOLDER
    assert row.client_secret_hash != entry["client_secret_sha256"]
    assert row.client_name == "Example Connector"
    assert row.redirect_uris == [CALLBACK]
    assert row.grant_types == ["authorization_code", "refresh_token"]
    assert row.response_types == ["code"]
    assert row.token_endpoint_auth_method == "client_secret_basic"
    assert "memory:admin" not in row.scope.split()
    assert row.hidden_at is None
    assert row.visibility_expires_at is None
    assert row.plaintext_secret_encrypted is None
    assert row.updated_at is None


async def test_an_unchanged_restart_and_a_rotation_write_nothing(world):
    entry = _entry(world.one)
    await _sync(world, _parsed(entry))
    before = await _row(world, world.one)

    again = await _sync(world, _parsed(entry))
    assert again.created == () and again.updated == {}
    rotated = await _sync(
        world, _parsed({**entry, "client_secret_sha256": _digest(secrets.token_urlsafe(32))})
    )
    assert rotated.created == () and rotated.updated == {}

    after = await _row(world, world.one)
    assert before.updated_at is None
    assert after.updated_at is None
    assert after.client_secret_hash == DEPLOYMENT_SECRET_PLACEHOLDER


async def test_a_real_change_updates_only_what_differs(world, caplog):
    entry = _entry(world.one)
    await _sync(world, _parsed(entry))
    changed = {
        **entry,
        "client_name": "Renamed Connector",
        "redirect_uris": [CALLBACK, "https://client.example/second"],
        "scope": "memory:read offline_access",
        "token_endpoint_auth_method": "client_secret_basic",
    }
    result = await _sync(world, _parsed(changed))
    assert result.updated == {
        world.one: ("client_name", "redirect_uris", "scope", "token_endpoint_auth_method")
    }
    row = await _row(world, world.one)
    assert row.client_name == "Renamed Connector"
    assert row.redirect_uris == [CALLBACK, "https://client.example/second"]
    assert row.scope == "memory:read offline_access"
    assert row.token_endpoint_auth_method == "client_secret_basic"
    assert row.updated_at is not None


async def test_a_tampered_system_row_is_restored(world):
    await _sync(world, _parsed(_entry(world.one)))
    async with world.factory() as s, s.begin():
        row = (
            await s.execute(select(OAuth2Client).where(OAuth2Client.client_id == world.one))
        ).scalar_one()
        row.client_secret_hash = _digest("written-into-the-row")
        row.grant_types = ["authorization_code", "refresh_token", "client_credentials"]
    result = await _sync(world, _parsed(_entry(world.one)))
    assert set(result.updated[world.one]) == {"client_secret_hash", "grant_types"}
    row = await _row(world, world.one)
    assert row.client_secret_hash == DEPLOYMENT_SECRET_PLACEHOLDER
    assert row.grant_types == ["authorization_code", "refresh_token"]


async def _stored_client(world, client_id: str, **values) -> None:
    async with world.factory() as s, s.begin():
        s.add(
            OAuth2Client(
                client_id=client_id,
                client_secret_hash=_digest("stored"),
                client_name="Stored",
                redirect_uris=[CALLBACK],
                grant_types=["authorization_code", "refresh_token"],
                response_types=["code"],
                scope="memory:read",
                token_endpoint_auth_method="client_secret_post",
                **values,
            )
        )


async def _account_with_workspace(world):
    workspace_id = uuid4()
    async with world.factory() as s, s.begin():
        s.add(User(user_id=world.owner, email=f"{world.owner}@example.test", name="o", role="user"))
        await s.flush()
        s.add(
            Workspace(
                id=workspace_id,
                name=f"ws-{world.tag}",
                plan_name="pro",
                owner_user_id=world.owner,
                daily_api_limit=1000,
                weekly_api_limit=5000,
            )
        )
    return workspace_id


@pytest.mark.parametrize(
    "kind", ["account", "ownerless_unmarked", "marked_with_owner", "marked_with_workspace"]
)
async def test_a_collision_refuses_the_whole_run(world, kind):
    values: dict = {"provider": "custom"}
    if kind == "account":
        values["owner_id"] = world.owner
        values["workspace_id"] = await _account_with_workspace(world)
    elif kind == "marked_with_owner":
        values = {"provider": DEPLOYMENT_PROVIDER, "owner_id": world.owner}
    elif kind == "marked_with_workspace":
        values = {
            "provider": DEPLOYMENT_PROVIDER,
            "workspace_id": await _account_with_workspace(world),
        }
    await _stored_client(world, world.two, **values)

    with pytest.raises(DeploymentClientCollision) as excinfo:
        await _sync(world, _parsed(_entry(world.one), _entry(world.two)))
    message = str(excinfo.value)
    assert "entry 2" in message and world.two in message

    # Nothing of the run was written; the stored client is untouched.
    assert await _row(world, world.one) is None
    stored = await _row(world, world.two)
    assert stored.client_name == "Stored"
    assert stored.client_secret_hash == _digest("stored")


async def test_concurrent_starts_give_one_row(world):
    entries = _parsed(_entry(world.one))
    results = await asyncio.gather(*(_sync(world, entries) for _ in range(4)))
    assert sum(len(r.created) for r in results) == 1
    async with world.factory() as s:
        rows = (
            (await s.execute(select(OAuth2Client).where(OAuth2Client.client_id == world.one)))
            .scalars()
            .all()
        )
    assert len(rows) == 1


async def test_a_removed_entry_leaves_its_row(world):
    await _sync(world, _parsed(_entry(world.one), _entry(world.two)))
    result = await _sync(world, _parsed(_entry(world.two)))
    assert result.created == () and result.updated == {}
    assert await _row(world, world.one) is not None


async def test_the_startup_step_syncs_through_its_session(world, monkeypatch):
    monkeypatch.setattr(get_settings(), "oauth_deployment_clients", json.dumps([_entry(world.one)]))
    await sync_deployment_clients_at_startup(world.factory)
    assert (await _row(world, world.one)).provider == DEPLOYMENT_PROVIDER


async def test_the_startup_step_raises_on_a_collision(world, monkeypatch):
    await _stored_client(world, world.one, provider="custom")
    monkeypatch.setattr(get_settings(), "oauth_deployment_clients", json.dumps([_entry(world.one)]))
    with pytest.raises(DeploymentClientCollision):
        await sync_deployment_clients_at_startup(world.factory)


async def test_with_nothing_configured_no_session_is_opened(monkeypatch):
    monkeypatch.setattr(get_settings(), "oauth_deployment_clients", "")

    def _no_session():
        raise AssertionError("a session was opened")

    import db.base

    monkeypatch.setattr(db.base, "_get_session_factory", _no_session)
    await sync_deployment_clients_at_startup()
    await sync_deployment_clients_at_startup(_no_session)
