"""A password reset asked on an additional host profile, on PostgreSQL (#3427).

The link of the mail is on the ``base_url`` of the profile and the mail names it; all
else is the reset of the default profile. The password belongs to the account, so no
access to the profile is asked and the link is bound to no host.

Run on a private database only (``REQUIRE_TEST_DATABASE=1 TEST_DATABASE_URL=...``).
"""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import replace
from typing import Any
from unittest.mock import AsyncMock, MagicMock
from uuid import uuid4

import httpx
import pytest
import pytest_asyncio
import structlog
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

import config.settings as config_settings
from api.main import app
from api.routes import password as password_routes
from auth.password import verify_password
from models.auth import User
from services.password_account_service import process_reset_request
from tests.auth._host_profiles import LISTED, SECOND, THIRD, use_profiles
from tests.integration._slot_world import StatementRecorder
from tests.services.test_password_account_service import (
    NEW,
    _email,
    _Made,
    _reload,
    _token_from,
    _user,
    made,  # noqa: F401 - a fixture
)

pytestmark = pytest.mark.asyncio(loop_scope="session")

FRONTEND = "https://app.example.org"
HOST = "second.example.org"
NAMED = replace(SECOND, display_name="Second Notes")
AUTH = "/api/v1/auth/password"


@pytest.fixture(autouse=True)
def _settings(monkeypatch: pytest.MonkeyPatch) -> None:
    use_profiles(monkeypatch, NAMED, THIRD, LISTED)
    settings = config_settings.get_settings()
    monkeypatch.setattr(settings, "frontend_url", FRONTEND)
    monkeypatch.setattr(settings, "mcp_public_domains_enabled", False)


@pytest_asyncio.fixture(loop_scope="session")
async def maker(async_engine) -> async_sessionmaker[AsyncSession]:
    return async_sessionmaker(async_engine, class_=AsyncSession, expire_on_commit=False)


@pytest.fixture
def reset(maker) -> Callable[..., Any]:
    """Run the task of one reset request; the keyword arguments of the mail, or None."""

    async def run(email: str, **profile: str) -> dict[str, Any] | None:
        mails = _email()
        await process_reset_request(
            email=email,
            ip_address="192.0.2.1",
            user_agent="pytest",
            session_factory=maker,
            email_service=mails,
            **profile,
        )
        if not mails.send_password_reset.await_count:
            return None
        mails.send_password_reset.assert_awaited_once()
        return dict(mails.send_password_reset.await_args.kwargs)

    return run


async def test_the_mail_is_of_the_profile(
    db_session: AsyncSession,
    made: _Made,  # noqa: F811
    async_engine,
    reset,
) -> None:
    user = await _user(db_session, made)
    with StatementRecorder(async_engine) as default:
        usual = await reset(user.email)
    with StatementRecorder(async_engine) as second:
        sent = await reset(user.email, host_profile="second")
    with StatementRecorder(async_engine) as third:
        unnamed = await reset(user.email, host_profile="third")

    assert usual is not None and sent is not None and unnamed is not None
    assert usual["reset_url"].startswith(f"{FRONTEND}/password/reset?token=")
    assert "service_name" not in usual
    assert sent["reset_url"].startswith(f"https://{HOST}/password/reset?token=")
    assert (sent["service_name"], sent["to_email"]) == ("Second Notes", user.email)
    assert unnamed["reset_url"].startswith("https://third.example.net/password/reset?token=")
    assert unnamed["service_name"] == "third.example.net"
    assert usual["expires_in_minutes"] == sent["expires_in_minutes"]
    # No access row, no other question: the statements are those of the default profile.
    assert default.statements
    assert second.statements == third.statements == default.statements


