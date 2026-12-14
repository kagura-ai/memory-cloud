"""Regenerate keeps the immutable bindings of the key it replaces (#1537 review).

``agent_id`` and ``bound_context_id`` are set once at mint time and never
edited. The regenerate route revokes the old row and mints a new one, so it
must carry both across — otherwise an agent-bound key silently loses its
agent containment (and, with default expiry now in play, picks up the longer
workspace default instead of the agent one), and a public-bound key becomes
an unbound key. DB and APIKeyManager are mocked; the route is called directly.

#1551 (block-new-only): rotation of an existing bound key is *grandfathered*
— it is the "may serve" side of the XL-only ``public_contexts`` gate, so the
create gate is deliberately not consulted here. The tests at the bottom pin
that, and pin why it is not a bypass: the route has no body that could bind an
unbound key or re-point a bound one at a different context.
"""

from __future__ import annotations

import inspect
import uuid
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from fastapi import BackgroundTasks, HTTPException

from api.routes.api_keys import regenerate_api_key
from utils.datetime import utcnow

USER = {"user_id": "user-1", "email": "u@example.com", "role": "user"}
REQUEST = SimpleNamespace(client=SimpleNamespace(host="192.0.2.1"), headers={})
AGENT_ID = uuid.uuid4()
CONTEXT_ID = uuid.uuid4()
WORKSPACE_ID = uuid.uuid4()
OLD_PID = "akey_" + "o" * 22
NEW_PID = "akey_" + "n" * 22


@pytest.fixture(autouse=True)
def _owner_holds_workspace():
    """The key's owner holds its workspace, or for a public-bound key the
    workspace of its bound context (#2928); the db below is mocked. The
    condition itself is covered on real rows in
    ``tests/integration/test_config_api_keys_workspace_membership_db.py``."""
    with (
        patch("api.routes.api_keys.key_owner_holds_workspace", new=AsyncMock(return_value=True)),
        patch(
            "api.routes.api_keys.bound_key_owner_holds_context_workspace",
            new=AsyncMock(return_value=True),
        ),
    ):
        yield


def _old_key(**over) -> SimpleNamespace:
    base = {
        "id": 7,
        "public_id": OLD_PID,
        "name": "ci",
        "user_id": "user-1",
        "workspace_id": WORKSPACE_ID,
        "expires_at": None,
        "revoked_at": None,
        "agent_id": None,
        "bound_context_id": None,
        "default_context_id": None,  # #2129
        "connector_id": None,  # #1952
    }
    base.update(over)
    return SimpleNamespace(**base)


def _new_key() -> SimpleNamespace:
    return SimpleNamespace(
        id=8,
        workspace_id=WORKSPACE_ID,
        bound_context_id=None,
        public_id=NEW_PID,
        key_prefix="kmc_live_abcdefgh",
        agent_id=None,
        name="ci",
        user_id="user-1",
        created_at=utcnow(),
        last_used_at=None,
        revoked_at=None,
        expires_at=None,
        default_context_id=None,  # #2129
        connector_id=None,  # #2299: the response carries it
    )


def _db(old_key) -> MagicMock:
    db = MagicMock()
    db.execute = AsyncMock(
        return_value=MagicMock(scalar_one_or_none=MagicMock(return_value=old_key))
    )
    # #3052: the key's workspace, read before the rotation's locks.
    db.scalar = AsyncMock(return_value=getattr(old_key, "workspace_id", None))
    db.flush = AsyncMock()
    db.commit = AsyncMock()
    return db


def _manager(create_side_effect=None) -> MagicMock:
    manager = MagicMock()
    manager.create_key = AsyncMock(
        return_value=("plaintext", _new_key()), side_effect=create_side_effect
    )
    return manager


@pytest.mark.asyncio
async def test_regenerate_carries_agent_binding_forward():
    old = _old_key(agent_id=AGENT_ID)
    manager = _manager()

    await regenerate_api_key(
        key_id=OLD_PID,
        request=REQUEST,
        background_tasks=BackgroundTasks(),
        user=USER,
        manager=manager,
        db=_db(old),
    )

    kwargs = manager.create_key.await_args.kwargs
    assert kwargs["agent_id"] == AGENT_ID
    assert kwargs["bound_context_id"] is None
    assert kwargs["workspace_id"] == WORKSPACE_ID
    # No expiry on the old key → None → create_key applies the *agent* default
    # because agent_id is present (not the longer workspace default).
    assert kwargs["expires_days"] is None
    assert old.revoked_at is not None


@pytest.mark.asyncio
async def test_regenerate_refuses_a_connector_key_with_422():
    """#1952: the connector holds this key's secret (Fernet, on its row), so a
    plain regenerate would revoke the key the connector uses and mint one it
    never receives. Refused before anything is revoked; rotate through the
    connector instead."""
    connector_id = uuid.uuid4()
    old = _old_key(name=f"connector:{connector_id}", connector_id=connector_id)
    manager = _manager()
    db = _db(old)

    with pytest.raises(HTTPException) as exc_info:
        await regenerate_api_key(
            key_id=OLD_PID,
            request=REQUEST,
            background_tasks=BackgroundTasks(),
            user=USER,
            manager=manager,
            db=db,
        )

    assert exc_info.value.status_code == 422
    assert "rotate-kmc-key" in exc_info.value.detail
    assert old.revoked_at is None
    manager.create_key.assert_not_awaited()
    db.commit.assert_not_awaited()


