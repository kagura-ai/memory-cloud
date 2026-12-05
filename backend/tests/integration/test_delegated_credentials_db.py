"""``cli.delegated_credentials`` lists the live secrets someone other than
their holder was given, on real rows (read only)."""

from __future__ import annotations

import hashlib
from datetime import UTC, datetime, timedelta
from uuid import uuid4

import pytest
from sqlalchemy import delete, select, update

from auth.api_keys import APIKeyManager
from cli.delegated_credentials import find_delegated_credentials
from models.auth import APIKey, OAuth2Client
from services.operation_history_writer import record_operation
from utils.datetime import utcnow


def _issue(
    db,
    workspace_id,
    target_id: str,
    actor: str | None,
    subject: str,
    op: str = "issued",
    at: datetime | None = None,
):
    record_operation(
        db,
        operation=f"credential.{op}",
        actor_user_id=actor,
        subject_user_id=subject,
        workspace_id=workspace_id,
        target_id=target_id,
        at=at,
        event_key=f"test:{target_id}:{op}:{uuid4().hex}",
    )


@pytest.fixture
async def oauth_apps(connector_world):
    created: list[str] = []
    yield created
    await connector_world.db.rollback()
    await connector_world.db.execute(
        delete(OAuth2Client).where(OAuth2Client.client_id.in_(created))
    )
    await connector_world.db.commit()


@pytest.mark.asyncio
async def test_lists_only_secrets_handed_to_someone_else(
    connector_world, fernet_api_key_secret, oauth_apps
):
    world = connector_world
    db = world.db
    owner = await world.user("dc-owner")
    admin = await world.user("dc-admin")
    member = await world.user("dc-member")
    ws = await world.workspace(owner, **{admin: "admin", member: "member"})
    ws_id = ws.id
    manager = APIKeyManager(db)

    # a member key an admin regenerated (old code): listed
    _, handed = await manager.create_key(name="handed", user_id=member, workspace_id=ws_id)
    _issue(db, ws_id, handed.public_id, admin, member)
    # the member's own key: not listed
    _, own = await manager.create_key(name="own", user_id=member, workspace_id=ws_id)
    _issue(db, ws_id, own.public_id, member, member)
    # a key an admin issued, then re-keyed by a departure (issue by nobody): not listed
    _, rekeyed = await manager.create_key(name="rekeyed", user_id=member, workspace_id=ws_id)
    _issue(db, ws_id, rekeyed.public_id, admin, member)
    # a handed key that is revoked by now: not listed
    _, dead = await manager.create_key(name="dead", user_id=member, workspace_id=ws_id)
    _issue(db, ws_id, dead.public_id, admin, member)
    dead.revoked_at = utcnow()
    await db.flush()
    _issue(db, ws_id, rekeyed.public_id, None, member)

    # a connector the admin provisioned whose key moved to the owner before
    # this release (user_id changed, no issue row): listed
    moved = await world.connector(ws, by=admin)
    moved_key = await db.scalar(
        select(APIKey.public_id).where(APIKey.connector_id == moved.connector.id)
    )
    await db.execute(
        update(APIKey).where(APIKey.connector_id == moved.connector.id).values(user_id=owner)
    )
    # a connector the admin provisioned and still holds: not listed
    kept = await world.connector(ws, by=admin)
    kept_id = kept.connector.id

    # OAuth apps: one whose current secret an admin issued (listed), one the
    # admin issued and then revoked (not listed)
    handed_app, revoked_app = f"oc-{uuid4().hex[:10]}", f"oc-{uuid4().hex[:10]}"
    for client_id in (handed_app, revoked_app):
        db.add(
            OAuth2Client(
                client_id=client_id,
                client_secret_hash=hashlib.sha256(b"x").hexdigest(),
                client_name=client_id,
                owner_id=member,
                workspace_id=ws_id,
                redirect_uris=["https://example.com/callback"],
            )
        )
        oauth_apps.append(client_id)
        _issue(db, ws_id, client_id, admin, member)
    await db.flush()
    _issue(db, ws_id, revoked_app, admin, member, op="revoked")
    await db.commit()

    found = await find_delegated_credentials(db, workspace_id=ws_id)

    listed = {(c.reason, c.credential.split("(")[-1].rstrip(")")) for c in found}
    assert listed == {
        ("issued_by_other", handed.public_id),
        ("connector_key_moved", moved_key),
        ("oauth_secret_issued_by_other", handed_app),
    }
    by_reason = {c.reason: c for c in found}
    assert by_reason["issued_by_other"].holder == member
    assert by_reason["issued_by_other"].issued_by == admin
    assert by_reason["connector_key_moved"].holder == owner
    assert by_reason["connector_key_moved"].issued_by == admin
    assert by_reason["connector_key_moved"].connector_id == moved.connector.id
    assert all(c.connector_id != kept_id for c in found)
    # no secret is ever printed: only prefixes and ids
    assert all("kagura_" not in c.credential or "…" in c.credential for c in found)

    # --before: issues recorded after the cut-off are left out
    earlier = await find_delegated_credentials(
        db, workspace_id=ws_id, before=datetime.now(UTC) - timedelta(days=1)
    )
    assert {c.reason for c in earlier} == {"connector_key_moved"}


