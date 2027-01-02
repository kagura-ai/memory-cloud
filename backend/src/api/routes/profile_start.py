"""An account confirms that it starts using an additional host profile (#3401).

The credential is the start ticket cookie that a password or Google sign-in set
when it answered ``profile_start_required`` (``services/profile_start.py``). Both
routes exist on an additional host profile only: on the default one they answer
as an unknown path does (router-level dependency). They are registered while
``HOST_PROFILES`` lists an entry.

- ``POST /auth/profile-start/preview``: the terms version a confirmation has to
  send back and when the ticket expires. Consumes nothing.
- ``POST /auth/profile-start/confirm``: uses the ticket once, writes the access
  rows (and the acceptance of the profile's terms) and signs this browser in.
  ``redirect_url`` is the target the sign-in was sent with, when the profile
  accepts it, and the root of the profile otherwise.
  400 ``AUTH-316`` without a usable ticket, 409 ``AUTH-317`` for another terms
  version (the ticket is kept), 503 when the profile was started but the
  session could not be opened (sign in again).

``PASSWORD_LOGIN_ENABLED=false``: 403 ``AUTH-312`` before anything is read, as
at the second step of a password sign-in; the ticket is kept. On a profile that
offers the Google sign-in the ticket is read first, and only one of a password
sign-in is refused this way.
"""

from __future__ import annotations

from collections.abc import Awaitable, Callable
from datetime import datetime

from fastapi import APIRouter, Depends, FastAPI, Request, Response
from pydantic import BaseModel, Field
from sqlalchemy.ext.asyncio import AsyncSession

from api.routes import auth as auth_module
from auth.host_profile import request_profile_id
from auth.profile_surfaces import google_sign_in_offered, require_additional_profile
from auth.session import SessionAmr, SessionManager
from auth.session_grant import decide_session_grant
from auth.sign_in_policy import require_password_login
from config.settings import Settings
from db.base import get_db
from db.redis import increment_counter
from models.api_base import TZAwareBaseModel
from services import sign_in_records
from services.known_device_service import note_browser_sign_in
from services.profile_start import (
    PROFILE_START_COOKIE,
    StartedAccount,
    StartTicket,
    clear_start_cookie,
    confirm_profile_start,
    read_start_ticket,
    take_start_ticket,
)
from services.provider_link_confirmation_service import account_stamp_unchanged
from services.terms_service import profile_terms_version
from utils.exceptions import (
    HostProfileAccessRefusedError,
    ProfileStartTermsError,
    ProfileStartTicketError,
    RateLimitError,
    RedisError,
    SignupSessionUnavailableError,
)
from utils.logger import get_logger

logger = get_logger(__name__)

# preview + confirm per client address (fixed window).
_WINDOW_SECONDS = 15 * 60
_ATTEMPTS_PER_IP = 20

_TRY_AGAIN = "Sign-in is temporarily unavailable. Please try again."
_STARTED_SIGN_IN_AGAIN = "Your account can be used here now. Sign in again."

router = APIRouter(
    prefix="/auth/profile-start",
    tags=["authentication"],
    dependencies=[Depends(require_additional_profile)],
)


class ProfileStartPreviewResponse(TZAwareBaseModel):
    """What a confirmation needs.

    ``terms_version`` is the version it has to send back; null when the host
    profile has no terms document of its own. ``expires_at`` is when the start
    ticket stops being usable.
    """

    terms_version: str | None
    expires_at: datetime


class ProfileStartConfirmBody(BaseModel):
    """The terms version the person accepted, as the preview named it."""

    accepted_terms: str | None = Field(None, max_length=64)


class ProfileStartConfirmResponse(BaseModel):
    """Where the browser goes next (the session cookie is set)."""

    redirect_url: str


