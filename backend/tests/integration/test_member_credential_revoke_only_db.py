"""Only a credential's owner receives a new secret for it, on real rows.

A workspace owner or admin acting on another member's API key or OAuth app
through the member-credential regenerate routes revokes it: the old secret
stops working, nothing is minted for the member, and the response carries no
secret. The member's own regenerate is unchanged. A connector's write key
rotated by someone other than its owner is replaced (the connector keeps
working) but not returned.
"""

from __future__ import annotations

import hashlib
from datetime import timedelta
from types import SimpleNamespace
from unittest.mock import MagicMock
from uuid import uuid4

import pytest
from fastapi import BackgroundTasks
from sqlalchemy import delete, func, select

from api.routes import member_credentials
from api.routes.member_credentials import regenerate_api_key, regenerate_oauth_secret
from auth.api_keys import APIKeyManager
from models.auth import APIKey, OAuth2Client
from models.operation_history import OperationHistory
from services.security_notification_service import SecurityEvent
from utils.datetime import utcnow

_REQUEST = SimpleNamespace(client=None, headers={})


@pytest.fixture
def notices(monkeypatch) -> MagicMock:
    recorder = MagicMock()
    monkeypatch.setattr(member_credentials, "schedule_security_notification", recorder)
    return recorder


async def _member_key(world, user_id: str, workspace) -> tuple[str, APIKey]:
    plaintext, row = await APIKeyManager(world.db).create_key(
        name=f"key-{uuid4().hex[:6]}",
        user_id=user_id,
        workspace_id=workspace.id,
        auto_hide_minutes=10,
    )
    await world.db.commit()
    return plaintext, row


async def _key_count(world, user_id: str) -> int:
    return await world.db.scalar(
        select(func.count()).select_from(APIKey).where(APIKey.user_id == user_id)
    )


async def _regenerate(world, workspace, target: str, caller: str, key_id: str):
    return await regenerate_api_key(
        workspace.id,
        target,
        _REQUEST,
        BackgroundTasks(),
        {"user_id": caller, "sub": caller},
        world.db,
        key_id=key_id,
    )


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("caller_role", "target_role"),
    [("owner", "member"), ("owner", "admin"), ("owner", "viewer"), ("admin", "member")],
)
async def test_a_manager_revokes_another_members_key_and_gets_no_key(
    connector_world, fernet_api_key_secret, notices, caller_role, target_role
):
    world = connector_world
    owner = await world.user("rv-owner")
    admin = await world.user("rv-admin")
    target = await world.user("rv-target")
    ws = await world.workspace(owner, **{admin: "admin", target: target_role})
    workspace_id = ws.id
    plaintext, key = await _member_key(world, target, ws)
    key_pk, public_id = key.id, key.public_id
    caller = owner if caller_role == "owner" else admin
    assert await APIKeyManager(world.db).verify_key(plaintext) is not None
    keys_before = await _key_count(world, target)

    response = await _regenerate(world, ws, target, caller, public_id)

    assert response.status == "revoked"
    assert response.key is None
    assert response.key_id == public_id
    assert plaintext not in response.model_dump_json()
    # Nothing was minted for the member; the selected key is revoked, keeps no
    # at-rest copy and no longer authenticates.
    assert await _key_count(world, target) == keys_before
    world.db.expire_all()
    row = await world.db.scalar(select(APIKey).where(APIKey.id == key_pk))
    assert row is not None and row.revoked_at is not None
    assert row.plaintext_encrypted is None
    assert await APIKeyManager(world.db).verify_key(plaintext) is None
    # The member is told it was revoked, by whom.
    ((_, kwargs),) = notices.call_args_list
    assert kwargs["user_id"] == target
    assert kwargs["event"] == SecurityEvent.API_KEY_REVOKED
    assert kwargs["actor_user_id"] == caller
    history = (
        await world.db.scalars(
            select(OperationHistory.operation).where(
                OperationHistory.workspace_id == workspace_id,
                OperationHistory.target_id == public_id,
            )
        )
    ).all()
    assert list(history) == ["credential.revoked"]


@pytest.mark.asyncio
async def test_the_members_own_regenerate_still_returns_a_new_key(
    connector_world, fernet_api_key_secret, notices
):
    world = connector_world
    owner = await world.user("rv-owner")
    member = await world.user("rv-member")
    ws = await world.workspace(owner, **{member: "member"})
    plaintext, key = await _member_key(world, member, ws)

    response = await _regenerate(world, ws, member, member, key.public_id)

    assert response.status == "regenerated"
    assert response.key and response.key != plaintext
    assert response.key_id != key.public_id
    manager = APIKeyManager(world.db)
    assert await manager.verify_key(plaintext) is None
    verified = await manager.verify_key(response.key)
    assert verified is not None and verified.user_id == member
    ((_, kwargs),) = notices.call_args_list
    assert kwargs["event"] == SecurityEvent.API_KEY_REGENERATED
    assert kwargs["actor_user_id"] == member


