"""The route that confirms a provider link, on a host profile (#3389).

A refusal before the link is made keeps the mailed link and is the fixed 403
with an anonymous row: the route does not know the account then. One at the
session write keeps the committed link and answers as when no session could
be opened.
"""

from __future__ import annotations

from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock, MagicMock

import pytest

from api.routes import provider_link_confirm as routes
from auth import oauth_browser
from auth.roles import Role
from services.provider_link_confirmation_service import ConfirmedProviderLink
from tests.api._profile_requests import SECOND_HOST, profile_request, record_rows
from tests.auth._host_profiles import SECOND, use_access, use_profiles
from tests.oauth_browser_helpers import BOUND_NONCE
from utils.exceptions import (
    HostProfileAccessRefusedError,
    HostProfileAccessUnavailableError,
    SignupSessionUnavailableError,
)

TOKEN = "T" * 43


@pytest.fixture
def route(monkeypatch, sign_in_sink) -> SimpleNamespace:
    """The route over a service that confirms the link of ``email:abc``."""
    use_profiles(monkeypatch, SECOND)
    link = ConfirmedProviderLink(
        user_id="email:abc",
        email="a@example.test",
        name="A",
        picture=None,
        role=Role.USER,
        provider="github",
        oauth_sub="583231",
        provider_login="octo-cat",
        return_to=None,
        account_stamp="stamp-1",
    )
    service = MagicMock(complete=AsyncMock(return_value=link))
    manager = MagicMock(session_ttl=3600)
    manager.create_session.return_value = "sess-1"
    sweep = AsyncMock(return_value=True)
    monkeypatch.setattr(routes, "increment_counter", AsyncMock(return_value=1))
    monkeypatch.setattr(routes, "ProviderLinkConfirmationService", lambda _db: service)
    monkeypatch.setattr(routes, "account_stamp_unchanged", AsyncMock(return_value=True))
    monkeypatch.setattr(routes, "get_redis_client", lambda: MagicMock(delete=AsyncMock()))
    monkeypatch.setattr(routes, "note_browser_sign_in", AsyncMock())
    monkeypatch.setattr(routes.auth_module, "_session_manager", manager)
    monkeypatch.setattr(routes.auth_module, "_complete_password_sign_in", sweep)

    async def complete() -> Any:
        return await routes.complete_provider_link(
            routes.ProviderLinkTokenBody(token=TOKEN),
            profile_request(SECOND_HOST, cookies={oauth_browser.cookie_name(): BOUND_NONCE}),
            db=MagicMock(rollback=AsyncMock()),
        )

    return SimpleNamespace(
        complete=complete,
        service=service,
        manager=manager,
        sweep=sweep,
        records=lambda: record_rows(sign_in_sink.rows),
    )


@pytest.mark.asyncio
async def test_an_early_refusal_is_the_fixed_refusal(monkeypatch, route) -> None:
    access = use_access(monkeypatch, default="allow")
    route.service.complete.side_effect = HostProfileAccessRefusedError()

    with pytest.raises(HostProfileAccessRefusedError) as refused:
        await route.complete()

    assert (refused.value.error_code, refused.value.status_code) == ("AUTH-315", 403)
    assert route.records() == [
        ("sign_in_failed", "provider_link_confirm", "profile_not_allowed", False)
    ]
    route.manager.create_session.assert_not_called()
    assert access.calls == []


@pytest.mark.asyncio
async def test_an_unavailable_decision_before_the_link_is_503_without_a_record(route) -> None:
    route.service.complete.side_effect = HostProfileAccessUnavailableError()

    with pytest.raises(HostProfileAccessUnavailableError) as failed:
        await route.complete()

    assert (failed.value.error_code, failed.value.status_code) == ("AUTH-304", 503)
    assert route.records() == []
    route.manager.create_session.assert_not_called()


@pytest.mark.asyncio
@pytest.mark.parametrize("outcome", ["refuse", "unavailable"])
async def test_a_late_refusal_keeps_the_link_and_opens_nothing(monkeypatch, route, outcome) -> None:
    access = use_access(monkeypatch, default=outcome)

    with pytest.raises(SignupSessionUnavailableError) as failed:
        await route.complete()

    assert failed.value.status_code == 503
    assert failed.value.message == "GitHub was connected to your account. Sign in again."
    assert access.calls == [("email:abc", "second")]
    refused = [("sign_in_failed", "provider_link_confirm", "profile_not_allowed", True)]
    assert route.records() == (refused if outcome == "refuse" else [])
    route.manager.create_session.assert_not_called()
    route.sweep.assert_not_awaited()


@pytest.mark.asyncio
async def test_the_completion_gets_the_profile(monkeypatch, route) -> None:
    use_access(monkeypatch, default="allow")

    response = await route.complete()

    assert response.status_code == 200
    assert route.service.complete.await_args.kwargs["host_profile"] == "second"
    assert route.manager.create_session.call_args.kwargs["host_profile"] == "second"
    assert route.sweep.await_args.kwargs == {"host_profile": "second"}