async def _attempt(request: Request) -> None:
    """Count one attempt for the client address; 429 over the limit (fails open)."""
    ip = auth_module._login_client_ip(request)
    try:
        count = await increment_counter(f"profile_start_ip:{ip}", ttl=_WINDOW_SECONDS)
    except RedisError as exc:
        logger.warning("profile_start_rate_limit_unavailable", error_type=type(exc).__name__)
        return
    if count > _ATTEMPTS_PER_IP:
        raise RateLimitError("Too many attempts. Please try again later.")


async def _ticket(
    reader: Callable[[str | None], Awaitable[StartTicket | None]], value: str | None
) -> StartTicket | None:
    """``reader``'s answer; 503 when the ticket store cannot be reached."""
    try:
        return await reader(value)
    except Exception as exc:
        logger.error("profile_start_ticket_unavailable", error_type=type(exc).__name__)
        raise SignupSessionUnavailableError(_TRY_AGAIN) from exc


def _require_an_offered_sign_in(host_profile: str) -> None:
    """403 ``AUTH-312`` while the profile offers no sign-in a ticket could be from."""
    if not google_sign_in_offered(host_profile):
        require_password_login()


def _usable(ticket: StartTicket | None, host_profile: str) -> StartTicket:
    """``ticket`` when it is of this profile and its sign-in is still offered here.

    Raises:
        ProfileStartTicketError: no ticket, one of another profile, or one of a
            Google sign-in the profile does not offer any more.
        PasswordLoginDisabledError: one of a password sign-in, which is off.
    """
    if ticket is None or ticket.host_profile != host_profile:
        raise ProfileStartTicketError()
    if ticket.method != "google":
        require_password_login()
    elif not google_sign_in_offered(host_profile):
        raise ProfileStartTicketError()
    return ticket


def _ticket_value(request: Request) -> str | None:
    """The value of the ticket cookie; None when the request has none or several of the name.

    A browser holds one: it is set for this host and one path. Of several,
    which one this browser was given cannot be told.
    """
    names = [
        pair.partition("=")[0].strip()
        for header in request.headers.getlist("cookie")
        for pair in header.split(";")
    ]
    if names.count(PROFILE_START_COOKIE) != 1:
        return None
    return request.cookies.get(PROFILE_START_COOKIE)


def _session_manager() -> SessionManager:
    manager = auth_module._session_manager
    if manager is None:
        raise SignupSessionUnavailableError(_TRY_AGAIN)
    return manager


async def _write_started_session(
    started: StartedAccount, *, amr: SessionAmr, proven_at: datetime | None, host_profile: str
) -> str:
    """Write the session of a confirmed start: the one its sign-in would have written.

    ``amr`` and ``proven_at`` say how and when the identity was proven at the
    sign-in, not when the start was confirmed.
    """
    return _session_manager().create_session(
        {
            "sub": started.user_id,
            "user_id": started.user_id,
            "email": started.email,
            "name": started.name,
            "picture": None,
            "role": started.role,
        },
        proven_at=proven_at,
        amr=amr,
        host_profile=host_profile,
        grant=await decide_session_grant(started.user_id, host_profile=host_profile),
    )


@router.post("/preview", response_model=ProfileStartPreviewResponse)
async def preview_start(request: Request) -> ProfileStartPreviewResponse:
    """What confirming the start of this host profile will do. Consumes nothing."""
    host_profile = request_profile_id(request)
    _require_an_offered_sign_in(host_profile)
    await _attempt(request)
    ticket = _usable(await _ticket(read_start_ticket, _ticket_value(request)), host_profile)
    return ProfileStartPreviewResponse(
        terms_version=profile_terms_version(host_profile), expires_at=ticket.expires_at
    )


