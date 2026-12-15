"""A browser session's key changes write audit rows (#3163).

The programmatic (API-key owner) paths wrote ``member_api_key_*`` rows since
#1164/#1165; a session wrote none. Now a session's self-mint writes
``api_key_created`` (one row per key: a public-bound key keeps
``public_bound_key_created``), a session delete or an admin's revoke-only
regenerate writes ``member_api_key_revoked`` with ``via=session``, the owner's
own workspace rotation writes ``api_key_regenerated``, and the row never holds
the key's name or secret.

Membership, permission and slot checks and the key manager are mocked; no DB.
"""

from __future__ import annotations

import datetime as dt
import uuid
from unittest.mock import AsyncMock, MagicMock

import pytest
from fastapi.testclient import TestClient

from api.main import app
from api.routes import member_credentials as mc
from auth.dependencies import get_user_from_api_key_or_session, require_session_auth
from db.base import get_db
from models.auth import AuditLog

_WS = uuid.uuid4()
PID = "akey_" + "5" * 22
SESSION = {"user_id": "member-1", "sub": "member-1", "email": "member-1@example.test"}


@pytest.fixture
def fake_db():
    db = MagicMock()
    db.commit = AsyncMock()
    db.flush = AsyncMock()
    db.delete = AsyncMock()
    db.execute = AsyncMock()
    return db


@pytest.fixture
def client(fake_db, monkeypatch):
    async def _user():
        return dict(SESSION)

    async def _db():
        yield fake_db

    app.dependency_overrides[get_user_from_api_key_or_session] = _user
    app.dependency_overrides[require_session_auth] = _user
    app.dependency_overrides[get_db] = _db
    monkeypatch.setattr(mc, "_require_path_workspace_member", AsyncMock())
    monkeypatch.setattr(mc, "ensure_slot_active", AsyncMock())
    monkeypatch.setattr(mc, "check_permission", AsyncMock())
    monkeypatch.setattr(mc, "MemberCredentialsService", lambda db: MagicMock())
    monkeypatch.setattr(mc, "schedule_security_notification", MagicMock())
    yield TestClient(app, raise_server_exceptions=False)
    app.dependency_overrides.clear()


def _key(**over):
    key = MagicMock()
    key.id = 5
    key.public_id = PID
    key.name = "laptop-key-name"
    key.key_prefix = "kagura_sesskey"
    key.user_id = SESSION["user_id"]
    key.workspace_id = _WS
    key.bound_context_id = None
    key.agent_id = None
    key.revoked_at = None
    key.expires_at = dt.datetime(2027, 1, 1)
    key.created_at = dt.datetime(2026, 12, 1)
    key.last_used_at = None
    key.visibility_expires_at = dt.datetime(2026, 12, 1, 0, 10)
    key.default_context_id = None
    key.connector_id = None
    key.issued_by_user_id = None
    for name, value in over.items():
        setattr(key, name, value)
    return key


def _audit_rows(db) -> list[AuditLog]:
    return [c.args[0] for c in db.add.call_args_list if isinstance(c.args[0], AuditLog)]


def _returns(db, key) -> None:
    result = MagicMock()
    result.scalar_one_or_none.return_value = key
    db.execute = AsyncMock(return_value=result)


def test_session_self_mint_writes_api_key_created(client, fake_db, monkeypatch) -> None:
    key = _key()
    manager = MagicMock()
    manager.create_key = AsyncMock(return_value=("kagura_PLAINTEXT_SECRET", key))
    monkeypatch.setattr(mc, "APIKeyManager", lambda db: manager)

    response = client.post(
        f"/api/v1/workspaces/{_WS}/members/member-1/credentials/api-keys",
        json={"name": "laptop-key-name"},
    )
    assert response.status_code in (200, 201), response.text
    [row] = _audit_rows(fake_db)
    assert row.action == "api_key_created"
    assert (row.user_id, row.resource) == ("member-1", f"api_key:{PID}")
    assert row.user_metadata == {
        "workspace_id": str(_WS),
        "agent_id": None,
        "minted_key_prefix": "kagura_sesskey",
        "via": "session",
        "expires_at": "2027-01-01T00:00:00Z",
    }
    text = repr(row.user_metadata)
    assert "laptop-key-name" not in text and "PLAINTEXT" not in text


