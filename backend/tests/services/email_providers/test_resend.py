"""Tests for ResendEmailService (Issue #478).

Covers:
- All 4 EmailService Protocol methods invoke ``resend.Emails.send`` with
  the expected payload shape.
- The synchronous SDK call runs on a worker thread (causal test, no
  wall-clock thresholds — mirrors PR #477's stripe_service test pattern).
- Hard failures from the SDK return ``False`` per the Protocol's "do not
  raise" contract; the failure log records the exception type (and
  status code when the SDK exposes one) without logging ``str(exc)`` or
  echoing the request body — defense in depth against SDK error messages
  that might surface request fields including the confirm URL.
- ``send_erasure_confirmation`` does NOT write the raw token or the
  confirm_url into any log (parity with the LoggingEmailService check
  in tests/services/test_email_service.py).
- Constructor fails fast when api_key is empty.
"""

from __future__ import annotations

import asyncio
import threading
from unittest.mock import patch

import pytest

import services.email_providers.resend as resend_module
from services.email_providers.resend import ResendEmailService

# ---------------------------------------------------------------------------
# Constructor
# ---------------------------------------------------------------------------


def test_constructor_rejects_empty_api_key():
    with pytest.raises(ValueError, match="api_key"):
        ResendEmailService(api_key="", from_email="noreply@example.com")


def test_constructor_rejects_blank_api_key():
    """Whitespace-only ``api_key`` is fail-fast — same discipline as
    ``from_email``. A bare-truthy check ``if not api_key`` would let
    ``"   "`` through and end up assigned to ``resend.api_key``."""
    with pytest.raises(ValueError, match="api_key"):
        ResendEmailService(api_key="   ", from_email="noreply@example.com")


def test_constructor_strips_api_key_whitespace():
    """Surrounding whitespace on ``api_key`` is normalized — a
    ``RESEND_API_KEY`` env value with stray leading/trailing whitespace
    (e.g. from a multi-line shell heredoc) gets trimmed before reaching
    the SDK."""
    svc = ResendEmailService(api_key="  re_test_abc  ", from_email="noreply@example.com")
    assert resend_module.resend.api_key == "re_test_abc"
    # Verify the service is usable; we re-derive the key from module state.
    del svc


def test_constructor_rejects_blank_from_email():
    """Whitespace-only ``from_email`` is fail-fast — the constructor
    strips before checking, so accidentally setting ``RESEND_FROM_EMAIL=""``
    or ``"   "`` raises rather than constructing a service that would
    later 4xx at first send.
    """
    with pytest.raises(ValueError, match="from_email"):
        ResendEmailService(api_key="re_test", from_email="")
    with pytest.raises(ValueError, match="from_email"):
        ResendEmailService(api_key="re_test", from_email="   ")


def test_constructor_strips_from_email_whitespace():
    """Surrounding whitespace on ``from_email`` is normalized — Resend
    rejects ``" noreply@... "`` and similar values, so trim before the
    SDK ever sees them."""
    svc = ResendEmailService(api_key="re_test", from_email="  noreply@example.com  ")
    assert svc._from_email == "noreply@example.com"


def test_constructor_sets_module_level_api_key():
    """Resend SDK uses module-level state. Constructor must propagate the
    api_key into that state so subsequent send calls authenticate.
    """
    ResendEmailService(api_key="re_test_abc123", from_email="noreply@example.com")
    assert resend_module.resend.api_key == "re_test_abc123"


# ---------------------------------------------------------------------------
# Happy path — all 4 methods
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_send_erasure_receipt_calls_sdk_with_expected_payload():
    svc = ResendEmailService(api_key="re_test", from_email="noreply@example.com")

    with patch.object(
        resend_module.resend.Emails, "send", return_value={"id": "re_msg_001"}
    ) as mock_send:
        result = await svc.send_erasure_receipt(
            to_email="user@example.com",
            request_id="req-123",
        )

    assert result is True
    mock_send.assert_called_once()
    (params,), _ = mock_send.call_args
    assert params["from"] == "noreply@example.com"
    assert params["to"] == ["user@example.com"]
    assert "Account erasure request received" in params["subject"]
    assert "req-123" in params["text"]


@pytest.mark.asyncio
async def test_send_erasure_cooling_off_started_includes_scheduled_for():
    svc = ResendEmailService(api_key="re_test", from_email="noreply@example.com")

    with patch.object(
        resend_module.resend.Emails, "send", return_value={"id": "re_msg_002"}
    ) as mock_send:
        result = await svc.send_erasure_cooling_off_started(
            to_email="user@example.com",
            request_id="req-456",
            scheduled_for_iso="2026-05-05T12:00:00Z",
        )

    assert result is True
    (params,), _ = mock_send.call_args
    assert "2026-05-05T12:00:00Z" in params["text"]
    assert "req-456" in params["text"]


