"""The sign-in method of a session stays on the server (#3162).

``amr`` reaches ``request.state.user`` through the projected session. The two
handlers that read the session for the web UI build named fields only, so it
appears in neither response.
"""

from __future__ import annotations

import json
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest

from api.routes import auth as auth_routes
from auth.session import SESSION_COOKIE_NAME, SessionManager
from tests.auth.test_session_container import FakeRedis


def _no_gate() -> SimpleNamespace:
    """A request the session middleware let through with no sign-in policy (#3162)."""
    return SimpleNamespace(state=SimpleNamespace())


@pytest.fixture
def manager(monkeypatch) -> SessionManager:
    fake = FakeRedis()
    monkeypatch.setattr(
        SessionManager, "_get_or_create_redis_client", staticmethod(lambda _url: fake)
    )
    mgr = SessionManager(redis_url="redis://fake:6379")
    monkeypatch.setattr(auth_routes, "_session_manager", mgr)
    return mgr


IDENTITY = {"sub": "u-1", "user_id": "u-1", "email": "a@example.test", "role": "user"}


@pytest.mark.asyncio
async def test_auth_accounts_does_not_return_amr(manager):
    sid = manager.create_session(IDENTITY, amr="pwd+mfa")
    manager.add_account(sid, {**IDENTITY, "sub": "u-2", "user_id": "u-2"}, amr="oauth")
    request = SimpleNamespace(cookies={SESSION_COOKIE_NAME: sid})
    user = manager.get_session(sid)
    assert user is not None and user["amr"] == "oauth"

    body = await auth_routes.list_signed_in_accounts(request, user)  # type: ignore[arg-type]

    assert len(body["accounts"]) == 2
    assert "amr" not in json.dumps(body)


@pytest.mark.asyncio
async def test_auth_me_does_not_return_amr(manager):
    sid = manager.create_session({**IDENTITY, "current_workspace_id": None}, amr="passkey")
    user = manager.get_session(sid)
    assert user is not None and user["amr"] == "passkey"
    db = AsyncMock()
    result = MagicMock()
    result.scalar_one_or_none.return_value = None
    db.execute.return_value = result

    body = await auth_routes.get_current_user_info(request=_no_gate(), user=user, db=db)

    assert "amr" not in json.dumps(body, default=str)
    assert "passkey" not in json.dumps(body, default=str)