@pytest.mark.asyncio
async def test_an_owner_may_still_regenerate_their_own_key(
    connector_world, fernet_api_key_secret, notices
):
    world = connector_world
    owner = await world.user("rv-owner")
    ws = await world.workspace(owner)
    _, key = await _member_key(world, owner, ws)

    response = await _regenerate(world, ws, owner, owner, key.public_id)

    assert response.status == "regenerated"
    assert response.key


@pytest.fixture
async def oauth_apps(connector_world):
    """OAuth apps the tests create; deleted afterwards by their ids."""
    created: list[str] = []
    yield created
    await connector_world.db.rollback()
    await connector_world.db.execute(
        delete(OAuth2Client).where(OAuth2Client.client_id.in_(created))
    )
    await connector_world.db.commit()


async def _oauth_app(world, owner_id: str, workspace, created: list[str]) -> str:
    client_id = f"oc-{uuid4().hex[:10]}"
    world.db.add(
        OAuth2Client(
            client_id=client_id,
            client_secret_hash=hashlib.sha256(b"known-secret").hexdigest(),
            client_name=client_id,
            owner_id=owner_id,
            workspace_id=workspace.id,
            redirect_uris=["https://example.com/callback"],
        )
    )
    await world.db.commit()
    created.append(client_id)
    return client_id


@pytest.mark.asyncio
@pytest.mark.parametrize("caller_role", ["owner", "admin"])
async def test_a_manager_revokes_another_members_oauth_secret_and_gets_none(
    connector_world, fernet_api_key_secret, notices, oauth_apps, caller_role
):
    world = connector_world
    owner = await world.user("rv-owner")
    admin = await world.user("rv-admin")
    member = await world.user("rv-member")
    ws = await world.workspace(owner, **{admin: "admin", member: "member"})
    client_id = await _oauth_app(world, member, ws, oauth_apps)
    caller = owner if caller_role == "owner" else admin

    response = await regenerate_oauth_secret(
        ws.id, member, _REQUEST, BackgroundTasks(), {"user_id": caller, "sub": caller}, world.db
    )

    assert response.status == "revoked"
    assert response.client_secret is None
    world.db.expire_all()
    app = await world.db.scalar(select(OAuth2Client).where(OAuth2Client.client_id == client_id))
    assert app is not None
    assert app.client_secret_hash != hashlib.sha256(b"known-secret").hexdigest()
    assert app.plaintext_secret_encrypted is None
    assert app.hidden_at is not None
    ((_, kwargs),) = notices.call_args_list
    assert kwargs["user_id"] == member
    assert kwargs["event"] == SecurityEvent.OAUTH_SECRET_REVOKED
    assert kwargs["actor_user_id"] == caller


@pytest.mark.asyncio
async def test_the_members_own_oauth_regenerate_still_returns_a_secret(
    connector_world, fernet_api_key_secret, notices, oauth_apps
):
    world = connector_world
    owner = await world.user("rv-owner")
    member = await world.user("rv-member")
    ws = await world.workspace(owner, **{member: "member"})
    client_id = await _oauth_app(world, member, ws, oauth_apps)

    response = await regenerate_oauth_secret(
        ws.id, member, _REQUEST, BackgroundTasks(), {"user_id": member, "sub": member}, world.db
    )

    assert response.status == "regenerated"
    assert response.client_secret
    world.db.expire_all()
    app = await world.db.scalar(select(OAuth2Client).where(OAuth2Client.client_id == client_id))
    assert app is not None
    assert app.client_secret_hash == hashlib.sha256(response.client_secret.encode()).hexdigest()


@pytest.mark.asyncio
@pytest.mark.parametrize("rotator", ["key_owner", "other_admin"])
async def test_connector_key_rotation_returns_the_key_only_to_its_owner(
    connector_world, fernet_api_key_secret, monkeypatch, rotator
):
    from api.routes import workspace_connectors
    from api.routes.workspace_connectors import rotate_connector_kmc_key
    from models.resource import WorkspaceConnector

    monkeypatch.setattr(workspace_connectors, "schedule_security_notification", MagicMock())
    world = connector_world
    owner = await world.user("rv-owner")
    installer = await world.user("rv-installer")
    other = await world.user("rv-other")
    ws = await world.workspace(owner, **{installer: "admin", other: "admin"})
    provisioned = await world.connector(ws, installer)
    await world.db.commit()
    connector_id = provisioned.connector.id
    caller = installer if rotator == "key_owner" else other

    response = await rotate_connector_kmc_key(
        connector_id,
        _REQUEST,
        BackgroundTasks(),
        {"user_id": caller, "current_workspace_id": ws.id},
        world.db,
    )

    connector = await world.db.scalar(
        select(WorkspaceConnector).where(WorkspaceConnector.id == connector_id)
    )
    assert connector is not None
    stored = connector.get_kmc_api_key()
    verified = await APIKeyManager(world.db).verify_key(stored)
    # The connector keeps working with the new key, still the installer's.
    assert verified is not None and verified.user_id == installer
    if rotator == "key_owner":
        assert response.kmc_api_key == stored
        assert response.kmc_api_key_returned is True
    else:
        assert response.kmc_api_key is None
        assert response.kmc_api_key_returned is False
        assert stored not in response.model_dump_json()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("caller_role", "target_role"),
    [("admin", "admin"), ("admin", "owner"), ("member", "member")],
)
async def test_a_caller_without_authority_over_the_target_revokes_nothing(
    connector_world, fernet_api_key_secret, notices, caller_role, target_role
):
    """The revoke branch keeps the permission matrix: an admin acts on
    members/viewers only, a member on nobody else. Refused, the key still works."""
    from utils.exceptions import AuthorizationError

    world = connector_world
    owner = await world.user("rv-owner")
    caller = await world.user("rv-caller")
    if target_role == "owner":
        target = owner
        ws = await world.workspace(owner, **{caller: caller_role})
    else:
        target = await world.user("rv-target")
        ws = await world.workspace(owner, **{caller: caller_role, target: target_role})
    plaintext, key = await _member_key(world, target, ws)
    public_id = key.public_id

    with pytest.raises(AuthorizationError):
        await _regenerate(world, ws, target, caller, public_id)

    await world.db.rollback()
    verified = await APIKeyManager(world.db).verify_key(plaintext)
    assert verified is not None and verified.user_id == target
    notices.assert_not_called()


