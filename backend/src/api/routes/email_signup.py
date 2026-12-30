"""Email + password sign-up endpoints (Issue #1734).

Public: the emailed link is the credential. ``ENABLE_EMAIL_SIGNUP=false``
404s every route (router-level dependency, before body validation).

- ``POST /auth/signup/email/request`` — always 202 with the same body. The
  route only counts its rate limits; the gate check, the account lookup, the
  pending request and the email happen after the response
  (``process_signup_request``), so neither the answer nor its timing tells
  whether an address has an account or may sign up. 429 per client address;
  the per-address limit is silent. When the limiter cannot count (Redis
  down) nothing is scheduled and the answer is still 202. On a host profile
  that does not offer sign-up: 403 ``AUTH-315`` before any limit, by the
  host's settings alone (#3391). There is no
  return path in the body: the browser that started the sign-up keeps it.
- ``POST /auth/signup/email/preview`` — the address and expiry of a live
  link; consumes nothing (mail scanners may open the page). A link is live
  only on the host profile it was requested on: on another one it is an
  unknown link (#3391).
- ``POST /auth/signup/email/complete`` — choose the password (and accept the
  terms) and create the account; answers ``{"redirect_url": ...}`` with a
  session cookie. 400 unknown / expired / used link or a link of another
  host profile (it stays usable there), 403 the sign-up controls refuse it
  now, 403 ``AUTH-315`` the host profile does not offer sign-up (the link
  stays usable), 409 the address has an account by now, 422 the
  password policy or the terms, 503 when the account was created but the
  session could not be opened (sign in with the password).
"""

from __future__ import annotations

import re
from datetime import datetime
from typing import Literal

from fastapi import APIRouter, BackgroundTasks, Depends, Request, Response
from pydantic import BaseModel, Field, field_validator
from sqlalchemy.ext.asyncio import AsyncSession

from api.routes import auth as auth_module
from auth.host_profile import request_profile_id
from auth.session_grant import require_profile_access
from auth.sign_in_policy import email_signup_enabled, session_verdict
from auth.turnstile import TurnstileTokenField, require_turnstile
from config.host_profiles import DEFAULT_PROFILE_ID
from config.settings import get_settings
from db.base import get_db
from db.redis import increment_counter
from models.api_base import TZAwareBaseModel
from services import sign_in_records
from services.announcement_consent_service import resolve_signup_consent
from services.beta_invite_service import BETA_INVITE_TOKEN_PATTERN
from services.email_service import redact_recipient
from services.email_signup_service import (
    EmailSignupService,
    SignupConsents,
    process_signup_request,
    validate_signup_address,
)
from services.known_device_service import note_browser_sign_in
from services.workspace_service import ensure_first_workspace
from utils.exceptions import (
    HostProfileAccessRefusedError,
    PasswordLinkInvalidError,
    RateLimitError,
    RedisError,
    SignupAccountExistsError,
    SignupNotAllowedError,
    SignupSessionUnavailableError,
    SurfaceSwitchedOffError,
    ValidationError,
)
from utils.hashing import sha256_hex
from utils.logger import get_logger

logger = get_logger(__name__)

# Rate limits (fixed windows, via ``increment_counter``).
_WINDOW_SECONDS = 15 * 60
_REQUESTS_PER_IP = 10
_REQUESTS_PER_EMAIL = 3
_LINK_ATTEMPTS_PER_IP = 20

_INVITE_RE = re.compile(BETA_INVITE_TOKEN_PATTERN)


def _require_enabled() -> None:
    """404 the whole surface when email sign-up is off for this deployment.

    Off when ``ENABLE_EMAIL_SIGNUP`` is false or password sign-in is switched
    off (``PASSWORD_LOGIN_ENABLED=false``, #3162): a sign-up creates a
    password account.

    Starlette's default ``"Not Found"`` detail, like ``beta_invites``: the
    route must be indistinguishable from one that does not exist.
    """
    if not email_signup_enabled():
        raise SurfaceSwitchedOffError()


router = APIRouter(
    prefix="/auth/signup/email",
    tags=["authentication"],
    dependencies=[Depends(_require_enabled)],
)


# ---------------------------------------------------------------------------
# Schemas
# ---------------------------------------------------------------------------


class EmailSignupRequestBody(BaseModel):
    """Body for POST /auth/signup/email/request.

    ``email`` is checked for its shape only (one ASCII mailbox), never for
    whether it exists. ``invite`` is a beta invite token; a malformed one is
    ignored, not an error.
    """

    email: str = Field(..., min_length=3, max_length=254)
    invite: str | None = Field(None, max_length=256)
    locale: str | None = Field(None, max_length=16)
    timezone: str | None = Field(None, max_length=64)
    # #3243: the Turnstile token of the form; read only while Turnstile is on
    # (any JSON value is taken; ``auth.turnstile.verify`` checks its shape).
    turnstile_token: TurnstileTokenField = None

    @field_validator("email")
    @classmethod
    def _valid_address(cls, value: str) -> str:
        return validate_signup_address(value)


