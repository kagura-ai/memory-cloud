"""E-mail sign-up on an additional host profile: the parts without a database (#3391)."""

from __future__ import annotations

from typing import Any
from unittest.mock import AsyncMock, MagicMock

import pytest

import services.email_signup_service as svc_module
from config.settings import get_settings
from services.email_signup_service import (
    AccountExistsNotice,
    EmailSignupService,
    process_signup_request,
)
from tests.auth._host_profiles import LISTED, SECOND, use_profiles

ASKED = {
    "email": "a@example.test",
    "beta_invite_token_hash": None,
    "locale": None,
    "timezone": None,
}


class _Factory:
    """A session factory whose sessions do nothing."""

    async def __aenter__(self) -> Any:
        return MagicMock()

    async def __aexit__(self, *_exc: Any) -> None:
        return None


@pytest.mark.asyncio
async def test_the_task_hands_the_profile_to_the_request(monkeypatch) -> None:
    request = AsyncMock(return_value=None)
    monkeypatch.setattr(EmailSignupService, "request", request)
    await process_signup_request(**ASKED, host_profile="second", session_factory=_Factory)
    await process_signup_request(**ASKED, session_factory=_Factory)
    assert [call.kwargs for call in request.await_args_list] == [
        {**ASKED, "host_profile": "second"},
        {**ASKED, "host_profile": "default"},
    ]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("base_url", "expected"),
    [
        ("https://second.example.org", "https://second.example.org"),
        (None, "https://app.example.org"),
    ],
)
async def test_the_notice_links_are_built_on_the_profile(monkeypatch, base_url, expected) -> None:
    monkeypatch.setattr(get_settings(), "frontend_url", "https://app.example.org/")
    mails = MagicMock(send_signup_account_exists=AsyncMock(return_value=True))
    await EmailSignupService(MagicMock(), email_service=mails).send(
        AccountExistsNotice(to_email="a@example.test", locale=None, base_url=base_url)
    )
    mails.send_signup_account_exists.assert_awaited_once_with(
        to_email="a@example.test",
        sign_in_url=f"{expected}/login",
        reset_url=f"{expected}/password/forgot",
        locale=None,
    )


@pytest.mark.asyncio
@pytest.mark.parametrize("profile", ["listed", "unknown"])
async def test_a_profile_without_an_enabled_entry_sends_nothing(monkeypatch, profile) -> None:
    use_profiles(monkeypatch, SECOND, LISTED)
    db = MagicMock(execute=AsyncMock(), commit=AsyncMock())
    assert await EmailSignupService(db).request(**ASKED, host_profile=profile) is None
    db.execute.assert_not_awaited()
    db.commit.assert_not_awaited()


@pytest.mark.asyncio
async def test_an_invalid_profile_id_is_swallowed_by_the_task(monkeypatch) -> None:
    log = MagicMock()
    monkeypatch.setattr(svc_module, "logger", log)
    await process_signup_request(**ASKED, host_profile="", session_factory=_Factory)
    assert [(c[0], c.args, c.kwargs) for c in log.mock_calls] == [
        ("error", ("email_signup_request_failed",), {"error_type": "ValueError"})
    ]