async def _grants(world, client_id: str, user_id: str) -> tuple[str, str]:
    """An issued token pair and a pending authorization code of the app."""
    from models.auth import OAuth2AuthorizationCode, OAuth2Token

    access, code = f"at-{uuid4().hex}", f"code-{uuid4().hex}"
    world.db.add_all(
        [
            OAuth2Token(
                client_id=client_id,
                user_id=user_id,
                access_token=access,
                refresh_token=f"rt-{uuid4().hex}",
                scope="memory:read",
            ),
            OAuth2AuthorizationCode(
                code=code,
                client_id=client_id,
                user_id=user_id,
                redirect_uri="https://example.com/callback",
                scope="memory:read",
                expires_at=utcnow() + timedelta(minutes=5),
            ),
        ]
    )
    await world.db.commit()
    return access, code


async def _token_state(world, access: str) -> tuple[bool, bool, bool]:
    from models.auth import OAuth2Token

    world.db.expire_all()
    token = await world.db.scalar(select(OAuth2Token).where(OAuth2Token.access_token == access))
    assert token is not None
    return (
        token.revoked,
        token.access_token_revoked_at is not None,
        token.refresh_token_revoked_at is not None,
    )


async def _code_exists(world, code: str) -> bool:
    from models.auth import OAuth2AuthorizationCode

    return (
        await world.db.scalar(
            select(func.count())
            .select_from(OAuth2AuthorizationCode)
            .where(OAuth2AuthorizationCode.code == code)
        )
    ) == 1


async def _drop_codes(world, codes: list[str]) -> None:
    from models.auth import OAuth2AuthorizationCode

    await world.db.rollback()
    await world.db.execute(
        delete(OAuth2AuthorizationCode).where(OAuth2AuthorizationCode.code.in_(codes))
    )
    await world.db.commit()


@pytest.mark.asyncio
async def test_revoking_another_members_oauth_secret_ends_the_apps_tokens(
    connector_world, fernet_api_key_secret, notices, oauth_apps
):
    world = connector_world
    owner = await world.user("rv-owner")
    member = await world.user("rv-member")
    other = await world.user("rv-other")
    ws = await world.workspace(owner, **{member: "member", other: "member"})
    client_id = await _oauth_app(world, member, ws, oauth_apps)
    other_client = await _oauth_app(world, other, ws, oauth_apps)
    access, code = await _grants(world, client_id, member)
    second_user_access, second_code = await _grants(world, client_id, other)
    untouched_access, untouched_code = await _grants(world, other_client, other)
    try:
        response = await regenerate_oauth_secret(
            ws.id, member, _REQUEST, BackgroundTasks(), {"user_id": owner, "sub": owner}, world.db
        )
        assert response.status == "revoked"
        # Every token the app was issued (whoever signed in) and every pending
        # code of the app end with the secret, in the same commit.
        assert await _token_state(world, access) == (True, True, True)
        assert await _token_state(world, second_user_access) == (True, True, True)
        assert not await _code_exists(world, code)
        assert not await _code_exists(world, second_code)
        # Another app is untouched.
        assert await _token_state(world, untouched_access) == (False, False, False)
        assert await _code_exists(world, untouched_code)
    finally:
        await _drop_codes(world, [code, second_code, untouched_code])


@pytest.mark.asyncio
async def test_the_members_own_oauth_regenerate_leaves_its_tokens(
    connector_world, fernet_api_key_secret, notices, oauth_apps
):
    world = connector_world
    owner = await world.user("rv-owner")
    member = await world.user("rv-member")
    ws = await world.workspace(owner, **{member: "member"})
    client_id = await _oauth_app(world, member, ws, oauth_apps)
    access, code = await _grants(world, client_id, member)
    try:
        response = await regenerate_oauth_secret(
            ws.id, member, _REQUEST, BackgroundTasks(), {"user_id": member, "sub": member}, world.db
        )
        assert response.status == "regenerated"
        assert await _token_state(world, access) == (False, False, False)
        assert await _code_exists(world, code)
    finally:
        await _drop_codes(world, [code])