@pytest.mark.asyncio
async def test_send_erasure_complete_includes_request_id():
    svc = ResendEmailService(api_key="re_test", from_email="noreply@example.com")

    with patch.object(
        resend_module.resend.Emails, "send", return_value={"id": "re_msg_003"}
    ) as mock_send:
        result = await svc.send_erasure_complete(
            to_email="user@example.com",
            request_id="req-789",
        )

    assert result is True
    (params,), _ = mock_send.call_args
    assert "req-789" in params["text"]


@pytest.mark.asyncio
async def test_send_erasure_confirmation_includes_confirm_url():
    svc = ResendEmailService(api_key="re_test", from_email="noreply@example.com")
    confirm_url = "https://app.example.com/account/erasure/confirm?token=raw-secret-7f3a"

    with patch.object(
        resend_module.resend.Emails, "send", return_value={"id": "re_msg_004"}
    ) as mock_send:
        result = await svc.send_erasure_confirmation(
            to_email="user@example.com",
            request_id="req-999",
            confirm_token="raw-secret-7f3a",  # noqa: S106
            confirm_url=confirm_url,
        )

    assert result is True
    (params,), _ = mock_send.call_args
    # The URL is in the email body — that is the whole point of this
    # method (recipient receives the confirmation link).
    assert confirm_url in params["text"]


# ---------------------------------------------------------------------------
# Failure handling — Protocol's "do not raise" contract
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_send_returns_false_when_sdk_raises():
    svc = ResendEmailService(api_key="re_test", from_email="noreply@example.com")

    with patch.object(
        resend_module.resend.Emails,
        "send",
        side_effect=RuntimeError("Domain not found"),
    ):
        result = await svc.send_erasure_receipt(
            to_email="user@example.com",
            request_id="req-fail",
        )

    assert result is False, "Protocol contract: must return False, not raise"


@pytest.mark.asyncio
async def test_send_returns_false_when_sdk_returns_no_id():
    """Resend without an ``id`` in the response means the email was not
    actually accepted — treat as failure rather than silently claiming
    success."""
    svc = ResendEmailService(api_key="re_test", from_email="noreply@example.com")

    with patch.object(resend_module.resend.Emails, "send", return_value={}):
        result = await svc.send_erasure_receipt(
            to_email="user@example.com",
            request_id="req-noid",
        )

    assert result is False


# ---------------------------------------------------------------------------
# Event-loop discipline (mirrors PR #477 stripe_service test)
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_synchronous_sdk_call_runs_on_worker_thread():
    """Causal (not temporal) test: the wrapped SDK call must complete on
    a thread other than the one driving the asyncio loop. We capture the
    caller's thread before invoking the service so the assertion stays
    correct even when the loop runs on a non-main thread (e.g. some test
    runners or app harnesses), instead of relying on
    ``threading.main_thread()``.
    """
    svc = ResendEmailService(api_key="re_test", from_email="noreply@example.com")
    captured: dict[str, threading.Thread] = {}
    caller_thread = threading.current_thread()

    def fake_send(_params: dict) -> dict:
        captured["thread"] = threading.current_thread()
        return {"id": "re_threaded"}

    with patch.object(resend_module.resend.Emails, "send", side_effect=fake_send):
        result = await svc.send_erasure_receipt(
            to_email="user@example.com",
            request_id="req-thread",
        )

    assert result is True
    assert captured["thread"] is not caller_thread, (
        "resend.Emails.send must run on a worker thread, not the asyncio loop thread"
    )


@pytest.mark.asyncio
async def test_synchronous_sdk_call_does_not_block_event_loop():
    """The wrapped sync call blocks until a concurrent asyncio task sets
    a flag and releases it. If the wrapper blocked the event loop, the
    threading.Event wait would time out and the test fails fast — no
    wall-clock thresholds.
    """
    svc = ResendEmailService(api_key="re_test", from_email="noreply@example.com")
    sync_started = threading.Event()
    async_progressed = threading.Event()
    allow_finish = threading.Event()

    def fake_send(_params: dict) -> dict:
        sync_started.set()
        assert allow_finish.wait(timeout=2), "sync call was never unblocked"
        assert async_progressed.is_set(), "concurrent asyncio task never made progress"
        return {"id": "re_unblocked"}

    async def unblock() -> None:
        started = await asyncio.to_thread(sync_started.wait, 2)
        assert started, "timed out waiting for sync send to start"
        await asyncio.sleep(0)
        async_progressed.set()
        allow_finish.set()

    with patch.object(resend_module.resend.Emails, "send", side_effect=fake_send):
        unblock_task = asyncio.create_task(unblock())
        result = await svc.send_erasure_receipt(
            to_email="user@example.com",
            request_id="req-nonblock",
        )
        await unblock_task

    assert result is True
    assert async_progressed.is_set()


