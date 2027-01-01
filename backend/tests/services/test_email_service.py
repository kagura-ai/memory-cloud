"""Tests for the EmailService Protocol's logging stub (Issue #478).

The Resend integration tests live in
``tests/services/email_providers/test_resend.py``. Tests here cover only:

1. ``LoggingEmailService`` writes the expected structured log fields and
   never logs the raw confirmation token or the confirm_url (which
   embeds the token).
2. ``reset_email_service_for_testing`` drops the singleton so a switch
   of ``EMAIL_PROVIDER`` between tests rebuilds the right backend.
3. ``get_email_service`` fails fast at boot when ``EMAIL_PROVIDER=resend``
   is set without a key (per Issue #478 design) or without a recorded DPA
   acceptance timestamp (per Issue #480 GDPR Art. 28 pre-flip gate).
"""

from __future__ import annotations

from unittest.mock import patch

import pytest

import services.email_service as email_service_module
from services.email_service import (
    LoggingEmailService,
    get_email_service,
    reset_email_service_for_testing,
)


@pytest.fixture(autouse=True)
def reset_singleton():
    """Each test starts and ends with no live email_service singleton."""
    reset_email_service_for_testing()
    yield
    reset_email_service_for_testing()


# ---------------------------------------------------------------------------
# LoggingEmailService — structured-log discipline
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_logging_send_erasure_receipt_logs_expected_fields():
    svc = LoggingEmailService()
    with patch.object(email_service_module, "logger") as mock_logger:
        result = await svc.send_erasure_receipt(
            to_email="user@example.com",
            request_id="req-123",
        )

    assert result is True
    mock_logger.info.assert_called_once()
    args, kwargs = mock_logger.info.call_args
    assert args[0] == "erasure_email_receipt"
    assert kwargs == {
        "to_email": "user@example.com",
        "request_id": "req-123",
        "email_dispatch_required": True,
        "template": "erasure_receipt",
    }


@pytest.mark.asyncio
async def test_logging_send_erasure_cooling_off_logs_scheduled_for():
    svc = LoggingEmailService()
    with patch.object(email_service_module, "logger") as mock_logger:
        result = await svc.send_erasure_cooling_off_started(
            to_email="user@example.com",
            request_id="req-456",
            scheduled_for_iso="2026-05-05T12:00:00Z",
        )

    assert result is True
    args, kwargs = mock_logger.info.call_args
    assert args[0] == "erasure_email_cooling_off_started"
    assert kwargs["scheduled_for"] == "2026-05-05T12:00:00Z"


@pytest.mark.asyncio
async def test_logging_send_erasure_complete_logs_expected_fields():
    svc = LoggingEmailService()
    with patch.object(email_service_module, "logger") as mock_logger:
        result = await svc.send_erasure_complete(
            to_email="user@example.com",
            request_id="req-789",
        )

    assert result is True
    args, kwargs = mock_logger.info.call_args
    assert args[0] == "erasure_email_complete"
    assert kwargs == {
        "to_email": "user@example.com",
        "request_id": "req-789",
        "email_dispatch_required": True,
        "template": "erasure_complete",
    }


@pytest.mark.asyncio
async def test_logging_send_erasure_confirmation_does_not_log_raw_token():
    """Critical Issue #478 invariant: the LoggingEmailService stub MUST
    NOT write the raw token (or the confirm_url that embeds it) to the
    structured log. Today the stub is the closed-beta default; if a
    future refactor accidentally surfaces the token, the gating work in
    #469 stops protecting OAuth users.
    """
    svc = LoggingEmailService()
    raw_token = "raw-secret-confirm-token-do-not-leak-7f3a"  # noqa: S105
    confirm_url = f"https://app.example.com/account/erasure/confirm?token={raw_token}"

    with patch.object(email_service_module, "logger") as mock_logger:
        result = await svc.send_erasure_confirmation(
            to_email="user@example.com",
            request_id="req-999",
            confirm_token=raw_token,
            confirm_url=confirm_url,
        )

    assert result is True
    mock_logger.info.assert_called_once()
    args, kwargs = mock_logger.info.call_args

    # Event name + non-sensitive fields are present.
    assert args[0] == "erasure_email_confirmation"
    assert kwargs["to_email"] == "user@example.com"
    assert kwargs["request_id"] == "req-999"
    assert kwargs["template"] == "erasure_confirmation"
    assert kwargs["email_dispatch_required"] is True

    # Raw token and confirm_url are NEVER in any log field — neither in
    # keys nor in values. The haystack flattens kwargs into both keys and
    # values so a future regression that names a kwarg literally after
    # the token (e.g. an accidental ``token=raw_token`` kwarg) is caught
    # the same way a value-side leak would be.
    haystack = " ".join(
        str(part)
        for part in (
            *args,
            *(item_part for item in kwargs.items() for item_part in item),
        )
    )
    assert raw_token not in haystack, "raw confirm_token leaked into log payload"
    assert confirm_url not in haystack, "confirm_url leaked into log payload"


