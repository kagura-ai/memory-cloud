"""E-mail sign-up on an additional host profile: the parts without a database (#3391)."""

from __future__ import annotations

from dataclasses import replace
from typing import Any
from unittest.mock import AsyncMock, MagicMock

import pytest

import services.email_signup_service as svc_module
from config.settings import get_settings
from services.email_signup_service import (
    AccountExistsNotice,
    EmailSignupService,
    PendingSignupEmail,
    SignupConsents,
    process_signup_request,
)
from tests.auth._host_profiles import LISTED, SECOND, use_profiles
from utils.exceptions import ValidationError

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
@pytest.mark.parametrize("name", [None, "Second Notes"])
async def test_a_mail_gets_the_name_only_when_there_is_one(name: str | None) -> None:
    mails = MagicMock(
        send_signup_account_exists=AsyncMock(return_value=True),
        send_signup_verification=AsyncMock(return_value=True),
    )
    service = EmailSignupService(MagicMock(), email_service=mails)
    await service.send(AccountExistsNotice(to_email="a", locale=None, service_name=name))
    await service.send(
        PendingSignupEmail(
            to_email="a", verify_url="u", expires_in_minutes=60, locale=None, service_name=name
        )
    )
    expected = {} if name is None else {"service_name": name}
    for sent in (mails.send_signup_account_exists, mails.send_signup_verification):
        sent.assert_awaited_once()
        handed = sent.await_args.kwargs
        assert {k: v for k, v in handed.items() if k == "service_name"} == expected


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


WITH_TERMS = replace(SECOND, self_signup=True, terms_version="2026-02")


@pytest.mark.parametrize("deployment", [None, "2026-01"])
def test_the_terms_version_of_a_profile(monkeypatch, deployment) -> None:
    monkeypatch.setattr(svc_module, "current_terms_version", lambda: deployment)
    use_profiles(monkeypatch, WITH_TERMS, replace(LISTED, terms_version="2026-03"))
    assert svc_module._signup_terms_version("default") == deployment
    assert svc_module._signup_terms_version("second") == "2026-02"
    assert svc_module._signup_terms_version("listed") is None
    use_profiles(monkeypatch, replace(WITH_TERMS, terms_version=""))
    assert svc_module._signup_terms_version("second") is None


@pytest.mark.asyncio
@pytest.mark.parametrize("accepted", [None, "2026-01"])
async def test_terms_of_the_profile_are_checked_before_the_link(monkeypatch, accepted) -> None:
    monkeypatch.setattr(svc_module, "current_terms_version", lambda: "2026-01")
    use_profiles(monkeypatch, WITH_TERMS)
    service = EmailSignupService(MagicMock())
    link = AsyncMock()
    monkeypatch.setattr(service, "_live_request", link)
    with pytest.raises(ValidationError) as info:
        await service.complete(
            raw_token="t",
            new_password="Correct-Horse-Battery-42",
            name=None,
            consents=SignupConsents(terms_version=accepted),
            host_profile="second",
        )
    assert info.value.details["field"] == "accepted_terms"
    link.assert_not_awaited()