# ---------------------------------------------------------------------------
# Confirmation flow — no token / URL leakage in logs
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_send_erasure_confirmation_does_not_leak_token_in_logs():
    """Same invariant the LoggingEmailService check enforces, applied to
    the Resend backend's structured logs: neither the raw token nor the
    confirm_url may appear in any log payload.
    """
    svc = ResendEmailService(api_key="re_test", from_email="noreply@example.com")
    raw_token = "raw-secret-DO-NOT-LEAK-9c2e"  # noqa: S105
    confirm_url = f"https://app.example.com/account/erasure/confirm?token={raw_token}"

    with (
        patch.object(resend_module.resend.Emails, "send", return_value={"id": "re_ok"}),
        patch.object(resend_module, "logger") as mock_logger,
    ):
        result = await svc.send_erasure_confirmation(
            to_email="user@example.com",
            request_id="req-confirm",
            confirm_token=raw_token,
            confirm_url=confirm_url,
        )

    assert result is True

    # Concatenate every positional and keyword argument from every logger
    # call — info, warning, anything else — and verify the raw token /
    # URL are absent throughout.
    haystack_parts: list[str] = []
    for method_call in mock_logger.method_calls:
        # method_call is (method_name, args, kwargs)
        _name, args, kwargs = method_call
        haystack_parts.extend(str(a) for a in args)
        haystack_parts.extend(f"{k}={v}" for k, v in kwargs.items())
    haystack = " ".join(haystack_parts)

    assert raw_token not in haystack, "raw confirm_token leaked into logs"
    assert confirm_url not in haystack, "confirm_url leaked into logs"


@pytest.mark.asyncio
async def test_send_erasure_confirmation_failure_does_not_leak_token_in_logs():
    """When the SDK raises, the failure-log path runs. Verify the redaction
    discipline holds even when the SDK exception message itself contains
    the request body (and therefore the confirm URL with the raw token) —
    a documented Resend SDK behavior under some failure modes. The
    implementation must NOT propagate ``str(exc)`` to the log; only
    structured non-sensitive metadata (exception type, status code if
    available) may be emitted.
    """
    svc = ResendEmailService(api_key="re_test", from_email="noreply@example.com")
    raw_token = "raw-secret-DO-NOT-LEAK-fail-4a"  # noqa: S105
    confirm_url = f"https://app.example.com/account/erasure/confirm?token={raw_token}"
    # Worst-case: the SDK echoes the request body in its exception. The
    # fix in resend.py:_send must drop this string before it reaches the
    # logger, no matter how the SDK chose to compose its error message.
    leaky_exc_message = f"Resend API error: invalid request body — {confirm_url}"

    with (
        patch.object(
            resend_module.resend.Emails,
            "send",
            side_effect=RuntimeError(leaky_exc_message),
        ),
        patch.object(resend_module, "logger") as mock_logger,
    ):
        result = await svc.send_erasure_confirmation(
            to_email="user@example.com",
            request_id="req-confirm-fail",
            confirm_token=raw_token,
            confirm_url=confirm_url,
        )

    assert result is False

    haystack_parts: list[str] = []
    for method_call in mock_logger.method_calls:
        _name, args, kwargs = method_call
        haystack_parts.extend(str(a) for a in args)
        haystack_parts.extend(f"{k}={v}" for k, v in kwargs.items())
    haystack = " ".join(haystack_parts)

    assert raw_token not in haystack, "raw confirm_token leaked into failure log"
    assert confirm_url not in haystack, "confirm_url leaked into failure log"


# ---------------------------------------------------------------------------
# Workspace invitation (Issue #654)
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_send_workspace_invitation_calls_sdk_with_expected_payload():
    svc = ResendEmailService(api_key="re_test", from_email="noreply@example.com")
    accept_url = "https://app.example.com/invite/tok-abc123"

    with patch.object(
        resend_module.resend.Emails, "send", return_value={"id": "re_inv_001"}
    ) as mock_send:
        result = await svc.send_workspace_invitation(
            to_email="invitee@example.com",
            inviter_name="Alice Admin",
            workspace_name="Acme Research",
            accept_url=accept_url,
            expires_at_iso="2026-06-01T00:00:00Z",
        )

    assert result is True
    mock_send.assert_called_once()
    params = mock_send.call_args.args[0]
    assert params["from"] == "noreply@example.com"
    assert params["to"] == ["invitee@example.com"]
    assert "Acme Research" in params["subject"]
    assert "Alice Admin" in params["text"]
    assert "Acme Research" in params["text"]
    assert accept_url in params["text"]
    assert "2026-06-01T00:00:00Z" in params["text"]


@pytest.mark.asyncio
async def test_send_workspace_invitation_renders_no_expiry():
    svc = ResendEmailService(api_key="re_test", from_email="noreply@example.com")

    with patch.object(
        resend_module.resend.Emails, "send", return_value={"id": "re_inv_002"}
    ) as mock_send:
        result = await svc.send_workspace_invitation(
            to_email="invitee@example.com",
            inviter_name="Bob",
            workspace_name="Team",
            accept_url="https://app.example.com/invite/tok-xyz",
            expires_at_iso=None,
        )

    assert result is True
    params = mock_send.call_args.args[0]
    assert "does not expire" in params["text"]