def test_session_self_delete_writes_member_api_key_revoked(client, fake_db) -> None:
    key = _key()
    _returns(fake_db, key)
    response = client.delete(
        f"/api/v1/workspaces/{_WS}/members/member-1/credentials/api-keys/{PID}"
    )
    assert response.status_code == 200, response.text
    fake_db.delete.assert_awaited_once_with(key)
    [row] = _audit_rows(fake_db)
    assert row.action == "member_api_key_revoked"
    assert row.resource == f"api_key:{PID}"
    assert row.user_metadata == {
        "workspace_id": str(_WS),
        "target": "member-1",
        "via": "session",
        "revoked_key_prefix": "kagura_sesskey",
        "self_revoke": True,
    }


def test_session_delete_of_a_public_bound_key_writes_its_own_row_only(client, fake_db) -> None:
    context_id = uuid.uuid4()
    key = _key(workspace_id=None, bound_context_id=context_id)
    context = MagicMock(workspace_id=_WS)
    found, bound = MagicMock(), MagicMock()
    found.scalar_one_or_none.return_value = key
    bound.scalar_one_or_none.return_value = context
    fake_db.execute = AsyncMock(side_effect=[found, bound])
    response = client.delete(
        f"/api/v1/workspaces/{_WS}/members/member-1/credentials/api-keys/{PID}"
    )
    assert response.status_code == 200, response.text
    assert [row.action for row in _audit_rows(fake_db)] == ["public_bound_key_revoked"]


def test_session_delete_of_another_members_key_writes_the_row(client, fake_db) -> None:
    key = _key(user_id="member-2", key_prefix="kagura_otherkey")
    _returns(fake_db, key)
    response = client.delete(f"/api/v1/workspaces/{_WS}/members/member-2/credentials/api-key")
    assert response.status_code == 200, response.text
    [row] = _audit_rows(fake_db)
    assert row.action == "member_api_key_revoked"
    assert row.user_id == "member-1"
    assert row.user_metadata["target"] == "member-2"
    assert row.user_metadata["via"] == "session"
    assert row.user_metadata["self_revoke"] is False
    assert row.user_metadata["revoked_key_prefix"] == "kagura_otherkey"


def _regenerate(client, fake_db, monkeypatch, key, target: str):
    monkeypatch.setattr(mc, "lock_key_rotation", AsyncMock(return_value=True))
    _returns(fake_db, key)
    return client.post(
        f"/api/v1/workspaces/{_WS}/members/{target}/credentials/api-key/regenerate",
        params={"key_id": PID},
    )


def test_session_regenerate_of_another_members_key_writes_the_revoke_row(
    client, fake_db, monkeypatch
) -> None:
    """An admin's revoke-only regenerate writes ``member_api_key_revoked``."""
    key = _key(user_id="member-2", key_prefix="kagura_otherkey")
    manager = MagicMock()
    manager.create_key = AsyncMock()
    monkeypatch.setattr(mc, "APIKeyManager", lambda db: manager)

    response = _regenerate(client, fake_db, monkeypatch, key, "member-2")
    assert response.status_code == 200, response.text
    assert response.json()["status"] == "revoked"
    manager.create_key.assert_not_awaited()
    [row] = _audit_rows(fake_db)
    assert row.action == "member_api_key_revoked"
    assert (row.user_id, row.resource) == ("member-1", f"api_key:{PID}")
    assert row.user_metadata == {
        "workspace_id": str(_WS),
        "target": "member-2",
        "via": "session",
        "revoked_key_prefix": "kagura_otherkey",
        "self_revoke": False,
    }
    assert "laptop-key-name" not in repr(row.user_metadata)


def test_session_regenerate_of_own_key_writes_api_key_regenerated(
    client, fake_db, monkeypatch
) -> None:
    """The owner's rotation writes one ``api_key_regenerated`` row naming the old key."""
    old_key = _key()
    new_pid = "akey_" + "6" * 22
    new_key = _key(id=6, public_id=new_pid, key_prefix="kagura_newkey00")
    manager = MagicMock()
    manager.create_key = AsyncMock(return_value=("kagura_PLAINTEXT_SECRET", new_key))
    monkeypatch.setattr(mc, "APIKeyManager", lambda db: manager)

    response = _regenerate(client, fake_db, monkeypatch, old_key, "member-1")
    assert response.status_code == 200, response.text
    assert response.json()["status"] == "regenerated"
    [row] = _audit_rows(fake_db)
    assert row.action == "api_key_regenerated"
    assert (row.user_id, row.resource) == ("member-1", f"api_key:{new_pid}")
    assert row.user_metadata == {
        "workspace_id": str(_WS),
        "agent_id": None,
        "minted_key_prefix": "kagura_newkey00",
        "via": "session",
        "expires_at": "2027-01-01T00:00:00Z",
        "replaced_key_id": PID,
    }
    text = repr(row.user_metadata)
    assert "laptop-key-name" not in text and "PLAINTEXT" not in text
