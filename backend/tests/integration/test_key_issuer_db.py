"""The issuer of an API key that is not its holder, on real rows.

* a key a workspace owner provisions for a member with an owner API key
  carries the owner as its issuer; verifying it marks the request delegated;
  such a request manages nothing (no further keys, no owner/admin check);
* the f80 backfill (``db.key_issuer_backfill``) marks the keys that the
  records name as issued by someone else and leaves the others;
* a connector's channel route is checked as the connector's key: a key issued
  by someone other than its owner cannot be routed into the owner's private
  context.
"""

from __future__ import annotations

from datetime import UTC, timedelta
from types import SimpleNamespace
from unittest.mock import MagicMock
from uuid import uuid4

import pytest
from fastapi import BackgroundTasks
from sqlalchemy import select, text, update

from auth.agent_scope import set_agent_scope, set_agent_scope_from_verified
from auth.api_keys import APIKeyManager
from auth.credential_delegation import credential_is_delegated, set_credential_delegated
from models.auth import APIKey, AuditLog, Context
from models.operation_history import OperationHistory
from utils.datetime import utcnow
from utils.exceptions import AuthorizationError, ValidationError

_REQUEST = SimpleNamespace(client=None, headers={})


def _owner_key_principal(owner: str, workspace_id) -> dict:
    return {
        "user_id": owner,
        "sub": owner,
        "email": f"{owner}@example.com",
        "api_key_workspace_id": workspace_id,
        "api_key_prefix": "kagura_test",
        "auth_type": "api_key",
    }


@pytest.mark.asyncio
async def test_an_owner_provisioned_key_is_delegated_and_manages_nothing(
    connector_world, fernet_api_key_secret, monkeypatch
):
    from api.routes import member_credentials
    from api.routes.member_credentials import _owner_provisioned_mint
    from auth.programmatic_workspace_auth import authorize_workspace_management
    from auth.workspace_roles import WorkspaceRole
    from models.schemas import CreateAPIKeyRequest
    from services.permission_service import PermissionService

    monkeypatch.setattr(member_credentials, "schedule_security_notification", MagicMock())
    world = connector_world
    owner = await world.user("ik-owner")
    member = await world.user("ik-member")
    ws = await world.workspace(owner, **{member: "member"})
    await world.db.commit()

    minted = await _owner_provisioned_mint(
        ws.id,
        member,
        CreateAPIKeyRequest(name="service", expires_days=30),
        _owner_key_principal(owner, ws.id),
        world.db,
        _REQUEST,
        BackgroundTasks(),
    )
    assert minted["issued_by_other"] is True
    row = await world.db.scalar(select(APIKey).where(APIKey.public_id == minted["id"]))
    assert row is not None and row.issued_by_user_id == owner and row.user_id == member

    try:
        verified = await APIKeyManager(world.db).verify_key(minted["plaintext_key"])
        assert verified is not None and verified.issued_by_user_id == owner
        set_agent_scope_from_verified(verified)
        assert credential_is_delegated() is True

        # Even after the member becomes the owner, the key manages nothing.
        perms = PermissionService(world.db)
        with pytest.raises(AuthorizationError):
            await perms.check_workspace_admin(owner, ws.id)
        with pytest.raises(AuthorizationError):
            await authorize_workspace_management(
                _owner_key_principal(owner, ws.id),
                ws.id,
                world.db,
                session_required_role=WorkspaceRole.OWNER,
            )
        # A member-level check still passes.
        await perms.check_workspace_access(member, ws.id, required_role=WorkspaceRole.MEMBER)
    finally:
        set_agent_scope(None)
    assert credential_is_delegated() is False

    # A key the holder issues is not delegated.
    plaintext, own = await APIKeyManager(world.db).create_key(
        name="own", user_id=member, workspace_id=ws.id, issued_by_user_id=member
    )
    assert own.issued_by_user_id is None
    await world.db.commit()
    verified = await APIKeyManager(world.db).verify_key(plaintext)
    assert verified is not None and verified.issued_by_user_id is None