@pytest.mark.asyncio
async def test_send_workspace_invitation_returns_false_when_sdk_raises():
    svc = ResendEmailService(api_key="re_test", from_email="noreply@example.com")

    with patch.object(
        resend_module.resend.Emails,
        "send",
        side_effect=RuntimeError("Domain not found"),
    ):
        result = await svc.send_workspace_invitation(
            to_email="invitee@example.com",
            inviter_name="Alice",
            workspace_name="Acme",
            accept_url="https://app.example.com/invite/tok-fail",
            expires_at_iso=None,
        )

    assert result is False, "Protocol contract: must return False, not raise"


@pytest.mark.asyncio
async def test_send_workspace_invitation_does_not_leak_token_in_logs():
    """The accept_url embeds the single-use token — it must never reach any
    log payload (same redaction invariant as send_erasure_confirmation)."""
    svc = ResendEmailService(api_key="re_test", from_email="noreply@example.com")
    token = "raw-invite-token-DO-NOT-LEAK-7f"  # noqa: S105
    accept_url = f"https://app.example.com/invite/{token}"

    with (
        patch.object(resend_module.resend.Emails, "send", return_value={"id": "ok"}),
        patch.object(resend_module, "logger") as mock_logger,
    ):
        result = await svc.send_workspace_invitation(
            to_email="invitee@example.com",
            inviter_name="Alice",
            workspace_name="Acme",
            accept_url=accept_url,
            expires_at_iso="2026-06-01T00:00:00Z",
        )

    assert result is True
    haystack_parts: list[str] = []
    for method_call in mock_logger.method_calls:
        _name, args, kwargs = method_call
        haystack_parts.extend(str(a) for a in args)
        haystack_parts.extend(f"{k}={v}" for k, v in kwargs.items())
    haystack = " ".join(haystack_parts)
    assert token not in haystack, "invitation token leaked into logs"
    assert accept_url not in haystack, "accept_url leaked into logs"


@pytest.mark.asyncio
async def test_send_workspace_invitation_failure_does_not_leak_token_in_logs():
    svc = ResendEmailService(api_key="re_test", from_email="noreply@example.com")
    token = "raw-invite-token-DO-NOT-LEAK-fail-2b"  # noqa: S105
    accept_url = f"https://app.example.com/invite/{token}"
    leaky_exc = f"Resend API error: invalid request body — {accept_url}"

    with (
        patch.object(resend_module.resend.Emails, "send", side_effect=RuntimeError(leaky_exc)),
        patch.object(resend_module, "logger") as mock_logger,
    ):
        result = await svc.send_workspace_invitation(
            to_email="invitee@example.com",
            inviter_name="Alice",
            workspace_name="Acme",
            accept_url=accept_url,
            expires_at_iso=None,
        )

    assert result is False
    haystack_parts: list[str] = []
    for method_call in mock_logger.method_calls:
        _name, args, kwargs = method_call
        haystack_parts.extend(str(a) for a in args)
        haystack_parts.extend(f"{k}={v}" for k, v in kwargs.items())
    haystack = " ".join(haystack_parts)
    assert token not in haystack, "invitation token leaked into failure log"
    assert accept_url not in haystack, "accept_url leaked into failure log"


@pytest.mark.asyncio
async def test_send_workspace_ownership_transferred_calls_sdk_with_expected_payload():
    # #1103: the prod (Resend) path builds a real subject/body and sends to the
    # new owner. Mirrors the sibling coverage (payload shape + return True).
    svc = ResendEmailService(api_key="re_test", from_email="noreply@example.com")

    with patch.object(
        resend_module.resend.Emails, "send", return_value={"id": "re_own_001"}
    ) as mock_send:
        result = await svc.send_workspace_ownership_transferred(
            to_email="new@owner.com",
            workspace_name="Acme Research",
        )

    assert result is True
    mock_send.assert_called_once()
    params = mock_send.call_args.args[0]
    assert params["from"] == "noreply@example.com"
    assert params["to"] == ["new@owner.com"]
    assert "Acme Research" in params["subject"]
    assert "Acme Research" in params["text"]


@pytest.mark.asyncio
async def test_send_workspace_ownership_transferred_returns_false_when_sdk_raises():
    svc = ResendEmailService(api_key="re_test", from_email="noreply@example.com")
    with patch.object(resend_module.resend.Emails, "send", side_effect=RuntimeError("resend down")):
        result = await svc.send_workspace_ownership_transferred(
            to_email="new@owner.com", workspace_name="Acme"
        )
    assert result is False


@pytest.mark.asyncio
async def test_send_workspace_ownership_force_transferred_calls_sdk_with_expected_payload():
    # #1101: the prod (Resend) path notifies the displaced previous owner.
    svc = ResendEmailService(api_key="re_test", from_email="noreply@example.com")

    with patch.object(
        resend_module.resend.Emails, "send", return_value={"id": "re_force_001"}
    ) as mock_send:
        result = await svc.send_workspace_ownership_force_transferred(
            to_email="prev@owner.com",
            workspace_name="Acme Research",
        )

    assert result is True
    mock_send.assert_called_once()
    params = mock_send.call_args.args[0]
    assert params["from"] == "noreply@example.com"
    assert params["to"] == ["prev@owner.com"]
    assert "Acme Research" in params["subject"]
    assert "Acme Research" in params["text"]
    assert "administrator" in params["text"]