@pytest.mark.asyncio
async def test_regenerate_carries_public_context_binding_forward():
    old = _old_key(workspace_id=None, bound_context_id=CONTEXT_ID)
    manager = _manager()

    await regenerate_api_key(
        key_id=OLD_PID,
        request=REQUEST,
        background_tasks=BackgroundTasks(),
        user=USER,
        manager=manager,
        db=_db(old),
    )

    kwargs = manager.create_key.await_args.kwargs
    assert kwargs["bound_context_id"] == CONTEXT_ID
    assert kwargs["agent_id"] is None
    assert kwargs["workspace_id"] is None


@pytest.mark.asyncio
async def test_regenerate_surfaces_binding_revalidation_as_400():
    """create_key re-checks the carried binding (agent active / context public);
    a rejection is a client error, not a 500."""
    old = _old_key(agent_id=AGENT_ID)
    manager = _manager(create_side_effect=ValueError("agent is 'suspended'"))

    with pytest.raises(HTTPException) as exc_info:
        await regenerate_api_key(
            key_id=OLD_PID,
            request=REQUEST,
            background_tasks=BackgroundTasks(),
            user=USER,
            manager=manager,
            db=_db(old),
        )

    assert exc_info.value.status_code == 400
    assert "suspended" in exc_info.value.detail


# ---------------------------------------------------------------------------
# #1551 — rotating an existing bound key is grandfathered (block-new-only)
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_pro_workspace_can_still_rotate_an_existing_bound_key() -> None:
    """A workspace that left XL keeps rotating the bound keys it already has:
    no FEAT-001, the create gate helpers are never consulted, the old row is
    revoked and the replacement is bound to the SAME context (count unchanged)."""
    old = _old_key(workspace_id=None, bound_context_id=CONTEXT_ID)
    manager = _manager()

    with (
        patch(
            "config.plan_tiers.has_feature",
            side_effect=AssertionError("regenerate consulted the create gate"),
        ),
        patch(
            "config.plan_tiers.feature_denied_message",
            side_effect=AssertionError("regenerate built a create-gate refusal"),
        ),
    ):
        response = await regenerate_api_key(
            key_id=OLD_PID,
            request=REQUEST,
            background_tasks=BackgroundTasks(),
            user=USER,
            manager=manager,
            db=_db(old),
        )

    assert response.api_key == "plaintext"
    assert old.revoked_at is not None  # the old key is gone …
    manager.create_key.assert_awaited_once()  # … and exactly one replacement minted
    assert manager.create_key.await_args.kwargs["bound_context_id"] == CONTEXT_ID


def test_regenerate_route_never_references_the_create_gate() -> None:
    """Source pin for the grandfathering decision (#1551): the route neither
    gates on the ``public_contexts`` feature nor raises FEAT-001."""
    src = inspect.getsource(regenerate_api_key)
    for token in ("has_feature", "feature_denied_message", "FeatureNotAvailableError"):
        assert token not in src, token


def test_regenerate_cannot_bind_an_unbound_key_or_rebind_to_another_context() -> None:
    """Why grandfathering is not a bypass: the only input is ``key_id`` — there
    is no request body that could carry a ``bound_context_id`` — and the
    binding is copied from the OLD row, so unbound stays unbound and bound
    stays bound to the same context."""
    params = inspect.signature(regenerate_api_key).parameters
    # ``request`` / ``background_tasks`` carry the security notice (#1752),
    # not a body.
    assert set(params) == {"key_id", "request", "background_tasks", "user", "manager", "db"}
    assert "bound_context_id" not in params


@pytest.mark.asyncio
async def test_regenerate_keeps_an_unbound_key_unbound() -> None:
    old = _old_key(workspace_id=None, bound_context_id=None)
    manager = _manager()
    db = _db(old)

    await regenerate_api_key(
        key_id=OLD_PID,
        request=REQUEST,
        background_tasks=BackgroundTasks(),
        user=USER,
        manager=manager,
        db=db,
    )

    assert manager.create_key.await_args.kwargs["bound_context_id"] is None
    # #3163: one audit row for the rotation, ids and the prefix only.
    from models.auth import AuditLog

    [row] = [c.args[0] for c in db.add.call_args_list if isinstance(c.args[0], AuditLog)]
    assert row.action == "api_key_regenerated"
    assert row.resource == f"api_key:{NEW_PID}"
    assert row.user_metadata["replaced_key_id"] == OLD_PID
    assert row.user_metadata["minted_key_prefix"] == "kmc_live_abcdefgh"
    assert "ci" not in row.user_metadata.values()  # never the key's name