async def _history(world, ws, *, actor, subject, target, at) -> None:
    from services.operation_history_writer import record_operation

    record_operation(
        world.db,
        operation="credential.issued",
        actor_user_id=actor,
        subject_user_id=subject,
        workspace_id=ws.id,
        target_id=target,
        at=at,
        event_key=f"test:{target}:{uuid4().hex}",
    )
    await world.db.flush()


async def _migration_backfill(world) -> None:
    """What migration f80 runs (``:before`` NULL: every recorded issue)."""
    from sqlalchemy import bindparam
    from sqlalchemy.types import DateTime

    from db.key_issuer_backfill import MIGRATION_STATEMENTS

    for statement in MIGRATION_STATEMENTS:
        clause = text(statement)
        if ":before" in statement:
            clause = clause.bindparams(bindparam("before", None, type_=DateTime(timezone=True)))
        await world.db.execute(clause)
    await world.db.commit()
    world.db.expire_all()


@pytest.mark.asyncio
async def test_the_backfill_marks_keys_the_records_name(connector_world, fernet_api_key_secret):
    world = connector_world
    owner = await world.user("bf-owner")
    admin = await world.user("bf-admin")
    member = await world.user("bf-member")
    ws = await world.workspace(owner, **{admin: "admin", member: "member"})
    manager = APIKeyManager(world.db)
    keys = {}
    for name in ("provisioned", "admin_issued", "self_issued", "rekeyed", "no_record"):
        _, keys[name] = await manager.create_key(
            name=f"bf-{name}", user_id=member, workspace_id=ws.id
        )
    await world.db.flush()
    keys = {name: SimpleNamespace(id=k.id, public_id=k.public_id) for name, k in keys.items()}
    now = utcnow()
    # 1. an owner-provisioned key (audit row only)
    world.db.add(
        AuditLog(
            user_email=f"{owner}@api",
            user_id=owner,
            action="member_api_key_provisioned",
            resource=f"api_key:{keys['provisioned'].public_id}",
            user_metadata={"target": member},
        )
    )
    # 2. an administrator's issue is the latest
    await _history(
        world, ws, actor=admin, subject=member, target=keys["admin_issued"].public_id, at=now
    )
    # 3. issued by its holder
    await _history(
        world, ws, actor=member, subject=member, target=keys["self_issued"].public_id, at=now
    )
    # 4. an administrator's issue, then a re-key by nobody
    await _history(
        world,
        ws,
        actor=admin,
        subject=member,
        target=keys["rekeyed"].public_id,
        at=now - timedelta(days=1),
    )
    await _history(world, ws, actor=None, subject=member, target=keys["rekeyed"].public_id, at=now)
    # 5. a connector key moved to the owner, never rotated (no issue row)
    provisioned = await world.connector(ws, admin)
    connector_key = await world.db.scalar(
        select(APIKey).where(
            APIKey.connector_id == provisioned.connector.id, APIKey.revoked_at.is_(None)
        )
    )
    assert connector_key is not None
    connector_key = SimpleNamespace(id=connector_key.id, public_id=connector_key.public_id)
    await world.db.execute(
        update(APIKey).where(APIKey.id == connector_key.id).values(user_id=owner)
    )
    await world.db.execute(
        OperationHistory.__table__.delete().where(
            OperationHistory.target_id == connector_key.public_id
        )
    )
    # 6. a connector whose provisioner left: its first key moved to the owner,
    # then the owner rotated it (a key minted after the move, no issue row on
    # a plan that records no history): the rotated key is the owner's own.
    rotated = await world.connector(ws, admin)
    first = await world.db.scalar(select(APIKey).where(APIKey.connector_id == rotated.connector.id))
    assert first is not None
    first_id = first.id
    await world.db.execute(
        update(APIKey)
        .where(APIKey.id == first_id)
        .values(user_id=owner, revoked_at=now, created_at=now - timedelta(days=2))
    )
    _, after_move = await manager.create_key(
        name=f"bf-rotated-{uuid4().hex[:6]}",
        user_id=owner,
        workspace_id=ws.id,
        connector_id=rotated.connector.id,
    )
    after_move_id = after_move.id
    await world.db.execute(
        OperationHistory.__table__.delete().where(
            OperationHistory.target_id.in_([first.public_id, after_move.public_id])
        )
    )
    await world.db.commit()

    await _migration_backfill(world)

    async def issuer(key_id: int) -> str | None:
        return await world.db.scalar(select(APIKey.issued_by_user_id).where(APIKey.id == key_id))

    assert await issuer(keys["provisioned"].id) == owner
    assert await issuer(keys["admin_issued"].id) == admin
    assert await issuer(keys["self_issued"].id) is None
    assert await issuer(keys["rekeyed"].id) is None
    assert await issuer(keys["no_record"].id) is None
    assert await issuer(connector_key.id) == admin
    assert await issuer(after_move_id) is None

    # Running it again changes nothing.
    await _migration_backfill(world)
    assert await issuer(keys["provisioned"].id) == owner

    # The operator command's --mark reads the issues recorded before its
    # cut-off only (a later rotation by a non-owner hands the key to nobody),
    # and never the connector-move statement.
    from cli.delegated_credentials import mark_key_issuers

    await world.db.execute(
        update(APIKey)
        .where(APIKey.id.in_([keys["admin_issued"].id, connector_key.id]))
        .values(issued_by_user_id=None)
    )
    await world.db.commit()
    assert (
        await mark_key_issuers(world.db, before=now.replace(tzinfo=UTC) - timedelta(hours=1)) == 0
    )
    await world.db.commit()
    world.db.expire_all()
    assert await issuer(keys["admin_issued"].id) is None
    assert (
        await mark_key_issuers(world.db, before=now.replace(tzinfo=UTC) + timedelta(hours=1)) == 1
    )
    await world.db.commit()
    world.db.expire_all()
    assert await issuer(keys["admin_issued"].id) == admin
    assert await issuer(connector_key.id) is None