@pytest.mark.asyncio
async def test_send_workspace_ownership_force_transferred_returns_false_when_sdk_raises():
    svc = ResendEmailService(api_key="re_test", from_email="noreply@example.com")
    with patch.object(resend_module.resend.Emails, "send", side_effect=RuntimeError("resend down")):
        result = await svc.send_workspace_ownership_force_transferred(
            to_email="prev@owner.com", workspace_name="Acme"
        )
    assert result is False


# ---------------------------------------------------------------------------
# Password emails (Issue #1678)
# ---------------------------------------------------------------------------

_PW_TOKEN = "tok_" + "P" * 40


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("method", "url_kw", "subject_part"),
    [
        ("send_password_reset", "reset_url", "Reset your Kagura password"),
        ("send_password_setup", "setup_url", "Set a password"),
    ],
)
async def test_password_emails_carry_the_link_but_never_log_it(
    method: str, url_kw: str, subject_part: str
) -> None:
    svc = ResendEmailService(api_key="re_test", from_email="noreply@example.com")
    url = f"https://app.example.test/password/x?token={_PW_TOKEN}"

    with (
        patch.object(
            resend_module.resend.Emails, "send", return_value={"id": "re_msg_pw"}
        ) as mock_send,
        patch.object(resend_module, "logger") as mock_logger,
    ):
        result = await getattr(svc, method)(
            to_email="user@example.com", **{url_kw: url}, expires_in_minutes=30
        )

    assert result is True
    (params,), _ = mock_send.call_args
    assert params["to"] == ["user@example.com"]
    assert subject_part in params["subject"]
    assert url in params["text"]
    assert "30 minutes" in params["text"]
    logged = repr(mock_logger.mock_calls)
    assert _PW_TOKEN not in logged
    assert "user@example.com" not in logged


@pytest.mark.asyncio
async def test_setup_email_names_what_the_setup_ends() -> None:
    svc = ResendEmailService(api_key="re_test", from_email="noreply@example.com")
    with patch.object(resend_module.resend.Emails, "send", return_value={"id": "re_msg_pw"}) as m:
        await svc.send_password_setup(
            to_email="user@example.com",
            setup_url=f"https://app.example.test/password/setup?token={_PW_TOKEN}",
            expires_in_minutes=30,
        )
    text = " ".join(m.call_args.args[0]["text"].split())
    assert "signs you out of every other browser session" in text
    assert "disconnects every app and MCP client connected to your account" in text
    assert "API keys and other integration credentials keep working" in text
    assert "passkeys" not in text


@pytest.mark.asyncio
async def test_reset_email_names_what_the_reset_revokes() -> None:
    """#1738: a reset signs out browsers and disconnects apps; API keys stay."""
    svc = ResendEmailService(api_key="re_test", from_email="noreply@example.com")
    with patch.object(resend_module.resend.Emails, "send", return_value={"id": "re_msg_pw"}) as m:
        await svc.send_password_reset(
            to_email="user@example.com",
            reset_url=f"https://app.example.test/password/reset?token={_PW_TOKEN}",
            expires_in_minutes=30,
        )
    (params,), _ = m.call_args
    assert "everywhere" not in params["text"]
    assert "browser" in params["text"]
    assert "MCP client" in params["text"]
    assert "API keys and other integration" in params["text"]
    # #2676: and the sign-in providers, which the owner connects again.
    assert "removes your passkeys\nand your Google / GitHub sign-ins" in params["text"]


@pytest.mark.asyncio
async def test_reset_email_of_an_additional_host_profile() -> None:
    """#3427: it names the profile and no page the profile does not have."""
    svc = ResendEmailService(api_key="re_test", from_email="noreply@example.com")
    url = f"https://second.example.org/password/reset?token={_PW_TOKEN}"
    with (
        patch.object(resend_module.resend.Emails, "send", return_value={"id": "re_pw"}) as send,
        patch.object(resend_module, "logger") as log,
    ):
        ok = await svc.send_password_reset(
            to_email="user@example.com",
            reset_url=url,
            expires_in_minutes=30,
            service_name="{Second} Notes",
        )
    assert ok is True
    (params,), _ = send.call_args
    assert params["subject"] == "Reset your {Second} Notes password"
    assert params["text"] == (
        "We received a request to reset the password for your {Second} Notes\n"
        "account.\n"
        "\n"
        "Open the link below to choose a new password:\n"
        "\n"
        f"  {url}\n"
        "\n"
        "The link expires in 30 minutes and works once.\n"
        "Resetting your password signs you out of every browser session,\n"
        "disconnects every app and MCP client connected to your account\n"
        "(they will ask you to sign in again) and removes your passkeys\n"
        "and your Google / GitHub sign-ins. API keys and other integration\n"
        "credentials keep working.\n"
        "\n"
        "If you did not ask for this, ignore this email — your password\n"
        "stays unchanged.\n"
    )
    logged = repr(log.mock_calls)
    assert _PW_TOKEN not in logged and "user@example.com" not in logged