@pytest.mark.parametrize("kind", ["unknown", "unverified", "no_password"])
async def test_nothing_is_sent_to_an_address_that_cannot_reset(
    db_session: AsyncSession,
    made: _Made,  # noqa: F811
    reset,
    kind: str,
) -> None:
    address = f"nobody-{uuid4().hex[:6]}@pw.example"
    if kind == "unverified":
        address = (await _user(db_session, made, verified=False)).email
    elif kind == "no_password":
        address = (await _user(db_session, made, password=None)).email
    assert await reset(address, host_profile="second") is None


@pytest.mark.parametrize("host_profile", ["listed", "gone"])
async def test_a_profile_that_is_not_enabled_any_more(
    db_session: AsyncSession,
    made: _Made,  # noqa: F811
    async_engine,
    reset,
    host_profile: str,
) -> None:
    user = await _user(db_session, made)
    with (
        StatementRecorder(async_engine) as recorded,
        structlog.testing.capture_logs() as logs,
    ):
        assert await reset(user.email, host_profile=host_profile) is None
    assert recorded.statements == []
    assert logs == [{"event": "password_reset_request_profile_not_offered", "log_level": "info"}]


async def test_the_older_link_ends_when_another_profile_asks(
    db_session: AsyncSession,
    made: _Made,  # noqa: F811
    reset,
    post,
) -> None:
    user = await _user(db_session, made)
    first = await reset(user.email, host_profile="second")
    last = await reset(user.email, host_profile="third")
    body = {"token": _token_from(first["reset_url"]), "new_password": NEW}
    assert (await post(HOST, "reset", body)).status_code == 400
    body["token"] = _token_from(last["reset_url"])
    assert (await post(HOST, "reset", body)).status_code == 204


# --- through the routes -----------------------------------------------------------------------


@pytest.fixture
def post(monkeypatch: pytest.MonkeyPatch, maker) -> Callable[..., Any]:
    """POST to a password route on ``host``, without a session store and a limit."""
    monkeypatch.setattr("db.base.async_session_factory", maker)
    monkeypatch.setattr(password_routes, "increment_counter", AsyncMock(return_value=1))
    monkeypatch.setattr(password_routes, "schedule_security_notification", MagicMock())
    monkeypatch.setattr(password_routes, "_session_revoker", lambda **_kwargs: MagicMock())

    async def send(host: str, path: str, body: dict[str, str], **headers: str) -> httpx.Response:
        transport = httpx.ASGITransport(app=app, raise_app_exceptions=False)
        async with httpx.AsyncClient(transport=transport, base_url=f"https://{host}") as client:
            return await client.post(f"{AUTH}/{path}", json=body, headers=headers)

    return send


@pytest.mark.parametrize("host", [HOST, "app.example.org"])
async def test_the_link_works_on_whichever_host_serves_its_page(
    db_session: AsyncSession,
    made: _Made,  # noqa: F811
    reset,
    post,
    host: str,
) -> None:
    user = await _user(db_session, made)
    user_id = user.user_id
    sent = await reset(user.email, host_profile="second")
    answer = await post(
        host, "reset", {"token": _token_from(sent["reset_url"]), "new_password": NEW}
    )
    assert answer.status_code == 204, answer.text
    stored: User = await _reload(db_session, user_id)
    assert stored.password_hash is not None and verify_password(NEW, stored.password_hash)


@pytest.mark.parametrize("headers", [{}, {"x-forwarded-host": "third.example.net"}])
async def test_the_route_hands_the_profile_of_its_host_on(post, monkeypatch, headers) -> None:
    task = AsyncMock()
    monkeypatch.setattr(password_routes, "process_reset_request", task)
    body = {"email": "nobody@example.test"}
    here = await post(HOST, "reset-request", body, **headers)
    there = await post("app.example.org", "reset-request", body, **headers)
    assert (here.status_code, here.content) == (there.status_code, there.content)
    assert here.status_code == 202
    second, default = (call.kwargs for call in task.await_args_list)
    assert second == {**default, "host_profile": "second"}
    assert set(default) == {"email", "ip_address", "user_agent"}