@pytest.mark.asyncio
@pytest.mark.parametrize("delegated_key", [False, True])
async def test_a_channel_route_is_checked_as_the_connector_key(
    connector_world, fernet_api_key_secret, delegated_key
):
    from services.connector_channel_routes import ChannelRouteInput
    from services.connector_provisioning import ConnectorProvisioningService

    world = connector_world
    owner = await world.user("cr-owner")
    admin = await world.user("cr-admin")
    ws = await world.workspace(owner, **{admin: "admin"})
    provisioned = await world.connector(ws, owner)
    private = Context(
        id=uuid4(),
        workspace_id=ws.id,
        name=f"cr-{uuid4().hex[:6]}",
        created_by=owner,
        is_private=True,
    )
    world.db.add(private)
    if delegated_key:
        await world.db.execute(
            update(APIKey)
            .where(APIKey.connector_id == provisioned.connector.id)
            .values(issued_by_user_id=admin)
        )
    await world.db.commit()
    route = ChannelRouteInput(channel_id="C0123456789", action="route", context_id=private.id)
    service = ConnectorProvisioningService(world.db)

    if delegated_key:
        with pytest.raises(ValidationError):
            await service._check_route_destinations_writable([route], provisioned.connector)
    else:
        await service._check_route_destinations_writable([route], provisioned.connector)
    # The configuring request's own flag is untouched.
    assert credential_is_delegated() is False
    set_credential_delegated(False)