@pytest.mark.asyncio
async def test_send_capacity_lock_notice_payload() -> None:
    """#1941: plain text, English, the facts and the links — no memory content."""
    from datetime import UTC, datetime

    svc = ResendEmailService(api_key="re_test", from_email="noreply@example.com")
    with patch.object(
        resend_module.resend.Emails, "send", return_value={"id": "re_msg_cap"}
    ) as mock_send:
        ok = await svc.send_capacity_lock_notice(
            to_email="owner@example.test",
            workspace_name="Research",
            period_end=datetime(2026, 11, 1, 9, tzinfo=UTC),
            over_memories=200,
            over_bytes=3 * 1024 * 1024,
            cleanup_url="https://app.example.test/workspace/settings/plan",
            contexts_url="https://app.example.test/workspace/contexts",
        )
    assert ok is True
    (params,), _ = mock_send.call_args
    assert params["to"] == ["owner@example.test"]
    assert "2026-11-01" in params["subject"]
    assert "Research" in params["subject"]
    text = params["text"]
    for fragment in (
        "Research",
        "2026-11-01",
        "200 memories and 3 MB",
        "Paused: search and recall, saving new memories",
        "Still available: listing memories, deleting memories, contexts and files",
        "https://app.example.test/workspace/contexts",
        "https://app.example.test/workspace/settings/plan",
        "export",
        "Nothing is deleted automatically.",
    ):
        assert fragment in text, fragment
    assert "html" not in params


@pytest.mark.asyncio
async def test_send_capacity_lock_notice_raises_when_delivery_is_uncertain() -> None:
    """#1941: at most once — an uncertain send raises instead of returning False."""
    from datetime import UTC, datetime

    svc = ResendEmailService(api_key="re_test", from_email="noreply@example.com")
    with (
        patch.object(resend_module, "_may_have_been_delivered", return_value=True),
        patch.object(resend_module.resend.Emails, "send", side_effect=RuntimeError("timeout")),
        pytest.raises(TimeoutError),
    ):
        await svc.send_capacity_lock_notice(
            to_email="owner@example.test",
            workspace_name="Research",
            period_end=datetime(2026, 11, 1, tzinfo=UTC),
            over_memories=1,
            over_bytes=0,
            cleanup_url="https://app.example.test/workspace/settings/plan",
            contexts_url="https://app.example.test/workspace/contexts",
        )


@pytest.mark.asyncio
async def test_capacity_lock_notice_subject_is_header_safe() -> None:
    """#1941 CSO: a user-chosen name cannot inject a header line or bloat the subject."""
    from datetime import UTC, datetime

    svc = ResendEmailService(api_key="re_test", from_email="noreply@example.com")
    evil = "Team\r\nBcc: attacker@example.test " + "x" * 200
    with patch.object(resend_module.resend.Emails, "send", return_value={"id": "m"}) as mock_send:
        await svc.send_capacity_lock_notice(
            to_email="owner@example.test",
            workspace_name=evil,
            period_end=datetime(2026, 11, 1, tzinfo=UTC),
            over_memories=1,
            over_bytes=0,
            cleanup_url="https://app.example.test/workspace/settings/plan",
            contexts_url="https://app.example.test/workspace/contexts",
        )
    (params,), _ = mock_send.call_args
    assert "\r" not in params["subject"] and "\n" not in params["subject"]
    assert "Team Bcc: attacker@example.test" in params["subject"]
    name_part = params["subject"].split(": ", 1)[1].split(" is over")[0]
    assert len(name_part) <= 80
    assert name_part.endswith("…")


# ---------------------------------------------------------------------------
# #1969: capacity purge countdown + completion
# ---------------------------------------------------------------------------

_PLAN_URL = "https://app.example.test/workspace/settings/plan"
_CONTEXTS_URL = "https://app.example.test/workspace/contexts"


@pytest.mark.asyncio
async def test_send_capacity_purge_notice_payload_en() -> None:
    """#1969: the countdown names the date, what is deleted, what stays, and the links."""
    from datetime import UTC, datetime

    svc = ResendEmailService(api_key="re_test", from_email="noreply@example.com")
    with patch.object(
        resend_module.resend.Emails, "send", return_value={"id": "re_msg_purge"}
    ) as mock_send:
        ok = await svc.send_capacity_purge_notice(
            to_email="owner@example.test",
            workspace_name="Research",
            locale="en",
            purge_at=datetime(2026, 11, 13, 4, tzinfo=UTC),
            days_left=7,
            over_memories=200,
            over_bytes=3 * 1024 * 1024,
            cleanup_url=_PLAN_URL,
            contexts_url=_CONTEXTS_URL,
        )
    assert ok is True
    (params,), _ = mock_send.call_args
    assert params["to"] == ["owner@example.test"]
    assert "7 days" in params["subject"] and "Research" in params["subject"]
    text = params["text"]
    for fragment in (
        "2026-11-13",
        "200 memories and 3 MB",
        "all memories, contexts and files",
        "account stays",
        _CONTEXTS_URL,
        _PLAN_URL,
        "export",
    ):
        assert fragment in text, fragment
    assert "html" not in params


