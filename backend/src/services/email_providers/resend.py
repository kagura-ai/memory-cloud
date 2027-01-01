"""Resend transactional email provider (Issue #478).

Wraps the synchronous ``resend`` Python SDK in ``asyncio.to_thread`` to
avoid blocking the FastAPI event loop, mirroring the discipline adopted
for ``stripe-python`` in PR #477 (commit ``5bdcf12``). Each ``EmailService``
method:

1. Builds the email body (plain text — templated HTML is a follow-up).
2. Hands the synchronous ``resend.Emails.send`` call off to a thread.
3. Catches every SDK exception, logs structured metadata (no raw token,
   no email body), and returns ``False`` per the Protocol's "do not raise"
   contract.

Outbound logs intentionally omit the email body and the confirm URL.
The send_erasure_confirmation flow puts the raw token inside ``confirm_url``
as a query parameter, so logging the body or the URL would defeat the
whole point of the gating work in #469.
"""

from __future__ import annotations

import asyncio
from contextlib import suppress
from datetime import UTC, datetime
from functools import cache
from typing import TYPE_CHECKING, Any

import resend

from services.email_service import redact_recipient
from utils.logger import get_logger

if TYPE_CHECKING:
    from services.security_notification_service import SecurityOccurrence

logger = get_logger(__name__)


# Timeout of one SDK HTTP request, applied to the connect and to the read
# separately. Twice it stays under ``EMAIL_SEND_TIMEOUT_SECONDS``, so the SDK
# reports a connect failure (definite) or a read failure (uncertain) itself
# before a caller's ``wait_for`` backstop has to guess.
_HTTP_TIMEOUT_SECONDS = 4


def _safe_headers(headers: dict[str, str]) -> bool:
    """True when every header name and value is a non-empty-name string pair
    without CR or LF (no header injection), #2761."""
    for name, value in headers.items():
        if not isinstance(name, str) or not isinstance(value, str) or not name:
            return False
        if any(ch in name or ch in value for ch in ("\r", "\n")):
            return False
        if ":" in name or " " in name:
            return False
    return True


@cache
def _uncertain_error_types() -> tuple[type[BaseException], ...]:
    """Transport errors raised while waiting for or reading the response.

    ``requests`` and ``urllib3`` come with the SDK's default client and are
    not dependencies of this project: whichever is missing is skipped.
    """
    types: list[type[BaseException]] = []
    with suppress(ImportError):
        import requests

        types += [requests.exceptions.ReadTimeout, requests.exceptions.ChunkedEncodingError]
    with suppress(ImportError):
        import urllib3

        types.append(urllib3.exceptions.ProtocolError)
    with suppress(ImportError):
        import httpx

        types += [httpx.ReadTimeout, httpx.ReadError, httpx.RemoteProtocolError]
    return tuple(types)


def _may_have_been_delivered(exc: BaseException) -> bool:
    """Whether a send failure may have happened after Resend took the request.

    The SDK wraps transport errors (``ResendError`` raised while handling a
    ``RuntimeError`` caused by the ``requests`` / ``httpx`` exception), so the
    whole chain is searched. A failure while waiting for or reading the
    response is uncertain: a read timeout, a read error, a response cut short,
    or the connection dropped mid-request. Failing to connect (refused, DNS,
    connect timeout) and an API error response are definite failures.
    """
    uncertain = _uncertain_error_types()
    seen: set[int] = set()
    current: BaseException | None = exc
    while current is not None and id(current) not in seen:
        seen.add(id(current))
        if isinstance(current, uncertain):
            return True
        current = current.__cause__ or current.__context__
    return False


_SUBJECT_NAME_MAX = 80


def _header_safe(value: str, limit: int = _SUBJECT_NAME_MAX) -> str:
    """``value`` on one line (control characters → spaces), at most ``limit`` chars."""
    flat = " ".join("".join(" " if ch.isspace() or ord(ch) < 32 else ch for ch in value).split())
    return flat if len(flat) <= limit else flat[: limit - 1].rstrip() + "…"