@pytest.mark.asyncio
async def test_a_delegated_key_of_an_administrator_administers_nothing_on_mcp(
    connector_world, fernet_api_key_secret
):
    """The MCP owner/admin gates (connector and resource setup, agent
    registry, secrets) read the role through ``_get_workspace_member_role``:
    under a key issued by someone else it is ``member`` at most, and no key
    is minted on such a request."""
    from mcp_server.tools._helpers import _get_workspace_member_role
    from mcp_server.tools.resource import _check_owner_admin_role

    world = connector_world
    owner = await world.user("mr-owner")
    admin = await world.user("mr-admin")
    viewer = await world.user("mr-viewer")
    ws = await world.workspace(owner, **{admin: "admin", viewer: "viewer"})
    await world.db.commit()

    assert await _get_workspace_member_role(world.db, admin, ws.id) == "admin"
    assert await _check_owner_admin_role(world.db, admin, ws.id) is None
    set_credential_delegated(True)
    try:
        assert await _get_workspace_member_role(world.db, admin, ws.id) == "member"
        assert await _get_workspace_member_role(world.db, owner, ws.id) == "member"
        assert await _get_workspace_member_role(world.db, viewer, ws.id) == "viewer"
        refused = await _check_owner_admin_role(world.db, admin, ws.id)
        assert refused is not None and "permission_denied" in refused[0].text
        with pytest.raises(AuthorizationError):
            await APIKeyManager(world.db).create_key(
                name=f"mr-{uuid4().hex[:6]}", user_id=admin, workspace_id=ws.id
            )
    finally:
        set_credential_delegated(False)
    assert (
        await world.db.scalar(
            select(APIKey.id).where(APIKey.user_id == admin, APIKey.name.like("mr-%"))
        )
        is None
    )


@pytest.mark.asyncio
async def test_a_departure_rekey_makes_the_moved_key_its_new_holders_own(
    connector_world, fernet_api_key_secret
):
    from services.connector_key_ownership import settle_departing_credentials

    world = connector_world
    owner = await world.user("rk-owner")
    admin = await world.user("rk-admin")
    ws = await world.workspace(owner, **{admin: "admin"})
    provisioned = await world.connector(ws, admin)
    key_id = await world.db.scalar(
        select(APIKey.id).where(
            APIKey.connector_id == provisioned.connector.id, APIKey.revoked_at.is_(None)
        )
    )
    # Marked at the upgrade (for example, an earlier rotation by someone else).
    await world.db.execute(
        update(APIKey).where(APIKey.id == key_id).values(issued_by_user_id=owner)
    )
    await world.db.commit()

    settled = await settle_departing_credentials(
        world.db, admin, path="member_removal", workspace_id=ws.id
    )
    await world.db.commit()
    world.db.expire_all()
    assert settled.connector_api_keys_reowned == 1
    row = await world.db.scalar(select(APIKey).where(APIKey.id == key_id))
    assert row is not None and row.user_id == owner and row.issued_by_user_id is None


@pytest.mark.asyncio
async def test_erasure_replaces_the_issuer_with_its_pseudonym(
    connector_world, fernet_api_key_secret
):
    """The authorship sweep's ``api_keys.issued_by_user_id`` step: the raw id
    goes, the key stays one its holder did not issue."""
    from services.account_erasure_service import AccountErasureService

    world = connector_world
    owner = await world.user("er-owner")
    member = await world.user("er-member")
    ws = await world.workspace(owner, **{member: "member"})
    _, key = await APIKeyManager(world.db).create_key(
        name="er-service", user_id=member, workspace_id=ws.id, issued_by_user_id=owner
    )
    _, own = await APIKeyManager(world.db).create_key(
        name="er-own", user_id=member, workspace_id=ws.id
    )
    key_id, own_id = key.id, own.id
    await world.db.commit()

    service = AccountErasureService(world.db)
    swept = await service._pseudonymize_field(APIKey, APIKey.issued_by_user_id, owner)
    await world.db.commit()
    world.db.expire_all()
    assert swept == 1
    issued_by = await world.db.scalar(select(APIKey.issued_by_user_id).where(APIKey.id == key_id))
    assert issued_by == service._pseudonym(owner) and issued_by != owner
    assert (
        await world.db.scalar(select(APIKey.issued_by_user_id).where(APIKey.id == own_id)) is None
    )