@pytest.mark.asyncio
async def test_send_capacity_purge_notice_one_day_is_singular() -> None:
    from datetime import UTC, datetime

    svc = ResendEmailService(api_key="re_test", from_email="noreply@example.com")
    with patch.object(resend_module.resend.Emails, "send", return_value={"id": "x"}) as m:
        await svc.send_capacity_purge_notice(
            to_email="owner@example.test",
            workspace_name="Research",
            locale="en",
            purge_at=datetime(2026, 11, 13, 4, tzinfo=UTC),
            days_left=1,
            over_memories=1,
            over_bytes=0,
            cleanup_url=_PLAN_URL,
            contexts_url=_CONTEXTS_URL,
        )
    (params,), _ = m.call_args
    assert params["subject"].startswith("1 day left:")


@pytest.mark.asyncio
async def test_send_capacity_purge_notice_payload_ja() -> None:
    from datetime import UTC, datetime

    svc = ResendEmailService(api_key="re_test", from_email="noreply@example.com")
    with patch.object(resend_module.resend.Emails, "send", return_value={"id": "x"}) as m:
        await svc.send_capacity_purge_notice(
            to_email="owner@example.test",
            workspace_name="Research",
            locale="ja",
            purge_at=datetime(2026, 11, 13, 4, tzinfo=UTC),
            days_left=1,
            over_memories=1,
            over_bytes=3 * 1024 * 1024,
            cleanup_url=_PLAN_URL,
            contexts_url=_CONTEXTS_URL,
        )
    (params,), _ = m.call_args
    assert "残り 1 日" in params["subject"]
    text = params["text"]
    assert "2026-11-13" in text
    assert "アカウントは残り" in text
    assert "メモリー 1 件と 3 MB" in text
    assert "memory" not in text
    assert _CONTEXTS_URL in text and _PLAN_URL in text


@pytest.mark.asyncio
async def test_capacity_purge_notice_subject_is_header_safe() -> None:
    from datetime import UTC, datetime

    svc = ResendEmailService(api_key="re_test", from_email="noreply@example.com")
    evil = "Team\r\nBcc: attacker@example.test " + "x" * 200
    with patch.object(resend_module.resend.Emails, "send", return_value={"id": "m"}) as m:
        await svc.send_capacity_purge_notice(
            to_email="owner@example.test",
            workspace_name=evil,
            locale="en",
            purge_at=datetime(2026, 11, 13, tzinfo=UTC),
            days_left=7,
            over_memories=1,
            over_bytes=0,
            cleanup_url=_PLAN_URL,
            contexts_url=_CONTEXTS_URL,
        )
    (params,), _ = m.call_args
    assert "\r" not in params["subject"] and "\n" not in params["subject"]
    assert "Team Bcc: attacker@example.test" in params["subject"]


@pytest.mark.asyncio
async def test_send_capacity_purge_complete_payload() -> None:
    from datetime import UTC, datetime

    svc = ResendEmailService(api_key="re_test", from_email="noreply@example.com")
    with patch.object(resend_module.resend.Emails, "send", return_value={"id": "x"}) as m:
        ok = await svc.send_capacity_purge_complete(
            to_email="owner@example.test",
            workspace_name="Research",
            locale="en",
            purged_at=datetime(2026, 11, 13, 4, tzinfo=UTC),
            contexts_deleted=3,
            memories_deleted=1200,
            files_deleted=4,
            cleanup_url=_PLAN_URL,
        )
    assert ok is True
    (params,), _ = m.call_args
    assert "Research" in params["subject"] and "deleted" in params["subject"]
    text = params["text"]
    for fragment in (
        "2026-11-13",
        "3 contexts",
        "1200 memories",
        "4 files",
        "Free plan",
        _PLAN_URL,
    ):
        assert fragment in text, fragment


@pytest.mark.asyncio
async def test_send_capacity_purge_complete_payload_ja() -> None:
    from datetime import UTC, datetime

    svc = ResendEmailService(api_key="re_test", from_email="noreply@example.com")
    with patch.object(resend_module.resend.Emails, "send", return_value={"id": "x"}) as m:
        await svc.send_capacity_purge_complete(
            to_email="owner@example.test",
            workspace_name="Research",
            locale="ja",
            purged_at=datetime(2026, 11, 13, 4, tzinfo=UTC),
            contexts_deleted=3,
            memories_deleted=1200,
            files_deleted=4,
            cleanup_url=_PLAN_URL,
        )
    (params,), _ = m.call_args
    assert "削除しました" in params["subject"]
    text = params["text"]
    for fragment in (
        "2026-11-13",
        "コンテキスト 3 件",
        "メモリー 1200 件",
        "ファイル 4 件",
        _PLAN_URL,
    ):
        assert fragment in text, fragment