class ResendEmailService:
    """``EmailService`` backend backed by the Resend HTTPS API.

    Constructed by ``get_email_service()`` when ``EMAIL_PROVIDER=resend``.
    Configuration validation (presence of the API key) lives at the call
    site so that misconfiguration fails fast at boot, not at first send.
    """

    def __init__(self, *, api_key: str, from_email: str) -> None:
        normalized_api_key = (api_key or "").strip()
        if not normalized_api_key:
            raise ValueError("ResendEmailService requires a non-empty api_key")
        normalized_from_email = (from_email or "").strip()
        if not normalized_from_email:
            raise ValueError("ResendEmailService requires a non-empty from_email")
        # The resend SDK uses module-level state — assigning api_key here
        # is process-wide. Idempotent across constructor calls; the last
        # writer wins. Tests that need a clean slate should reset both
        # this attribute and the email_service singleton via
        # services.email_service.reset_email_service_for_testing.
        resend.api_key = normalized_api_key
        # Also process-wide: bound the SDK's requests (its default is 30 s per
        # phase, longer than any caller waits).
        client_class = getattr(resend, "RequestsClient", None)
        if client_class is not None:
            resend.default_http_client = client_class(timeout=_HTTP_TIMEOUT_SECONDS)
        self._from_email = normalized_from_email

    async def _send(
        self,
        *,
        to_email: str,
        subject: str,
        text: str,
        log_event: str,
        log_context: dict[str, Any],
        raise_if_uncertain: bool = False,
        headers: dict[str, str] | None = None,
    ) -> bool:
        params: dict[str, Any] = {
            "from": self._from_email,
            "to": [to_email],
            "subject": subject,
            "text": text,
        }
        if headers is not None:
            # #2761: server-built headers only (List-Unsubscribe). A name or
            # value that could end the header line is refused outright.
            if not _safe_headers(headers):
                logger.warning(f"{log_event}_refused_headers", **log_context)
                return False
            params["headers"] = dict(headers)
        try:
            response = await asyncio.to_thread(resend.Emails.send, params)
        except Exception as exc:
            # Defense in depth: do NOT log ``str(exc)``. The SDK exception
            # message can — under some failure modes — echo request fields,
            # and the request body of ``send_erasure_confirmation`` contains
            # the confirm_url that embeds the raw token. Restrict the log
            # to non-sensitive structured metadata: the exception type and,
            # when the SDK exposes one, an HTTP status code. Operators who
            # need the raw error to debug should reproduce in staging with
            # logging-only or use Resend's own dashboard.
            error_fields: dict[str, Any] = {"error_type": type(exc).__name__}
            status_code = getattr(exc, "status_code", None) or getattr(exc, "status", None)
            if isinstance(status_code, (int, str)):
                error_fields["status_code"] = status_code
            if raise_if_uncertain and _may_have_been_delivered(exc):
                logger.warning(
                    f"{log_event}_uncertain",
                    **error_fields,
                    **log_context,
                )
                raise TimeoutError(f"{log_event}: provider response timed out") from None
            logger.warning(
                f"{log_event}_failed",
                **error_fields,
                **log_context,
            )
            return False

        message_id = response.get("id") if isinstance(response, dict) else None
        if not message_id:
            logger.warning(
                f"{log_event}_no_id",
                response_shape=type(response).__name__,
                **log_context,
            )
            return False

        logger.info(
            f"{log_event}_sent",
            resend_message_id=message_id,
            **log_context,
        )
        return True

    async def send_erasure_receipt(self, *, to_email: str, request_id: str) -> bool:
        text = (
            "We have received your account erasure request.\n"
            "\n"
            f"Request ID: {request_id}\n"
            "\n"
            "What happens next:\n"
            "  1. You confirm the request through a separate confirmation step.\n"
            "  2. After confirmation, a 7-day cooling-off period begins. You can\n"
            "     cancel during this window.\n"
            "  3. Once the cooling-off period ends, your account and personal\n"
            "     data are permanently deleted.\n"
            "\n"
            "If you did not initiate this request, contact support immediately.\n"
        )
        return await self._send(
            to_email=to_email,
            subject="Account erasure request received",
            text=text,
            log_event="erasure_email_receipt",
            log_context={
                "to_email": to_email,
                "request_id": request_id,
                "template": "erasure_receipt",
            },
        )

    async def send_erasure_cooling_off_started(
        self,
        *,
        to_email: str,
        request_id: str,
        scheduled_for_iso: str,
    ) -> bool:
        text = (
            "Your account erasure has entered the 7-day cooling-off period.\n"
            "\n"
            f"Request ID: {request_id}\n"
            f"Scheduled deletion: {scheduled_for_iso}\n"
            "\n"
            "If you change your mind, sign in and cancel the request before\n"
            "the scheduled date. After that point the deletion is permanent\n"
            "and cannot be undone.\n"
        )
        return await self._send(
            to_email=to_email,
            subject="Account erasure: 7-day cooling-off period started",
            text=text,
            log_event="erasure_email_cooling_off_started",
            log_context={
                "to_email": to_email,
                "request_id": request_id,
                "scheduled_for": scheduled_for_iso,
                "template": "erasure_cooling_off_started",
            },
        )

    async def send_erasure_complete(self, *, to_email: str, request_id: str) -> bool:
        text = (
            "Your account and personal data have been permanently deleted.\n"
            "\n"
            f"Request ID (kept for audit purposes only): {request_id}\n"
            "\n"
            "This is the final email you will receive from us regarding this\n"
            "account. Thank you for using Kagura.\n"
        )
        return await self._send(
            to_email=to_email,
            subject="Account erasure complete",
            text=text,
            log_event="erasure_email_complete",
            log_context={
                "to_email": to_email,
                "request_id": request_id,
                "template": "erasure_complete",
            },
        )

    async def send_embedding_spend_alert(
        self,
        *,
        to_email: str,
        workspace_id: str,
        workspace_name: str,
        period: str,
        current_usd: float,
        cap_usd: float,
        threshold_pct: int,
    ) -> bool:
        # ``period`` is one of "daily" / "monthly"; the value comes from
        # ``EmbeddingSpendCapService`` (operator-controlled, not user input)
        # so a-priori we don't need to escape it for the plain-text body,
        # but we still capitalize it for display.
        period_label = period.capitalize()
        if threshold_pct >= 100:
            subject = f"{period_label} embedding spend cap reached — {workspace_name}"
            headline = (
                f"Your workspace has reached its {period} embedding spend cap.\n"
                "New BYOK embedding requests will be rejected until the period rolls.\n"
            )
        else:
            subject = f"{period_label} embedding spend at {threshold_pct}% — {workspace_name}"
            headline = (
                f"Your workspace has used {threshold_pct}% of its {period} embedding "
                f"spend cap.\n"
                "Calls will continue to succeed until 100% is reached.\n"
            )
        text = (
            f"{headline}"
            "\n"
            f"Workspace: {workspace_name}\n"
            f"Workspace ID: {workspace_id}\n"
            f"Period: {period}\n"
            f"Current spend: ${current_usd:.4f}\n"
            f"Cap: ${cap_usd:.4f}\n"
            "\n"
            "Adjust the cap in the workspace admin panel, or wait for the\n"
            "period to roll — daily resets at 00:00 UTC, monthly on the 1st.\n"
        )
        return await self._send(
            to_email=to_email,
            subject=subject,
            text=text,
            log_event="embedding_spend_alert_email",
            log_context={
                "to_email": to_email,
                "workspace_id": workspace_id,
                "period": period,
                "threshold_pct": threshold_pct,
                "template": "embedding_spend_alert",
            },
        )

    async def send_workspace_invitation(
        self,
        *,
        to_email: str,
        inviter_name: str,
        workspace_name: str,
        accept_url: str,
        expires_at_iso: str | None,
    ) -> bool:
        # ``accept_url`` embeds the single-use invitation token as a path
        # segment, so it goes in the body (delivered to the recipient inbox)
        # but is NEVER placed in ``log_context`` — same redaction discipline as
        # send_erasure_confirmation (Issue #654 / #478 Phase-3 precedent).
        expiry_line = (
            f"This invitation expires on {expires_at_iso}.\n"
            if expires_at_iso
            else "This invitation does not expire.\n"
        )
        text = (
            f'{inviter_name} has invited you to join the "{workspace_name}" '
            "workspace on Kagura Memory Cloud.\n"
            "\n"
            "Accept the invitation by opening the link below:\n"
            "\n"
            f"  {accept_url}\n"
            "\n"
            f"{expiry_line}"
            "\n"
            "If you were not expecting this invitation, you can ignore this "
            "email — no action is taken unless you open the link.\n"
        )
        return await self._send(
            to_email=to_email,
            subject=f"You're invited to the {workspace_name} workspace on Kagura",
            text=text,
            log_event="workspace_invitation_email",
            log_context={
                "to_email": to_email,
                "workspace_name": workspace_name,
                "expires_at": expires_at_iso,
                "template": "workspace_invitation",
            },
        )

    async def send_workspace_ownership_transferred(
        self,
        *,
        to_email: str,
        workspace_name: str,
    ) -> bool:
        text = (
            f'You are now the owner of the "{workspace_name}" workspace on '
            "Kagura Memory Cloud.\n"
            "\n"
            "Ownership was transferred to you by the previous owner. You now have "
            "full control of the workspace, including billing and member "
            "management.\n"
            "\n"
            "If you were not expecting this, contact the previous owner or your "
            "Kagura administrator.\n"
        )
        return await self._send(
            to_email=to_email,
            subject=f"You're now the owner of the {workspace_name} workspace on Kagura",
            text=text,
            log_event="workspace_ownership_transferred_email",
            log_context={
                "to_email": to_email,
                "workspace_name": workspace_name,
                "template": "workspace_ownership_transferred",
            },
        )

    async def send_workspace_ownership_force_transferred(
        self,
        *,
        to_email: str,
        workspace_name: str,
    ) -> bool:
        text = (
            f'Ownership of the "{workspace_name}" workspace on Kagura Memory Cloud '
            "was transferred away from your account by a Kagura administrator.\n"
            "\n"
            "Administrators can reassign workspace ownership (for example, when the "
            "owner is unavailable). You no longer have owner privileges on this "
            "workspace.\n"
            "\n"
            "If you believe this was a mistake, contact your Kagura administrator.\n"
        )
        return await self._send(
            to_email=to_email,
            subject=f"Ownership of the {workspace_name} workspace was reassigned",
            text=text,
            log_event="workspace_ownership_force_transferred_email",
            log_context={
                "to_email": to_email,
                "workspace_name": workspace_name,
                "template": "workspace_ownership_force_transferred",
            },
        )

    async def send_erasure_confirmation(
        self,
        *,
        to_email: str,
        request_id: str,
        confirm_token: str,
        confirm_url: str,
    ) -> bool:
        # confirm_url already embeds the token as a query parameter. Putting
        # the bare token in the body separately would just give the recipient
        # two copies of the same secret. We keep confirm_token in the
        # signature for forward compatibility with template engines that
        # render the token outside a URL (e.g. one-time codes), and discard
        # it here so it cannot accidentally leak into the body or logs.
        del confirm_token

        text = (
            "Your account erasure request needs confirmation.\n"
            "\n"
            "Click the link below within 1 hour to proceed. After 1 hour the\n"
            "link expires and you will need to start a new erasure request.\n"
            "\n"
            f"  {confirm_url}\n"
            "\n"
            f"Request ID: {request_id}\n"
            "\n"
            "If you did not initiate this request, ignore this email — the\n"
            "link will expire on its own and no further action will be taken.\n"
        )
        return await self._send(
            to_email=to_email,
            subject="Confirm your account erasure request",
            text=text,
            log_event="erasure_email_confirmation",
            log_context={
                "to_email": to_email,
                "request_id": request_id,
                "template": "erasure_confirmation",
            },
        )

    async def send_password_reset(
        self,
        *,
        to_email: str,
        reset_url: str,
        expires_in_minutes: int,
        service_name: str | None = None,
    ) -> bool:
        # reset_url embeds the single-use token: it goes in the body only,
        # never in log_context, and the recipient is logged as a digest.
        # ``service_name`` is a setting that was validated at start-up (one
        # line, at most 60 characters), here and in the two sign-up mails.
        subject = "Reset your Kagura password"
        text = (
            "We received a request to reset the password for your Kagura Memory\n"
            "Cloud account.\n"
            "\n"
            "Open the link below to choose a new password:\n"
            "\n"
            f"  {reset_url}\n"
            "\n"
            f"The link expires in {expires_in_minutes} minutes and works once.\n"
            "Resetting your password signs you out of every browser session,\n"
            "disconnects every app and MCP client connected to your account\n"
            "(they will ask you to sign in again) and removes your passkeys\n"
            "and your Google / GitHub sign-ins (add them again from your\n"
            "profile). API keys and other integration credentials keep working:\n"
            "if you think someone else had access, review them in Settings.\n"
            "\n"
            "If you did not ask for this, ignore this email — your password\n"
            "stays unchanged.\n"
        )
        if service_name is not None:
            # #3427: without the two hints at pages a host profile does not have.
            subject = f"Reset your {service_name} password"
            text = (
                f"We received a request to reset the password for your {service_name}\n"
                "account.\n"
                "\n"
                "Open the link below to choose a new password:\n"
                "\n"
                f"  {reset_url}\n"
                "\n"
                f"The link expires in {expires_in_minutes} minutes and works once.\n"
                "Resetting your password signs you out of every browser session,\n"
                "disconnects every app and MCP client connected to your account\n"
                "(they will ask you to sign in again) and removes your passkeys\n"
                "and your Google / GitHub sign-ins. API keys and other integration\n"
                "credentials keep working.\n"
                "\n"
                "If you did not ask for this, ignore this email — your password\n"
                "stays unchanged.\n"
            )
        return await self._send(
            to_email=to_email,
            subject=subject,
            text=text,
            log_event="password_reset_email",
            log_context={
                "recipient_hash": redact_recipient(to_email),
                "purpose": "reset_password",
                "template": "password_reset",
            },
        )

    async def send_password_setup(
        self,
        *,
        to_email: str,
        setup_url: str,
        expires_in_minutes: int,
    ) -> bool:
        text = (
            "You asked to add a password to your Kagura Memory Cloud account.\n"
            "\n"
            "Open the link below to choose it:\n"
            "\n"
            f"  {setup_url}\n"
            "\n"
            f"The link expires in {expires_in_minutes} minutes and works once.\n"
            "After that you can also sign in with this email address and the\n"
            "password. Setting your password signs you out of every other\n"
            "browser session and disconnects every app and MCP client connected\n"
            "to your account (they will ask you to sign in again). API keys and\n"
            "other integration credentials keep working: if you think someone\n"
            "else had access, review them in Settings.\n"
            "\n"
            "If you did not ask for this, ignore this email — nothing changes.\n"
        )
        return await self._send(
            to_email=to_email,
            subject="Set a password for your Kagura account",
            text=text,
            log_event="password_setup_email",
            log_context={
                "recipient_hash": redact_recipient(to_email),
                "purpose": "set_password",
                "template": "password_setup",
            },
        )

    async def send_signup_verification(
        self,
        *,
        to_email: str,
        verify_url: str,
        expires_in_minutes: int,
        locale: str | None,
        service_name: str | None = None,
    ) -> bool:
        # verify_url embeds the single-use token: body only, never log_context.
        if service_name is not None and locale == "ja":
            subject = f"{service_name} アカウントの登録を完了してください"
            text = (
                f"{service_name} へのアカウント登録を受け付けました。\n"
                "\n"
                "下のリンクを開いてパスワードを設定すると、アカウントが作成されます。\n"
                "\n"
                f"  {verify_url}\n"
                "\n"
                f"リンクの有効期限は {expires_in_minutes} 分で、1 回だけ使えます。\n"
                "\n"
                "心当たりがない場合は、このメールを無視してください。アカウントは作成されません。\n"
            )
        elif service_name is not None:
            subject = f"Finish creating your {service_name} account"
            text = (
                f"Someone asked to create a {service_name} account with this\n"
                "email address.\n"
                "\n"
                "Open the link below and choose a password to create the account:\n"
                "\n"
                f"  {verify_url}\n"
                "\n"
                f"The link expires in {expires_in_minutes} minutes and works once.\n"
                "\n"
                "If you did not ask for this, ignore this email — no account is\n"
                "created.\n"
            )
        elif locale == "ja":
            subject = "Kagura アカウントの登録を完了してください"
            text = (
                "Kagura Memory Cloud へのアカウント登録を受け付けました。\n"
                "\n"
                "下のリンクを開いてパスワードを設定すると、アカウントが作成されます。\n"
                "\n"
                f"  {verify_url}\n"
                "\n"
                f"リンクの有効期限は {expires_in_minutes} 分で、1 回だけ使えます。\n"
                "\n"
                "心当たりがない場合は、このメールを無視してください。アカウントは作成されません。\n"
            )
        else:
            subject = "Finish creating your Kagura account"
            text = (
                "Someone asked to create a Kagura Memory Cloud account with this\n"
                "email address.\n"
                "\n"
                "Open the link below and choose a password to create the account:\n"
                "\n"
                f"  {verify_url}\n"
                "\n"
                f"The link expires in {expires_in_minutes} minutes and works once.\n"
                "\n"
                "If you did not ask for this, ignore this email — no account is\n"
                "created.\n"
            )
        return await self._send(
            to_email=to_email,
            subject=subject,
            text=text,
            log_event="signup_verification_email",
            log_context={
                "recipient_hash": redact_recipient(to_email),
                "purpose": "email_signup",
                "locale": locale,
                "template": "signup_verification",
            },
        )

    async def send_signup_account_exists(
        self,
        *,
        to_email: str,
        sign_in_url: str,
        reset_url: str,
        locale: str | None,
        service_name: str | None = None,
    ) -> bool:
        # #3427: the mail of a host profile names no provider; it has none.
        if service_name is not None and locale == "ja":
            subject = f"{service_name} で使えるアカウントはすでにあります"
            text = (
                f"このメールアドレスで {service_name} のアカウント登録が\n"
                "申し込まれましたが、このアドレスのアカウントはすでにあります。\n"
                "\n"
                "このメールアドレスとパスワードでサインインしてください:\n"
                "\n"
                f"  {sign_in_url}\n"
                "\n"
                "パスワードを忘れた場合は、こちらから再設定できます:\n"
                "\n"
                f"  {reset_url}\n"
                "\n"
                "心当たりがない場合は、このメールを無視してください。何も変更されません。\n"
            )
        elif service_name is not None:
            subject = f"You already have an account for {service_name}"
            text = (
                f"Someone asked to create a {service_name} account with this\n"
                "email address, but the address already has an account.\n"
                "\n"
                "Sign in with this email address and your password:\n"
                "\n"
                f"  {sign_in_url}\n"
                "\n"
                "If you forgot your password, you can reset it here:\n"
                "\n"
                f"  {reset_url}\n"
                "\n"
                "If you did not ask for this, ignore this email — nothing changes.\n"
            )
        elif locale == "ja":
            subject = "このメールアドレスの Kagura アカウントはすでにあります"
            text = (
                "このメールアドレスで Kagura Memory Cloud のアカウント登録が\n"
                "申し込まれましたが、このアドレスのアカウントはすでにあります。\n"
                "\n"
                "これまでと同じ方法(Google、GitHub、またはメールアドレスとパスワード)で\n"
                "サインインしてください:\n"
                "\n"
                f"  {sign_in_url}\n"
                "\n"
                "パスワードを忘れた場合は、こちらから再設定できます:\n"
                "\n"
                f"  {reset_url}\n"
                "\n"
                "心当たりがない場合は、このメールを無視してください。何も変更されません。\n"
            )
        else:
            subject = "You already have a Kagura account"
            text = (
                "Someone asked to create a Kagura Memory Cloud account with this\n"
                "email address, but the address already has an account.\n"
                "\n"
                "Sign in the way you did before (Google, GitHub, or this email\n"
                "address and your password):\n"
                "\n"
                f"  {sign_in_url}\n"
                "\n"
                "If you forgot your password, you can reset it here:\n"
                "\n"
                f"  {reset_url}\n"
                "\n"
                "If you did not ask for this, ignore this email — nothing changes.\n"
            )
        return await self._send(
            to_email=to_email,
            subject=subject,
            text=text,
            log_event="signup_account_exists_email",
            log_context={
                "recipient_hash": redact_recipient(to_email),
                "purpose": "email_signup",
                "locale": locale,
                "template": "signup_account_exists",
            },
        )

    async def send_provider_link_confirmation(
        self,
        *,
        to_email: str,
        confirm_url: str,
        provider_label: str,
        provider_login: str,
        expires_in_minutes: int,
        locale: str | None,
    ) -> bool:
        # confirm_url embeds the single-use token: body only, never log_context.
        # The login is restricted to the provider's alphabet by the caller;
        # it is still flattened to one line here.
        login = _header_safe(provider_login)
        label = _header_safe(provider_label, 20)
        if locale == "ja":
            subject = f"{label} アカウントを Kagura アカウントに連携しますか?"
            text = (
                f"{label} アカウント「{login}」で Kagura Memory Cloud へのサインインが\n"
                "試みられました。このアカウントにはあなたのメールアドレスが登録されています。\n"
                "\n"
                f"この {label} アカウントをあなたの Kagura アカウントに連携してサインインするには、\n"
                f"サインインを始めたのと同じブラウザで、{expires_in_minutes} 分以内に次のリンクを開いてください:\n"
                "\n"
                f"  {confirm_url}\n"
                "\n"
                "心当たりがない場合は、何も連携されていないので、何もする必要はありません。\n"
                "リンクを開いて「心当たりがない」を選ぶと、今後このような連携の案内は届きません。\n"
                "\n"
                "このリンクは誰にも転送しないでください。サインインを始めたブラウザでこのリンクを\n"
                "開いた人は、あなたのアカウントに入れるようになります。\n"
            )
        else:
            subject = f"Connect your {label} account to Kagura?"
            text = (
                f"Someone tried to sign in to Kagura Memory Cloud with the {label} account\n"
                f'"{login}", which uses this email address.\n'
                "\n"
                f"To connect this {label} account to your Kagura account and sign in, open\n"
                f"this link in the same browser that started the sign-in, within\n"
                f"{expires_in_minutes} minutes:\n"
                "\n"
                f"  {confirm_url}\n"
                "\n"
                "If this wasn't you, nothing was connected and you do not need to do\n"
                'anything. If you open the link and choose "This wasn\'t me", no such\n'
                "offer is sent again.\n"
                "\n"
                "Never send this link to anyone: whoever opens it in the browser that\n"
                "started the sign-in gets into your account.\n"
            )
        return await self._send(
            to_email=to_email,
            subject=_header_safe(subject, 200),
            text=text,
            log_event="provider_link_confirmation_email",
            log_context={
                "recipient_hash": redact_recipient(to_email),
                "purpose": "provider_link_confirm",
                "locale": locale,
                "template": "provider_link_confirmation",
            },
        )

    async def send_security_notification(
        self,
        *,
        to_email: str,
        event: str,
        occurrences: list[SecurityOccurrence],
        digest: bool,
        window_minutes: int,
        profile_page_url: str,
        total: int | None = None,
        service_name: str | None = None,
    ) -> bool:
        # The body lists IPs and user agents: it goes to the recipient only,
        # never into log_context; the recipient is logged as a digest.
        from services.security_notification_service import render_security_notification

        subject, text = render_security_notification(
            event,
            occurrences,
            digest=digest,
            window_minutes=window_minutes,
            profile_page_url=profile_page_url,
            total=total,
            service_name=service_name,
        )
        return await self._send(
            to_email=to_email,
            subject=subject,
            text=text,
            log_event="security_notification_email",
            log_context={
                "recipient_hash": redact_recipient(to_email),
                "security_event": event,
                "digest": digest,
                "template": "security_notification",
            },
            # After a read timeout the notice may already be out; the caller
            # treats TimeoutError as "may have been sent" and never resends.
            raise_if_uncertain=True,
        )

    async def send_capacity_lock_notice(
        self,
        *,
        to_email: str,
        workspace_name: str,
        period_end: datetime,
        over_memories: int,
        over_bytes: int,
        cleanup_url: str,
        contexts_url: str,
    ) -> bool:
        from utils.exceptions import capacity_overage_text

        if period_end.tzinfo is not None:
            period_end = period_end.astimezone(UTC)
        end_day = period_end.strftime("%Y-%m-%d")
        overage = capacity_overage_text(over_memories, over_bytes)
        # The name is user-chosen: no CR/LF into a header, and a bounded length.
        workspace_name = _header_safe(workspace_name)
        subject = (
            f"Action needed before {end_day}: {workspace_name} is over the Free plan's capacity"
        )
        text = (
            f'Your workspace "{workspace_name}" goes back to the Free plan on {end_day} (UTC).\n'
            f"It currently holds more than the Free plan allows: {overage} over.\n"
            "\n"
            "If it is still over the limit on that date, the workspace will be locked:\n"
            "- Paused: search and recall, saving new memories, edits, file uploads and\n"
            "  creating contexts.\n"
            "- Still available: listing memories, deleting memories, contexts and files,\n"
            "  and exporting your data.\n"
            "\n"
            "To keep using it without interruption, before that date either:\n"
            f"- remove {overage} (delete by filter on a context's Memories tab):\n"
            f"  {contexts_url}\n"
            "- or keep your subscription:\n"
            f"  {cleanup_url}\n"
            "\n"
            "You can export any context as JSON from its page before deleting it.\n"
            "Nothing is deleted automatically.\n"
        )
        return await self._send(
            to_email=to_email,
            subject=subject,
            text=text,
            log_event="capacity_lock_notice_email",
            log_context={
                "recipient_hash": redact_recipient(to_email),
                "over_memories": over_memories,
                "over_bytes": over_bytes,
                "template": "capacity_lock_notice",
            },
            # At most once: a timeout after the provider may have accepted the
            # email raises, and the caller keeps its idempotency claim.
            raise_if_uncertain=True,
        )

    async def send_capacity_purge_notice(
        self,
        *,
        to_email: str,
        workspace_name: str,
        locale: str,
        purge_at: datetime,
        days_left: int,
        over_memories: int,
        over_bytes: int,
        cleanup_url: str,
        contexts_url: str,
    ) -> bool:
        from utils.exceptions import capacity_overage_text, capacity_overage_text_ja

        if purge_at.tzinfo is not None:
            purge_at = purge_at.astimezone(UTC)
        day = purge_at.strftime("%Y-%m-%d")
        # The name is user-chosen: no CR/LF into a header, and a bounded length.
        workspace_name = _header_safe(workspace_name)
        if locale == "ja":
            overage = capacity_overage_text_ja(over_memories, over_bytes)
            subject = f"【残り {days_left} 日】{workspace_name} のデータは {day} に削除されます"
            text = (
                f"ワークスペース「{workspace_name}」は Free プランの上限を {overage} 超えています。\n"
                f"{day}(UTC)まで超過したままの場合、このワークスペースのメモリー・コンテキスト・\n"
                "ファイルはすべて削除されます。アカウントは残り、空の状態で Free プランを\n"
                "引き続き使えます。\n"
                "\n"
                "削除を避けるには、その日までに次のどちらかを行ってください。\n"
                f"- {overage} を減らす(各コンテキストの「メモリー」タブからフィルタ削除):\n"
                f"  {contexts_url}\n"
                "- または再契約する:\n"
                f"  {cleanup_url}\n"
                "\n"
                "必要なデータは、削除の前に各コンテキストのページから JSON でエクスポートできます。\n"
            )
        else:
            overage = capacity_overage_text(over_memories, over_bytes)
            days = f"{days_left} day" if days_left == 1 else f"{days_left} days"
            subject = f"{days} left: data in {workspace_name} will be deleted on {day}"
            text = (
                f'Your workspace "{workspace_name}" is over the Free plan\'s capacity by {overage}.\n'
                f"If it is still over on {day} (UTC), all memories, contexts and files in\n"
                "this workspace will be deleted. Your account stays, and you can keep using\n"
                "the Free plan with an empty workspace.\n"
                "\n"
                "To avoid the deletion, before that date either:\n"
                f"- remove {overage} (delete by filter on a context's Memories tab):\n"
                f"  {contexts_url}\n"
                "- or re-subscribe:\n"
                f"  {cleanup_url}\n"
                "\n"
                "You can export any context as JSON from its page before then.\n"
            )
        return await self._send(
            to_email=to_email,
            subject=subject,
            text=text,
            log_event="capacity_purge_notice_email",
            log_context={
                "recipient_hash": redact_recipient(to_email),
                "days_left": days_left,
                "over_memories": over_memories,
                "over_bytes": over_bytes,
                "locale": locale,
                "template": "capacity_purge_notice",
            },
            # At most once: the caller keeps its claim on an uncertain send.
            raise_if_uncertain=True,
        )

    async def send_capacity_purge_complete(
        self,
        *,
        to_email: str,
        workspace_name: str,
        locale: str,
        purged_at: datetime,
        contexts_deleted: int,
        memories_deleted: int,
        files_deleted: int,
        cleanup_url: str,
    ) -> bool:
        if purged_at.tzinfo is not None:
            purged_at = purged_at.astimezone(UTC)
        day = purged_at.strftime("%Y-%m-%d")
        workspace_name = _header_safe(workspace_name)
        if locale == "ja":
            subject = f"{workspace_name} のデータを削除しました"
            text = (
                f"ワークスペース「{workspace_name}」は Free プランの上限を 30 日間超えていたため、\n"
                f"{day}(UTC)にデータを削除しました。\n"
                f"削除したもの: コンテキスト {contexts_deleted} 件、メモリー {memories_deleted} 件、"
                f"ファイル {files_deleted} 件\n"
                "\n"
                "アカウントはそのまま残っています。空の状態で Free プランを引き続き使えます。\n"
                f"プランの確認と再契約: {cleanup_url}\n"
            )
        else:
            subject = f"Data in {workspace_name} has been deleted"
            text = (
                f'Your workspace "{workspace_name}" stayed over the Free plan\'s capacity for\n'
                f"30 days, so its data was deleted on {day} (UTC).\n"
                f"Deleted: {contexts_deleted} contexts, {memories_deleted} memories, "
                f"{files_deleted} files\n"
                "\n"
                "Your account is unchanged. You can keep using the Free plan with an empty\n"
                "workspace.\n"
                f"Plan and re-subscribe: {cleanup_url}\n"
            )
        return await self._send(
            to_email=to_email,
            subject=subject,
            text=text,
            log_event="capacity_purge_complete_email",
            log_context={
                "recipient_hash": redact_recipient(to_email),
                "contexts_deleted": contexts_deleted,
                "memories_deleted": memories_deleted,
                "files_deleted": files_deleted,
                "locale": locale,
                "template": "capacity_purge_complete",
            },
            raise_if_uncertain=True,
        )

    async def send_referral_bonus_removed(
        self,
        *,
        to_email: str,
        locale: str,
        workspace_name: str | None,
        memory_limit: int | None,
        capacity_locked: bool,
        plan_url: str,
    ) -> bool:
        in_workspace = workspace_name is not None and memory_limit is not None
        # The name is user-chosen: no CR/LF into a header, and a bounded length.
        name = _header_safe(workspace_name or "")
        if locale == "ja":
            follows = (
                "このワークスペースは Free プランの上限を超えています。上限内に収まるまで、検索と保存は\n"
                "できません。一覧、削除、エクスポートは引き続き使えます。\n"
                if capacity_locked
                else "記憶の件数がこの上限に達している間は、新しい記憶を保存できません。\n"
            )
            subject = (
                f"{name} の紹介特典がなくなりました" if in_workspace else "紹介特典がなくなりました"
            )
            text = (
                (
                    f"ワークスペース「{name}」に付いていた紹介特典が取り消されました。\n"
                    f"このワークスペースの記憶の上限は、現在 {memory_limit:,} 件です。\n"
                    "\n"
                    f"{follows}"
                )
                if in_workspace
                else "アカウントの紹介特典が取り消されました。\n"
            ) + f"\n現在のプランと使用量: {plan_url}\n"
        else:
            follows = (
                "The workspace is over the Free plan's capacity: search and saving are paused\n"
                "until it is back within its limits. Listing, deleting and export still work.\n"
                if capacity_locked
                else "While the workspace holds that many memories or more, new ones cannot be\n"
                "saved.\n"
            )
            subject = (
                f"A referral bonus was removed from {name}"
                if in_workspace
                else "A referral bonus was removed"
            )
            text = (
                (
                    f'A referral bonus was removed from your workspace "{name}".\n'
                    f"The memory limit of this workspace is now {memory_limit:,}.\n"
                    "\n"
                    f"{follows}"
                )
                if in_workspace
                else "A referral bonus on your account was removed.\n"
            ) + f"\nYour plan and usage: {plan_url}\n"
        return await self._send(
            to_email=to_email,
            subject=subject,
            text=text,
            log_event="referral_bonus_removed_email",
            log_context={
                "recipient_hash": redact_recipient(to_email),
                "memory_limit": memory_limit,
                "locale": locale,
                "template": "referral_bonus_removed",
            },
            raise_if_uncertain=True,
        )