@pytest.mark.asyncio
async def test_logging_send_workspace_invitation_logs_safe_fields_only():
    """Issue #654: the logging stub records ops-triage metadata but MUST NOT
    log the accept_url (it embeds the single-use token) or the inviter name."""
    svc = LoggingEmailService()
    token = "raw-invite-token-DO-NOT-LEAK-3c"  # noqa: S105
    accept_url = f"https://app.example.com/invite/{token}"

    with patch.object(email_service_module, "logger") as mock_logger:
        result = await svc.send_workspace_invitation(
            to_email="invitee@example.com",
            inviter_name="Alice Admin",
            workspace_name="Acme Research",
            accept_url=accept_url,
            expires_at_iso="2026-06-01T00:00:00Z",
        )

    assert result is True
    mock_logger.info.assert_called_once()
    args, kwargs = mock_logger.info.call_args
    assert args[0] == "workspace_invitation_email"
    assert kwargs == {
        "to_email": "invitee@example.com",
        "workspace_name": "Acme Research",
        "expires_at": "2026-06-01T00:00:00Z",
        "email_dispatch_required": True,
        "template": "workspace_invitation",
    }

    haystack_parts: list[str] = []
    for method_call in mock_logger.method_calls:
        _name, m_args, m_kwargs = method_call
        haystack_parts.extend(str(a) for a in m_args)
        haystack_parts.extend(f"{k}={v}" for k, v in m_kwargs.items())
    haystack = " ".join(haystack_parts)
    assert token not in haystack, "invitation token leaked into log payload"
    assert accept_url not in haystack, "accept_url leaked into log payload"
    assert "Alice Admin" not in haystack, "inviter name leaked into log payload"


@pytest.mark.asyncio
async def test_logging_send_workspace_ownership_transferred():
    """#1103: the logging stub records the new owner's address + workspace for
    ops triage and returns True (the no-raise courtesy-notification contract)."""
    svc = LoggingEmailService()

    with patch.object(email_service_module, "logger") as mock_logger:
        result = await svc.send_workspace_ownership_transferred(
            to_email="new@owner.com",
            workspace_name="Acme Research",
        )

    assert result is True
    mock_logger.info.assert_called_once()
    args, kwargs = mock_logger.info.call_args
    assert args[0] == "workspace_ownership_transferred_email"
    assert kwargs == {
        "to_email": "new@owner.com",
        "workspace_name": "Acme Research",
        "email_dispatch_required": True,
        "template": "workspace_ownership_transferred",
    }


# ---------------------------------------------------------------------------
# Singleton + provider switch
# ---------------------------------------------------------------------------


def test_get_email_service_returns_logging_by_default(monkeypatch: pytest.MonkeyPatch):
    """With no env override, EMAIL_PROVIDER defaults to 'logging' and the
    singleton is a LoggingEmailService."""
    monkeypatch.delenv("EMAIL_PROVIDER", raising=False)
    monkeypatch.delenv("RESEND_API_KEY", raising=False)
    # Settings is itself a module-level singleton — reset it too.
    import config.settings as settings_module

    settings_module._settings = None

    svc = get_email_service()
    assert isinstance(svc, LoggingEmailService)


def test_get_email_service_returns_singleton(monkeypatch: pytest.MonkeyPatch):
    """Successive calls return the same instance until reset."""
    monkeypatch.delenv("EMAIL_PROVIDER", raising=False)
    import config.settings as settings_module

    settings_module._settings = None

    first = get_email_service()
    second = get_email_service()
    assert first is second


def test_get_email_service_resend_without_api_key_raises(monkeypatch: pytest.MonkeyPatch):
    """EMAIL_PROVIDER=resend with no RESEND_API_KEY must fail fast at Settings load.

    Settings._validate_resend_config raises a ``ValueError`` inside a
    ``model_validator(mode="after")``; pydantic surfaces it as a
    ``ValidationError`` whose message embeds the original ``ValueError``
    text, so the ``match=`` regex still binds against the meaningful token.
    """
    from pydantic import ValidationError

    monkeypatch.setenv("EMAIL_PROVIDER", "resend")
    monkeypatch.delenv("RESEND_API_KEY", raising=False)
    import config.settings as settings_module

    settings_module._settings = None

    with pytest.raises(ValidationError, match="RESEND_API_KEY"):
        get_email_service()