class EmailSignupAcceptedResponse(BaseModel):
    """Identical for every sign-up request, whatever happened after it."""

    status: Literal["accepted"] = "accepted"
    message: str = "If this address can be used to sign up, we sent a link to it."


class EmailSignupTokenBody(BaseModel):
    """Body for POST /auth/signup/email/preview."""

    token: str = Field(..., min_length=1, max_length=256)


class EmailSignupPreviewResponse(TZAwareBaseModel):
    """The address a live link was sent to, and when it expires."""

    email: str
    expires_at: datetime


class EmailSignupCompleteBody(BaseModel):
    """Body for POST /auth/signup/email/complete.

    No ``max_length`` on ``new_password``: the policy answers an over-long
    password with its own message. ``return_to`` is the path the browser
    that started the sign-up kept; it is validated like the password
    sign-in's (same-origin only).
    """

    token: str = Field(..., min_length=1, max_length=256)
    new_password: str
    name: str | None = Field(None, max_length=255)
    accepted_terms: str | None = Field(None, max_length=64)
    return_to: str | None = Field(None, max_length=2048)
    # #2761: the announcement-email opt-in and the wording version the page
    # showed. Only here: the box is answered by whoever opened the link.
    announcement_emails: bool | None = None
    announcement_consent_version: str | None = Field(None, max_length=64)


class EmailSignupCompleteResponse(BaseModel):
    """Where the browser goes next (the session cookie is set)."""

    redirect_url: str


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


async def _count(key: str) -> int | None:
    """Count one request against ``key``; None when Redis cannot count."""
    try:
        return await increment_counter(key, ttl=_WINDOW_SECONDS)
    except RedisError as exc:
        logger.warning("email_signup_rate_limit_unavailable", error_type=type(exc).__name__)
        return None


def _display_name(name: str | None) -> str | None:
    """Collapse whitespace (newlines, tabs) in the chosen name; blank = none."""
    if name is None:
        return None
    collapsed = " ".join(name.split())
    return collapsed or None


# ---------------------------------------------------------------------------
# Routes
# ---------------------------------------------------------------------------


@router.post("/request", status_code=202, response_model=EmailSignupAcceptedResponse)
async def request_email_signup(
    body: EmailSignupRequestBody,
    request: Request,
    background_tasks: BackgroundTasks,
) -> EmailSignupAcceptedResponse:
    """Email a sign-up link if the address may sign up; always 202, same body.

    Sending fails closed: when the limiter cannot count, nothing is scheduled.

    With Turnstile on (#3243) the body needs a ``turnstile_token`` for the
    action ``email_signup``: 403 ``AUTH-314`` otherwise, after the per-client
    limit and before the per-address one, so the refusal depends on the token
    alone and never on the address.

    On a host profile that does not offer sign-up (#3391): 403 ``AUTH-315``
    before anything is counted, whatever the address. It writes no sign-in
    record: the request carries no credential and names no account.
    """
    # #3391: whether a new account may be created on the host profile of this
    # request. The settings alone decide it (no read), before anything is
    # counted: the answer depends on the host, never on the address.
    host_profile = request_profile_id(request)
    await require_profile_access(None, host_profile=host_profile)
    ip = auth_module._login_client_ip(request)
    per_ip = await _count(f"email_signup_ip:{ip}")
    if per_ip is None:
        return EmailSignupAcceptedResponse()
    if per_ip > _REQUESTS_PER_IP:
        raise RateLimitError(
            "Too many sign-up requests. Please try again later.", retry_after=_WINDOW_SECONDS
        )
    await require_turnstile(body.turnstile_token, "email_signup", ip)
    # A keyed digest, not the address: the key is logged when Redis fails.
    per_email = await _count(f"email_signup_email:{redact_recipient(body.email)}")
    if per_email is None or per_email > _REQUESTS_PER_EMAIL:
        logger.info("email_signup_request_throttled")
        return EmailSignupAcceptedResponse()

    invite_hash: str | None = None
    if body.invite and get_settings().enable_beta_invites and _INVITE_RE.fullmatch(body.invite):
        invite_hash = sha256_hex(body.invite)
    if host_profile == DEFAULT_PROFILE_ID:
        background_tasks.add_task(
            process_signup_request,
            email=body.email,
            beta_invite_token_hash=invite_hash,
            locale=body.locale,
            timezone=body.timezone,
        )
    else:
        # An additional profile: the pending request records it, and the
        # mail's links are built on the profile's base URL.
        background_tasks.add_task(
            process_signup_request,
            email=body.email,
            beta_invite_token_hash=invite_hash,
            locale=body.locale,
            timezone=body.timezone,
            host_profile=host_profile,
        )
    return EmailSignupAcceptedResponse()


async def _link_attempt(request: Request) -> None:
    ip = auth_module._login_client_ip(request)
    count = await _count(f"email_signup_link_ip:{ip}")
    if count is not None and count > _LINK_ATTEMPTS_PER_IP:
        raise RateLimitError("Too many attempts. Please try again later.")