@pytest.mark.asyncio
async def test_send_capacity_purge_mails_raise_when_delivery_is_uncertain() -> None:
    from datetime import UTC, datetime

    svc = ResendEmailService(api_key="re_test", from_email="noreply@example.com")
    with (
        patch.object(resend_module, "_may_have_been_delivered", return_value=True),
        patch.object(resend_module.resend.Emails, "send", side_effect=RuntimeError("timeout")),
    ):
        with pytest.raises(TimeoutError):
            await svc.send_capacity_purge_notice(
                to_email="owner@example.test",
                workspace_name="Research",
                locale="en",
                purge_at=datetime(2026, 11, 13, tzinfo=UTC),
                days_left=0,
                over_memories=1,
                over_bytes=0,
                cleanup_url=_PLAN_URL,
                contexts_url=_CONTEXTS_URL,
            )
        with pytest.raises(TimeoutError):
            await svc.send_capacity_purge_complete(
                to_email="owner@example.test",
                workspace_name="Research",
                locale="en",
                purged_at=datetime(2026, 11, 13, tzinfo=UTC),
                contexts_deleted=1,
                memories_deleted=1,
                files_deleted=0,
                cleanup_url=_PLAN_URL,
            )


# ---------------------------------------------------------------------------
# #3316: a referral bonus was removed
# ---------------------------------------------------------------------------


async def _referral_bonus_removed(
    locale: str, name: str | None, limit: int | None, *, locked: bool = False
) -> dict:
    svc = ResendEmailService(api_key="re_test", from_email="noreply@example.com")
    with patch.object(resend_module.resend.Emails, "send", return_value={"id": "x"}) as m:
        ok = await svc.send_referral_bonus_removed(
            to_email="owner@example.test",
            locale=locale,
            workspace_name=name,
            memory_limit=limit,
            capacity_locked=locked,
            plan_url=_PLAN_URL,
        )
    assert ok is True
    (params,), _ = m.call_args
    assert params["to"] == ["owner@example.test"]
    assert "html" not in params
    assert _PLAN_URL in params["text"]
    return params


@pytest.mark.asyncio
async def test_send_referral_bonus_removed_payload_en() -> None:
    params = await _referral_bonus_removed("en", "Research", 1000)
    assert params["subject"] == "A referral bonus was removed from Research"
    assert 'removed from your workspace "Research"' in params["text"]
    assert "memory limit of this workspace is now 1,000." in params["text"]


@pytest.mark.asyncio
async def test_send_referral_bonus_removed_payload_ja() -> None:
    params = await _referral_bonus_removed("ja", "Research", 1000)
    assert params["subject"] == "Research の紹介特典がなくなりました"
    assert "紹介特典が取り消されました" in params["text"]
    assert "記憶の上限は、現在 1,000 件" in params["text"]
    assert "招待" not in params["text"]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("locale", "saving_only", "locked"),
    [
        ("en", "new ones cannot be", "search and saving are paused"),
        ("ja", "新しい記憶を保存できません", "検索と保存は"),
    ],
)
async def test_send_referral_bonus_removed_says_what_follows(
    locale: str, saving_only: str, locked: str
) -> None:
    """A capacity-locked workspace cannot be searched either (#1941)."""
    text = (await _referral_bonus_removed(locale, "Research", 1000))["text"]
    assert saving_only in text and locked not in text
    text = (await _referral_bonus_removed(locale, "Research", 1000, locked=True))["text"]
    assert locked in text and saving_only not in text


@pytest.mark.asyncio
async def test_send_referral_bonus_removed_names_a_limit_of_zero() -> None:
    assert "is now 0." in (await _referral_bonus_removed("en", "Research", 0))["text"]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("locale", "subject"),
    [("en", "A referral bonus was removed"), ("ja", "紹介特典がなくなりました")],
)
async def test_send_referral_bonus_removed_without_a_workspace(locale: str, subject: str) -> None:
    params = await _referral_bonus_removed(locale, None, None)
    assert params["subject"] == subject
    assert "None" not in params["text"]
    assert "limit" not in params["text"] and "上限" not in params["text"]


@pytest.mark.asyncio
async def test_referral_bonus_removed_subject_is_header_safe() -> None:
    params = await _referral_bonus_removed("en", "Team\r\nBcc: x@example.test " + "x" * 200, 1000)
    assert "\r" not in params["subject"] and "\n" not in params["subject"]
    assert len(params["subject"]) < 130


@pytest.mark.asyncio
async def test_referral_bonus_removed_raises_when_delivery_is_uncertain() -> None:
    svc = ResendEmailService(api_key="re_test", from_email="noreply@example.com")
    with (
        patch.object(resend_module, "_may_have_been_delivered", return_value=True),
        patch.object(resend_module.resend.Emails, "send", side_effect=RuntimeError("timeout")),
        pytest.raises(TimeoutError),
    ):
        await svc.send_referral_bonus_removed(
            to_email="owner@example.test",
            locale="en",
            workspace_name="Research",
            memory_limit=1000,
            capacity_locked=False,
            plan_url=_PLAN_URL,
        )