def test_get_email_service_resend_with_blank_api_key_raises(monkeypatch: pytest.MonkeyPatch):
    """Whitespace-only RESEND_API_KEY must fail at Settings load too —
    the validator strips before checking, so ``"   "`` is rejected the same
    way an unset value would be."""
    from pydantic import ValidationError

    monkeypatch.setenv("EMAIL_PROVIDER", "resend")
    monkeypatch.setenv("RESEND_API_KEY", "   ")
    import config.settings as settings_module

    settings_module._settings = None

    with pytest.raises(ValidationError, match="RESEND_API_KEY"):
        get_email_service()


def test_get_email_service_resend_with_blank_from_email_raises(monkeypatch: pytest.MonkeyPatch):
    """Whitespace-only RESEND_FROM_EMAIL must fail at Settings load too —
    the validator strips before checking, so ``"   "`` is rejected the same
    way an empty string would be."""
    from pydantic import ValidationError

    monkeypatch.setenv("EMAIL_PROVIDER", "resend")
    monkeypatch.setenv("RESEND_API_KEY", "re_test_key_12345")
    monkeypatch.setenv("RESEND_FROM_EMAIL", "   ")
    import config.settings as settings_module

    settings_module._settings = None

    with pytest.raises(ValidationError, match="RESEND_FROM_EMAIL"):
        get_email_service()


def test_get_email_service_resend_without_dpa_accepted_at_raises(
    monkeypatch: pytest.MonkeyPatch,
):
    """EMAIL_PROVIDER=resend with no RESEND_DPA_ACCEPTED_AT must fail at boot.

    GDPR Art. 28 requires controllers to engage processors only under a
    documented DPA; this boot-time gate prevents production traffic from
    flipping to Resend before ops has recorded the DPA acceptance
    timestamp. Defense-in-depth alongside the Privacy Policy disclosure.
    """
    from pydantic import ValidationError

    monkeypatch.setenv("EMAIL_PROVIDER", "resend")
    monkeypatch.setenv("RESEND_API_KEY", "re_test_key_12345")
    monkeypatch.setenv("RESEND_FROM_EMAIL", "noreply@kagura-ai.com")
    monkeypatch.delenv("RESEND_DPA_ACCEPTED_AT", raising=False)
    import config.settings as settings_module

    settings_module._settings = None

    with pytest.raises(ValidationError, match="RESEND_DPA_ACCEPTED_AT"):
        get_email_service()


def test_get_email_service_resend_with_blank_dpa_accepted_at_raises(
    monkeypatch: pytest.MonkeyPatch,
):
    """Whitespace-only RESEND_DPA_ACCEPTED_AT must fail at boot with the
    friendly message — the field_validator coerces blank input to ``None``
    so the model_validator's DPA-URL-bearing ValueError fires, mirroring
    parity with RESEND_API_KEY and RESEND_FROM_EMAIL whitespace tests.
    """
    from pydantic import ValidationError

    monkeypatch.setenv("EMAIL_PROVIDER", "resend")
    monkeypatch.setenv("RESEND_API_KEY", "re_test_key_12345")
    monkeypatch.setenv("RESEND_FROM_EMAIL", "noreply@kagura-ai.com")
    monkeypatch.setenv("RESEND_DPA_ACCEPTED_AT", "   ")
    import config.settings as settings_module

    settings_module._settings = None

    with pytest.raises(ValidationError, match="RESEND_DPA_ACCEPTED_AT"):
        get_email_service()


def test_get_email_service_resend_with_dpa_accepted_at_succeeds(
    monkeypatch: pytest.MonkeyPatch,
):
    """A fully-configured Resend deployment (API key + from-email + DPA timestamp)
    must boot successfully and yield a ResendEmailService instance.

    Pydantic auto-parses the ISO 8601 string into a ``datetime``; the
    validator only enforces presence (not a future-dated value or a
    specific timezone), so the happy path is "any non-empty ISO datetime
    accepted by pydantic".
    """
    from services.email_providers.resend import ResendEmailService

    monkeypatch.setenv("EMAIL_PROVIDER", "resend")
    monkeypatch.setenv("RESEND_API_KEY", "re_test_key_12345")
    monkeypatch.setenv("RESEND_FROM_EMAIL", "noreply@kagura-ai.com")
    monkeypatch.setenv("RESEND_DPA_ACCEPTED_AT", "2026-01-01T00:00:00Z")
    import config.settings as settings_module

    settings_module._settings = None

    svc = get_email_service()
    assert isinstance(svc, ResendEmailService)


