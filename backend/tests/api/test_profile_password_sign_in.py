"""Password sign-in and its second step on a host profile (#3389).

- the access decision is taken after the password is verified and before
  anything else is read or written, again at the second step before the
  attempt is reserved, and last when the session is written;
- a pending second step finishes only on the host profile that issued it;
- the counters, the default terms document and the personal workspace of the
  default profile are untouched by a sign-in on another profile.
"""

from __future__ import annotations

from typing import Any

import fakeredis
import pytest

from api.routes import auth as auth_routes
from auth.session import SessionManager
from tests.auth._host_profiles import SECOND, use_access, use_profiles


@pytest.fixture
def manager(monkeypatch) -> SessionManager:
    fake = fakeredis.FakeRedis(decode_responses=True)
    monkeypatch.setattr(
        SessionManager, "_get_or_create_redis_client", staticmethod(lambda _url: fake)
    )
    built = SessionManager(redis_url="redis://fake:6379")
    monkeypatch.setattr(auth_routes, "_session_manager", built)
    return built


@pytest.mark.asyncio
async def test_the_late_decision_reads_on_the_callers_session(monkeypatch, manager) -> None:
    use_profiles(monkeypatch, SECOND)
    access = use_access(monkeypatch, default="allow")
    held = object()
    account: dict[str, Any] = {
        "user_id": "u-1",
        "email": "person@example.test",
        "name": None,
        "role": "user",
        "amr": "passkey",
        "host_profile": "second",
    }

    await auth_routes._create_password_session(**account, db=held)
    await auth_routes._create_password_session(**account)

    assert access.calls == [("u-1", "second"), ("u-1", "second")]
    assert access.sessions == [held, None]