@router.post("/confirm", response_model=ProfileStartConfirmResponse)
async def confirm_start(
    body: ProfileStartConfirmBody, request: Request, db: AsyncSession = Depends(get_db)
) -> Response:
    """Start using this host profile and sign in. The start ticket is used once."""
    host_profile = request_profile_id(request)
    _require_an_offered_sign_in(host_profile)
    await _attempt(request)
    session_manager = _session_manager()
    value = _ticket_value(request)
    # A ticket of another profile, and one sent with an outdated terms
    # version, stay usable where and when they are right.
    ticket = _usable(await _ticket(read_start_ticket, value), host_profile)
    current = profile_terms_version(host_profile)
    if current is not None and body.accepted_terms != current:
        raise ProfileStartTermsError()
    # Taken once: a parallel request with the same ticket finds none. From
    # here on the ticket is spent, whatever happens.
    if await _ticket(take_start_ticket, value) is None:
        raise ProfileStartTicketError()
    try:
        started = await confirm_profile_start(
            db,
            ticket,
            host_profile=host_profile,
            accepted_terms=current,
            ip_address=auth_module._login_client_ip(request),
            user_agent=request.headers.get("user-agent"),
        )
    except HostProfileAccessRefusedError:
        await sign_in_records.record_failure(
            request, method=ticket.method, reason="profile_not_allowed", user_id=ticket.user_id
        )
        raise ProfileStartTicketError() from None

    # The rows are committed and stay. Open the session the way a password
    # sign-in does (#1809): write it, re-read the account (a security change
    # that committed after the start signed the account out before this session
    # existed), then sign the account out elsewhere on this profile under the
    # per-account sweep lock.
    unavailable = SignupSessionUnavailableError(_STARTED_SIGN_IN_AGAIN)
    session_id: str | None = None
    try:
        session_id = await _write_started_session(
            started,
            amr=ticket.amr,
            # A round trip to Google is no fresh proof, as at its callback.
            proven_at=None if ticket.method == "google" else ticket.identity_proven_at,
            host_profile=host_profile,
        )
        try:
            unchanged = await account_stamp_unchanged(db, started.user_id, ticket.account_stamp)
        finally:
            # Drop the share lock at once.
            await db.rollback()
        if not unchanged:
            session_manager.delete_session(session_id)
            logger.warning("profile_start_session_superseded", account_id=started.id)
            raise unavailable
        completed = await auth_module._complete_password_sign_in(
            started.user_id, started.email, session_id, host_profile=host_profile
        )
    except SignupSessionUnavailableError:
        raise
    except HostProfileAccessRefusedError:
        # The access was ended in between: only the session is refused.
        await sign_in_records.record_failure(
            request, method=ticket.method, reason="profile_not_allowed", user_id=started.user_id
        )
        raise unavailable from None
    except Exception as exc:
        # The grant or the re-read (database), the sweep lock, or Redis. The
        # new session cannot be kept.
        if session_id is not None:
            session_manager.delete_session(session_id)
        logger.error(
            "profile_start_session_failed", account_id=started.id, error_type=type(exc).__name__
        )
        raise unavailable from None
    if not completed:
        logger.warning("profile_start_session_swept", account_id=started.id)
        raise unavailable

    response = Response(
        content=ProfileStartConfirmResponse(
            redirect_url=auth_module._safe_redirect_url(ticket.return_to, host_profile=host_profile)
        ).model_dump_json(),
        media_type="application/json",
    )
    auth_module._set_session_cookie(response, session_id)
    clear_start_cookie(response)
    # The sign-in the ticket stood for happens here: notice and record it.
    await note_browser_sign_in(
        request,
        response,
        user_id=started.user_id,
        sign_in_method="Google" if ticket.method == "google" else "Password",
    )
    await sign_in_records.record_success(request, user_id=started.user_id, method=ticket.method)
    logger.info("profile_start_signed_in", account_id=started.id)
    return response


def register_profile_start_routes(app: FastAPI, settings: Settings) -> bool:
    """Include the two routes while ``HOST_PROFILES`` lists an entry; False and nothing added otherwise."""
    if not settings.host_profile_list:
        return False
    app.include_router(router, prefix="/api/v1")
    return True