def test_reset_email_service_for_testing_drops_singleton(monkeypatch: pytest.MonkeyPatch):
    """Calling reset_email_service_for_testing must rebuild on the next call."""
    monkeypatch.delenv("EMAIL_PROVIDER", raising=False)
    import config.settings as settings_module

    settings_module._settings = None

    first = get_email_service()
    reset_email_service_for_testing()
    second = get_email_service()
    assert first is not second


@pytest.mark.asyncio
async def test_logging_send_workspace_ownership_force_transferred():
    """#1101: the logging stub records the displaced owner's address + workspace
    for ops triage and returns True (no-raise courtesy-notification contract)."""
    svc = LoggingEmailService()

    with patch.object(email_service_module, "logger") as mock_logger:
        result = await svc.send_workspace_ownership_force_transferred(
            to_email="prev@owner.com",
            workspace_name="Acme Research",
        )

    assert result is True
    mock_logger.info.assert_called_once()
    args, kwargs = mock_logger.info.call_args
    assert args[0] == "workspace_ownership_force_transferred_email"
    assert kwargs == {
        "to_email": "prev@owner.com",
        "workspace_name": "Acme Research",
        "email_dispatch_required": True,
        "template": "workspace_ownership_force_transferred",
    }


# ---------------------------------------------------------------------------
# Password emails (Issue #1678) — no URL, no token, no clear-text recipient
# ---------------------------------------------------------------------------

_SECRET_TOKEN = "tok_" + "S" * 40
_SECRET_URL = f"https://app.example.test/password/reset?token={_SECRET_TOKEN}"


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("method", "url_kw", "event", "purpose"),
    [
        ("send_password_reset", "reset_url", "password_reset_email", "reset_password"),
        ("send_password_setup", "setup_url", "password_setup_email", "set_password"),
    ],
)
async def test_logging_password_emails_redact_url_and_recipient(
    method: str, url_kw: str, event: str, purpose: str
) -> None:
    svc = LoggingEmailService()
    with patch.object(email_service_module, "logger") as mock_logger:
        result = await getattr(svc, method)(
            to_email="Person@Example.com",
            **{url_kw: _SECRET_URL},
            expires_in_minutes=30,
        )

    assert result is True
    mock_logger.info.assert_called_once()
    args, kwargs = mock_logger.info.call_args
    assert args[0] == event
    assert kwargs["purpose"] == purpose
    assert kwargs["email_dispatch_required"] is True
    logged = repr(args) + repr(kwargs)
    assert _SECRET_TOKEN not in logged
    assert "password/reset" not in logged
    assert "person@example.com" not in logged.lower()
    # The digest is stable per mailbox, whatever the case / whitespace.
    assert kwargs["recipient_hash"] == email_service_module.redact_recipient(" person@example.COM ")
    assert len(kwargs["recipient_hash"]) == 16


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("method", "arguments"),
    [
        ("send_password_reset", {"reset_url": _SECRET_URL, "expires_in_minutes": 30}),
        (
            "send_signup_verification",
            {"verify_url": _SECRET_URL, "expires_in_minutes": 30, "locale": None},
        ),
        (
            "send_signup_account_exists",
            {"sign_in_url": _SECRET_URL, "reset_url": _SECRET_URL, "locale": None},
        ),
    ],
)
async def test_logging_emails_take_the_name_of_a_host_profile(
    method: str, arguments: dict[str, object]
) -> None:
    """#3427: neither the name nor the link is logged."""
    lines = []
    for named in ({}, {"service_name": "Second Notes"}):
        with patch.object(email_service_module, "logger") as mock_logger:
            sent = getattr(LoggingEmailService(), method)
            assert await sent(to_email="a@example.com", **arguments, **named) is True
        lines.append(mock_logger.mock_calls)
    assert lines[0] == lines[1]
    assert "Second Notes" not in repr(lines) and _SECRET_TOKEN not in repr(lines)


def test_redact_recipient_differs_per_address() -> None:
    assert email_service_module.redact_recipient(
        "a@example.com"
    ) != email_service_module.redact_recipient("b@example.com")