@router.post("/preview", response_model=EmailSignupPreviewResponse)
async def preview_email_signup(
    body: EmailSignupTokenBody,
    request: Request,
    db: AsyncSession = Depends(get_db),
) -> EmailSignupPreviewResponse:
    """The address and expiry of a live sign-up link. 400 when it is not live.

    A link requested on another host profile is not live here (#3391).
    """
    await _link_attempt(request)
    email, expires_at = await EmailSignupService(db).preview(
        body.token, host_profile=request_profile_id(request)
    )
    return EmailSignupPreviewResponse(email=email, expires_at=expires_at)


@router.post("/complete", response_model=EmailSignupCompleteResponse)
async def complete_email_signup(
    body: EmailSignupCompleteBody,
    request: Request,
    db: AsyncSession = Depends(get_db),
) -> Response:
    """Create the account from a sign-up link and sign this browser in.

    400 for a link of another host profile, and 403 ``AUTH-315`` when the host
    profile of the request does not offer sign-up (#3391); the link stays
    usable in both cases.
    """
    await _link_attempt(request)
    ip = auth_module._login_client_ip(request)
    host_profile = request_profile_id(request)
    try:
        created = await EmailSignupService(db).complete(
            raw_token=body.token,
            new_password=body.new_password,
            name=_display_name(body.name),
            consents=SignupConsents(
                terms_version=body.accepted_terms,
                announcement=resolve_signup_consent(
                    body.announcement_emails, body.announcement_consent_version
                ),
            ),
            ip_address=ip,
            user_agent=request.headers.get("user-agent"),
            host_profile=host_profile,
        )
    except (
        HostProfileAccessRefusedError,
        PasswordLinkInvalidError,
        SignupNotAllowedError,
        SignupAccountExistsError,
        ValidationError,
    ) as exc:
        # #3164: one anonymous row per reason and window; the link names no account.
        await sign_in_records.record_failure(
            request, method="email_signup", reason=_signup_failure_reason(exc)
        )
        raise
    # The account is committed. A personal workspace unless invitations wait
    # (the OAuth callbacks' rule); never fails the sign-up. Only for an account
    # of the default profile (#3391).
    if host_profile == DEFAULT_PROFILE_ID:
        await ensure_first_workspace(db, created.user_id, created.email)
    try:
        session_id = await auth_module._create_password_session(
            user_id=created.user_id,
            email=created.email,
            name=created.name,
            role=created.role.value,
            amr="pwd",
            host_profile=host_profile,
        )
    except Exception as exc:
        logger.error(
            "email_signup_session_failed", user_id=created.user_id, error_type=type(exc).__name__
        )
        if isinstance(exc, HostProfileAccessRefusedError):
            # #3391: the late decision refused after the account was created.
            await sign_in_records.record_failure(
                request,
                method="email_signup",
                reason="profile_not_allowed",
                user_id=created.user_id,
            )
        raise SignupSessionUnavailableError() from None
    # #3400: the workspace of an additional host profile, once the session is
    # written. Never fails the sign-up; nothing on the default profile.
    await auth_module._prepare_profile_workspace(created.user_id, host_profile=host_profile)
    response = Response(
        content=EmailSignupCompleteResponse(
            redirect_url=auth_module._safe_redirect_url(body.return_to, host_profile=host_profile)
        ).model_dump_json(),
        media_type="application/json",
    )
    auth_module._set_session_cookie(response, session_id)
    # #1769: the first browser of a new account registers silently.
    await note_browser_sign_in(
        request, response, user_id=created.user_id, sign_in_method="Password"
    )
    await sign_in_records.record_success(
        request,
        user_id=created.user_id,
        method="email_signup",
        held=await _held_at_enrolment(db, created.user_id, created.role.value),
    )
    return response


async def _held_at_enrolment(db: AsyncSession, user_id: str, role: str) -> bool:
    """Whether the sign-up's password session is held at the MFA set-up page (#3164).

    The verdict the gate gives this session on its next request: a new
    account has a password and no second factor, so it is held whenever
    ``REQUIRE_MFA_FOR_PASSWORD`` covers it. No statement while the mode is
    off; otherwise one read in a SAVEPOINT on the request's session. A failed
    read is not ``held`` (the row's flag only describes the sign-in).
    """
    verdict = await session_verdict({"user_id": user_id, "role": role, "amr": "pwd"}, db)
    return verdict.verdict == "enrol"


def _signup_failure_reason(exc: Exception) -> sign_in_records.FailureReason:
    """The ``sign_in_failed`` reason of a refused sign-up completion (#3164).

    ``profile_not_allowed``: the host profile of the request does not offer
    sign-up (#3391).
    """
    if isinstance(exc, HostProfileAccessRefusedError):
        return "profile_not_allowed"
    if isinstance(exc, PasswordLinkInvalidError):
        return "invalid_link"
    if isinstance(exc, SignupNotAllowedError):
        return "signup_refused"
    if isinstance(exc, SignupAccountExistsError):
        return "email_in_use"
    return "invalid_request"