@pytest.mark.asyncio
async def test_a_departure_rekey_ends_the_listing_of_a_moved_connector_key(
    connector_world, fernet_api_key_secret
):
    world = connector_world
    owner = await world.user("dc-owner")
    admin = await world.user("dc-admin")
    ws = await world.workspace(owner, **{admin: "admin"})
    ws_id = ws.id
    await world.connector(ws, by=admin)
    await world.db.commit()

    await world.remove(ws_id, admin)

    assert await find_delegated_credentials(world.db, workspace_id=ws_id) == []


@pytest.mark.asyncio
async def test_before_judges_the_newest_event_not_the_newest_before_the_cut_off(
    connector_world, fernet_api_key_secret, oauth_apps
):
    """A credential handed over before the cut-off and fixed after it is not
    listed with ``--before``: the cut-off applies to its newest event (as the
    marking statement does), not to the events the ranking sees."""
    world = connector_world
    db = world.db
    owner = await world.user("dc-owner")
    admin = await world.user("dc-admin")
    member = await world.user("dc-member")
    ws = await world.workspace(owner, **{admin: "admin", member: "member"})
    ws_id = ws.id
    cut_off = datetime.now(UTC) - timedelta(hours=1)
    handed_at = cut_off - timedelta(hours=1)

    # an API key an admin issued before the cut-off, re-keyed in place by a
    # departure (issue by nobody, same public id) after it: not listed
    _, rekeyed = await APIKeyManager(db).create_key(
        name="rekeyed", user_id=member, workspace_id=ws_id
    )
    _issue(db, ws_id, rekeyed.public_id, admin, member, at=handed_at)
    _issue(db, ws_id, rekeyed.public_id, None, member)
    # an API key an admin issued before the cut-off and nothing since: listed
    _, handed = await APIKeyManager(db).create_key(
        name="handed", user_id=member, workspace_id=ws_id
    )
    _issue(db, ws_id, handed.public_id, admin, member, at=handed_at)

    # an OAuth app whose secret an admin issued before the cut-off and its
    # member regenerated after it: not listed
    fixed_app = f"oc-{uuid4().hex[:10]}"
    db.add(
        OAuth2Client(
            client_id=fixed_app,
            client_secret_hash=hashlib.sha256(b"x").hexdigest(),
            client_name=fixed_app,
            owner_id=member,
            workspace_id=ws_id,
            redirect_uris=["https://example.com/callback"],
        )
    )
    oauth_apps.append(fixed_app)
    await db.flush()
    _issue(db, ws_id, fixed_app, admin, member, at=handed_at)
    _issue(db, ws_id, fixed_app, member, member)
    await db.commit()

    found = await find_delegated_credentials(db, workspace_id=ws_id, before=cut_off)

    listed = {(c.reason, c.credential.split("(")[-1].rstrip(")")) for c in found}
    assert listed == {("issued_by_other", handed.public_id)}