# ---------------------------------------------------------------------------
# #1941: capacity-lock notice + Protocol parity
# ---------------------------------------------------------------------------


def _send_methods(cls) -> set[str]:
    return {name for name in vars(cls) if name.startswith("send_")}


def test_every_implementation_covers_the_protocol() -> None:
    """A new Protocol method must land in every implementation."""
    from services.email_providers.resend import ResendEmailService
    from services.email_service import EmailService, LoggingEmailService

    protocol = _send_methods(EmailService)
    assert "send_capacity_lock_notice" in protocol
    assert _send_methods(LoggingEmailService) == protocol
    assert _send_methods(ResendEmailService) == protocol


@pytest.mark.asyncio
async def test_logging_capacity_lock_notice_redacts_the_recipient(caplog) -> None:
    from datetime import UTC, datetime

    from services.email_service import LoggingEmailService

    with patch("services.email_service.logger") as log:
        ok = await LoggingEmailService().send_capacity_lock_notice(
            to_email="owner@example.test",
            workspace_name="Research",
            period_end=datetime(2026, 11, 1, tzinfo=UTC),
            over_memories=12,
            over_bytes=0,
            cleanup_url="https://app.example.test/workspace/settings/plan",
            contexts_url="https://app.example.test/workspace/contexts",
        )
    assert ok is True
    kwargs = log.info.call_args.kwargs
    assert kwargs["template"] == "capacity_lock_notice"
    assert kwargs["over_memories"] == 12
    assert "owner@example.test" not in repr(log.info.call_args)


# ---------------------------------------------------------------------------
# #1969: capacity purge countdown + completion (logging stub)
# ---------------------------------------------------------------------------


def test_protocol_has_the_capacity_purge_mails() -> None:
    from services.email_service import EmailService

    protocol = _send_methods(EmailService)
    assert {"send_capacity_purge_notice", "send_capacity_purge_complete"} <= protocol


@pytest.mark.asyncio
async def test_logging_capacity_purge_notice_redacts_the_recipient() -> None:
    from datetime import UTC, datetime

    from services.email_service import LoggingEmailService

    with patch("services.email_service.logger") as log:
        ok = await LoggingEmailService().send_capacity_purge_notice(
            to_email="owner@example.test",
            workspace_name="Research",
            locale="ja",
            purge_at=datetime(2026, 11, 13, tzinfo=UTC),
            days_left=7,
            over_memories=12,
            over_bytes=0,
            cleanup_url="https://app.example.test/workspace/settings/plan",
            contexts_url="https://app.example.test/workspace/contexts",
        )
    assert ok is True
    kwargs = log.info.call_args.kwargs
    assert kwargs["template"] == "capacity_purge_notice"
    assert kwargs["email_dispatch_required"] is True
    assert kwargs["days_left"] == 7
    assert "owner@example.test" not in repr(log.info.call_args)


@pytest.mark.asyncio
async def test_logging_capacity_purge_complete_redacts_the_recipient() -> None:
    from datetime import UTC, datetime

    from services.email_service import LoggingEmailService

    with patch("services.email_service.logger") as log:
        ok = await LoggingEmailService().send_capacity_purge_complete(
            to_email="owner@example.test",
            workspace_name="Research",
            locale="en",
            purged_at=datetime(2026, 11, 13, tzinfo=UTC),
            contexts_deleted=3,
            memories_deleted=1200,
            files_deleted=4,
            cleanup_url="https://app.example.test/workspace/settings/plan",
        )
    assert ok is True
    kwargs = log.info.call_args.kwargs
    assert kwargs["template"] == "capacity_purge_complete"
    assert kwargs["email_dispatch_required"] is True
    assert kwargs["memories_deleted"] == 1200
    assert "owner@example.test" not in repr(log.info.call_args)


@pytest.mark.asyncio
async def test_logging_referral_bonus_removed_redacts_the_recipient() -> None:
    """#3316."""
    from services.email_service import LoggingEmailService

    with patch("services.email_service.logger") as log:
        ok = await LoggingEmailService().send_referral_bonus_removed(
            to_email="owner@example.test",
            locale="ja",
            workspace_name="Research",
            memory_limit=1000,
            capacity_locked=False,
            plan_url="https://app.example.test/workspace/settings/plan",
        )
    assert ok is True
    kwargs = log.info.call_args.kwargs
    assert kwargs["template"] == "referral_bonus_removed"
    assert kwargs["email_dispatch_required"] is True
    assert kwargs["memory_limit"] == 1000
    assert "owner@example.test" not in repr(log.info.call_args)
