"""OAuth2 Web Login endpoints for Kagura Memory Cloud.

Issue #650 - Google OAuth2 Web Login & API Key Management
Issue #115 - Cookie name changed from 'session_id' to 'kagura_session'
Issue #315 - GitHub OAuth2 Authentication

Provides web-based OAuth2 authentication flow:
1. GET /auth/google/login - Redirect to Google OAuth2
2. GET /auth/google/callback - Handle Google callback
3. GET /auth/github/login - Redirect to GitHub OAuth2
4. GET /auth/github/callback - Handle GitHub callback
5. POST /auth/logout?scope=current|all - Sign out one account, or the session

Security features:
- CSRF protection via state parameter
- HttpOnly, Secure, SameSite cookies (kagura_session)
- Session stored in Redis
- First user auto-assigned ADMIN role
"""

import asyncio
import contextvars
import functools
import hashlib
import json
import os
import re
import secrets
import time
from collections.abc import Awaitable, Callable, Mapping
from concurrent.futures import ThreadPoolExecutor
from contextlib import asynccontextmanager
from datetime import datetime, timedelta
from typing import Any, Literal, NamedTuple, NoReturn, TypeVar

import httpx
from fastapi import APIRouter, BackgroundTasks, Depends, HTTPException, Query, Request, Response
from fastapi.responses import RedirectResponse
from pydantic import BaseModel, Field
from redis.exceptions import RedisError
from sqlalchemy import exists, or_, select
from sqlalchemy.exc import IntegrityError, SQLAlchemyError
from sqlalchemy.ext.asyncio import AsyncSession

# #1442: spelled as an explicit submodule import rather than
# ``from auth import oauth_endpoints``. This file is itself named ``auth.py``,
# so within ``api/routes/`` the bare form is ambiguous between the top-level
# ``auth`` package and this sibling module — pyright resolves it to the sibling
# and reports every ``oauth_endpoints.*`` call as an unknown attribute. Runtime
# always resolved it correctly (absolute import); this makes the intent explicit
# for readers and analyzers alike.
import auth.oauth_browser as oauth_browser
import auth.oauth_endpoints as oauth_endpoints
import auth.profile_surfaces as profile_surfaces
from auth.admission import SignupAdmission
from auth.dependencies import SessionUser
from auth.flow_profile import (
    MFA_PENDING_PROFILE_KEY,
    OAUTH_STATE_PROFILE_KEY,
    flow_profile_matches,
    remember_flow_profile,
)
from auth.host_profile import profile_entry, request_profile_id
from auth.oauth2 import OAuth2Manager
from auth.password import hash_password, verify_password
from auth.profile_account_id import answered_account_id
from auth.profile_google import google_callback_url, profile_google_client
from auth.provider_link import provider_link_established
from auth.recovery_codes import RecoveryClaim, claim_login_code, is_recovery_code, settle_login_code
from auth.roles import get_role_manager
from auth.session import (
    SESSION_COOKIE_NAME,
    SessionAmr,
    SessionManager,
    SweepLeaseLostError,
    browser_cookie_attrs,
    set_session_manager,
)
from auth.session_grant import (
    decide_session_grant,
    profile_access,
    profile_access_in_force,
    require_profile_access,
)
from auth.sign_in_policy import (
    RequestCheck,
    SecondStepMethod,
    SignInPlan,
    configured_sign_in_providers,
    enforcement_mode,
    enrolment_route_allows,
    load_account_state,
    password_login_enabled,
    policy_unavailable_error,
    require_password_login,
    session_verdict,
    sign_in_plan,
    verdict_needed,
)
from auth.totp import verify_totp
from auth.turnstile import TurnstileTokenField, require_turnstile, turnstile_site_key
from config.constants import IDENTITY_LINK_SIGN_IN_WINDOW
from config.host_profile_google import ProfileGoogleClient
from config.host_profiles import DEFAULT_PROFILE_ID
from config.settings import TERMS_VERSION_RE
from db.base import get_db
from models.auth import AuditLog, User, UserOAuthProvider
from services import sign_in_records
from services.account_linking_service import AccountLinkingService
from services.announcement_consent_service import (
    SignupAnnouncementConsent,
    announcement_prompt_version,
    resolve_signup_consent,
)
from services.beta_invite_service import BETA_INVITE_TOKEN_PATTERN
from services.identity_link_service import linked_user_ids
from services.known_device_service import note_browser_sign_in
from services.mcp_notice_service import mcp_notice_prompt_version
from services.password_account_service import (
    credential_fingerprint,
    find_password_user_by_email,
    password_unchanged,
)
from services.profile_start import (
    ProofMethod,
    clear_start_cookie,
    issue_start_ticket,
    set_start_cookie,
)
from services.provider_link_confirmation_service import spawn_link_offer
from services.security_notification_service import (
    PROVIDER_SIGN_IN_LABELS,
    SecurityEvent,
    schedule_security_notification,
    spawn_security_notification,
)
from services.signup_gate_service import check_signup_access
from services.terms_service import TermsService, current_terms_version, profile_terms_version
from services.workspace_service import WorkspaceService
from services.workspace_slots import owner_selection_required
from utils.datetime import to_utc_iso, utcnow
from utils.encryption import get_encryptor
from utils.exceptions import (
    AuthenticationError,
    ConflictError,
    HostProfileAccessRefusedError,
    HostProfileAccessUnavailableError,
    InvalidCredentialsError,
    PasswordLoginDisabledError,
    ProviderLinkConfirmable,
    SignupSessionUnavailableError,
    SurfaceSwitchedOffError,
    UnlinkedProviderSignInError,
)
from utils.hashing import SHA256_HEX_PATTERN, sha256_hex
from utils.logger import get_logger
from utils.public_base_url import frontend_base_url
from utils.redis_lock import (
    acquire_lock_sync,
    execute_watched_sync,
    release_lock_sync,
    watch_token_sync,
)
from utils.user_prefs import is_valid_locale, is_valid_timezone
from utils.utf8 import is_utf8_encodable

# auth.py historically bound logger via stdlib ``logging.getLogger``
# while every other module in the project uses ``utils.logger.get_logger``
# (structlog). The mismatch meant ``logger.info("event", key=value)`` calls
# anywhere in this file would TypeError at runtime — only the f-string
# style worked. Switching to ``get_logger`` aligns this module with the
# rest of the codebase so the structlog kwargs convention works uniformly
# (Copilot review on PR #522).
logger = get_logger(__name__)

router = APIRouter(prefix="/auth", tags=["authentication"])

# Google OAuth2 subrouter (provider-specific endpoints)
google_router = APIRouter(prefix="/google", tags=["authentication", "google-oauth2"])

# Global instances (initialized on server startup)
_oauth2_manager: OAuth2Manager | None = None
# For the additional host profiles, built only when the default host has none.
_profile_oauth2_manager: OAuth2Manager | None = None
_session_manager: SessionManager | None = None

# #2501: the Google callback's blocking OAuth2Manager calls (code exchange,
# userinfo, ID-token verification: HTTP to Google via ``requests``) run here.
# On the event loop they would stall every request on the worker. They stay off
# asyncio's default pool too: that pool is the head-room the OAuth token
# endpoint draws on (#1885, see ``_OAUTH_SYNC_EXECUTOR`` in oauth.py), and a
# burst of sign-ins while Google is slow must queue here instead of eating it.
_T = TypeVar("_T")

_GOOGLE_OAUTH_EXECUTOR = ThreadPoolExecutor(max_workers=8, thread_name_prefix="google-oauth")


async def _run_google_sync(fn: Callable[..., _T], *args: Any) -> _T:
    """Run a blocking Google call in ``_GOOGLE_OAUTH_EXECUTOR``.

    Contextvars (structlog correlation fields) are copied like
    ``asyncio.to_thread``, and the callable's exception is re-raised here.
    """
    call: Callable[[], _T] = functools.partial(fn, *args)
    loop = asyncio.get_running_loop()
    return await loop.run_in_executor(_GOOGLE_OAUTH_EXECUTOR, contextvars.copy_context().run, call)


def initialize_auth_routes(
    oauth2_manager: OAuth2Manager | None,
    session_manager: SessionManager,
    *,
    profile_oauth2_manager: OAuth2Manager | None = None,
):
    """Initialize auth routes with managers.

    Args:
        oauth2_manager: OAuth2 manager instance; None while the default host
            has no Google client.
        session_manager: Session manager instance
        profile_oauth2_manager: The manager of the additional host profiles
            when ``oauth2_manager`` is None and one of them has a Google client.
    """
    global _oauth2_manager, _profile_oauth2_manager, _session_manager
    _oauth2_manager = oauth2_manager
    _profile_oauth2_manager = profile_oauth2_manager
    _session_manager = session_manager
    # Code outside the routes reads it through auth.session (#1809).
    set_session_manager(session_manager)


def _google_manager(host_profile: str) -> OAuth2Manager | None:
    """The manager of a Google sign-in on the profile; None when none was built.

    The default host never uses the one that was built for the additional profiles.
    """
    if host_profile == DEFAULT_PROFILE_ID:
        return _oauth2_manager
    return _oauth2_manager or _profile_oauth2_manager


# Models
class LoginResponse(BaseModel):
    """OAuth2 login response."""

    authorization_url: str
    state: str


class CallbackResponse(BaseModel):
    """OAuth2 callback response."""

    success: bool
    user_id: str
    email: str
    role: str
    message: str


# ============================================================================
# Registration Gate (Issue #349)
# ============================================================================


async def _check_registration_allowed(
    email: str,
    db: AsyncSession | None = None,
    *,
    user_id: str | None = None,
    admit_by_invitation: Callable[[], Awaitable[bool]] | None = None,
) -> RedirectResponse | SignupAdmission | None:
    """Check if a new user is allowed to register.

    Returns None for an existing account, the admission (#2803) when a new
    account is allowed, a RedirectResponse when blocked. Rules:
    - Existing users: always allowed (login, not registration) → None
    - First user (no users exist): always allowed (need initial admin)
      → ``first_user``
    - ALLOW_REGISTRATION=true: always allowed → ``open_registration``
    - A pending workspace invitation addressed to this email: allowed through
      ``admit_by_invitation``, which the signup gate passes only when the
      provider reports the address verified (#2785) → ``workspace_invitation``
    - Otherwise: blocked → redirect to login with error

    Args:
        email: Candidate signup email.
        db: Optional existing session. When provided, the check runs on the
            caller's session (avoids opening a second pool connection when
            dispatched from SignupGateService's fallback path).
        user_id: OAuth sub claim. When provided, an existing-user match on
            *either* email or user_id counts as "existing" so a returning
            user whose IdP email changed is still recognised as a login (not
            blocked as a new signup).
        admit_by_invitation: The signup gate's invitation admission
            (``SignupGateService._admit_by_workspace_invitation``, on the same
            session): True when a pending invitation is addressed to the
            address, with the admission recorded. None (the default) = no
            invitation admits.
    """
    from sqlalchemy import func, or_, select

    from config.settings import get_settings
    from models.auth import User

    settings = get_settings()

    async def _run(session: AsyncSession) -> RedirectResponse | SignupAdmission | None:
        # Existing users can always login. NOTE (#481): an email match here
        # also lets through cross-provider squatters (e.g. Google user
        # alice@x.com → GitHub login with same address). That case is caught
        # downstream by RoleManager.ensure_user, which raises ConflictError
        # → callback redirects to /login?error=email_in_use. Don't tighten
        # this gate to also reject cross-provider — multi-provider account
        # linking is intentionally deferred to a separate issue.
        #
        # user_id (OAuth sub) is included as an OR condition so a returning
        # user whose email changed at the IdP is recognised as existing and
        # never blocked — RoleManager.ensure_user handles the email sync.
        #
        # #1734: the address in any letter case (an email sign-up account
        # stores it normalized); ensure_user then links or refuses, never
        # creates. Several rows can match the OR, hence ``.first()``.
        from auth.roles import address_holder_clause

        if user_id is not None and user_id:
            cond = or_(address_holder_clause(email), User.user_id == user_id)
        else:
            cond = address_holder_clause(email)
        result = await session.execute(select(User.id).where(cond).limit(1))
        if result.first() is not None:
            return None

        # First user always allowed
        user_count_result = await session.execute(select(func.count()).select_from(User))
        if user_count_result.scalar() == 0:
            return "first_user"

        # Registration open
        if settings.allow_registration:
            return "open_registration"

        # Invited users bypass the gate: a pending invitation addressed to this
        # (verified) address, the same rule as with the signup gate on.
        if admit_by_invitation is not None and await admit_by_invitation():
            return "workspace_invitation"

        # Block. Log the HMAC of the email rather than the plaintext —
        # mirrors the audit-log pattern used elsewhere in the auth flow
        # (see RoleManager._sync_existing_user) so production logs don't
        # carry stranded PII.
        from utils.hashing import hmac_sha256_hex

        frontend_url = frontend_base_url(strip_trailing_slash=True)
        logger.warning(
            "registration_blocked",
            email_hmac=hmac_sha256_hex(email, settings.audit_hmac_key),
        )
        return RedirectResponse(
            f"{frontend_url}/login?error=registration_disabled",
            status_code=303,
        )

    if db is not None:
        return await _run(db)
    async for session in get_db():
        return await _run(session)
    return None


def _front_origin(host_profile: str) -> str:
    """The origin whose ``/login`` a provider sign-in of ``host_profile`` ends on.

    The ``base_url`` of an additional host profile, else ``FRONTEND_URL``.
    """
    entry = None if host_profile == DEFAULT_PROFILE_ID else profile_entry(host_profile)
    return entry.base_url if entry else frontend_base_url(strip_trailing_slash=True)


def _email_in_use_redirect(*, host_profile: str = DEFAULT_PROFILE_ID) -> RedirectResponse:
    """Redirect to the frontend login page on cross-provider email collision.

    Issue #481: when ``RoleManager.ensure_user`` raises ``ConflictError`` (the
    OAuth user's email is already bound to a different provider's account),
    surface a stable error code on the login page rather than a JSON 409 mid-
    redirect. Mirrors the shape of ``_check_registration_allowed``'s blocked
    branch so both Google and GitHub callbacks end on the same UX surface.

    Issue #517: the collision now also means "this email already has an
    account — you probably want to *link* this provider, not log in fresh".
    ``&link_hint=true`` lets the login page nudge the user toward signing in
    with their original provider and then linking from the profile page. The
    URL is built from the fixed origin of the host profile (``FRONTEND_URL`` on
    the default one) and passed through ``_safe_redirect_url`` (CWE-601
    defense-in-depth, edge case 5).
    """
    frontend_url = _front_origin(host_profile)
    return RedirectResponse(
        _safe_redirect_url(
            f"{frontend_url}/login?error=email_in_use&link_hint=true", host_profile=host_profile
        ),
        status_code=303,
    )


# --- Browser binding of a sign-in (#2786, #2791) -----------------------------
#
# ``google_login`` / ``github_login`` are the only writers: they give the
# browser a nonce cookie (``auth.oauth_browser``) and store its digest under
# ``oauth2_flow:{state}``. The callbacks take the binding with the other
# state-bound carriers, after the state check, on every path. A Google or
# GitHub sign-in finishes only in the browser that started it (#2791): a
# callback without the binding is refused before the provider is asked
# anything (``_starting_browser_check``), and no session is ever opened
# without it. A provider link confirmed by email is offered only for a sign-in
# that has one, and completes only in the browser that presents the nonce.


def _bind_oauth_flow(request: Request, state: str) -> str | None:
    """Bind this sign-in's ``state`` to the browser; returns the nonce to set.

    Reuses the nonce the request carries only while its server-side marker
    exists, and mints a new one otherwise. Refreshes the marker every time.
    None without a session manager (nothing can be bound).
    """
    if not _session_manager:
        return None
    redis = _session_manager._redis
    nonce = oauth_browser.presented_nonce(request.cookies)
    if nonce is not None and not redis.get(
        oauth_browser.marker_key(oauth_browser.nonce_digest(nonce))
    ):
        nonce = None
    if nonce is None:
        nonce = secrets.token_urlsafe(32)
    digest = oauth_browser.nonce_digest(nonce)
    redis.setex(oauth_browser.marker_key(digest), oauth_browser.OAUTH_BROWSER_TTL_SECONDS, "1")
    redis.setex(
        oauth_browser.OAUTH_FLOW_KEY.format(state=state),
        oauth_browser.OAUTH_FLOW_TTL_SECONDS,
        digest,
    )
    return nonce


def _set_oauth_browser_cookie(response: Response, nonce: str | None) -> None:
    """Set (or refresh) the browser nonce cookie; no-op without a nonce."""
    if nonce is None:
        return
    response.set_cookie(
        key=oauth_browser.cookie_name(),
        value=nonce,
        max_age=oauth_browser.OAUTH_BROWSER_TTL_SECONDS,
        **browser_cookie_attrs(),
    )


class OAuthFlowBinding(NamedTuple):
    """What a callback learned from ``oauth2_flow:{state}``.

    ``digest`` is the nonce digest when the request's cookie matches the
    binding (the browser that ran ``/login``), else None. ``record`` says
    whether the flow had a binding at all (for the refusal log only).
    """

    record: bool
    digest: str | None


def _take_oauth_flow(state: str, request: Request) -> OAuthFlowBinding:
    """Read-and-delete ``oauth2_flow:{state}`` and compare it with the cookie.

    Call only AFTER the CSRF state check has passed. Consumes the key on every
    path. ``digest`` is None when the flow has no binding or the request's
    cookie is missing or is another nonce.
    """
    if not _session_manager:
        return OAuthFlowBinding(record=False, digest=None)
    key = oauth_browser.OAUTH_FLOW_KEY.format(state=state)
    stored = _session_manager._redis.get(key)
    if stored is None:
        return OAuthFlowBinding(record=False, digest=None)
    _session_manager._redis.delete(key)
    if not isinstance(stored, str):
        return OAuthFlowBinding(record=True, digest=None)
    nonce = oauth_browser.presented_nonce(getattr(request, "cookies", None))
    if not oauth_browser.matches(nonce, stored):
        return OAuthFlowBinding(record=True, digest=None)
    return OAuthFlowBinding(record=True, digest=stored)


# Flows started from Profile write their own state without ``/login``, so they
# carry no browser binding: ``link`` is bound to the browser by its session
# (``_maybe_link_redirect``) and ``refresh`` never opens a session
# (``_maybe_refresh_redirect``). Every other flow must come back to the browser
# that ran ``/login``.
def _starting_browser_check(
    state: str, browser_hash: str | None
) -> Literal["bound", "link", "refresh"] | None:
    """How a callback may go on, given its browser binding (#2791).

    ``"bound"``: the browser that ran ``/login`` (``browser_hash`` set).
    ``"link"`` / ``"refresh"``: no binding, but the flow was started from
    Profile with that intent; it may go on only to its own branch, and the
    callback checks again (``browser_hash is None`` refuses) before any
    session is opened. None: refuse with ``_other_browser_refusal``.

    One Redis read at most. Callers guarantee a session manager.
    """
    if browser_hash is not None:
        return "bound"
    redis = _session_manager._redis if _session_manager else None
    intent = redis.get(f"oauth2_state_intent:{state}") if redis is not None else None
    if intent == "link":
        return "link"
    if intent == "refresh":
        return "refresh"
    return None


def _drop_state_bound_keys(state: str) -> None:
    """Delete every key still bound to a flow that ends here.

    The carriers the callbacks take after the state check (invite, terms,
    sign-up preferences, link proof, the browser binding) are already gone;
    this drops the rest so nothing lingers for the TTL.
    """
    if not _session_manager:
        return
    _session_manager._redis.delete(
        f"oauth2_return_to:{state}",
        _ADD_ACCOUNT_KEY.format(state=state),
        _LINK_PROOF_KEY.format(state=state),
        f"oauth2_state_intent:{state}",
        f"oauth2_state_user:{state}",
        f"oauth2_state_session:{state}",
        oauth_browser.OAUTH_FLOW_KEY.format(state=state),
    )


def _other_browser_refusal(
    provider: Literal["google", "github"],
    state: str,
    request: Request,
    *,
    flow_record: bool,
    host_profile: str = DEFAULT_PROFILE_ID,
) -> RedirectResponse:
    """End a sign-in that this browser did not start (#2791).

    Nothing is created and no cookie is set: every key bound to the state is
    dropped and the browser goes to ``/login?error=oauth_other_browser``,
    the same answer for both providers and every identity. No ``return_to``
    rides along (it was chosen by whoever started the flow). The log carries
    the state's HMAC and two booleans, never the nonce, the state or the code.
    """
    logger.warning(
        "oauth_callback_not_from_starting_browser",
        provider=provider,
        state_hash=_state_hash(state),
        cookie_present=oauth_browser.presented_nonce(getattr(request, "cookies", None)) is not None,
        flow_record=flow_record,
    )
    _drop_state_bound_keys(state)
    return _oauth_error_redirect(provider, "oauth_other_browser", host_profile=host_profile)


async def _offer_link_confirmation(
    *,
    request: Request,
    state: str,
    provider: Literal["google", "github"],
    user_info: Mapping[str, Any],
    exc: ProviderLinkConfirmable,
    browser_hash: str | None,
    link_proof: bool,
    host_profile: str,
) -> RedirectResponse:
    """Answer a sign-in that may be confirmed by email, exactly as ``email_in_use``.

    The response is the plain ``_email_in_use_redirect()`` in every case: no
    cookie, same status and location. The record and the mail are produced
    by a detached task after it (``spawn_link_offer``), so the request ends
    at the same moment whatever happens next. No offer is made when the
    sign-in was not started by this browser's ``/login`` (no binding: since
    #2791 only a Profile ``refresh`` flow gets this far), or when it carries
    an add-account intent or an identity-link proof: an intent that cannot be
    honoured is refused, never turned into another sign-in. Nor when the
    account may not use the host profile of the sign-in, or that cannot be
    read (#3389). Nor on an additional host profile: it serves no page and no
    route the mailed link could be completed on. Never raises.
    """
    in_use = _email_in_use_redirect(host_profile=host_profile)
    try:
        redis = _session_manager._redis if _session_manager else None
        return_to: str | None = None
        add_intent = None
        if redis is not None:
            add_key = _ADD_ACCOUNT_KEY.format(state=state)
            return_key = f"oauth2_return_to:{state}"
            add_intent = redis.get(add_key)
            return_to = redis.get(return_key)
            redis.delete(add_key, return_key)
        if browser_hash is None or add_intent or link_proof:
            logger.info(
                "provider_link_confirmation_not_offered",
                provider=provider,
                reason="no_browser_binding" if browser_hash is None else "flow_intent",
            )
            return in_use
        if host_profile != DEFAULT_PROFILE_ID:
            logger.info(
                "provider_link_confirmation_not_offered",
                provider=provider,
                reason="additional_profile",
            )
            return in_use
        safe_return_to = (
            return_to
            if isinstance(return_to, str) and _safe_redirect_url(return_to) == return_to
            else None
        )
        if await profile_access(exc.account_user_id, host_profile=host_profile) != "allow":
            logger.info(
                "provider_link_confirmation_not_offered", provider=provider, reason="host_profile"
            )
            return in_use
        spawn_link_offer(
            account_user_id=exc.account_user_id,
            account_stamp=exc.account_stamp,
            provider=provider,
            user_info=dict(user_info),
            browser_hash=browser_hash,
            return_to=safe_return_to,
            ip_address=_login_client_ip(request),
            user_agent=request.headers.get("user-agent"),
            host_profile=host_profile,
        )
    except Exception as e:
        logger.error("provider_link_confirmation_offer_failed", error_type=type(e).__name__)
    return in_use


def _refresh_expired_answer() -> RedirectResponse:
    """A refresh whose starting account record is gone (``refresh_state_expired``)."""
    frontend_url = frontend_base_url(strip_trailing_slash=True)
    return RedirectResponse(f"{frontend_url}/profile?error=refresh_state_expired", status_code=303)


def _refresh_mismatch_answer(*, expected_user_id: str, user_id: str) -> RedirectResponse:
    """A refresh that came back with another identity (``refresh_user_mismatch``).

    The expected/returned ids are opaque account ids (not PII); ``user_id`` is
    empty when the identity owns nothing here.
    """
    logger.warning("refresh_user_mismatch", expected_user_id=expected_user_id, user_id=user_id)
    frontend_url = frontend_base_url(strip_trailing_slash=True)
    return RedirectResponse(f"{frontend_url}/profile?error=refresh_user_mismatch", status_code=303)


async def _maybe_refresh_redirect(
    *,
    state: str,
    user_id: str,
    account_id: int | None = None,
) -> RedirectResponse | None:
    """Issue #515: handle the manual-refresh branch of a callback.

    Returns ``None`` if this callback is a normal login (no
    ``oauth2_state_intent:{state}="refresh"`` was set), so the caller
    proceeds with the existing session-creation flow. Returns a
    ``RedirectResponse`` when this is a refresh round-trip, in which
    case the caller MUST short-circuit before touching session state —
    the user is already logged in and we want to leave their cookie alone.

    Errors during a refresh redirect to ``/profile?error=<code>`` rather
    than dropping the user on the dashboard, so the profile page can
    surface the failure inline:

    - ``error=refresh_state_expired``: the originating user_id record
      expired or was never written. The user can click the button again.
    - ``error=refresh_user_mismatch``: the IdP returned a different
      account than the one that initiated the refresh (e.g. the user
      switched Google accounts mid-flow). Treat as suspicious — do not
      sync identity into the wrong session.

    ``user_id`` is the account the returning identity signs in to — the owner
    resolved by :func:`_session_owner`, not the raw IdP ``sub`` (#1805): the
    pinned ``oauth2_state_user`` is the session's ``user_id``, which for a
    provider linked to another account (#517) is that account's id.
    """
    if not _session_manager:
        return None

    redis = _session_manager._redis
    intent = redis.get(f"oauth2_state_intent:{state}")
    if intent != "refresh":
        return None

    # Once intent="refresh" is confirmed, ALL refresh-only keys must be
    # deleted on every branch (delete-on-read contract). Reading them all
    # up front + deleting unconditionally prevents stale keys from piling
    # up under repeated mismatch / expired errors before TTL clears them.
    redis.delete(f"oauth2_state_intent:{state}")
    expected_user_id = redis.get(f"oauth2_state_user:{state}")
    if expected_user_id:
        redis.delete(f"oauth2_state_user:{state}")
    return_to_url = redis.get(f"oauth2_return_to:{state}")
    if return_to_url:
        redis.delete(f"oauth2_return_to:{state}")

    frontend_url = frontend_base_url(strip_trailing_slash=True)

    if not expected_user_id:
        # The originating user_id record expired (TTL ran out between
        # POST /me/refresh-oauth and the IdP round-trip). Without it we
        # cannot enforce the same-user check; safest is to refuse.
        return _refresh_expired_answer()

    if user_id != expected_user_id:
        # The IdP returned a different account. We must NOT redirect the
        # originating session to a place that implies the refresh succeeded
        # for them. Surface the mismatch.
        return _refresh_mismatch_answer(expected_user_id=expected_user_id, user_id=user_id)

    # Happy path: same user. Honour return_to (already read above).
    # POST /me/refresh-oauth persists return_to as a same-origin
    # frontend path (e.g. "/profile?refreshed=1") — prefix FRONTEND_URL
    # so the redirect lands on the frontend origin, not the API origin.
    # The validator at write-time already rejects absolute URLs, so any
    # value reaching us here starts with "/" and is safe to prefix.
    if return_to_url and return_to_url.startswith("/"):
        redirect_url = f"{frontend_url}{return_to_url}"
    else:
        redirect_url = f"{frontend_url}/profile?refreshed=1"

    # #3202: ``user_id`` is the IdP sub of an OAuth account; log ``users.id``.
    logger.info("refresh_oauth_success", account_id=account_id)
    return RedirectResponse(url=redirect_url, status_code=303)


async def _refresh_identity_mismatch(
    provider: Literal["google", "github"],
    state: str,
    idp_sub: str,
    *,
    browser_check: Literal["bound", "link", "refresh"],
    request: Request,
    flow_record: bool,
) -> RedirectResponse | None:
    """End a Profile refresh whose identity is not the account that started it.

    Runs before the terms gate, the sign-up gate and ``ensure_user``, so a
    refresh never creates an account or records a sign-up admission. Every
    Redis key the decision needs is read once, up front, before the returning
    identity is resolved (without writing, from its link row); nothing read
    afterwards can change the answer. A refresh flow (``browser_check ==
    "refresh"``, or a flow whose intent is ``refresh``) has exactly these
    outcomes:

    - its intent is gone by now: ``_other_browser_refusal`` (it has no
      binding and may not become a sign-in);
    - the starting account's record is gone: the expired answer;
    - the identity owns nothing here or belongs to another account: the
      refresh mismatch answer;
    - the identity is the starting account's own: None, the callback goes on
      (``ensure_user`` syncs the profile, ``_maybe_refresh_redirect``
      answers, and no session is opened without a browser binding).

    Every answer drops the keys bound to the state. None also for a flow
    that is not a refresh.
    """
    if not _session_manager:
        if browser_check == "refresh":
            return _other_browser_refusal(provider, state, request, flow_record=flow_record)
        return None
    redis = _session_manager._redis
    intent = redis.get(f"oauth2_state_intent:{state}")
    expected_user_id = redis.get(f"oauth2_state_user:{state}")
    if intent != "refresh":
        if browser_check == "refresh":
            return _other_browser_refusal(provider, state, request, flow_record=flow_record)
        return None
    if not expected_user_id:
        _drop_state_bound_keys(state)
        return _refresh_expired_answer()
    owner_id = ""
    async for db in get_db():
        owner = await _owning_user(db, provider, idp_sub)
        owner_id = owner.user_id if owner is not None else ""
        break
    if owner_id == expected_user_id:
        return None
    _drop_state_bound_keys(state)
    return _refresh_mismatch_answer(expected_user_id=expected_user_id, user_id=owner_id)


async def _maybe_link_redirect(
    *,
    state: str,
    request: Request,
    provider: str,
    idp_sub: str,
    idp_email: str,
    ip_address: str | None,
    user_agent: str | None,
) -> RedirectResponse | None:
    """Issue #517: handle the account-linking branch of an OAuth callback.

    Returns ``None`` when this callback is NOT a link round-trip (no
    ``oauth2_state_intent:{state}="link"`` was set), so the caller proceeds
    with the normal login flow.

    Returns a ``RedirectResponse`` when this IS a link attempt. The caller
    MUST short-circuit before ``check_signup_access`` / ``ensure_user`` /
    session creation: linking must never register the freshly-authorized
    identity as its own user, and must never create, rotate, or delete the
    initiating user's session — link ≠ login, mirroring the refresh contract.
    The user stays logged in as themselves; only a ``user_oauth_providers``
    row is added.

    The state alone is not authority. ``POST /me/account/link-provider`` pins
    the initiating browser session under ``oauth2_state_session:{state}``, and
    the link is honoured only when ``request`` carries that very session
    cookie and the session still holds the pinned account — as the add-account
    flow requires of its callback. Otherwise whoever was handed the
    authorization URL and completed the provider consent would have THEIR
    identity attached to the initiator's account, and would sign in to it
    from then on.

    Redirect outcomes (all on the ``/profile`` surface so the page can flash
    the result inline):

    - success → ``oauth2_return_to`` value (default ``/profile?linked=1``).
    - ``error=link_failed``: the initiating session's user_id or session
      record expired (TTL) before the IdP round-trip returned, the callback
      did not come from the browser session that started the link, or that
      session no longer holds the account — we cannot attribute the link.
    - ``error=link_failed`` also when the account may not use the host profile
      of this request, or that could not be read (#3402).
    - ``error=provider_already_linked``: the returned identity is already
      bound to a different account (``AccountLinkingService.link`` raised
      ``ConflictError`` after writing the failed-attempt audit row), or a
      composite-UNIQUE race tripped ``IntegrityError``. Never a 500.
    """
    if not _session_manager:
        return None

    redis = _session_manager._redis
    intent = redis.get(f"oauth2_state_intent:{state}")
    if intent != "link":
        return None

    # delete-on-read contract: once intent="link" is confirmed, drop ALL
    # link-only keys up front so the state token can't be replayed regardless
    # of which branch we exit on (mirrors _maybe_refresh_redirect).
    redis.delete(f"oauth2_state_intent:{state}")
    user_id = redis.get(f"oauth2_state_user:{state}")
    if user_id:
        redis.delete(f"oauth2_state_user:{state}")
    expected_session = redis.get(f"oauth2_state_session:{state}")
    if expected_session:
        redis.delete(f"oauth2_state_session:{state}")
    return_to_url = redis.get(f"oauth2_return_to:{state}")
    if return_to_url:
        redis.delete(f"oauth2_return_to:{state}")

    frontend_url = frontend_base_url(strip_trailing_slash=True)

    if not user_id:
        # The initiating session's user_id record expired (TTL ran out between
        # POST /me/account/link-provider and the IdP round-trip). Without it we
        # cannot attribute the new identity to a user — refuse rather than guess.
        return RedirectResponse(
            _safe_redirect_url(f"{frontend_url}/profile?error=link_failed"),
            status_code=303,
        )

    # The callback must arrive from the browser that started the link: its
    # session cookie must be the pinned session (constant-time compare), and
    # that session must still hold the pinned account. A missing pin — expired,
    # or a state minted before the pin existed — fails closed.
    cookie_session = request.cookies.get(SESSION_COOKIE_NAME)
    if (
        not expected_session
        or not cookie_session
        or not secrets.compare_digest(cookie_session.encode(), expected_session.encode())
    ):
        logger.warning(
            "oauth_provider_link_rejected_session_mismatch",
            user_id=user_id,
            provider=provider,
            pinned=bool(expected_session),
            cookie=bool(cookie_session),
        )
        return RedirectResponse(
            _safe_redirect_url(f"{frontend_url}/profile?error=link_failed"),
            status_code=303,
        )
    if not _session_manager.session_holds_user(expected_session, user_id):
        logger.warning(
            "oauth_provider_link_rejected_session_lost_user", user_id=user_id, provider=provider
        )
        return RedirectResponse(
            _safe_redirect_url(f"{frontend_url}/profile?error=link_failed"),
            status_code=303,
        )

    newly_linked = False
    try:
        async for db in get_db():
            # The audit actor for a link is the INITIATING SESSION USER, not the
            # IdP-returned identity. ``idp_email`` (esp. on arm-3 failed links)
            # may be ANOTHER user's address — recording it would misattribute the
            # audit row and store unexpected PII. Load the session user in the
            # SAME unit of work as link() and audit under their email.
            # Locked: a password reset holds this row from before it signs the
            # account out until it commits, so the session check below sees
            # the outcome of any reset that started first.
            session_user = (
                await db.execute(select(User).filter_by(user_id=user_id).with_for_update())
            ).scalar_one_or_none()
            if session_user is None:
                # The initiating user row was deleted mid-flow (or otherwise
                # cannot be loaded). Without it we cannot attribute the link —
                # refuse gracefully rather than guess (also covers the
                # deleted-user race).
                logger.warning(
                    "oauth_provider_link_user_missing", user_id=user_id, provider=provider
                )
                return RedirectResponse(
                    _safe_redirect_url(f"{frontend_url}/profile?error=link_failed"),
                    status_code=303,
                )
            if not _session_manager.session_holds_user(expected_session, user_id):
                await db.rollback()
                logger.warning(
                    "oauth_provider_link_rejected_session_lost_user",
                    user_id=user_id,
                    provider=provider,
                )
                return RedirectResponse(
                    _safe_redirect_url(f"{frontend_url}/profile?error=link_failed"),
                    status_code=303,
                )
            # #3402: the pinned account is decided for the host profile of
            # this request, under the lock: the request that started the
            # round trip was decided up to 300 s ago, on another request.
            # Asked only while a profile is listed. Not allowed, or not
            # readable: nothing is attached.
            if profile_access_in_force():
                host_profile = request_profile_id(request)
                outcome = await profile_access(user_id, host_profile=host_profile, db=db)
                if outcome != "allow":
                    # Read before the rollback, which expires the row.
                    account_id = session_user.id
                    await db.rollback()
                    logger.warning(
                        "host_profile_link_refused",
                        outcome=outcome,
                        provider=provider,
                        account_id=account_id,
                    )
                    return RedirectResponse(
                        _safe_redirect_url(f"{frontend_url}/profile?error=link_failed"),
                        status_code=303,
                    )
            # #3162: the link was authorized by a request up to 300 s ago and
            # completes on a public path, so the pinned identity's verdict is
            # taken again here, under the lock. Not full (held at the gate,
            # asked to sign in again, or the read failed): nothing is attached.
            if verdict_needed():
                pinned = _session_manager.account_identity(expected_session, user_id)
                if not (await session_verdict(pinned, db)).full:
                    await db.rollback()
                    logger.warning(
                        "mfa_link_refused_gated_identity", user_id=user_id, provider=provider
                    )
                    return RedirectResponse(
                        _safe_redirect_url(f"{frontend_url}/profile?error=link_failed"),
                        status_code=303,
                    )
            newly_linked = await AccountLinkingService(db).link(
                user_id=user_id,
                provider=provider,
                oauth_sub=idp_sub,
                email=session_user.email,
                ip_address=ip_address,
                user_agent=user_agent,
            )
            break
    except ConflictError:
        # arm 3: the identity is already bound to a different user. The service
        # already wrote the oauth_provider_link_failed audit row before raising.
        logger.info("oauth_provider_link_conflict", user_id=user_id, provider=provider)
        return RedirectResponse(
            _safe_redirect_url(f"{frontend_url}/profile?error=provider_already_linked"),
            status_code=303,
        )
    except IntegrityError:
        # Composite-UNIQUE race: two parallel link attempts for the same
        # identity slipped past the read-side guard. Route to the same conflict
        # surface — never surface a raw 500 to the user.
        logger.warning("oauth_provider_link_race", provider=provider)
        return RedirectResponse(
            _safe_redirect_url(f"{frontend_url}/profile?error=provider_already_linked"),
            status_code=303,
        )

    # Success. Honour return_to (POST /me/account/link-provider persists
    # "/profile?linked=1" as a same-origin frontend path). Prefix FRONTEND_URL
    # so the redirect lands on the frontend origin, not the API origin.
    if return_to_url and return_to_url.startswith("/"):
        redirect_url = _safe_redirect_url(f"{frontend_url}{return_to_url}")
    else:
        redirect_url = _safe_redirect_url(f"{frontend_url}/profile?linked=1")

    logger.info("oauth_provider_link_success", user_id=user_id, provider=provider)
    # #1752: tell the owner a sign-in method was added (after the commit, once
    # the redirect is sent). Re-linking an identity already on the account is
    # not a change.
    notice = BackgroundTasks()
    if newly_linked:
        schedule_security_notification(
            notice,
            user_id=user_id,
            event=SecurityEvent.SIGN_IN_METHOD_ADDED,
            ip=ip_address,
            user_agent=user_agent,
            sign_in_method=PROVIDER_SIGN_IN_LABELS.get(provider, provider),
        )
    return RedirectResponse(url=redirect_url, status_code=303, background=notice)


# ============================================================================
# Provider Discovery (Issue #360)
# ============================================================================


class ProviderInfo(BaseModel):
    """OAuth provider info."""

    name: str


class ProvidersResponse(BaseModel):
    """Available OAuth providers."""

    providers: list[ProviderInfo]


@router.get("/providers", response_model=ProvidersResponse)
async def get_auth_providers(request: Request) -> ProvidersResponse:
    """Return list of enabled OAuth providers for login page.

    Checks AUTH_PROVIDERS setting and configured credentials.
    Cached per process (env vars don't change at runtime).
    """
    # #3402: no provider is listed where a provider sign-in cannot start.
    if not profile_surfaces.provider_sign_in_offered(request_profile_id(request)):
        return ProvidersResponse(providers=[])
    return ProvidersResponse(providers=_get_enabled_providers())


def _get_enabled_providers() -> list[ProviderInfo]:
    """Compute enabled providers from env vars (cacheable)."""
    auth_providers_setting = os.getenv("AUTH_PROVIDERS", "auto").lower().strip()

    configured = {
        "google": bool(os.getenv("GOOGLE_CLIENT_ID")),
        "github": bool(os.getenv("GITHUB_CLIENT_ID")),
    }

    if auth_providers_setting != "auto":
        allowed = {p.strip() for p in auth_providers_setting.split(",")}
        configured = {k: v for k, v in configured.items() if k in allowed}

    return [ProviderInfo(name=k) for k, enabled in configured.items() if enabled]


# ============================================================================
# OAuth2 Endpoints
# ============================================================================


def _google_redirect_uri(client: ProfileGoogleClient | None) -> str:
    """The callback address a Google sign-in is asked and exchanged with.

    That of the profile ``client`` belongs to, or the configured
    ``GOOGLE_REDIRECT_URI`` without one (the default host).
    """
    if client is not None:
        return google_callback_url(client.host_profile)
    redirect_uri = os.getenv("GOOGLE_REDIRECT_URI")
    if not redirect_uri:
        raise HTTPException(status_code=500, detail="GOOGLE_REDIRECT_URI not configured")
    return redirect_uri


@google_router.get("/login")
async def google_login(
    request: Request,
    response: Response,
    redirect_uri: str | None = None,
    return_to: str | None = None,
    add_account: bool = False,
    invite: str | None = None,
    accepted_terms: str | None = None,
    link_proof: bool = False,
    locale: str | None = None,
    timezone: str | None = None,
    announcement_emails: str | None = None,
    announcement_consent_version: str | None = None,
):
    """Initiate Google OAuth2 login flow.

    Generates OAuth2 authorization URL with CSRF state token.

    Args:
        redirect_uri: Ignored; the configured ``GOOGLE_REDIRECT_URI`` is always
            used (the callback exchanges the code with it, so no other value
            can finish a sign-in); on an additional host profile the callback
            address of that profile.
        return_to: If provided, auto-redirects browser to Google (for iOS/browser users)
        invite: Optional closed-beta invite token (#1581). Its hash is bound to
            this flow's state for the signup gate; malformed values are ignored.
        accepted_terms: The terms version the person agreed to on the sign-in
            page (#1665). Bound to this flow's state; ignored while
            ``TERMS_VERSION`` is empty.
        link_proof: This sign-in proves the account for an identity link
            (#1818): Google is asked for ``auth_time``, and the callback
            records it from the verified ID token. Ordinary sign-ins send the
            same request as before. Ignored on an additional host profile,
            where no identity is linked.
        locale: The UI language the sign-in page was showing (``en`` / ``ja``,
            #2700). Bound to this flow's state; a NEW account starts in it,
            an existing one keeps its own. Unsupported values are ignored.
        timezone: The browser's IANA time zone (e.g. ``Asia/Tokyo``, #2700).
            Same handling as ``locale``.
        announcement_emails: The answer to the announcement-email opt-in on
            the sign-in page (``true`` / ``false``, #2761), with
            ``announcement_consent_version`` the wording version it showed.
            Bound to this flow's state; recorded only when this sign-in
            creates the account. Ignored while ANNOUNCEMENT_EMAILS_ENABLED is
            off, with a stale version, or from a cross-site navigation.

    Both modes set the sign-in cookie (``kagura_oauth_browser``, or
    ``__Host-kagura_oauth_browser`` over https) and bind the flow to it: the
    sign-in finishes only in the browser that holds it. A client of the JSON
    mode must open ``authorization_url`` with the cookie jar that received
    this response; otherwise the callback answers
    ``/login?error=oauth_other_browser`` and nothing is created.

    Returns:
        If return_to: RedirectResponse to Google OAuth (browser user)
        Otherwise: JSON {authorization_url, state} (API client)

    Example:
        GET /api/v1/auth/google/login (API client)
        Response: {"authorization_url": "...", "state": "..."}

        GET /api/v1/auth/google/login?return_to=... (browser user)
        Response: 303 Redirect to Google OAuth

    Note:
        Frontend should redirect user to authorization_url.
        State token is stored in Redis for CSRF validation.

    404 on an additional host profile without a Google client of its own, and for
    ``add_account`` on any additional profile (#3389).
    """
    from fastapi.responses import RedirectResponse

    host_profile = request_profile_id(request)
    if add_account and host_profile != DEFAULT_PROFILE_ID:
        # #3389: an additional profile holds one account per session.
        raise SurfaceSwitchedOffError()
    if not profile_surfaces.google_sign_in_offered(host_profile):
        raise SurfaceSwitchedOffError()
    google_client = profile_google_client(host_profile)

    google = _google_manager(host_profile)
    if google is None:
        raise HTTPException(status_code=500, detail="OAuth2 manager not initialized")

    if host_profile == DEFAULT_PROFILE_ID:
        # #1665: an invite sign-up that would be refused goes back to /join now,
        # while the token is still at hand.
        invite_bounce = _invite_terms_bounce(invite, accepted_terms, return_to)
        if invite_bounce is not None:
            return invite_bounce
    else:
        # Neither /join nor identity linking exists on an additional profile.
        link_proof = False

    # Generate CSRF state token
    state = secrets.token_urlsafe(32)
    browser_nonce: str | None = None

    # Store state in Redis (5 minute TTL)
    if _session_manager:
        # #3389: the profile first, so the state never lives without it.
        remember_flow_profile(
            _session_manager._redis,
            OAUTH_STATE_PROFILE_KEY.format(state=state),
            300,
            host_profile=host_profile,
        )
        _session_manager._redis.setex(f"oauth2_state:{state}", 300, "pending")

        # Issue #102: Store return_to for later redirect after callback
        if return_to:
            _session_manager._redis.setex(f"oauth2_return_to:{state}", 300, return_to)

        # #1488: "add another account" — remember WHICH session this flow may
        # append to. Only meaningful when the caller already has one; without a
        # cookie there is nothing to add to and this degrades to a normal login.
        if add_account:
            current_session = request.cookies.get(SESSION_COOKIE_NAME)
            if current_session:
                _remember_add_account_intent(state, current_session)

        # #1581: closed-beta invite — only its hash, bound to this state.
        _remember_beta_invite(state, invite)

        # #1665: the terms version the person agreed to, bound to this state.
        _remember_accepted_terms(state, accepted_terms, host_profile=host_profile)

        # #2700: the sign-in page's language / time zone, for a new account;
        # #2761: with the announcement-email opt-in shown on that page.
        _remember_signup_prefs(
            state,
            locale,
            timezone,
            announcement=_signup_announcement_from_query(
                request, announcement_emails, announcement_consent_version
            ),
        )

        # #2786: bind this sign-in to the browser (nonce cookie below).
        browser_nonce = _bind_oauth_flow(request, state)

        # #1818: a sign-in that proves this account for an identity link.
        if link_proof:
            _remember_link_proof_intent(state)

    # Get authorization URL. The Google sign-in always uses the configured
    # redirect URI: the callback exchanges the code with it, and a caller's
    # ``redirect_uri`` must not shape the request sent to Google.
    redirect = _google_redirect_uri(google_client)

    # #1488: "add another account" must show Google's account chooser. Without
    # it, a user with one Google session is returned the identity they already
    # have and the switcher never gains a second account.
    auth_url = google.get_authorization_url_web(
        redirect,
        state,
        select_account=add_account,
        request_auth_time=link_proof,
        client=google_client,
    )

    # Issue #102: Auto-redirect for browser/iOS users
    if return_to:
        # #2786: the cookie goes on the returned redirect itself (headers of
        # the injected ``response`` are not merged into a returned Response).
        redirect_response = RedirectResponse(auth_url, status_code=303)
        _set_oauth_browser_cookie(redirect_response, browser_nonce)
        return redirect_response
    else:
        # API client - return JSON
        _set_oauth_browser_cookie(response, browser_nonce)
        return LoginResponse(authorization_url=auth_url, state=state)


def _state_hash(state: str | None) -> str | None:
    """HMAC the CSRF state token for audit logs — the raw token is never logged."""
    from config.settings import get_settings
    from utils.hashing import hmac_sha256_hex

    return hmac_sha256_hex(state, get_settings().audit_hmac_key) if state else None


# Internal reason tokens for the non-cancel failure redirect (#1381). These are
# literals chosen by call sites — IdP-supplied text never reaches the URL.
# ``provider_unlinked``: the identity has no link row any more (its account
# removed this sign-in method), so no session is opened for it.
# ``oauth_other_browser``: the callback was opened in a browser that did not
# start the sign-in (#2791); nothing was created.
# ``profile_not_allowed``: the account may not use the host the sign-in came in
# on (#3389); no session was opened.
# ``registration_disabled``: an additional host profile's answer when the sign-up
# controls refuse (the default host has a page of its own for it).
_OAUTH_ERROR_REASONS = frozenset(
    {
        "oauth_failed",
        "oauth_expired",
        "provider_unlinked",
        "oauth_other_browser",
        "profile_not_allowed",
        "registration_disabled",
    }
)


def _oauth_error_redirect(
    provider: str, reason: str, *, host_profile: str = DEFAULT_PROFILE_ID
) -> RedirectResponse:
    """Redirect a non-cancel callback failure to the login page (#1381).

    Counterpart to ``_oauth_cancel_redirect`` for real failures: missing
    params, expired/replayed state, exchange failure, DB trouble. The login
    page maps the well-known ``error`` tokens (``oauth_failed`` /
    ``oauth_expired`` / ``provider_unlinked`` / ``oauth_other_browser`` /
    ``profile_not_allowed``) to i18n'd banners — the same
    channel already used by ``registration_disabled`` / ``email_in_use``.

    ``reason`` is an internal literal (never IdP-derived); an unknown value
    collapses to ``oauth_failed`` so the URL vocabulary cannot widen by
    accident. The base is the fixed origin of the host profile (``FRONTEND_URL``
    on the default one), so this is not an open redirect (CWE-601).
    """
    from urllib.parse import quote

    if reason not in _OAUTH_ERROR_REASONS:
        reason = "oauth_failed"
    frontend_url = _front_origin(host_profile)
    return RedirectResponse(
        f"{frontend_url}/login?error={reason}&provider={quote(provider, safe='')}",
        status_code=303,
    )


def _oauth_cancel_redirect(
    provider: str, error: str | None, state: str | None, *, host_profile: str = DEFAULT_PROFILE_ID
) -> RedirectResponse:
    """Redirect a cancelled/errored IdP callback to the friendly login page.

    When a user cancels at the IdP (or the IdP rejects the request), the
    callback arrives as ``?error=<code>&state=...`` with no ``code``. Instead
    of letting pydantic reject the missing ``code`` with a raw 422 JSON
    (issue #727), the callbacks short-circuit here: audit-log the cancellation
    (no PII — the CSRF ``state`` token is HMAC-hashed) and 303-redirect to
    ``/login?cancelled=1`` so the frontend renders a friendly banner.

    The redirect base is the fixed origin of the host profile (``FRONTEND_URL`` on
    the default one), so this is not an open redirect (CWE-601). ``error`` is the only IdP-controlled value
    reflected; it is constrained to a short ``[A-Za-z0-9_-]`` token before
    being url-encoded. ``error_description`` is intentionally NOT reflected —
    it is free-form IdP/attacker text.
    """
    from urllib.parse import quote

    frontend_url = _front_origin(host_profile)

    # Charset restriction is the primary defense against query-string
    # injection (``&``/``#``/CRLF); quote() below is belt-and-suspenders in
    # case the charset is ever widened. ``str.isalnum()`` is Unicode-aware, so
    # guard with ``isascii()`` to keep the reason to ASCII ``[A-Za-z0-9_-]``
    # (an IdP-supplied ``error=失敗`` reduces to ``unknown``, not reflected —
    # Copilot review on PR #832).
    reason = (
        "".join(c for c in (error or "") if (c.isascii() and c.isalnum()) or c in "_-")[:64]
        or "unknown"
    )

    logger.info(
        "oauth_login_cancelled",
        provider=provider,
        reason=reason,
        state_hash=_state_hash(state),
    )

    return RedirectResponse(
        f"{frontend_url}/login?cancelled=1"
        f"&provider={quote(provider, safe='')}&reason={quote(reason, safe='')}",
        status_code=303,
    )


# #3164: the ``error`` tokens of ``/login`` a provider sign-in can end on, as
# the reason of its ``sign_in_failed`` row; another token is ``other``.
# ``profile_not_allowed`` is the host profile access refusal (#3389).
_PROVIDER_FAILURE_REASONS: frozenset[str] = frozenset(
    {
        "oauth_failed",
        "oauth_expired",
        "oauth_other_browser",
        "provider_unlinked",
        "email_in_use",
        "registration_disabled",
        "terms_required",
        "profile_not_allowed",
    }
)


def _provider_refusal_reason(response: Any) -> sign_in_records.FailureReason | None:
    """The failure a callback's answer shows on ``/login``, or None (#3164).

    A sign-in that fails ends on ``/login?error=<token>`` or
    ``/login?cancelled=1``; every other answer (a session, a Profile flow, a
    link offer by email, the sign-up gate's own page) records no failure here.
    """
    from urllib.parse import parse_qs, urlsplit

    location = getattr(response, "headers", {}).get("location") if response else None
    if not location:
        return None
    parts = urlsplit(location)
    if parts.path.rstrip("/") != "/login":
        return None
    query = parse_qs(parts.query)
    if query.get("cancelled") == ["1"]:
        return "cancelled"
    error = (query.get("error") or [None])[0]
    if not error:
        return None
    return error if error in _PROVIDER_FAILURE_REASONS else "other"  # type: ignore[return-value]


def _records_provider_refusals(
    method: Literal["google", "github"],
) -> Callable[[Callable[..., Awaitable[Any]]], Callable[..., Awaitable[Any]]]:
    """Record the failure a provider callback ends on (#3164).

    The callbacks answer every failure with a redirect to ``/login`` from
    many branches; the answer is read once here instead. No account is known
    at most of them: the row is anonymous, one per method and reason and
    window (``sign_in_records``).
    """

    def decorate(endpoint: Callable[..., Awaitable[Any]]) -> Callable[..., Awaitable[Any]]:
        @functools.wraps(endpoint)
        async def recorded(*args: Any, **kwargs: Any) -> Any:
            response = await endpoint(*args, **kwargs)
            reason = _provider_refusal_reason(response)
            if reason is not None:
                request = kwargs.get("request", args[0] if args else None)
                await sign_in_records.record_failure(request, method=method, reason=reason)
            return response

        return recorded

    return decorate


async def _linked_account(provider: str, idp_sub: str) -> User | None:
    """The account whose link row holds this provider identity, or None."""
    async with asynccontextmanager(get_db)() as db:
        return await db.scalar(
            select(User)
            .join(UserOAuthProvider, UserOAuthProvider.user_id == User.user_id)
            .where(UserOAuthProvider.provider == provider, UserOAuthProvider.oauth_sub == idp_sub)
        )


async def _answer_google_start(state: str, idp_sub: str, *, host_profile: str) -> RedirectResponse:
    """Answer a Google sign-in whose account may start the host profile: a start ticket.

    The counterpart of ``_answer_profile_start``: no session, and nothing is
    written on the account. The browser goes to the sign-in page of the profile,
    which asks for the confirmation (``api/routes/profile_start.py``); a
    ``return_to`` that stays on the profile rides along. Terms accepted at the
    start of the sign-in do not count: the confirmation asks for its own.

    Raises:
        UnlinkedProviderSignInError: the identity was unlinked meanwhile.
    """
    from urllib.parse import urlencode

    account = await _linked_account("google", idp_sub)
    if account is None:
        raise UnlinkedProviderSignInError()
    redis = _session_manager._redis if _session_manager else None
    return_to = redis.get(f"oauth2_return_to:{state}") if redis is not None else None
    if return_to and _safe_redirect_url(return_to, host_profile=host_profile) != return_to:
        return_to = None
    # The ticket keeps the target for the confirmation, as at a password sign-in.
    kept = return_to if return_to and len(return_to) <= _START_RETURN_TO_MAX else None
    value = await issue_start_ticket(
        account, amr="oauth", method="google", host_profile=host_profile, return_to=kept
    )
    query = {"profile_start_required": "1", "provider": "google"}
    if return_to:
        query["return_to"] = return_to
    _drop_state_bound_keys(state)
    response = RedirectResponse(
        f"{_front_origin(host_profile)}/login?{urlencode(query)}", status_code=303
    )
    set_start_cookie(response, value)
    logger.info("profile_start_ticket_issued", account_id=account.id)
    return response


@google_router.get("/callback")
@_records_provider_refusals("google")
async def google_callback(
    request: Request,
    code: str | None = Query(None, description="OAuth2 authorization code"),
    state: str | None = Query(None, description="CSRF state token"),
    error: str | None = Query(
        None, description="OAuth2 error code (e.g. access_denied) when the user cancels"
    ),
    error_description: str | None = Query(
        None, description="Human-readable OAuth2 error detail (not reflected)"
    ),
):
    """Handle Google OAuth2 callback.

    Exchanges authorization code for access token, retrieves user info,
    creates session, and sets HttpOnly cookie.

    Args:
        request: FastAPI request (used for IP / User-Agent capture on the
            audit row written by ``RoleManager.ensure_user`` when the IdP-
            provided email differs from the stored value).
        code: OAuth2 authorization code from Google.
        state: CSRF state token (must match stored state).

    The sign-in finishes only in the browser that started it: a callback
    without the cookie ``/auth/google/login`` set for this state goes to
    ``/login?error=oauth_other_browser`` before Google is asked anything, and
    nothing is created. Flows started from Profile (refresh, link) carry no
    such cookie and go on to their own branch, which never opens a session.

    Returns:
        Redirect to dashboard with session cookie set. Every failure class on
        this browser-facing route 303-redirects to ``/login`` with a
        well-known ``error`` token (#1381) — raw JSON is never the terminal
        state for an interactive user.

    Example:
        GET /api/v1/auth/google/callback?code=xxx&state=yyy
        → Sets cookie: kagura_session=...
        → Redirects to /dashboard

    Security:
        - State validation (CSRF protection)
        - HttpOnly cookie (XSS protection)
        - Secure cookie (HTTPS only)
        - SameSite=Lax (CSRF protection)

    On an additional host profile the code is exchanged with the client of that
    profile, every redirect stays on its ``base_url``, and an account that may
    start using the profile gets a start ticket instead of a session
    (``_answer_google_start``).
    """
    host_profile = request_profile_id(request)
    if not profile_surfaces.google_sign_in_offered(host_profile):
        raise SurfaceSwitchedOffError()
    google_client = profile_google_client(host_profile)

    # Issue #727: a cancelled/errored IdP callback arrives as
    # ?error=access_denied&state=... with no code. Short-circuit BEFORE any
    # other validation so the user gets a friendly /login?cancelled=1 page
    # instead of a raw pydantic 422. The state is left in Redis to expire on
    # its own TTL — deleting it here would break a concurrent legitimate tab.
    # #1381: truthiness (not `is not None`) — a proxy echoing `?error=`
    # (empty) alongside a valid code must not abort the sign-in (#1375 lesson).
    if error:
        return _oauth_cancel_redirect("google", error, state, host_profile=host_profile)
    if not code or not state:
        # #1381: browser-facing route — redirect instead of a raw 400 JSON.
        # Truthiness also catches `?code=&state=` empty-string params.
        logger.warning("oauth_callback_missing_params", provider="google")
        return _oauth_error_redirect("google", "oauth_failed", host_profile=host_profile)

    google = _google_manager(host_profile)
    if google is None or not _session_manager:
        logger.error("oauth_callback_managers_not_initialized", provider="google")
        return _oauth_error_redirect("google", "oauth_failed", host_profile=host_profile)

    # 1. Validate CSRF state
    stored_state = _session_manager._redis.get(f"oauth2_state:{state}")
    # #3389: a state of another host profile is an unknown one here, and stays
    # valid there: compared before it is deleted.
    if not stored_state or not flow_profile_matches(
        _session_manager._redis,
        OAUTH_STATE_PROFILE_KEY.format(state=state),
        host_profile=host_profile,
    ):
        # #1381: expired TTL or replay of a consumed state. The hash keeps the
        # event correlatable for CSRF triage without logging the raw token.
        logger.warning(
            "oauth_callback_state_invalid",
            provider="google",
            state_hash=_state_hash(state),
        )
        return _oauth_error_redirect("google", "oauth_expired", host_profile=host_profile)

    # Delete state (one-time use)
    _session_manager._redis.delete(f"oauth2_state:{state}")

    # #1581: closed-beta invite hash bound to this state, if any. Taken here —
    # after the CSRF check, consumed on every path — so a failed exchange below
    # cannot leave it behind for a replay of the same state.
    beta_invite_token_hash = _take_beta_invite_hash(state)
    # #1665: likewise single-use and taken only after the CSRF check.
    accepted_terms = _take_accepted_terms(state, host_profile=host_profile)
    # #2700: likewise; seeds a new account only. #2761: the announcement-email
    # opt-in rides in the same carrier.
    signup_prefs = _take_signup_bundle(state)
    signup_locale, signup_timezone = signup_prefs.locale, signup_prefs.timezone
    # #2786: likewise; the browser binding written by google_login.
    flow = _take_oauth_flow(state, request)
    browser_hash = flow.digest
    # #2761: a "yes" counts only from the browser that ran /login.
    signup_announcement = _announcement_for_browser(signup_prefs.announcement, browser_hash)
    # #1818: likewise.
    link_proof = _take_link_proof_intent(state)

    # #2791: a sign-in finishes only in the browser that started it. Decided
    # before Google is asked anything, so the answer never depends on who
    # signed in there.
    browser_check = _starting_browser_check(state, browser_hash)
    if browser_check is None:
        return _other_browser_refusal(
            "google", state, request, flow_record=flow.record, host_profile=host_profile
        )

    try:
        # 2. Exchange code for token
        redirect_uri = _google_redirect_uri(google_client)

        # #2501: blocking HTTP to Google — off the event loop, in the bounded
        # Google pool (see ``_GOOGLE_OAUTH_EXECUTOR``).
        credentials = await _run_google_sync(
            google.exchange_code_web,
            code,
            redirect_uri,
            *((google_client,) if google_client else ()),
        )

        # 3. Get user info from Google
        user_info = await _run_google_sync(google.get_user_info_web, credentials)

        # 3.4. Account-linking short-circuit (Issue #517). MUST precede the
        # registration gate + ensure_user: when intent="link", the returned
        # Google identity is being bound to an *existing* signed-in user — it
        # must never be registered as its own user, and the initiating
        # session must stay untouched (link ≠ login, same as refresh).
        link_redirect = await _maybe_link_redirect(
            state=state,
            request=request,
            provider="google",
            idp_sub=user_info["sub"],
            idp_email=user_info["email"],
            ip_address=request.client.host if request.client else None,
            user_agent=request.headers.get("user-agent"),
        )
        if link_redirect is not None:
            return link_redirect
        # #2791: a Profile link flow without the browser binding may only end
        # in the link branch above; its intent is gone, so stop before any
        # account is looked at or created.
        if browser_check == "link":
            return _other_browser_refusal(
                "google", state, request, flow_record=flow.record, host_profile=host_profile
            )
        # A Profile refresh goes on only for the account that started it.
        refresh_mismatch = await _refresh_identity_mismatch(
            "google",
            state,
            user_info["sub"],
            browser_check=browser_check,
            request=request,
            flow_record=flow.record,
        )
        if refresh_mismatch is not None:
            return refresh_mismatch

        # #3389: the early decision, before any gate can spend or write. The
        # holder of an address is decided under its row lock (``ensure_user``)
        # or when a confirmation is offered.
        if profile_access_in_force():
            target = await get_role_manager().provider_sign_in_target(
                auth_provider="google", user_id=user_info["sub"], email=user_info["email"]
            )
            if target.kind == "account" and host_profile != DEFAULT_PROFILE_ID:
                # Only the owner of the identity may start the profile; an
                # address match never leads there.
                access = await profile_access(target.user_id, host_profile=host_profile)
                if access == "start" and browser_hash is not None:
                    return await _answer_google_start(
                        state, user_info["sub"], host_profile=host_profile
                    )
                if access == "unavailable":
                    raise HostProfileAccessUnavailableError()
                if access != "allow":
                    raise HostProfileAccessRefusedError()
            elif target.kind != "holder":
                await require_profile_access(target.user_id, host_profile=host_profile)

        # 3.45. Terms gate (#1665). Runs BEFORE the signup gate: that gate may
        # redeem a beta invite, which must not be spent on a sign-up that is
        # then refused. Existing users always pass (re-acceptance happens in
        # the web UI); a new identity needs the current version.
        terms_refusal = await _terms_refusal(
            provider="google",
            idp_sub=user_info["sub"],
            email=user_info["email"],
            accepted_terms=accepted_terms,
            state=state,
            host_profile=host_profile,
        )
        if terms_refusal is not None:
            return terms_refusal

        # 3.5. Registration gate. #655 removed the Google pass-through that
        # #358 Phase 1 had — Google's "Testing" status does not enforce the
        # test-users list for non-sensitive scopes (openid/email/profile),
        # so the backend now gates Google uniformly with GitHub. Match is on
        # the immutable OIDC `sub` claim; ip_address/user_agent are plumbed
        # in so the audit_log row written on a blocked attempt has triage
        # context (CSO gate1 D2).
        gate = await check_signup_access(
            provider="google",
            oauth_sub=user_info["sub"],
            email=user_info["email"],
            # Google has no GitHub-style "login" handle, so use the email
            # as the display label. This is logged in audit_log
            # user_metadata.subject_label and structlog only — never used
            # for the allowlist match.
            username=user_info["email"],
            ip_address=request.client.host if request.client else None,
            user_agent=request.headers.get("user-agent"),
            # #1581: tried last, only if the gate would otherwise block.
            beta_invite_token_hash=beta_invite_token_hash,
            # #2785: an address matches an invitation only when verified.
            email_verified=user_info.get("email_verified") is True,
        )
        # #2803: the answer is a redirect (blocked), how a new account is
        # admitted (a truthy record that must never become the response) or
        # None (an existing account): tested by type only.
        if isinstance(gate, RedirectResponse):
            if host_profile != DEFAULT_PROFILE_ID:
                # The gate's own answer is a page of the default host.
                _drop_state_bound_keys(state)
                return _oauth_error_redirect(
                    "google", "registration_disabled", host_profile=host_profile
                )
            return gate

        # 4. Ensure user exists in database & assign role.
        # Issue #481: pass email_verified from Google's userinfo response so
        # ensure_user can sync mutable email/name without trusting the IdP
        # blindly. Google v3 /oauth2/v3/userinfo always populates the
        # email_verified boolean; default False here so a missing field is
        # treated as unverified rather than implicitly trusted.
        role_manager = get_role_manager()
        role = await role_manager.ensure_user(
            email=user_info["email"],
            user_id=user_info["sub"],
            name=user_info.get("name"),
            auth_provider="google",
            # Strict identity check (not bool coercion) so a stringly-typed
            # "True" / "false" from a misconfigured IdP cannot pass the gate.
            email_verified=user_info.get("email_verified") is True,
            # #1734: only an authoritative provider may link to an account
            # created by email sign-up for this address.
            email_authoritative=provider_authoritative_for_address("google", user_info),
            ip_address=request.client.host if request.client else None,
            user_agent=request.headers.get("user-agent"),
            # #2700: applied only when this sign-in creates the account.
            locale=signup_locale,
            timezone=signup_timezone,
            # #2761: likewise — an existing account keeps its own answer.
            announcement_consent=signup_announcement,
            # #2803: how the gate admitted it; recorded only on a new row.
            admission=gate,
            # #3389: the profile a new account is created on, and the terms
            # version this sign-in carried.
            host_profile=host_profile,
            accepted_terms=accepted_terms,
        )

        # 4.1. Record the terms acceptance this sign-in carried (#1665).
        await _record_terms_acceptance(
            oauth_identity=("google", user_info["sub"]),
            email=user_info["email"],
            accepted_terms=accepted_terms,
            source="join" if beta_invite_token_hash else "login",
            request=request,
        )

        # Issue #515: refresh-mode short-circuit. POST /me/refresh-oauth set
        # oauth2_state_intent:{state}="refresh" + oauth2_state_user:{state}
        # to the originating session's user_id. ensure_user above has already
        # synced email/name; we now skip session creation/workspace creation
        # so the user keeps their current session, then redirect to return_to.
        # #1805: a provider linked to another account signs in to that account.
        owner = await _session_owner("google", user_info["sub"], user_info["email"])
        owner_id, owner_email = owner.user_id, owner.email

        refresh_redirect = await _maybe_refresh_redirect(
            state=state, user_id=owner_id, account_id=owner.account_id
        )
        if refresh_redirect is not None:
            return refresh_redirect

        # #2791: no session is opened without the browser that started the
        # sign-in, whatever happened to a Profile intent since the first check.
        if browser_hash is None:
            return _other_browser_refusal(
                "google", state, request, flow_record=flow.record, host_profile=host_profile
            )

        # 5. Create session
        # Note on key naming:
        # - "sub" is OAuth2/OpenID Connect standard (RFC 7519) for user identifier
        # - "user_id" is Kagura Memory Cloud's internal standard used across:
        #   * Memory API endpoints (user_id parameter)
        #   * API Key authentication (returns user_id)
        #   * OAuth2 token authentication (returns user_id)
        #   * MCP authentication (uses user_id)
        #
        # Both keys are included for:
        # - OAuth2 standard compliance ("sub" for audit/debugging)
        # - Internal API compatibility ("user_id" for consistent access)
        #
        # The value is the same: the id of the account that owns this Google
        # identity — its sub, unless the identity is linked to another
        # account (#517, #1805).

        # #1488: "add another account" keeps the CURRENT session and appends to
        # it; a normal login mints a fresh one.
        #
        # Read BEFORE the #114 invalidation below, which needs to know which
        # session it must not destroy. The earlier ordering — invalidate, then
        # read the intent — was wrong whenever the returning identity was
        # ALREADY in the caller's container: `delete_user_sessions` matches by
        # membership and deletes whole containers, so it wiped the session this
        # flow exists to append to, taking every other signed-in account with
        # it. Re-adding is a supported, tested operation (see
        # `SessionManager.add_account`), and `prompt=consent` means a user with
        # one account at the IdP hits it every time.
        #
        # An intent that cannot be honoured must NOT fall through to
        # create_session: that replaces the cookie and discards every other
        # account already signed in, which is the opposite of what was asked.
        intent, add_to_session, active = _take_add_account_intent(state, request)
        if intent == "unusable":
            return _oauth_error_redirect("google", "add_account_failed", host_profile=host_profile)
        # #3162: before the sweep below, so a refusal deletes nothing.
        if intent == "add" and not await _session_may_add_account(active):
            return _oauth_error_redirect("google", "add_account_failed", host_profile=host_profile)

        if intent != "none" and host_profile != DEFAULT_PROFILE_ID:
            # #3389: an additional profile holds one account per session.
            return _oauth_error_redirect("google", "add_account_failed", host_profile=host_profile)

        # #3379: what allows the session write below, whichever branch makes it.
        # #3389: before the sweep, so a refusal signs nobody out.
        session_grant = await decide_session_grant(owner_id, host_profile=host_profile)

        # Issue #114: Invalidate old sessions before creating new one
        # This prevents session fixation attacks and ensures only one active session per user
        #
        # #1488: every OTHER session for this identity still goes — #114 is
        # unchanged. Only the container being added to is spared.
        deleted_count = _session_manager.delete_user_sessions(
            owner_id, exclude_session_id=add_to_session, host_profile=host_profile
        )
        if user_info["sub"] != owner_id and not await _account_exists(user_info["sub"]):
            # #1805: sessions opened before the fix were keyed by the sub.
            # #1875: not when that sub is a live account's own ``user_id``.
            deleted_count += _session_manager.delete_user_sessions(
                user_info["sub"],
                exclude_session_id=add_to_session,
                host_profile=host_profile,
            )
        if deleted_count > 0:
            logger.info(
                f"Invalidated {deleted_count} old session(s) for account={owner.account_id}"
            )

        # #1875: the owning account's name and picture when the identity is
        # linked to another account, the provider's otherwise.
        session_name, session_picture = _session_profile(owner, user_info)
        session_data = {
            "sub": owner_id,  # OAuth2 standard: user identifier
            "user_id": owner_id,  # Internal API: same value for compatibility
            "email": owner_email,
            "name": session_name,
            "picture": session_picture,
            "role": role.value,
        }

        # #1818: what this sign-in proves for an identity link. Only a
        # link-proof flow asked Google for auth_time; a missing or unverifiable
        # one proves nothing (fail closed).
        auth_time = None
        if link_proof:
            auth_time = await _run_google_sync(
                google.verified_auth_time, credentials, user_info["sub"]
            )
            if auth_time is None:
                logger.warning("link_proof_auth_time_missing", provider="google")
        # #1875: a provider attached inside the link window proves nothing yet.
        can_prove = _identity_can_prove(owner, user_info["sub"])
        if not can_prove:
            logger.info("link_proof_provider_recently_attached", provider="google")
        proven_at = _oauth_proven_at(auth_time) if can_prove else None
        # #1833: what to tell the Linked accounts page when this sign-in proved
        # nothing (None when it did, or when the operator counts sign-ins).
        link_proof_result = None
        if link_proof:
            link_proof_result = (
                _link_proof_result(auth_time) if can_prove else _LINK_PROOF_RECENT_PROVIDER
            )

        if intent == "add" and add_to_session:
            if not _session_manager.add_account(
                add_to_session,
                session_data,
                proven_at=proven_at,
                amr="oauth",
                expected_profile=host_profile,
                grant=session_grant,
            ):
                # The session died between the check and the write. Refuse for
                # the same reason — better a retryable error than a silent loss.
                logger.warning("add_account_write_failed")
                return _oauth_error_redirect(
                    "google", "add_account_failed", host_profile=host_profile
                )
            session_id = add_to_session
            logger.info(f"Added account to existing session: account={owner.account_id}")
        else:
            session_id = _session_manager.create_session(
                session_data,
                proven_at=proven_at,
                amr="oauth",
                host_profile=host_profile,
                grant=session_grant,
            )

        # Issue #212: Auto-create personal workspace on first login
        # Skip if user has pending invitations (they'll get workspace via invitation)
        # #3389: the personal workspace belongs to the default host profile.
        if host_profile == DEFAULT_PROFILE_ID:
            try:
                async for db in get_db():
                    from services.invitation_service import InvitationService

                    invitation_service = InvitationService(db)

                    # Check for pending invitations
                    pending_invites = await invitation_service.get_pending_invitations_for_email(
                        email=owner_email
                    )
                    # #2785: addressed invitations are accepted by a verified address
                    # only; only then do they stand in for the personal workspace.
                    if pending_invites and not await invitation_service.account_address_verified(
                        owner_id
                    ):
                        pending_invites = []

                    if pending_invites:
                        # Issue #276: Skip personal workspace creation if user has pending invitations
                        # Note: If user never accepts invitations, they'll have 0 workspaces.
                        # WorkspaceGuard will redirect to /workspace/dashboard where they can create one manually.
                        logger.info(
                            f"account={owner.account_id} has {len(pending_invites)} pending "
                            f"invitation(s), "
                            f"skipping personal workspace auto-creation"
                        )
                    else:
                        # No pending invitations - create personal workspace
                        workspace_service = WorkspaceService(db)
                        await workspace_service.ensure_personal_workspace(
                            user_id=owner_id,
                            email=owner_email,
                        )
                    break  # Exit async for loop
            except Exception as e:
                logger.error(
                    f"Error ensuring personal workspace for account={owner.account_id}: {e}",
                    exc_info=True,
                )
                # Non-blocking: User can create workspace manually if auto-creation fails
        # #3400: an additional profile has a workspace of its own. Never raises.
        await _prepare_profile_workspace(owner_id, host_profile=host_profile)

        # 6. Set HttpOnly cookie and redirect
        # Issue #102: Restore return_to from Redis if exists
        return_to_url = None
        if _session_manager:
            return_to_url = _session_manager._redis.get(f"oauth2_return_to:{state}")
            if return_to_url:
                # Delete after use (one-time)
                _session_manager._redis.delete(f"oauth2_return_to:{state}")

        # Issue #776: server-side validation of the Redis-sourced return_to
        # (CWE-601 defense-in-depth). See _safe_redirect_url docstring.
        redirect_url = _safe_redirect_url(return_to_url, host_profile=host_profile)
        # #1833: only the page that asked for the proof reads the result, so
        # it rides on a return_to that passed validation — never on the
        # dashboard fallback.
        if link_proof_result and redirect_url != _safe_redirect_url(
            None, host_profile=host_profile
        ):
            redirect_url = _with_link_proof_result(redirect_url, link_proof_result)

        redirect = RedirectResponse(url=redirect_url, status_code=303)
        # Issue #115: Cookie name changed from 'session_id' to 'kagura_session'.
        #
        # #1487: use the shared helper instead of open-coding set_cookie. This
        # site hardcoded `secure=False` behind a comment saying it should be
        # True in production, so the session cookie from an OAuth login shipped
        # WITHOUT the Secure attribute over HTTPS, while the password/MFA path
        # set it correctly. Funnelling every login through one writer removes
        # the divergence — and gives multi-account (#1488) a single place to
        # change.
        _set_session_cookie(redirect, session_id)
        # #1769: alert the owner when this browser has not signed in before.
        await _note_provider_sign_in(
            request, redirect, provider="google", idp_sub=user_info["sub"], method="Google"
        )
        await sign_in_records.record_success(
            request,
            user_id=owner_id,
            method="google",
            added_to_session=intent == "add" and bool(add_to_session),
        )

        # #3202: the internal account id, never the address or the IdP sub.
        logger.info(
            f"OAuth2 login successful: account={owner.account_id} provider=google role={role}"
        )

        return redirect

    except HostProfileAccessRefusedError:
        # #3389: no sweep and no session; the flow ends here.
        _drop_state_bound_keys(state)
        return _oauth_error_redirect("google", "profile_not_allowed", host_profile=host_profile)
    except HostProfileAccessUnavailableError:
        return _oauth_error_redirect("google", "oauth_failed", host_profile=host_profile)
    except UnlinkedProviderSignInError:
        # The identity has no link row (its account removed this sign-in
        # method): no session, a banner that says so.
        return _oauth_error_redirect("google", "provider_unlinked", host_profile=host_profile)
    except ProviderLinkConfirmable as exc:
        # #2786: the same answer as email_in_use; a confirmation may be mailed.
        return await _offer_link_confirmation(
            request=request,
            state=state,
            provider="google",
            user_info=user_info,
            exc=exc,
            browser_hash=browser_hash,
            link_proof=link_proof,
            host_profile=host_profile,
        )
    except ConflictError:
        return _email_in_use_redirect(host_profile=host_profile)
    except SQLAlchemyError:
        # #1381: this route only ever renders in a browser mid-login, so the
        # app-wide SQLAlchemyError→503 JSON handler (correct for API routes)
        # is a dead-end here. The error log keeps the outage visible to
        # log-based alerting; every API route still surfaces the 503.
        logger.error("oauth_callback_db_error", provider="google", exc_info=True)
        return _oauth_error_redirect("google", "oauth_failed", host_profile=host_profile)
    except Exception as e:
        # #1381: exchange/userinfo/session failures redirect instead of the
        # former 401 JSON. The internal exception text stays in the log only.
        logger.error(f"OAuth2 callback failed: {e}")
        return _oauth_error_redirect("google", "oauth_failed", host_profile=host_profile)


@router.post("/logout")
async def logout(
    request: Request,
    response: Response,
    scope: Literal["current", "all"] = Query(
        "all",
        description=(
            "'all' ends the whole browser session (every signed-in account). "
            "'current' signs out only the active account, leaving the others."
        ),
    ),
):
    """Sign out — either the active account, or every account (#1488 Phase 4).

    Issue #93-2: Implement proper logout
    Issue #115: Cookie name changed from 'session_id' to 'kagura_session'

    Once one session can hold several accounts, "log out" stops having a single
    meaning, and the two meanings are not interchangeable: ending the session
    when the user meant "sign out of this one" evicts accounts they never
    touched, and the reverse leaves them signed in when they asked not to be.
    `scope` names which one is intended.

    **The default is ``all``**, so every existing caller — and any older
    frontend still deployed during a rollout — keeps the exact behaviour it had
    before this route learned about accounts.

    Carried as a query parameter rather than a body: `apiClient.post()` sends
    `Content-Type: application/json` with no body when called without one, and
    a body-typed parameter makes that pairing a parsing edge case for no gain.
    `/auth/login?return_to=` and `/auth/google/login?add_account=1` in this same
    router already read state-changing input this way.

    Deliberately NOT behind an auth dependency, as before. Logging out with an
    expired session must succeed rather than 401 — the user's intent is already
    satisfied, and a client that cannot log out of a dead session is stuck.

    Returns ``session_ended`` because the caller's next move depends on it:
    False means another account is now active and the page should be reloaded
    as them; True means go to /login. Two paths reach True with
    ``scope="current"`` — the active account was the last one, and the removal
    could not be completed. The second is a deliberate fail-safe: refusing to
    remove one account is not a reason to leave the user signed in as it, so it
    degrades to a full sign-out, which always satisfies the request.

    Example:
        POST /auth/logout
        Cookie: kagura_session=...
        Response: {"success": true, "scope": "all", "session_ended": true}
        Set-Cookie: kagura_session=; Max-Age=0
    """
    if not _session_manager:
        raise HTTPException(status_code=500, detail="Session manager not initialized")

    host_profile = request_profile_id(request)
    if host_profile != DEFAULT_PROFILE_ID:
        # #3401: a start of the profile that waits for its confirmation ends
        # with the sign-out too: this browser forgets the ticket.
        clear_start_cookie(response)

    # Read session_id from cookie (Issue #115: renamed to kagura_session)
    session_id = request.cookies.get(SESSION_COOKIE_NAME)

    if not session_id:
        # Nothing to end. Idempotent success — see the docstring.
        return {
            "success": True,
            "scope": scope,
            "session_ended": True,
            "message": "Logged out successfully",
        }

    # #3402: a sign-out ends only a session of the host profile the request
    # came in on. A cookie that names a session of another profile ends
    # nothing: the record stays as it is, and the answer and the cleared
    # cookie are those of a session that is already gone.
    if scope == "current":
        active = _session_manager.get_session(
            session_id, update_access=False, expected_profile=host_profile
        )
        account_id = (active.get("user_id") or active.get("sub")) if active else None

        # No account_id means the session is already gone or unusable; that is
        # not a failure, it just leaves nothing to remove and the full sign-out
        # below is exactly right.
        if account_id:
            if _session_manager.remove_account(session_id, str(account_id)):
                # `remove_account` deletes the whole session when it removed the
                # last account, so a surviving record is what distinguishes
                # "switched to the remaining account" from "that was the last
                # one". Ask, rather than assume, so this stays correct if the
                # promotion rule ever changes.
                remaining = _session_manager.get_session(
                    session_id, update_access=False, expected_profile=host_profile
                )
                if remaining:
                    logger.info(f"Signed one account out of session {session_id[:8]}...")
                    # The session lives on, so the cookie MUST survive — clearing
                    # it here would strand the remaining accounts in Redis and
                    # log the user out anyway, which is the bug this branch
                    # exists to prevent.
                    return {
                        "success": True,
                        "scope": "current",
                        "session_ended": False,
                        "active_user_id": answered_account_id(
                            host_profile, remaining.get("user_id") or remaining.get("sub")
                        ),
                        "message": "Signed out of the active account",
                    }
            else:
                logger.warning(
                    f"Falling back to a full sign-out for session {session_id[:8]}...: "
                    "the active account could not be removed"
                )

    # Full sign-out: `scope="all"`, the last account, or the fail-safe above.
    _session_manager.delete_session(session_id, expected_profile=host_profile)
    logger.info(f"User logged out: session={session_id[:8]}...")
    response.delete_cookie(key=SESSION_COOKIE_NAME, path="/")

    return {
        "success": True,
        "scope": scope,
        "session_ended": True,
        "message": "Logged out successfully",
    }


class AccountSwitchRequest(BaseModel):
    """Which already-signed-in account to make active (#1488)."""

    user_id: str = Field(..., min_length=1, max_length=255)


# --- adding a second account to an existing session (#1488 Phase 2/3) -------
#
# A normal login REPLACES: it deletes the user's old sessions and mints a new
# cookie. To sign a second account into the SAME browser session we need a
# login that ADDS instead, or the switcher can never have anything to switch
# between.
#
# The intent travels the same way `return_to` does — a short-lived Redis key
# beside the CSRF state — but it stores the SESSION ID it is allowed to add to,
# and the callback additionally requires the request's cookie to still match
# that id. State alone is therefore not enough: the callback must come from the
# browser that actually holds the session, so a leaked state cannot graft an
# account onto someone else's session.
_ADD_ACCOUNT_KEY = "oauth2_add_to_session:{state}"
_ADD_ACCOUNT_TTL = 300


def _remember_add_account_intent(state: str, session_id: str) -> None:
    """Record that this OAuth flow should ADD to ``session_id``."""
    if _session_manager:
        _session_manager._redis.setex(
            _ADD_ACCOUNT_KEY.format(state=state), _ADD_ACCOUNT_TTL, session_id
        )


class AddAccountIntent(NamedTuple):
    """What ``_take_add_account_intent`` found (#1488, #3162)."""

    status: str
    session_id: str | None
    # The session's active identity as read for the liveness check, so the
    # callback can take its verdict without reading the session again.
    active: dict[str, Any] | None = None


def _take_add_account_intent(state: str, request: Request) -> AddAccountIntent:
    """Classify this callback: normal login, add-to-session, or refuse.

    Returns ``(status, session_id, active)`` where status is one of:

    - ``"none"``     — no intent recorded; this is an ordinary login.
    - ``"add"``      — append to ``session_id``.
    - ``"unusable"`` — an intent WAS recorded but cannot be honoured.

    The three-way answer is load-bearing. Collapsing "unusable" into "none"
    makes the caller mint a fresh session, which REPLACES the cookie and
    silently discards every other account already signed in — the exact
    outcome someone asking to *add* an account must not get. Two-valued, that
    bug is invisible; named, the caller cannot fall into it.

    Consumes the key on every path — an intent is single-use, like the state.
    """
    if not _session_manager:
        return AddAccountIntent("none", None)
    key = _ADD_ACCOUNT_KEY.format(state=state)
    intended = _session_manager._redis.get(key)
    if not intended:
        return AddAccountIntent("none", None)
    _session_manager._redis.delete(key)

    # Possession of `state` is not authority: the callback must arrive from the
    # browser that actually holds the session. A session of another host
    # profile is not this browser's session here (#3374).
    cookie_session = request.cookies.get(SESSION_COOKIE_NAME)
    if not cookie_session or cookie_session != intended:
        logger.warning("add_account_intent_rejected_cookie_mismatch")
        return AddAccountIntent("unusable", None)
    active = _session_manager.get_session(
        cookie_session, update_access=False, expected_profile=request_profile_id(request)
    )
    if active is None:
        logger.warning("add_account_intent_rejected_dead_session")
        return AddAccountIntent("unusable", None)
    return AddAccountIntent("add", cookie_session, active)


async def _session_may_add_account(active: dict[str, Any] | None) -> bool:
    """Whether the session's active identity may grow the session (#3162).

    An account is added only from a session whose active identity is full
    under the sign-in policy: a session held at the gate (or asked to sign in
    again, or whose check failed) must not gain an account through the
    public callback. With the mode off and password sign-in on this reads
    settings only.
    """
    if not verdict_needed():
        return True
    verdict = await session_verdict(active)
    if verdict.full:
        return True
    logger.warning("add_account_refused_gated_session", verdict=verdict.verdict)
    return False


# --- Identity-link proof (#1818) -------------------------------------------
#
# An identity link asks both accounts to have proved their credential within a
# few minutes (#1803). An OAuth round trip is not such a proof on its own: a
# browser that still holds a provider session completes it without a password.
# A sign-in started with ``link_proof=1`` asks Google for ``auth_time`` (the
# last time the person actually authenticated there) and the callback records
# that time, read from the verified ID token, as the account's proof. Google
# cannot be made to re-authenticate (no ``prompt=login``, no ``max_age``), so a
# stale ``auth_time`` is recorded as it is and the link refuses it. GitHub
# reports no authentication time at all, so a GitHub sign-in proves nothing —
# unless the operator turns ``IDENTITY_LINK_ALLOW_OAUTH_SIGNIN_PROOF`` on,
# which brings back the #1803 rule (the sign-in itself counts).
_LINK_PROOF_KEY = "oauth2_link_proof:{state}"
_LINK_PROOF_TTL = 300  # same lifetime as oauth2_state:{state}


def _remember_link_proof_intent(state: str) -> None:
    """Mark this OAuth flow as a sign-in meant to prove an account."""
    if _session_manager:
        _session_manager._redis.setex(_LINK_PROOF_KEY.format(state=state), _LINK_PROOF_TTL, "1")


def _take_link_proof_intent(state: str) -> bool:
    """Whether this flow asked for a proof. Single-use, like the state."""
    if not _session_manager:
        return False
    key = _LINK_PROOF_KEY.format(state=state)
    value = _session_manager._redis.get(key)
    _session_manager._redis.delete(key)
    return value == "1"


# A proof that would expire before the page can use it is reported as stale:
# the browser still has to follow the redirect and load the Linked accounts
# card, and the link itself is a further click away.
_LINK_PROOF_HEADROOM = timedelta(minutes=1)


# #1875: the proof was refused because the provider that signed in was attached
# to the account inside the link window (see ``_identity_can_prove``). Reported
# whatever the operator's setting: the sign-in proved nothing either way.
_LINK_PROOF_RECENT_PROVIDER = "recent_provider"


def _link_proof_result(auth_time: datetime | None) -> str | None:
    """Why a link-proof sign-in proved nothing, for the page that asked (#1833).

    ``"unproved"``: Google sent no usable ``auth_time`` (the OAuth app is not
    Verified, or Session age claims is off — the operator's side). ``"stale"``:
    it did, but the person authenticated with Google too long ago for the link
    window, counting the time the page needs to come back and act on it (sign
    out of Google and in again). None when the proof stands, or when the
    operator counts the sign-in itself (see ``_oauth_proven_at``).

    A stale time is the ordinary case — Google's ``auth_time`` is usually hours
    old — so it is logged at info; the missing claim, an operator-side setup
    gap, keeps its warning in the caller.
    """
    from config.settings import get_settings

    if get_settings().identity_link_allow_oauth_signin_proof:
        return None
    if auth_time is None:
        return "unproved"
    if utcnow() - auth_time > IDENTITY_LINK_SIGN_IN_WINDOW - _LINK_PROOF_HEADROOM:
        logger.info("link_proof_auth_time_stale", provider="google")
        return "stale"
    return None


def _with_link_proof_result(url: str, result: str) -> str:
    """``url`` with ``link_proof=<result>`` added to its query (#1833).

    Merges with any query the page already carries (``?tab=…``) instead of
    appending a second ``?`` (#218).
    """
    from urllib.parse import parse_qsl, urlencode, urlsplit, urlunsplit

    parts = urlsplit(url)
    # Replace, never stack: a return_to that still carries last round's result
    # (a retry started before the page stripped it) must not win the read.
    query = [
        (key, value)
        for key, value in parse_qsl(parts.query, keep_blank_values=True)
        if key != "link_proof"
    ]
    query.append(("link_proof", result))
    return urlunsplit(parts._replace(query=urlencode(query)))


def _oauth_proven_at(auth_time: datetime | None) -> datetime | None:
    """The proof an OAuth sign-in leaves on the session (#1818).

    The provider's authentication time when it gave one, nothing otherwise —
    unless the operator counts the sign-in itself, which then always wins.
    """
    from config.settings import get_settings

    if get_settings().identity_link_allow_oauth_signin_proof:
        # The operator counts the sign-in itself; a provider time can only
        # be older, so it never makes the proof weaker than that.
        return utcnow()
    return auth_time


# --- carrying a closed-beta invite across the OAuth round trip (#1581) -------
#
# ``GET /auth/{provider}/login?invite=<token>`` travels the same way `return_to`
# does — a short-lived Redis key beside the CSRF state — so no new cookie is
# needed and multi-origin deployments (API and frontend on different hosts) work
# unchanged. Only ``sha256_hex(token)`` is stored: the plaintext never rests in
# Redis, and the callback (and everything downstream of it) only ever sees the
# hash. Both providers go through these two helpers so they cannot diverge.
_BETA_INVITE_KEY = "oauth2_beta_invite:{state}"
_BETA_INVITE_TTL = 300  # same lifetime as oauth2_state:{state}
_BETA_INVITE_TOKEN_RE = re.compile(BETA_INVITE_TOKEN_PATTERN)
_SHA256_HEX_RE = re.compile(SHA256_HEX_PATTERN)


def _remember_beta_invite(state: str, invite: str | None) -> None:
    """Bind the hash of an ``invite=`` token to this OAuth flow's ``state``.

    A malformed or over-long value is ignored, not an error: the login proceeds
    and the signup gate decides. With ``ENABLE_BETA_INVITES=false`` the
    parameter is inert — nothing is hashed, nothing is stored.

    Never logs ``invite``: it is a credential.
    """
    from config.settings import get_settings

    if not invite or not _session_manager:
        return
    if not get_settings().enable_beta_invites:
        return
    if not _BETA_INVITE_TOKEN_RE.fullmatch(invite):
        return
    _session_manager._redis.setex(
        _BETA_INVITE_KEY.format(state=state), _BETA_INVITE_TTL, sha256_hex(invite)
    )


def _take_beta_invite_hash(state: str) -> str | None:
    """Read-and-delete the invite hash bound to ``state`` (single-use, like it).

    Call only AFTER the CSRF state check has passed. Consumes the key on every
    path; returns the hash only when the feature is still on and the stored
    value really is a sha256 hex digest, so nothing else can reach the gate.
    """
    from config.settings import get_settings

    if not _session_manager:
        return None
    key = _BETA_INVITE_KEY.format(state=state)
    token_hash = _session_manager._redis.get(key)
    if not token_hash:
        return None
    _session_manager._redis.delete(key)
    if not get_settings().enable_beta_invites:
        return None
    if not isinstance(token_hash, str) or not _SHA256_HEX_RE.fullmatch(token_hash):
        return None
    return token_hash


# --- carrying the accepted terms version across the OAuth round trip (#1665) --
#
# ``GET /auth/{provider}/login?accepted_terms=<version>`` travels exactly like
# the invite above: a short-lived Redis key beside the CSRF state, read and
# deleted by the callback after the state check. The value is the version string
# the sign-in page showed (not a credential), limited to the TERMS_VERSION
# shape. While TERMS_VERSION is empty the parameter is inert.
_ACCEPTED_TERMS_KEY = "oauth2_accepted_terms:{state}"
_ACCEPTED_TERMS_TTL = 300  # same lifetime as oauth2_state:{state}


def _sign_in_terms_version(host_profile: str) -> str | None:
    """The terms version a sign-up on this host profile must accept, or None (#3389).

    The current version on the default profile; the entry's own version on an
    additional one (empty there means no terms step).
    """
    if host_profile == DEFAULT_PROFILE_ID:
        return current_terms_version()
    entry = profile_entry(host_profile)
    return (entry.terms_version or None) if entry is not None else None


def _remember_accepted_terms(
    state: str, accepted_terms: str | None, *, host_profile: str = DEFAULT_PROFILE_ID
) -> None:
    """Bind the terms version the person agreed to to this OAuth ``state``.

    A malformed value is ignored, not an error — the callback then sees no
    acceptance, which refuses a new account and changes nothing for an existing
    one. Whether the value is the *current* version is decided in the callback,
    so a version bump inside the 5-minute window cannot slip an old one through.
    """
    if not accepted_terms or not _session_manager:
        return
    if _sign_in_terms_version(host_profile) is None:
        return
    if not TERMS_VERSION_RE.fullmatch(accepted_terms):
        return
    _session_manager._redis.setex(
        _ACCEPTED_TERMS_KEY.format(state=state), _ACCEPTED_TERMS_TTL, accepted_terms
    )


def _take_accepted_terms(state: str, *, host_profile: str = DEFAULT_PROFILE_ID) -> str | None:
    """Read-and-delete the accepted terms version bound to ``state``.

    Call only AFTER the CSRF state check has passed. Consumes the key on every
    path; returns ``None`` when the feature is off or the stored value does not
    have the version shape.
    """
    if not _session_manager:
        return None
    key = _ACCEPTED_TERMS_KEY.format(state=state)
    value = _session_manager._redis.get(key)
    if not value:
        return None
    _session_manager._redis.delete(key)
    if _sign_in_terms_version(host_profile) is None:
        return None
    if not isinstance(value, str) or not TERMS_VERSION_RE.fullmatch(value):
        return None
    return value


# --- carrying the sign-in page's language and time zone (#2700) --------------
#
# ``GET /auth/{provider}/login?locale=<en|ja>&timezone=<IANA name>`` travels
# like ``accepted_terms`` above: a short-lived Redis key beside the CSRF state,
# read and deleted by the callback after the state check, and handed to
# ``ensure_user``, which applies it to a NEW account only. Each value is
# validated when stored and again when read; an invalid one is dropped on its
# own. Application logs never record them (a time zone is a coarse location
# signal); the server's access log does record the request line, query string
# included, as it does for any GET.
_SIGNUP_PREFS_KEY = "oauth2_signup_prefs:{state}"
_SIGNUP_PREFS_TTL = 300  # same lifetime as oauth2_state:{state}


def _remember_signup_prefs(
    state: str,
    locale: str | None,
    timezone: str | None,
    *,
    announcement: SignupAnnouncementConsent | None = None,
) -> None:
    """Bind the sign-in page's language and time zone to this OAuth ``state``.

    Stores ``{"locale": ..., "timezone": ...}`` with an invalid value as
    ``null``; stores nothing when neither value is valid and there is no
    announcement answer. #2761: a resolved announcement-email answer adds
    ``"announcement": {"value": <bool>, "version": <wording version>}``; without
    one the JSON is exactly what it was before.
    """
    if not _session_manager:
        return
    valid_locale = locale if is_valid_locale(locale) else None
    valid_timezone = timezone if is_valid_timezone(timezone) else None
    if valid_locale is None and valid_timezone is None and announcement is None:
        return
    payload: dict[str, Any] = {"locale": valid_locale, "timezone": valid_timezone}
    if announcement is not None:
        payload["announcement"] = {
            "value": announcement.value,
            "version": announcement.wording_version,
        }
    _session_manager._redis.setex(
        _SIGNUP_PREFS_KEY.format(state=state),
        _SIGNUP_PREFS_TTL,
        json.dumps(payload),
    )


class SignupPrefsBundle(NamedTuple):
    """What the sign-up carrier held: language, time zone and, #2761, the
    announcement-email opt-in. Each is ``None`` when absent or no longer valid."""

    locale: str | None
    timezone: str | None
    announcement: SignupAnnouncementConsent | None


def _take_signup_bundle(state: str) -> SignupPrefsBundle:
    """Read-and-delete everything the sign-up carrier bound to ``state``.

    Call only AFTER the CSRF state check has passed. Consumes the key on every
    path; a value that is not valid any more (or JSON that is not the stored
    shape) comes back as ``None``. The announcement answer is re-validated
    (feature still on, wording version still current).
    """
    empty = SignupPrefsBundle(None, None, None)
    if not _session_manager:
        return empty
    key = _SIGNUP_PREFS_KEY.format(state=state)
    raw = _session_manager._redis.get(key)
    if raw is None:
        return empty
    _session_manager._redis.delete(key)
    try:
        prefs = json.loads(raw)
    except (TypeError, ValueError):
        return empty
    if not isinstance(prefs, dict):
        return empty
    locale = prefs.get("locale")
    timezone = prefs.get("timezone")
    stored = prefs.get("announcement")
    announcement = (
        resolve_signup_consent(stored.get("value"), stored.get("version"))
        if isinstance(stored, dict)
        else None
    )
    return SignupPrefsBundle(
        locale if is_valid_locale(locale) else None,
        timezone if is_valid_timezone(timezone) else None,
        announcement,
    )


def _take_signup_prefs(state: str) -> tuple[str | None, str | None]:
    """Read-and-delete the ``(locale, timezone)`` bound to ``state``.

    Call only AFTER the CSRF state check has passed. Consumes the key on every
    path; a value that is not valid any more (or JSON that is not the stored
    shape) comes back as ``None``. See :func:`_take_signup_bundle`.
    """
    bundle = _take_signup_bundle(state)
    return bundle.locale, bundle.timezone


# --- the announcement-email opt-in on the sign-in page (#2761) ---------------
#
# ``announcement_emails=<true|false>&announcement_consent_version=<v>`` on the
# login URL is the answer to the unchecked-by-default checkbox the sign-up
# screens show while ANNOUNCEMENT_EMAILS_ENABLED is on. It rides in the
# signup-prefs carrier above and is recorded only when the sign-in creates the
# account. Anyone can publish a login link with these parameters, so an answer
# that did not come from a click on this service's own page is dropped: with
# Fetch Metadata, only a same-origin or same-site navigation counts (browsers
# that send no ``Sec-Fetch-Site`` are taken at their word).
_SAME_SITE_FETCH = frozenset({"same-origin", "same-site"})


def _same_site_navigation(request: Request) -> bool:
    """Whether the request came from this site's own page (or an old browser)."""
    site = request.headers.get("sec-fetch-site")
    return site is None or site in _SAME_SITE_FETCH


def _signup_announcement_from_query(
    request: Request, value: str | None, version: str | None
) -> SignupAnnouncementConsent | None:
    """The opt-in answer to carry, or ``None`` to carry nothing.

    ``value`` must be exactly ``true`` or ``false``; the rest is
    :func:`services.announcement_consent_service.resolve_signup_consent`.
    """
    if value is None:
        return None
    parsed = {"true": True, "false": False}.get(value)
    if parsed is None:
        return None
    if not _same_site_navigation(request):
        return None
    return resolve_signup_consent(parsed, version)


def _announcement_for_browser(
    announcement: SignupAnnouncementConsent | None, browser_hash: str | None
) -> SignupAnnouncementConsent | None:
    """The carried answer the callback may record, given the #2786 binding.

    A missing ``Sec-Fetch-Site`` header is taken at its word on ``/login``,
    and ``/login`` without ``return_to`` hands the authorization URL back as
    JSON, so the request that stored the answer need not be the browser that
    finishes the sign-in. A ``yes`` is kept only when the callback runs in the
    browser that ran ``/login`` (its nonce cookie matches the flow binding);
    otherwise nothing is recorded. A ``no`` is kept either way.
    """
    if announcement is None or not announcement.value or browser_hash is not None:
        return announcement
    return None


async def _identity_exists(provider: str, idp_sub: str, email: str) -> bool:
    """Whether ``ensure_user`` would NOT create a new account here (#1665).

    Mirrors every branch of ``RoleManager.ensure_user`` that ends without an
    insert:

    - the ``(provider, oauth_sub)`` link row — a returning user;
    - a ``users`` row whose ``user_id`` is the sub — an identity with no link
      row, whose account removed this sign-in method: ensure_user's
      IntegrityError retry refuses it (``/login?error=provider_unlinked``)
      rather than creating anything, and that answer must not be masked by
      ``terms_required`` either;
    - a ``users`` row holding ``email`` in any letter case — ensure_user
      links to it or raises ``ConflictError`` (``/login?error=email_in_use``),
      regardless of ``email_verified``, never inserting (#1734). Treating it as
      "not new" keeps that pre-#1665 answer instead of masking it with
      ``terms_required``; no account is created either way.
    """
    from auth.roles import address_holder_clause
    from models.auth import UserOAuthProvider

    exists = False
    async for db in get_db():
        link = await db.execute(
            select(UserOAuthProvider.user_id)
            .where(UserOAuthProvider.provider == provider, UserOAuthProvider.oauth_sub == idp_sub)
            .limit(1)
        )
        if link.scalar_one_or_none() is not None:
            exists = True
        else:
            # #1734: the address in any letter case — ensure_user links to
            # its holder or refuses, never inserts.
            existing = await db.execute(
                select(User.user_id)
                .where(or_(User.user_id == idp_sub, address_holder_clause(email)))
                .limit(1)
            )
            exists = existing.scalar_one_or_none() is not None
        break
    return exists


def _invite_terms_bounce(
    invite: str | None, accepted_terms: str | None, return_to: str | None
) -> RedirectResponse | None:
    """Send an invite sign-up without the current terms back to its /join page.

    The callback only ever sees the invite's hash, so a sign-up it refuses can
    only be sent to the generic ``/login`` — where the invite is gone. The
    login endpoint still holds the token the browser sent (it is in this
    request's own URL), so an invite flow that is going to be refused is
    stopped here instead, before any state is written or the IdP is visited:
    back to ``/join/{token}?error=terms_required``, which shows the banner and
    the checkbox with the current version. Only for a browser flow
    (``return_to`` present — /join always sends one), only with the invite
    feature on and a well-formed token; ``return_to`` rides along when it
    passes ``_safe_redirect_url`` unchanged. The token is never logged.

    An existing user following a /join link with stale terms is bounced too —
    harmless: the page they land on asks for the current version.
    """
    from urllib.parse import quote

    from config.settings import get_settings

    current = current_terms_version()
    if current is None or accepted_terms == current:
        return None
    if not invite or not return_to or not get_settings().enable_beta_invites:
        return None
    if not _BETA_INVITE_TOKEN_RE.fullmatch(invite):
        return None
    frontend_url = frontend_base_url(strip_trailing_slash=True)
    url = f"{frontend_url}/join/{quote(invite, safe='')}?error=terms_required"
    if _safe_redirect_url(return_to) == return_to:
        url += f"&return_to={quote(return_to, safe='')}"
    return RedirectResponse(url, status_code=303)


def _terms_required_redirect(
    provider: str, return_to: str | None, *, host_profile: str = DEFAULT_PROFILE_ID
) -> RedirectResponse:
    """Send a refused sign-up back to the login page (#1665).

    ``error=terms_required`` is a fixed token the login page maps to an i18n'd
    banner, like ``registration_disabled``. The flow's own ``return_to`` is kept
    when it passes ``_safe_redirect_url`` unchanged, so agreeing and signing in
    again resumes where the person was going. The base is the fixed origin of
    the host profile, ``FRONTEND_URL`` on the default one (CWE-601).
    """
    from urllib.parse import quote

    frontend_url = _front_origin(host_profile)
    url = f"{frontend_url}/login?error=terms_required&provider={quote(provider, safe='')}"
    if return_to and _safe_redirect_url(return_to, host_profile=host_profile) == return_to:
        url += f"&return_to={quote(return_to, safe='')}"
    return RedirectResponse(url, status_code=303)


async def _terms_refusal(
    *,
    provider: str,
    idp_sub: str,
    email: str,
    accepted_terms: str | None,
    state: str,
    host_profile: str = DEFAULT_PROFILE_ID,
) -> RedirectResponse | None:
    """Refuse to create an account for a sign-up without the current terms.

    The current terms are those of ``host_profile`` (``_sign_in_terms_version``).
    Returns ``None`` (proceed) when that version is empty, when the flow
    carried the current version, or when the identity already has an account —
    an existing user with a missing or stale acceptance signs in normally and
    is asked to accept in the web UI. Otherwise nothing is created: the flow's
    remaining state-bound keys are dropped and the browser goes back to
    ``/login?error=terms_required``.
    """
    current = _sign_in_terms_version(host_profile)
    if current is None or accepted_terms == current:
        return None
    if await _identity_exists(provider, idp_sub, email):
        return None

    logger.info(
        "oauth_signup_refused_terms_not_accepted",
        provider=provider,
        state_hash=_state_hash(state),
    )
    # delete-on-read: this flow ends here, so nothing bound to its state may
    # linger for the TTL.
    redis = _session_manager._redis if _session_manager else None
    return_to = redis.get(f"oauth2_return_to:{state}") if redis is not None else None
    _drop_state_bound_keys(state)
    return _terms_required_redirect(provider, return_to, host_profile=host_profile)


# The providers whose identities live in ``user_oauth_providers`` (#517): for
# them a link row is the only thing that binds an identity to an account.
_LINK_ROW_PROVIDERS = frozenset({"google", "github"})


class SessionOwner(NamedTuple):
    """The account an IdP identity signs in to, as :func:`_owning_user` resolves it.

    ``name`` and ``picture`` are the account's own (``users`` columns), so a
    session opened through a linked provider shows the account, not whichever
    provider was used (#1875). ``provider_linked_at`` is when the identity was
    attached (naive UTC) — None when no link row was found. ``account_created_at``
    is when the account itself was created (naive UTC), None when no row was
    found.
    """

    user_id: str
    email: str
    name: str | None = None
    picture: str | None = None
    provider_linked_at: datetime | None = None
    account_created_at: datetime | None = None
    # ``users.id``: the internal row id the sign-in log lines carry (#3202).
    # ``user_id`` is the IdP ``sub`` an OAuth account was created with, so it
    # identifies the person at Google or GitHub; None when no row was found.
    account_id: int | None = None


async def _owning_user(db: AsyncSession, provider: str, idp_sub: str) -> SessionOwner | None:
    """The account that owns this IdP identity (#1665), with its profile (#1875).

    Resolved the way ``RoleManager.ensure_user`` resolves it: through the
    ``(provider, oauth_sub)`` link row — a provider linked to another account
    (#517) belongs to that account's ``user_id``, not to the sub. For google
    and github the link row is the only answer: a ``users`` row whose
    ``user_id`` is the sub but has no link row is the account that removed
    this sign-in method, and the identity owns nothing (None). Other providers
    keep the ``users.user_id == sub`` fallback.
    """
    from models.auth import UserOAuthProvider

    row = (
        await db.execute(
            select(
                User.user_id,
                User.email,
                User.name,
                User.picture,
                UserOAuthProvider.linked_at,
                User.created_at,
                User.id,
            )
            .join(UserOAuthProvider, UserOAuthProvider.user_id == User.user_id)
            .where(UserOAuthProvider.provider == provider, UserOAuthProvider.oauth_sub == idp_sub)
            .limit(1)
        )
    ).first()
    if row is not None:
        return SessionOwner(*row)
    if provider in _LINK_ROW_PROVIDERS:
        return None
    row = (
        await db.execute(
            select(User.user_id, User.email, User.name, User.picture, User.created_at, User.id)
            .where(User.user_id == idp_sub)
            .limit(1)
        )
    ).first()
    if row is None:
        return None
    return SessionOwner(row[0], row[1], row[2], row[3], None, *row[4:])


async def _session_owner(provider: str, idp_sub: str, idp_email: str) -> SessionOwner:
    """The account an OAuth sign-in opens its session for (#1805).

    A provider linked to another account (#517) signs in to that account, so
    the session, the #114 invalidation, the personal-workspace step and the
    refresh same-user check all use the owner :func:`_owning_user` resolves —
    the way the known-device (#1769) and terms (#1665) steps already do. Call
    it after ``ensure_user``, so a first sign-in finds the row that call
    created.

    Unlike those advisory steps this one fails closed: a database error
    propagates, and the callback turns it into ``oauth_failed`` rather than
    opening a session for an id that may own nothing. A google or github
    identity with no owning row raises ``UnlinkedProviderSignInError``
    (``provider_unlinked``, no session): after ``ensure_user`` such an identity
    has a link row, so none means it owns nothing. Only another provider with
    no owning row keeps the IdP ``sub`` and email, which is what every sign-in
    used before.
    """
    async for db in get_db():
        owner = await _owning_user(db, provider, idp_sub)
        if owner is not None:
            return owner
        break
    logger.warning("session_owner_not_found", provider=provider, idp_sub=idp_sub)
    if provider in _LINK_ROW_PROVIDERS:
        raise UnlinkedProviderSignInError()
    return SessionOwner(idp_sub, idp_email)


def _session_profile(owner: SessionOwner, user_info: dict[str, Any]) -> tuple[str | None, Any]:
    """``(name, picture)`` for the session of an OAuth sign-in (#1875).

    A sign-in through a provider linked to another account (#517) opens that
    account's session, so it shows that account's name and picture — with the
    provider's, ``GET /auth/me`` and the account switcher showed the owner's
    id and email beside whichever provider profile was used last. The
    account's own identity keeps the provider's values: ``ensure_user`` has
    just synced the name from it, and the picture is only ever the provider's.
    """
    if owner.user_id != user_info["sub"]:
        return owner.name, owner.picture
    return user_info.get("name"), user_info.get("picture")


def _identity_can_prove(owner: SessionOwner, idp_sub: str) -> bool:
    """Whether a sign-in through this identity may prove ``owner`` (#1875).

    Attaching a sign-in provider (``POST /me/account/link-provider``) needs
    fresh proof of the account in the browser session that attaches it: the
    current password, a passkey, or a verified sign-in within the last five
    minutes. A sign-in through a provider attached minutes ago would therefore
    prove the account on the strength of that session's proof, which is what
    the identity-link window exists to rule out (#1803, #1818).

    Decision (#1875): the gate is here, on the proof, not on attaching — an
    OAuth-only account without a password or passkey can prove itself for
    attaching only through that recent sign-in. The identity counts once its
    link is established: see
    :func:`auth.provider_link.provider_link_established`, the rule
    ``RoleManager`` also reads before a provider becomes primary.

    An identity with no link row at all (the owner was found by the ``users``
    row keyed by the sub, or not found) was never attached, so it counts.
    """
    if owner.provider_linked_at is None:
        return owner.user_id == idp_sub
    return provider_link_established(
        sub_is_user_id=owner.user_id == idp_sub,
        linked_at=owner.provider_linked_at,
        account_created_at=owner.account_created_at,
    )


async def _account_exists(user_id: str) -> bool:
    """Whether a ``users`` row has this ``user_id`` (#1875).

    Asked before the #1805 sweep of sessions keyed by a linked identity's sub.
    Sessions opened before that fix carried the sub as ``user_id``, so a
    linked sign-in drops them — unless the sub is itself the ``user_id`` of a
    live account (it set a password and unlinked the provider, which was then
    linked elsewhere). Those sessions are that account's own, and
    ``delete_user_sessions`` removes whole multi-account containers.

    A database error propagates: the callback fails the sign-in, as for
    :func:`_session_owner`, rather than guess either way.
    """
    async for db in get_db():
        row = await db.execute(select(User.user_id).where(User.user_id == user_id).limit(1))
        return row.first() is not None
    return False


async def _note_provider_sign_in(
    request: Request, response: Response, *, provider: str, idp_sub: str, method: str
) -> None:
    """Record the device of an OAuth sign-in for the account that owns the identity.

    A provider linked to another account (#517) signs in to that account's
    ``user_id``, not to the sub, so the owner is resolved the way
    :func:`_owning_user` does before the device is recorded (#1769). Never
    raises — the sign-in stands.
    """
    owner_id = idp_sub
    try:
        async for db in get_db():
            owner = await _owning_user(db, provider, idp_sub)
            if owner is not None:
                owner_id = owner.user_id
            break
    except Exception as exc:
        logger.error(
            "sign_in_owner_lookup_failed", provider=provider, error_type=type(exc).__name__
        )
    await note_browser_sign_in(request, response, user_id=owner_id, sign_in_method=method)


async def _record_terms_acceptance(
    *,
    email: str,
    accepted_terms: str | None,
    source: Literal["login", "join", "password"],
    request: Request | None,
    user_id: str | None = None,
    oauth_identity: tuple[str, str] | None = None,
) -> None:
    """Record ``accepted_terms`` for a user who just signed in (#1665).

    Pass ``user_id`` when the account is already known (password login), or
    ``oauth_identity=(provider, sub)`` from an OAuth callback: the acceptance
    then goes to the account that OWNS the identity, which differs from the sub
    for a provider linked to another account (#517).

    A no-op unless it is exactly the current version. Never fails the sign-in:
    if the write fails the user simply still shows as needing to accept, and
    the web UI asks them.

    A no-op for a request on another host profile (#3389): this records the
    default document, and a sign-in elsewhere is not an acceptance of it.
    """
    if request is not None and request_profile_id(request) != DEFAULT_PROFILE_ID:
        return
    current = current_terms_version()
    if current is None or accepted_terms != current:
        return
    try:
        async for db in get_db():
            if oauth_identity is not None:
                owner = await _owning_user(db, *oauth_identity)
                if owner is None:
                    logger.warning("terms_acceptance_owner_missing", provider=oauth_identity[0])
                    break
                user_id, email = owner.user_id, owner.email
            if user_id is None:
                break
            await TermsService(db).record(
                user_id=user_id,
                user_email=email,
                version=current,
                source=source,
                ip_address=request.client.host if request and request.client else None,
                user_agent=request.headers.get("user-agent") if request else None,
            )
            break
    except Exception:
        logger.error("terms_acceptance_record_failed", user_id=user_id, exc_info=True)


@router.get("/accounts")
async def list_signed_in_accounts(request: Request, user: SessionUser):
    """List the accounts signed in on THIS browser session (#1488 Phase 2).

    Reads only from the caller's own session container, so it can never
    enumerate anyone else's identities. Returns the active one flagged, which
    is what the sidebar switcher renders.
    """
    if not _session_manager:
        raise HTTPException(status_code=500, detail="Session manager not initialized")

    # `SessionUser` (require_session_auth -> get_current_user -> the cookie the
    # middleware resolved) has already established that a session exists, so an
    # absent cookie here is a contradiction rather than an anonymous caller.
    # Answer 401 as the dependency itself would, instead of an empty list that
    # would read as "signed in with no accounts".
    session_id = request.cookies.get(SESSION_COOKIE_NAME)
    if not session_id:
        raise HTTPException(status_code=401, detail="Not authenticated")

    accounts = _session_manager.list_accounts(session_id)
    # #3402: the opaque ids on an additional host profile.
    host_profile = request_profile_id(request)
    # Never ship anything but display fields — this is read by a menu.
    return {
        "accounts": [
            {
                "user_id": answered_account_id(host_profile, a.get("user_id") or a.get("sub")),
                "email": a.get("email"),
                "name": a.get("name"),
                "picture": a.get("picture"),
                "is_active": a.get("is_active", False),
            }
            for a in accounts
        ]
    }


@router.post("/accounts/switch")
async def switch_active_account(
    body: AccountSwitchRequest,
    request: Request,
    user: SessionUser,
    db: AsyncSession = Depends(get_db),
):
    """Make another already-signed-in account active (#1488 Phase 2).

    The security boundary is `switch_account`'s membership check: the target
    must already be in THIS session's container. A caller naming an arbitrary
    user id gets 404, not that user's session — there is no lookup anywhere in
    this path, so no id a caller invents can widen their access.

    404 rather than 403 on a non-member: whether some other account exists is
    not this caller's business to learn. A member that may not use the
    request's host profile is 403 ``AUTH-315``, and nothing is switched
    (#3389).
    """
    if not _session_manager:
        raise HTTPException(status_code=500, detail="Session manager not initialized")

    session_id = request.cookies.get(SESSION_COOKIE_NAME)
    if not session_id:
        raise HTTPException(status_code=401, detail="Not authenticated")

    host_profile = request_profile_id(request)
    member = True
    if profile_access_in_force():
        # Membership first: the answer for a non-member is unchanged and the
        # decision cannot be asked about an arbitrary account.
        member = _session_manager.account_identity(session_id, body.user_id) is not None
        if member:
            # On the request's own connection, which the sign-in check of this
            # route already holds: no wait for a second one.
            await require_profile_access(body.user_id, host_profile=host_profile, db=db)

    if not member or not _session_manager.switch_account(
        session_id, body.user_id, expected_profile=host_profile
    ):
        raise HTTPException(status_code=404, detail="Account not found in this session")

    logger.info(f"Switched active account on session {session_id[:8]}...")
    return {"success": True, "active_user_id": body.user_id}


async def _has_sign_in_provider(db: AsyncSession, user_id: str) -> bool:
    """Whether the account has a Google or GitHub sign-in attached (one EXISTS)."""
    return bool(await db.scalar(select(exists().where(UserOAuthProvider.user_id == user_id))))


async def _mfa_gate_keys(request: Request, user: dict, db: AsyncSession) -> dict[str, bool]:
    """The three ``/auth/me`` keys of ``REQUIRE_MFA_FOR_PASSWORD`` (#3162).

    Read from what the session middleware kept for this request: all false,
    with no statement, while the mode is off.

    - ``mfa_enrolment_required``: the session is held at the set-up page.
    - ``mfa_enforced``: the mode covers this account.
    - ``mfa_password_removal_allowed``: held at the gate, the session was not
      opened with the password alone, and a provider is attached (removing
      the password needs one to remain; an account at the gate has no
      passkey). One EXISTS, only in that case.
    """
    check = getattr(request.state, "mfa_check", None)
    if not isinstance(check, RequestCheck):
        return {
            "mfa_enrolment_required": False,
            "mfa_enforced": False,
            "mfa_password_removal_allowed": False,
        }
    held = getattr(request.state, "mfa_gate", None) == "enrol"
    removal = False
    if held and enrolment_route_allows("DELETE", "/api/v1/me/password", user):
        # In a SAVEPOINT, as the policy's own reads: a failed statement leaves
        # the request's transaction usable, and the answer is the one an
        # ``unavailable`` verdict gets here (503 ``AUTH-304``), not a 500.
        try:
            async with db.begin_nested():
                removal = await _has_sign_in_provider(
                    db, user.get("user_id") or user.get("sub") or ""
                )
        except Exception as exc:
            logger.error("sign_in_policy_read_failed", error_type=type(exc).__name__)
            raise policy_unavailable_error() from exc
    return {
        "mfa_enrolment_required": held,
        "mfa_enforced": check.verdict.in_scope,
        "mfa_password_removal_allowed": bool(removal),
    }


@router.get("/me")
async def get_current_user_info(
    request: Request,
    user: SessionUser,
    db: AsyncSession = Depends(get_db),
):
    """Get current authenticated user info.

    Issue #252: Now uses require_session_auth (Session-only, no API keys).

    Args:
        user: Current user from session (via require_session_auth)
        db: Database session

    Returns:
        User information from session + database (wrapped in "user" object for frontend compatibility)

    Raises:
        HTTPException:
            - 401 if not authenticated
            - 403 if API key is provided

    Example:
        GET /api/v1/auth/me
        Cookie: kagura_session=...
        Response: {
            "user": {
                "id": "google_123",
                "email": "user@example.com",
                "name": "Example User",
                "role": "admin",
                "current_workspace_id": "uuid..."
            }
        }

    Note:
        Frontend expects {user: {...}} format (Issue #664).
        Response wrapped in "user" object for compatibility.
    """
    from sqlalchemy import select

    from models.auth import User

    user_id = user.get("user_id")
    # #3402: an additional host profile answers its own view of the account.
    host_profile = request_profile_id(request)
    on_default = host_profile == DEFAULT_PROFILE_ID

    # Fetch timezone from database
    result = await db.execute(select(User).where(User.user_id == user_id))
    db_user = result.scalar_one_or_none()

    # Return wrapped in "user" object for frontend compatibility
    return {
        "user": {
            # #3402: an opaque id on an additional host profile.
            "id": answered_account_id(host_profile, user_id),
            "email": user.get("email"),
            "name": user.get("name"),
            "picture": user.get("picture"),
            "role": user.get("role", "user"),
            "timezone": db_user.timezone if db_user else "UTC",  # Issue #175
            "locale": db_user.locale if db_user else "en",  # Issue #221: i18n locale
            # Issue #3310: the sign-up time. The web UI redeems a kept referral
            # code by itself only for an account created after it was entered.
            # Its age is ``server_time - created_at``, whatever the clock of
            # the browser says.
            "created_at": to_utc_iso(db_user.created_at) if db_user else None,
            "server_time": to_utc_iso(utcnow()),
            "current_workspace_id": str(user["current_workspace_id"])
            if user.get("current_workspace_id")
            else None,
            # Issue #246: current_context_id removed
            # Issue #514: surface auth_method + auth_provider for sign-in-method display
            "auth_method": db_user.auth_method if db_user else "oauth",
            "auth_provider": db_user.auth_provider if db_user else None,
            # Issue #1678: ``auth_method`` is the ORIGINAL sign-in method; this
            # says whether the account can sign in with a password now.
            "has_password": bool(db_user and db_user.password_hash is not None),
            "mfa_enabled": bool(db_user and db_user.totp_enabled),
            "mfa_recovery_codes_remaining": len(db_user.totp_recovery_hashes or [])
            if db_user and db_user.totp_enabled
            else 0,
            # Issue #1784: the other accounts counted as this owner, so the
            # web UI attributes their private contexts to the viewer.
            # #3402: always empty on an additional host profile.
            "linked_user_ids": (
                sorted((await linked_user_ids(db, user_id)) - {user_id})
                if user_id and on_default
                else []
            ),
            # Issue #953: surface the protected-initial-admin flag so the frontend
            # can hide the self-serve account-deletion control. The backend hard-
            # blocks erasure of this account (InitialAdminCannotBeErasedError —
            # ERASURE-004 / 403); this just keeps the UI honest.
            "is_initial_admin": db_user.is_initial_admin if db_user else False,
            # Issue #1665: true only when TERMS_VERSION is set and this user's
            # latest accepted version differs; the web UI then blocks on an
            # "accept the updated terms" step (POST /me/terms-acceptance).
            # #3402: about the terms of the profile on an additional host profile.
            "terms_acceptance_required": (
                (
                    await TermsService(db).acceptance_required(user_id)
                    if on_default
                    else await TermsService(db).acceptance_required(
                        user_id, host_profile=host_profile
                    )
                )
                if db_user and user_id
                else False
            ),
            # The version to accept (null while TERMS_VERSION is empty), so the
            # re-acceptance step does not depend on a separate /system/info
            # fetch that may have failed.
            # #3402: the version of the profile on an additional host profile.
            "terms_version": profile_terms_version(host_profile),
            # Issue #2918: true while a drop of this owner's workspace allowance
            # left workspaces suspended that they have not chosen; the web UI then
            # takes them to the workspace management page. Always false unless
            # WORKSPACE_SLOT_SUSPENSION=enforce (no statement runs then).
            # #3402: always false on an additional host profile.
            "workspace_selection_required": (
                await owner_selection_required(db, user_id) if user_id and on_default else False
            ),
            # Issue #3264: non-null when this account is to be asked once about
            # announcement emails (the feature is on, it never answered and has
            # not closed the prompt); the web UI sends this version back with
            # the answer (POST /me/announcement-emails/prompt). No statement
            # runs while ANNOUNCEMENT_EMAILS_ENABLED is off.
            # #3402: always null on an additional host profile.
            "announcement_prompt_version": (
                await announcement_prompt_version(db, db_user) if db_user and on_default else None
            ),
            # Issue #3324: non-null when this account is to be asked about
            # service notices in AI tools (offered, not asked about this wording
            # yet, and no answer or only a "yes" to an earlier wording); the
            # answer goes to POST /me/mcp-notices/prompt. No statement runs
            # while MCP_NOTICES_ENABLED is off or once the account was asked.
            # #3402: always null on an additional host profile.
            "mcp_notice_prompt_version": (
                await mcp_notice_prompt_version(db, db_user) if db_user and on_default else None
            ),
            # Issue #3162: REQUIRE_MFA_FOR_PASSWORD. The web UI shows the
            # set-up page while ``mfa_enrolment_required``; all false while the
            # setting is off.
            **await _mfa_gate_keys(request, user, db),
        }
    }


# ============================================================================
# GitHub OAuth2 (Issue #315)
# ============================================================================

github_router = APIRouter(prefix="/github", tags=["authentication", "github-oauth2"])

# GitHub OAuth endpoint URLs are resolved at call time via ``auth.oauth_endpoints``
# so the E2E test-IdP harness (#937) can redirect the server-side token/userinfo
# exchange at a mock IdP. Resolution returns the real GitHub URLs unless overrides
# are explicitly enabled in a non-production environment (see oauth_endpoints).


def build_github_authorization_url(*, client_id: str, redirect_uri: str, state: str) -> str:
    """Compose the GitHub OAuth2 authorization URL.

    Shared by the login flow (``github_login``) and the manual-refresh
    flow (``me_oauth.refresh_oauth``) so the scope string and parameter
    order stay identical between them. Each value is URL-encoded so
    that a ``redirect_uri`` carrying its own query string (or any value
    with ``&`` / ``=`` / spaces) cannot inject extra top-level OAuth
    params or corrupt GitHub's parameter parsing.

    GitHub's ``scope`` parameter accepts both ``+`` and a literal space
    as the token separator. ``urlencode`` defaults to ``quote_plus``,
    which encodes spaces as ``+`` — exactly the form GitHub's OAuth doc
    examples use, so no override is needed.
    """
    from urllib.parse import urlencode

    params = [
        ("client_id", client_id),
        ("redirect_uri", redirect_uri),
        ("scope", "read:user user:email"),
        ("state", state),
    ]
    return f"{oauth_endpoints.github_auth_url()}?{urlencode(params)}"


@github_router.get("/login")
async def github_login(
    request: Request,
    response: Response,
    return_to: str | None = None,
    add_account: bool = False,
    invite: str | None = None,
    accepted_terms: str | None = None,
    locale: str | None = None,
    timezone: str | None = None,
    announcement_emails: str | None = None,
    announcement_consent_version: str | None = None,
):
    """Initiate GitHub OAuth2 login flow.

    ``invite`` is an optional closed-beta invite token (#1581),
    ``accepted_terms`` the terms version agreed to (#1665), and ``locale`` /
    ``timezone`` the sign-in page's UI language (``en`` / ``ja``) and the
    browser's IANA time zone, which seed a NEW account only (#2700), and
    ``announcement_emails`` / ``announcement_consent_version`` the
    announcement-email opt-in for a NEW account (#2761) — see
    ``google_login``; both providers share ``_remember_beta_invite``,
    ``_remember_accepted_terms`` and ``_remember_signup_prefs``. The 404s of a
    host profile are those of ``google_login`` too (#3389).
    """
    host_profile = request_profile_id(request)
    if add_account and host_profile != DEFAULT_PROFILE_ID:
        # #3389: an additional profile holds one account per session.
        raise SurfaceSwitchedOffError()
    if not profile_surfaces.provider_sign_in_offered(host_profile):
        raise SurfaceSwitchedOffError()

    if not _session_manager:
        raise HTTPException(status_code=500, detail="Auth managers not initialized")

    client_id = os.getenv("GITHUB_CLIENT_ID")
    if not client_id:
        raise HTTPException(status_code=500, detail="GITHUB_CLIENT_ID not configured")

    # #1665: see google_login.
    invite_bounce = _invite_terms_bounce(invite, accepted_terms, return_to)
    if invite_bounce is not None:
        return invite_bounce

    state = secrets.token_urlsafe(32)
    # #3389: the profile first, so the state never lives without it.
    remember_flow_profile(
        _session_manager._redis,
        OAUTH_STATE_PROFILE_KEY.format(state=state),
        300,
        host_profile=host_profile,
    )
    _session_manager._redis.setex(f"oauth2_state:{state}", 300, "pending")

    if return_to:
        _session_manager._redis.setex(f"oauth2_return_to:{state}", 300, return_to)

    # #1488: see the Google login for why the session id (not just a flag) is
    # what gets stored.
    if add_account:
        current_session = request.cookies.get(SESSION_COOKIE_NAME)
        if current_session:
            _remember_add_account_intent(state, current_session)

    # #1581: closed-beta invite — only its hash, bound to this state.
    _remember_beta_invite(state, invite)

    # #1665: the terms version the person agreed to, bound to this state.
    _remember_accepted_terms(state, accepted_terms, host_profile=host_profile)

    # #2700: the sign-in page's language / time zone, for a new account;
    # #2761: with the announcement-email opt-in shown on that page.
    _remember_signup_prefs(
        state,
        locale,
        timezone,
        announcement=_signup_announcement_from_query(
            request, announcement_emails, announcement_consent_version
        ),
    )

    # #2786: bind this sign-in to the browser (nonce cookie below).
    browser_nonce = _bind_oauth_flow(request, state)

    redirect_uri = os.getenv(
        "GITHUB_REDIRECT_URI",
        "http://localhost:8080/api/v1/auth/github/callback",
    )

    auth_url = build_github_authorization_url(
        client_id=client_id, redirect_uri=redirect_uri, state=state
    )

    if return_to:
        # #2786: the cookie goes on the returned redirect itself.
        redirect_response = RedirectResponse(auth_url, status_code=303)
        _set_oauth_browser_cookie(redirect_response, browser_nonce)
        return redirect_response
    _set_oauth_browser_cookie(response, browser_nonce)
    return LoginResponse(authorization_url=auth_url, state=state)


async def _github_exchange_code(code: str) -> str:
    """Exchange GitHub authorization code for access token."""
    client_id = os.getenv("GITHUB_CLIENT_ID")
    client_secret = os.getenv("GITHUB_CLIENT_SECRET")
    redirect_uri = os.getenv(
        "GITHUB_REDIRECT_URI",
        "http://localhost:8080/api/v1/auth/github/callback",
    )

    async with httpx.AsyncClient() as client:
        resp = await client.post(
            oauth_endpoints.github_token_url(),
            data={
                "client_id": client_id,
                "client_secret": client_secret,
                "code": code,
                "redirect_uri": redirect_uri,
            },
            headers={"Accept": "application/json"},
            timeout=10.0,
        )
        resp.raise_for_status()
        data = resp.json()

    if "error" in data:
        raise ValueError(f"GitHub OAuth error: {data.get('error_description', data['error'])}")

    return data["access_token"]


_GOOGLE_CONSUMER_DOMAINS = frozenset({"gmail.com", "googlemail.com"})


def provider_authoritative_for_address(
    provider: Literal["google", "github"], user_info: Mapping[str, Any]
) -> bool:
    """Whether the provider vouches for the mailbox NOW, not only once (#1734).

    The one place that decides whether a Google / GitHub sign-in may link to
    an account created by email sign-up for the same address
    (``ensure_user(email_authoritative=...)``). Everything else about the
    sign-in (the email sync, ``email_verified_at``) keeps using
    ``email_verified``.

    - Google: the address is verified (``email_verified is True``) AND Google
      owns the mailbox: a Workspace account (``hd`` non-empty) or a Gmail
      address. For a consumer Google account on another domain the address
      was verified once and may have changed hands since.
    - GitHub: never (owner decision, v1). GitHub verifies an address once and
      keeps it verified; the person signs in with the password and connects
      GitHub in Profile.
    """
    if provider != "google":
        return False
    if user_info.get("email_verified") is not True:
        return False
    hd = user_info.get("hd")
    if isinstance(hd, str) and hd.strip():
        return True
    email = user_info.get("email")
    if not isinstance(email, str) or email.count("@") != 1:
        return False
    return email.rsplit("@", 1)[1].strip().lower() in _GOOGLE_CONSUMER_DOMAINS


async def _github_get_user_info(access_token: str) -> dict[str, Any]:
    """Get user info from GitHub API.

    Always fetches ``/user/emails`` and selects the primary verified address,
    ignoring the public-profile ``email`` field on ``/user``. The public field
    is user-mutable in GitHub UI and verification status is not exposed there,
    so trusting it would defeat the ``email_verified`` gate (Issue #481): a
    user could surface an unverified address as their public email and have
    it written into ``users.email`` on every login.

    The returned dict carries ``email_verified=True`` as an invariant — if no
    verified primary exists, the function raises ``ValueError`` and the OAuth
    callback fails before any DB write. Callers can therefore unconditionally
    pass ``email_verified=True`` to ``RoleManager.ensure_user`` without a
    second-guessing branch.
    """
    headers = {
        "Authorization": f"Bearer {access_token}",
        "Accept": "application/vnd.github+json",
    }
    async with httpx.AsyncClient() as client:
        user_resp = await client.get(
            oauth_endpoints.github_user_url(), headers=headers, timeout=10.0
        )
        user_resp.raise_for_status()
        user_data = user_resp.json()

        emails_resp = await client.get(
            oauth_endpoints.github_emails_url(), headers=headers, timeout=10.0
        )
        emails_resp.raise_for_status()
        primary_verified = next(
            (e["email"] for e in emails_resp.json() if e.get("primary") and e.get("verified")),
            None,
        )

    if not primary_verified:
        raise ValueError("GitHub account has no verified primary email")

    return {
        "sub": str(user_data["id"]),  # GitHub user ID as string (like Google's sub)
        "email": primary_verified,
        "email_verified": True,  # Invariant — only verified primary reaches here
        "name": user_data.get("name") or user_data.get("login"),
        "picture": user_data.get("avatar_url"),
        "login": user_data.get("login"),  # GitHub username for audit logging (Issue #358)
    }


@github_router.get("/callback")
@_records_provider_refusals("github")
async def github_callback(
    request: Request,
    code: str | None = Query(None, description="GitHub authorization code"),
    state: str | None = Query(None, description="CSRF state token"),
    error: str | None = Query(
        None, description="OAuth2 error code (e.g. access_denied) when the user cancels"
    ),
    error_description: str | None = Query(
        None, description="Human-readable OAuth2 error detail (not reflected)"
    ),
):
    """Handle GitHub OAuth2 callback.

    Same flow as Google callback: state check → browser check → token
    exchange → user info → session creation → cookie → redirect. The sign-in
    finishes only in the browser that started it: without the cookie
    ``/auth/github/login`` set for this state the callback goes to
    ``/login?error=oauth_other_browser`` before GitHub is asked anything.
    """
    host_profile = request_profile_id(request)
    if not profile_surfaces.provider_sign_in_offered(host_profile):
        raise SurfaceSwitchedOffError()

    # Issue #727: cancelled/errored callback (?error=access_denied&state=...,
    # no code) → friendly /login?cancelled=1 instead of a raw pydantic 422.
    # #1381: truthiness — empty `?error=` must not abort the sign-in; every
    # other failure class redirects with a well-known token (see
    # google_callback for the full rationale).
    if error:
        return _oauth_cancel_redirect("github", error, state)
    if not code or not state:
        logger.warning("oauth_callback_missing_params", provider="github")
        return _oauth_error_redirect("github", "oauth_failed")

    if not _oauth2_manager or not _session_manager:
        logger.error("oauth_callback_managers_not_initialized", provider="github")
        return _oauth_error_redirect("github", "oauth_failed")

    # 1. Validate CSRF state
    stored_state = _session_manager._redis.get(f"oauth2_state:{state}")
    # #3389: a state of another host profile is an unknown one here, and stays
    # valid there: compared before it is deleted.
    if not stored_state or not flow_profile_matches(
        _session_manager._redis,
        OAUTH_STATE_PROFILE_KEY.format(state=state),
        host_profile=host_profile,
    ):
        logger.warning(
            "oauth_callback_state_invalid",
            provider="github",
            state_hash=_state_hash(state),
        )
        return _oauth_error_redirect("github", "oauth_expired")
    _session_manager._redis.delete(f"oauth2_state:{state}")

    # #1581: closed-beta invite hash bound to this state — see google_callback.
    beta_invite_token_hash = _take_beta_invite_hash(state)
    # #1665: the accepted terms version — see google_callback.
    accepted_terms = _take_accepted_terms(state, host_profile=host_profile)
    # #2700: the sign-in page's language / time zone — see google_callback.
    signup_prefs = _take_signup_bundle(state)
    signup_locale, signup_timezone = signup_prefs.locale, signup_prefs.timezone
    # #2786: the browser binding written by github_login — see google_callback.
    flow = _take_oauth_flow(state, request)
    browser_hash = flow.digest
    # #2761: a "yes" counts only from the browser that ran /login.
    signup_announcement = _announcement_for_browser(signup_prefs.announcement, browser_hash)

    # #2791: a sign-in finishes only in the browser that started it — see
    # google_callback.
    browser_check = _starting_browser_check(state, browser_hash)
    if browser_check is None:
        return _other_browser_refusal("github", state, request, flow_record=flow.record)

    try:
        # 2. Exchange code for token
        access_token = await _github_exchange_code(code)

        # 3. Get user info
        user_info = await _github_get_user_info(access_token)

        # 3.4. Account-linking short-circuit (Issue #517). See google_callback
        # for the full rationale: must precede the registration gate +
        # ensure_user so a link round-trip never registers the returned GitHub
        # identity as its own user nor disturbs the initiating session.
        link_redirect = await _maybe_link_redirect(
            state=state,
            request=request,
            provider="github",
            idp_sub=user_info["sub"],
            idp_email=user_info["email"],
            ip_address=request.client.host if request.client else None,
            user_agent=request.headers.get("user-agent"),
        )
        if link_redirect is not None:
            return link_redirect
        # #2791: an unbound Profile link flow ends in the link branch only.
        if browser_check == "link":
            return _other_browser_refusal("github", state, request, flow_record=flow.record)
        # A Profile refresh goes on only for the account that started it.
        refresh_mismatch = await _refresh_identity_mismatch(
            "github",
            state,
            user_info["sub"],
            browser_check=browser_check,
            request=request,
            flow_record=flow.record,
        )
        if refresh_mismatch is not None:
            return refresh_mismatch

        # #3389: the early decision, before any gate can spend or write. The
        # holder of an address is decided under its row lock (``ensure_user``)
        # or when a confirmation is offered.
        if profile_access_in_force():
            target = await get_role_manager().provider_sign_in_target(
                auth_provider="github", user_id=user_info["sub"], email=user_info["email"]
            )
            if target.kind != "holder":
                await require_profile_access(target.user_id, host_profile=host_profile)

        # 3.45. Terms gate (#1665) — see google_callback.
        terms_refusal = await _terms_refusal(
            provider="github",
            idp_sub=user_info["sub"],
            email=user_info["email"],
            accepted_terms=accepted_terms,
            state=state,
            host_profile=host_profile,
        )
        if terms_refusal is not None:
            return terms_refusal

        # 3.5. Registration gate: admin-configurable (Issue #358) with legacy
        # _check_registration_allowed delegation when disabled (Issue #349).
        # #655 added ip_address/user_agent plumbing so the audit_log row
        # written on a blocked attempt has triage context.
        gate = await check_signup_access(
            provider="github",
            oauth_sub=user_info["sub"],
            email=user_info["email"],
            username=user_info.get("login"),
            ip_address=request.client.host if request.client else None,
            user_agent=request.headers.get("user-agent"),
            # #1581: tried last, only if the gate would otherwise block.
            beta_invite_token_hash=beta_invite_token_hash,
            # #2785: the verified primary address (an invariant of
            # _github_get_user_info); strict, as for Google.
            email_verified=user_info.get("email_verified") is True,
        )
        # #2803: the answer is a redirect (blocked), how a new account is
        # admitted (a truthy record that must never become the response) or
        # None (an existing account): tested by type only.
        if isinstance(gate, RedirectResponse):
            return gate

        # 4. Ensure user exists & assign role.
        # Issue #481: lookup is by user_id (GitHub sub), so the post-call DB
        # re-query previously needed for cross-provider account linking is
        # no longer correct — when a Google user attempts a GitHub login with
        # the same email, ensure_user raises ConflictError(409) instead of
        # silently linking the GitHub login to the Google row. The session
        # subject can therefore be user_info["sub"] directly.
        # email_verified is an invariant True here: _github_get_user_info
        # always selects the verified primary address from /user/emails or
        # raises before reaching this point.
        role_manager = get_role_manager()
        role = await role_manager.ensure_user(
            email=user_info["email"],
            user_id=user_info["sub"],
            name=user_info.get("name"),
            auth_provider="github",
            # _github_get_user_info enforces the verified-primary invariant
            # and always sets email_verified=True; KeyError on a missing key
            # is the desired loud failure.
            email_verified=user_info["email_verified"],
            # #1734: GitHub never links automatically (see the helper).
            email_authoritative=provider_authoritative_for_address("github", user_info),
            ip_address=request.client.host if request.client else None,
            user_agent=request.headers.get("user-agent"),
            # #2700: applied only when this sign-in creates the account.
            locale=signup_locale,
            timezone=signup_timezone,
            # #2761: likewise — an existing account keeps its own answer.
            announcement_consent=signup_announcement,
            # #2803: how the gate admitted it; recorded only on a new row.
            admission=gate,
            # #3389: the profile a new account is created on, and the terms
            # version this sign-in carried.
            host_profile=host_profile,
            accepted_terms=accepted_terms,
        )

        # 4.1. Record the terms acceptance this sign-in carried (#1665).
        await _record_terms_acceptance(
            oauth_identity=("github", user_info["sub"]),
            email=user_info["email"],
            accepted_terms=accepted_terms,
            source="join" if beta_invite_token_hash else "login",
            request=request,
        )

        # Issue #515: refresh-mode short-circuit (see google_callback for the
        # full rationale). The branch must precede session swap so the user
        # keeps their current cookie when refresh ends.
        # #1805: a provider linked to another account signs in to that account.
        owner = await _session_owner("github", user_info["sub"], user_info["email"])
        db_user_id, db_email = owner.user_id, owner.email

        refresh_redirect = await _maybe_refresh_redirect(
            state=state, user_id=db_user_id, account_id=owner.account_id
        )
        if refresh_redirect is not None:
            return refresh_redirect

        # #2791: no session without the browser that started the sign-in.
        if browser_hash is None:
            return _other_browser_refusal("github", state, request, flow_record=flow.record)

        # #1488: append when this flow was started as "add another account";
        # otherwise mint a fresh one. See the Google callback for why the intent
        # is read BEFORE the #114 invalidation, and why an unusable intent
        # refuses instead of falling back to a replacing login.
        intent, add_to_session, active = _take_add_account_intent(state, request)
        if intent == "unusable":
            return _oauth_error_redirect("github", "add_account_failed")
        # #3162: before the sweep below, so a refusal deletes nothing.
        if intent == "add" and not await _session_may_add_account(active):
            return _oauth_error_redirect("github", "add_account_failed")

        if intent != "none" and host_profile != DEFAULT_PROFILE_ID:
            # #3389: an additional profile holds one account per session.
            return _oauth_error_redirect("github", "add_account_failed")

        # #3379: what allows the session write below, whichever branch makes it.
        # #3389: before the sweep, so a refusal signs nobody out.
        session_grant = await decide_session_grant(db_user_id, host_profile=host_profile)

        # 5. Create session for the account that owns the GitHub identity
        deleted_count = _session_manager.delete_user_sessions(
            db_user_id, exclude_session_id=add_to_session, host_profile=host_profile
        )
        if user_info["sub"] != db_user_id and not await _account_exists(user_info["sub"]):
            # #1805: sessions opened before the fix were keyed by the sub.
            # #1875: not when that sub is a live account's own ``user_id``.
            deleted_count += _session_manager.delete_user_sessions(
                user_info["sub"],
                exclude_session_id=add_to_session,
                host_profile=host_profile,
            )
        if deleted_count > 0:
            logger.info(
                f"Invalidated {deleted_count} old session(s) for account={owner.account_id}"
            )

        # #1875: the owning account's name and picture when the identity is
        # linked to another account, the provider's otherwise.
        session_name, session_picture = _session_profile(owner, user_info)
        session_data = {
            "sub": db_user_id,
            "user_id": db_user_id,
            "email": db_email,
            "name": session_name,
            "picture": session_picture,
            "role": role.value,
        }
        # #1818: GitHub reports no authentication time, so its sign-in proves
        # nothing for an identity link unless the operator allows it — and
        # then not through a provider attached inside the link window (#1875).
        proven_at = None
        if _identity_can_prove(owner, user_info["sub"]):
            proven_at = _oauth_proven_at(None)
        if intent == "add" and add_to_session:
            if not _session_manager.add_account(
                add_to_session,
                session_data,
                proven_at=proven_at,
                amr="oauth",
                expected_profile=host_profile,
                grant=session_grant,
            ):
                logger.warning("add_account_write_failed")
                return _oauth_error_redirect("github", "add_account_failed")
            session_id = add_to_session
            logger.info(f"Added account to existing session: account={owner.account_id}")
        else:
            session_id = _session_manager.create_session(
                session_data,
                proven_at=proven_at,
                amr="oauth",
                host_profile=host_profile,
                grant=session_grant,
            )

        # 6. Auto-create personal workspace
        # #3389: the personal workspace belongs to the default host profile.
        if host_profile == DEFAULT_PROFILE_ID:
            try:
                async for db in get_db():
                    from services.invitation_service import InvitationService

                    invitation_service = InvitationService(db)
                    pending_invites = await invitation_service.get_pending_invitations_for_email(
                        email=db_email
                    )
                    # #2785: as for Google, only for a verified address.
                    if pending_invites and not await invitation_service.account_address_verified(
                        db_user_id
                    ):
                        pending_invites = []

                    if not pending_invites:
                        workspace_service = WorkspaceService(db)
                        await workspace_service.ensure_personal_workspace(
                            user_id=db_user_id,
                            email=db_email,
                        )
                    break
            except Exception as e:
                logger.error(f"Error ensuring workspace for GitHub account={owner.account_id}: {e}")

        # 7. Set cookie and redirect
        return_to_url = _session_manager._redis.get(f"oauth2_return_to:{state}")
        if return_to_url:
            _session_manager._redis.delete(f"oauth2_return_to:{state}")

        # Issue #776: server-side validation of the Redis-sourced return_to
        # (CWE-601 defense-in-depth). See _safe_redirect_url docstring.
        redirect_url = _safe_redirect_url(return_to_url)

        redirect = RedirectResponse(url=redirect_url, status_code=303)
        # #1487: same as the Google callback above — this hardcoded
        # `secure=False`, so the OAuth session cookie had no Secure attribute in
        # production. Route it through the shared helper.
        _set_session_cookie(redirect, session_id)
        # #1769: alert the owner when this browser has not signed in before.
        await _note_provider_sign_in(
            request, redirect, provider="github", idp_sub=user_info["sub"], method="GitHub"
        )
        await sign_in_records.record_success(
            request,
            user_id=db_user_id,
            method="github",
            added_to_session=intent == "add" and bool(add_to_session),
        )

        # #3202: the internal account id, never the address or the IdP sub.
        logger.info(
            f"GitHub OAuth2 login successful: account={owner.account_id} provider=github "
            f"role={role}"
        )
        return redirect

    except HostProfileAccessRefusedError:
        # #3389: no sweep and no session; the flow ends here.
        _drop_state_bound_keys(state)
        return _oauth_error_redirect("github", "profile_not_allowed")
    except HostProfileAccessUnavailableError:
        return _oauth_error_redirect("github", "oauth_failed")
    except UnlinkedProviderSignInError:
        # No link row for this identity (see google_callback): no session.
        return _oauth_error_redirect("github", "provider_unlinked")
    except ProviderLinkConfirmable as exc:
        # #2786: see google_callback.
        return await _offer_link_confirmation(
            request=request,
            state=state,
            provider="github",
            user_info=user_info,
            exc=exc,
            browser_hash=browser_hash,
            link_proof=False,
            host_profile=host_profile,
        )
    except ConflictError:
        return _email_in_use_redirect()
    except SQLAlchemyError:
        # #1381: browser-facing dead-end → redirect; see google_callback's
        # matching block for the observability rationale.
        logger.error("oauth_callback_db_error", provider="github", exc_info=True)
        return _oauth_error_redirect("github", "oauth_failed")
    except Exception as e:
        # #1381: redirect instead of the former 401 JSON; str(e) stays in the
        # log only.
        logger.error(f"GitHub OAuth2 callback failed: {e}")
        return _oauth_error_redirect("github", "oauth_failed")


# ============================================================================
# Password + MFA Endpoints (Issue #51)
# ============================================================================


class PasswordLoginRequest(BaseModel):
    """Password login request."""

    login_id: str
    password: str
    # #1665: the terms version the person agreed to on the sign-in page.
    # Recorded on success when it is the current TERMS_VERSION; ignored
    # otherwise. Password login never creates an account, so a missing value
    # never blocks it.
    accepted_terms: str | None = Field(None, max_length=64)
    # #3243: the Turnstile token of the sign-in form. Read only while
    # Turnstile is on; any JSON value is taken here and its shape is checked
    # by ``auth.turnstile.verify`` (403), so a bad token answers like a
    # missing one.
    turnstile_token: TurnstileTokenField = None


class PasswordLoginResponse(BaseModel):
    """Password login response."""

    success: bool
    mfa_required: bool = False
    mfa_session_token: str | None = None
    redirect_url: str | None = None


class PasswordLoginStep(PasswordLoginResponse):
    """The body of a password sign-in that stops at a second step (#3162).

    ``mfa_methods`` names the factors that finish it: ``totp`` (a code or a
    recovery code, ``POST /auth/mfa/verify``) and ``passkey``
    (``POST /auth/passkeys/mfa/options`` then ``/mfa/verify``). A sign-in
    without a step keeps the plain ``PasswordLoginResponse`` body.
    """

    mfa_methods: list[SecondStepMethod]


class MfaVerifyRequest(BaseModel):
    """MFA verification request."""

    mfa_session_token: str
    totp_code: str


class AuthConfigResponse(BaseModel):
    """Auth configuration for frontend."""

    password_login_enabled: bool
    google_oauth_enabled: bool
    github_oauth_enabled: bool
    # #3243: the Turnstile site key (public); null while Turnstile is off.
    turnstile_site_key: str | None = None


async def _create_password_session(
    user_id: str,
    email: str,
    name: str | None,
    role: str,
    picture: str | None = None,
    *,
    amr: SessionAmr,
    host_profile: str,
    db: AsyncSession | None = None,
) -> str:
    """Write the session of a password (or password + MFA) sign-in, nothing else.

    The account's other sessions, its personal workspace and ``last_login_at``
    are left to ``_complete_password_sign_in``, which runs only once the
    password re-check has accepted the sign-in (#1878). The OAuth callbacks
    build their own session. ``amr`` says how the sign-in authenticated
    (#3162): ``pwd``, ``pwd+mfa`` or, for a passkey sign-in, ``passkey``.
    ``host_profile`` is the host profile of the request that signs in (#3374).
    The session's grant is decided here, for this account and profile (#3379).
    ``db`` is the caller's session when the caller holds the account's rows
    locked: the decision then reads on it (#3389).
    """
    if not _session_manager:
        raise HTTPException(status_code=500, detail="Session manager not initialized")

    session_data = {
        "sub": user_id,
        "user_id": user_id,
        "email": email,
        "name": name,
        "picture": picture,
        "role": role,
    }
    # #1818: a password (and MFA) sign-in proves the account here and now.
    return _session_manager.create_session(
        session_data,
        proven_at=utcnow(),
        amr=amr,
        host_profile=host_profile,
        grant=await decide_session_grant(user_id, host_profile=host_profile, db=db),
    )


# Two sign-ins of one account that overlap must not sweep each other's new
# session (#1878): the liveness check and the sweep below run under this
# per-account Redis lock, so the first to get there keeps its session and the
# other finds its own gone. The lock frees itself if its holder died, and is
# released by token so an expired holder cannot free its successor's.
#
# The lease (#1918): the sweep is one SMEMBERS, a GET per candidate and one
# transaction of DELs, milliseconds in all. The TTL bounds one thing: how
# long a lock whose holder died (or whose release failed) stays. A waiter
# outlives the lease (the wait is derived from the TTL, see
# ``_sign_in_sweep_lock_wait_seconds``), so such a lock costs one lease of
# waiting, never a 503 while it lives. 5 s rather than 10: the stale wait is
# all it buys, and a sweep that outlives it is not cut short — see the fence.
#
# The fence: the lock key is deleted on release, so a sweep that outlived
# its lease cannot tell from it whether a later sign-in came and went. The
# fence key holds the lock token of the LATEST sign-in to take the lock, for
# far longer than any sweep; the sweep's deletes run as one WATCH/MULTI
# transaction on it and land only while it still holds this sign-in's token.
# A sweep that merely outlived its lease (a slow Redis call, the #1809
# legacy SCAN) with no later sign-in therefore still completes, and one a
# later sign-in has overtaken deletes nothing — that sign-in may already have
# answered for its session — and is refused (``SweepLeaseLostError``). The
# fence is written only while the lock is still this sign-in's, so a holder
# that stalled between taking the lock and naming itself cannot overwrite
# its successor's name. Like the lock (#1878), the fence covers the password
# flows: the OAuth callbacks write and sweep sessions without either.
_SIGN_IN_SWEEP_LOCK_KEY = "signin_sweep_lock:{user_id}"
_SIGN_IN_SWEEP_FENCE_KEY = "signin_sweep_fence:{user_id}"
_SIGN_IN_SWEEP_LOCK_TTL_SECONDS = 5
_SIGN_IN_SWEEP_FENCE_TTL_SECONDS = 3600
_SIGN_IN_SWEEP_LOCK_POLL_SECONDS = 0.05


def _sign_in_sweep_lock_wait_seconds() -> float:
    """How long a sign-in polls for the sweep lock: the lease plus one poll.

    Derived rather than configured beside the TTL (#1918): a lock whose
    holder died frees itself after the TTL, and the last attempt is made at
    or after the deadline, so a key set just before the wait began has
    expired by then.
    """
    return _SIGN_IN_SWEEP_LOCK_TTL_SECONDS + _SIGN_IN_SWEEP_LOCK_POLL_SECONDS


def _name_latest_sweep_holder(redis: Any, lock_key: str, lock_token: str, fence_key: str) -> None:
    """Write ``lock_token`` to the fence, only while ``lock_key`` still holds it.

    One WATCH/MULTI transaction on the lock (#1918): a holder that stalled
    past its lease between taking the lock and this write finds a successor
    there and must not overwrite the successor's name.

    Raises:
        SweepLeaseLostError: A later sign-in holds the lock.
        TimeoutError: The lock expired and nobody holds it: the lease was
            lost before the sweep began, which is not an overtaking.
        Exception: A Redis connection or timeout failure, as it is.
    """
    with redis.pipeline(transaction=True) as pipe:
        if not watch_token_sync(pipe, lock_key, lock_token):
            if redis.get(lock_key) is None:
                raise TimeoutError("sign-in sweep lock expired before the sweep")
            raise SweepLeaseLostError(fence_key)
        pipe.set(fence_key, lock_token, ex=_SIGN_IN_SWEEP_FENCE_TTL_SECONDS)
        if execute_watched_sync(pipe) is None:
            raise SweepLeaseLostError(fence_key)


def _release_sweep_lock(redis: Any, lock_key: str, lock_token: str, user_id: str) -> None:
    """Release the sweep lock; a release that cannot or need not is logged, not raised."""
    try:
        released = release_lock_sync(redis, lock_key, lock_token)
    except Exception as exc:
        logger.warning(
            "password_login_sweep_lock_release_failed",
            user_id=user_id,
            error_type=type(exc).__name__,
        )
        return
    if not released:
        # The lease ran out under us: the sweep took longer than the TTL,
        # with no later sign-in. Nothing to free.
        logger.warning("password_login_sweep_lock_expired", user_id=user_id)


async def _prepare_profile_workspace(user_id: str, *, host_profile: str) -> None:
    """Prepare the workspace of an additional host profile once its session stands (#3400).

    Nothing on the default profile. Runs on a database session of its own
    (the allocation commits and rolls back the session it is given) and never
    raises: a result other than ``ready`` and any failure are logged, the
    sign-in stands, and the next sign-in tries again.
    """
    if host_profile == DEFAULT_PROFILE_ID:
        return
    try:
        from services.profile_workspace import ProfileWorkspaceStatus, ensure_profile_workspace

        async with asynccontextmanager(get_db)() as db:
            result = await ensure_profile_workspace(db, user_id, host_profile)
    except Exception as exc:
        # No ``user_id`` and no message: either can name the account.
        logger.error("profile_workspace_prepare_failed", error_class=type(exc).__name__)
        return
    log = logger.info if result.status is ProfileWorkspaceStatus.READY else logger.warning
    log(
        "profile_workspace_prepared",
        status=result.status.value,
        workspace_id=str(result.workspace_id) if result.workspace_id else None,
    )


async def _complete_password_sign_in(
    user_id: str, email: str, session_id: str, *, host_profile: str
) -> bool:
    """The side effects of an ACCEPTED password sign-in (#1878).

    Signs the account out everywhere else (#114) but spares ``session_id``,
    the session this sign-in just wrote, then ensures the personal workspace
    and stamps ``last_login_at``.

    ``host_profile`` is the host profile of the sign-in (#3389): only the
    account's sessions of that profile are swept. The personal workspace is
    ensured on the default profile only. On an additional profile the workspace
    of that profile is prepared instead (#3400); a preparation that does not
    finish never fails the sign-in. The second step settles a recovery code
    after this: a code that cannot be settled then refuses the sign-in, and the
    prepared workspace stays for the next one.

    Returns False, having stamped nothing, when ``session_id`` is no longer
    live: an overlapping sign-in of the account completed first, or a
    password write swept the sessions after the re-check. Also False when a
    password write swept ``session_id`` while this sweep ran. The caller must
    refuse the sign-in. Raises when the sweep lock cannot be taken or Redis
    fails, the sweep included, and when a later sign-in overtook this one's
    sweep (``SweepLeaseLostError``: its deletes did not land, see #1918).

    The lock (#1918): a waiter polls for the whole lease plus one poll, so a
    key left by a holder that died delays the sign-in by the TTL at most. A
    release that finds the lock no longer ours is only logged: its WATCH /
    MULTI fails only when the key changed under it, which means it expired
    or a successor took it, so nothing of ours is left to DEL — an
    unconditional DEL after a re-read would reintroduce the check-then-act
    race the token exists to prevent. A release that fails outright (Redis
    error) leaves the key to its TTL, which the next waiter sits out.
    """
    if not _session_manager:
        raise RuntimeError("Session manager not initialized")

    redis = _session_manager._redis
    lock_key = _SIGN_IN_SWEEP_LOCK_KEY.format(user_id=user_id)
    fence_key = _SIGN_IN_SWEEP_FENCE_KEY.format(user_id=user_id)
    deadline = time.monotonic() + _sign_in_sweep_lock_wait_seconds()
    while True:
        lock_token = acquire_lock_sync(redis, lock_key, _SIGN_IN_SWEEP_LOCK_TTL_SECONDS)
        if lock_token is not None:
            break
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            raise TimeoutError("sign-in sweep lock is held")
        # Never overshoot the deadline by a poll: the last attempt is made
        # at or after it, when a lease that began before the wait is over.
        await asyncio.sleep(min(_SIGN_IN_SWEEP_LOCK_POLL_SECONDS, remaining))
    overtaken = False
    try:
        if not _session_manager.session_holds_user(session_id, user_id):
            return False
        # Named after the liveness check: a sign-in that is already refused
        # does not overtake — and so abort — an older sweep for nothing.
        _name_latest_sweep_holder(redis, lock_key, lock_token, fence_key)
        # strict: a sweep that failed must not read as "nothing to sweep".
        # fence: the deletes land only while no later sign-in has the lock.
        deleted_count = _session_manager.delete_user_sessions(
            user_id,
            exclude_session_id=session_id,
            strict=True,
            fence=(fence_key, lock_token),
            host_profile=host_profile,
        )
        # A password write sweeps without this lock (it holds the ``users``
        # row instead). If it deleted the new session between the check and
        # the sweep above, refuse rather than answer with a dead cookie. The
        # session that write kept is gone too in that case: its owner signs
        # in again with the new password.
        if not _session_manager.session_holds_user(session_id, user_id):
            return False
    except SweepLeaseLostError:
        overtaken = True  # The caller logs it; the lock is the successor's.
        raise
    finally:
        # Overtaken: the lock is the successor's, nothing of ours to release.
        if not overtaken:
            _release_sweep_lock(redis, lock_key, lock_token, user_id)
    if deleted_count > 0:
        logger.info(f"Invalidated {deleted_count} old session(s) on a password sign-in")

    try:
        async for db in get_db():
            if host_profile == DEFAULT_PROFILE_ID:
                workspace_service = WorkspaceService(db)
                await workspace_service.ensure_personal_workspace(
                    user_id=user_id,
                    email=email,
                )
            # Update last_login_at
            result = await db.execute(select(User).where(User.user_id == user_id))
            db_user = result.scalar_one_or_none()
            if db_user:
                db_user.last_login_at = utcnow()
                await db.commit()
            break
    except Exception as e:
        # #3202: no ``user_id`` (an OAuth account's IdP sub); the service's
        # own error line names the account.
        logger.error(f"Error ensuring personal workspace on a password sign-in: {e}", exc_info=True)

    # #3400: the workspace of an additional host profile, once the session
    # stands and the other sessions of the profile are gone. Never fails the
    # sign-in; nothing on the default profile.
    await _prepare_profile_workspace(user_id, host_profile=host_profile)

    return True


def _set_session_cookie(response: Response, session_id: str) -> None:
    """Set session cookie on response."""
    if not _session_manager:
        return
    response.set_cookie(
        key=SESSION_COOKIE_NAME,
        value=session_id,
        max_age=_session_manager.session_ttl,
        **browser_cookie_attrs(),
    )


_ALLOWED_REDIRECT_SCHEMES = ("http", "https")
# Reject any byte that lets an attacker confuse the URL parser vs. the
# browser (backslash → / normalisation) or smuggle a header (CR/LF/NUL/TAB)
# or sneak past leading-whitespace checks in client-side handling.
_FORBIDDEN_REDIRECT_CHARS = ("\\", "\n", "\r", "\t", "\x00")


def _profile_redirect_url(return_to: str | None, base_url: str) -> str:
    """The redirect target of a sign-in on an additional host profile (#3400).

    ``base_url`` is the entry's base URL (an origin without a path). The
    fallback is that origin's root. ``return_to`` is kept only when it stays on
    that origin: a path with exactly one leading slash, or an absolute URL
    whose scheme and host are the ones of ``base_url`` and whose path does not
    start with ``//``. The default host, the API host and the local development
    ports are other origins here.
    """
    from urllib.parse import urlparse

    fallback = f"{base_url}/"
    if not return_to:
        return fallback
    if any(ch in return_to for ch in _FORBIDDEN_REDIRECT_CHARS):
        return fallback
    if return_to != return_to.strip():
        return fallback
    try:
        parsed = urlparse(return_to)
    except ValueError:
        return fallback
    if not parsed.scheme and not parsed.netloc:
        # A path of this host starts with exactly one slash.
        if return_to.startswith("/") and not return_to.startswith("//"):
            return return_to
        return fallback
    if parsed.path.startswith("//"):
        return fallback
    base = urlparse(base_url)
    if (parsed.scheme, parsed.netloc) == (base.scheme, base.netloc):
        return return_to
    return fallback


def _safe_redirect_url(return_to: str | None, *, host_profile: str = DEFAULT_PROFILE_ID) -> str:
    """Validate ``return_to`` to prevent CWE-601 open-redirect attacks.

    Layered defense (Issue #776):

    1. Allow a path that starts with a single ``/``, or an absolute
       ``http``/``https`` URL. Rejects ``javascript:``, ``data:``,
       ``vbscript:``, ``file:``, etc.
    2. Reject any forbidden character (``\\``, CR, LF, TAB, NUL) and any
       leading whitespace — these enable backslash-trick navigation and
       header-injection style smuggling.
    3. Allow only same-origin absolute URLs (matched against
       ``FRONTEND_URL``/``API_URL`` or the dev localhost ports). ``https`` is
       also accepted for an origin configured with ``http``. The path of an
       absolute URL does not start with ``//``.

    Any input that fails the checks above resolves to the configured
    frontend dashboard so the user lands somewhere sane instead of being
    routed to an attacker-controlled origin.

    ``host_profile`` (#3400): on an additional host profile the target is
    judged by :func:`_profile_redirect_url` against the entry's base URL; the
    default profile, an unknown id and a listed entry that is not enabled are
    judged as before.
    """
    from urllib.parse import urlparse

    if host_profile != DEFAULT_PROFILE_ID:
        entry = profile_entry(host_profile)
        if entry is not None:
            return _profile_redirect_url(return_to, entry.base_url)

    frontend_url = frontend_base_url(strip_trailing_slash=True)
    default = f"{frontend_url}/workspace/dashboard"

    if not return_to:
        return default

    # Reject backslash + control bytes anywhere in the string (browser
    # \-to-/ normalisation, header smuggling) AND any leading/trailing
    # whitespace (strict strip() symmetry with frontend safeReturnTo #773).
    if any(ch in return_to for ch in _FORBIDDEN_REDIRECT_CHARS):
        return default
    if return_to != return_to.strip():
        return default

    # A path starts with a single ``/``.
    if return_to.startswith("/"):
        return default if return_to.startswith("//") else return_to

    # Everything else is an absolute URL, scheme allow-list first.
    scheme, separator, _ = return_to.partition("://")
    if not separator or scheme.lower() not in _ALLOWED_REDIRECT_SCHEMES:
        return default

    try:
        target = urlparse(return_to)
    except ValueError:
        return default
    if target.path.startswith("//"):
        return default

    # Same-origin absolute URLs only.
    for origin in (
        frontend_url,
        os.getenv("API_URL", "http://localhost:8080"),
        "http://localhost:8080",
        "http://localhost:3000",
    ):
        listed = urlparse(origin)
        if (
            target.netloc
            and target.netloc == listed.netloc
            and target.scheme in (listed.scheme, "https")
        ):
            return return_to
    return default


_LOGIN_ATTEMPT_PREFIX = "login_attempts:"
_MAX_LOGIN_ATTEMPTS = 5
_LOGIN_LOCKOUT_SECONDS = 300  # 5 minutes


def _normalize_login_identifier(identifier: str) -> str:
    """Normalize a login id / email for rate-limit keys (#1678).

    ``Admin`` and ``admin `` share one failure counter, and so do the case
    variants of an email address.
    """
    return identifier.strip().lower()


def _login_rate_key(identifier: str, user: User | None) -> str:
    """The failure counter a sign-in attempt counts against (#1678).

    An identifier that resolves to an account counts against the ACCOUNT, so
    its login id and its email share one budget and a success clears it.
    Anything else counts against the normalized identifier. The two
    namespaces are disjoint: a typed ``user:<id>`` is an identifier, never an
    account's counter.

    There is deliberately no per-client-address counter: behind a reverse
    proxy that does not forward the client address, every request shares the
    proxy's, and such a counter becomes a global lockout.
    """
    if user is not None:
        return _account_rate_key(user.user_id)
    return f"id:{_normalize_login_identifier(identifier)}"


def _account_rate_key(user_id: str) -> str:
    """The failure counter of an account — shared by the password and the TOTP step."""
    return f"user:{user_id}"


def _login_client_ip(request: Request) -> str:
    """Client address for audit rows and per-client limits.

    ``request.client`` is what the ASGI server resolved — behind a trusted
    proxy uvicorn's ``--proxy-headers`` / ``--forwarded-allow-ips`` already
    applied ``X-Forwarded-For`` — the same source the device-flow and DCR
    limiters use.
    """
    return request.client.host if request.client else "unknown"


def _check_login_rate_limit(rate_key: str) -> None:
    """Check brute-force protection. Raises 429 if too many attempts.

    Args:
        rate_key: The counter to check (see ``_login_rate_key``).
    """
    if not _session_manager:
        return
    attempts = _session_manager._redis.get(f"{_LOGIN_ATTEMPT_PREFIX}{rate_key}")
    if attempts and int(attempts) >= _MAX_LOGIN_ATTEMPTS:
        raise HTTPException(
            status_code=429,
            detail="Too many login attempts. Please try again later.",
        )


def _record_login_failure(rate_key: str) -> int:
    """Record a failed login attempt against ``rate_key``.

    Returns:
        The attempts now counted, including this one (0 without Redis).
    """
    if not _session_manager:
        return 0
    key = f"{_LOGIN_ATTEMPT_PREFIX}{rate_key}"
    pipe = _session_manager._redis.pipeline()
    pipe.incr(key)
    pipe.expire(key, _LOGIN_LOCKOUT_SECONDS)
    counted = pipe.execute()[0]
    return int(counted) if isinstance(counted, int | str) else 0


def _reserve_login_attempt(rate_key: str) -> int:
    """Take one attempt from the budget BEFORE a credential is checked.

    One ``INCR``, so the check and the record are a single Redis operation:
    of several requests arriving at once on different workers, those whose
    result exceeds ``_MAX_LOGIN_ATTEMPTS`` are refused (429) without a check,
    while a separate read-then-write would let every one of them guess once.
    The attempt is spent whether the check then fails or not; a sign-in that
    completes clears the budget anyway.

    Raises:
        HTTPException: 429 when the budget was already spent.

    Returns:
        The attempts counted, this one included.
    """
    attempt = _record_login_failure(rate_key)
    if attempt > _MAX_LOGIN_ATTEMPTS:
        raise HTTPException(
            status_code=429,
            detail="Too many login attempts. Please try again later.",
        )
    return attempt


def _clear_login_failures(rate_key: str) -> None:
    """Clear the failed attempts counted against ``rate_key`` on success."""
    if not _session_manager:
        return
    _session_manager._redis.delete(f"{_LOGIN_ATTEMPT_PREFIX}{rate_key}")


@functools.cache
def _dummy_password_hash() -> str:
    """A bcrypt hash of a random secret, computed once (#1678).

    Checked against on a sign-in miss so an unknown identifier costs the same
    bcrypt work as a wrong password — response time does not reveal whether an
    account exists.
    """
    return hash_password(secrets.token_urlsafe(16))


async def resolve_password_login_user(db: AsyncSession, identifier: str) -> User | None:
    """Find the account a password sign-in identifier names (#1678).

    Resolution order:

    1. An exact ``login_id`` match on an account with a password — the CLI
       admins' arbitrary login ids keep working unchanged.
    2. Otherwise, when the identifier looks like an email address, the
       account whose ``lower(email)`` equals ``lower(trim(identifier))``, whose
       email is verified and which has a password. ``@local`` addresses (CLI
       admins) never match. More than one match — accounts whose emails
       differ only by case — fails closed.

    Args:
        db: The async session.
        identifier: What the person typed as "Login ID or email".

    Returns:
        The user, or ``None`` when nothing (or more than one thing) matches.
    """
    result = await db.execute(
        select(User).where(User.login_id == identifier, User.password_hash.is_not(None))
    )
    user = result.scalar_one_or_none()
    if user is not None or "@" not in identifier:
        return user
    return await find_password_user_by_email(db, identifier)


# #1665: a password login that stops at the MFA step carries its terms
# acceptance to /mfa/verify beside ``mfa_pending:{token}`` — a separate key, so
# the pending token's value contract (the bare user_id) is unchanged.
_MFA_ACCEPTED_TERMS_KEY = "mfa_pending_terms:{token}"


def _remember_mfa_accepted_terms(mfa_token: str, accepted_terms: str | None) -> None:
    """Bind a well-formed ``accepted_terms`` to a pending MFA token (#1665)."""
    if not accepted_terms or not _session_manager:
        return
    if current_terms_version() is None:
        return
    if not TERMS_VERSION_RE.fullmatch(accepted_terms):
        return
    _session_manager._redis.setex(
        _MFA_ACCEPTED_TERMS_KEY.format(token=mfa_token), 300, accepted_terms
    )


def _take_mfa_accepted_terms(mfa_token: str) -> str | None:
    """Read-and-delete the acceptance bound to a pending MFA token (#1665)."""
    if not _session_manager:
        return None
    key = _MFA_ACCEPTED_TERMS_KEY.format(token=mfa_token)
    value = _session_manager._redis.get(key)
    if not value:
        return None
    _session_manager._redis.delete(key)
    return value if isinstance(value, str) else None


# The fingerprint of the password hash a pending MFA step verified (#1809),
# beside ``mfa_pending:{token}`` and with the same lifetime.
_MFA_PENDING_CRED_KEY = "mfa_pending_cred:{token}"

# A TOTP code the second factor accepted, so it is not accepted again. The
# marker is keyed by a digest of the code (never the code itself) and lives
# past the code's validity: ``verify_totp`` accepts a code for its own 30 s
# step and one on either side, so a code is good for at most 90 s.
_MFA_USED_CODE_KEY = "mfa_totp_used:{user_id}:{digest}"
_MFA_USED_CODE_TTL_SECONDS = 120


def _claim_totp_code(user_id: str, code: str) -> bool:
    """Mark an accepted TOTP code as used; False when it already was.

    One ``SET NX``, so of two sign-ins presenting the same code at once only
    one completes.
    """
    if not _session_manager:
        return True
    digest = hashlib.sha256(f"{user_id}:{code}".encode()).hexdigest()
    key = _MFA_USED_CODE_KEY.format(user_id=user_id, digest=digest)
    return bool(_session_manager._redis.set(key, "1", nx=True, ex=_MFA_USED_CODE_TTL_SECONDS))


def _pending_user_id(mfa_token: str) -> str:
    """The account a pending second step belongs to, without consuming it.

    #1718: a token that cannot be UTF-8 encoded was never issued, and it
    would raise as a Redis key, so it is refused before the read.

    Raises:
        AuthenticationError: The token is unencodable, unknown or expired.
    """
    if not is_utf8_encodable(mfa_token):
        raise AuthenticationError("Invalid or expired MFA session")
    user_id = _session_manager._redis.get(f"mfa_pending:{mfa_token}") if _session_manager else None
    if not isinstance(user_id, str) or not user_id:
        raise AuthenticationError("Invalid or expired MFA session")
    return user_id


def _take_pending_fingerprint(mfa_token: str) -> str:
    """Take the password fingerprint of a pending step: its single-use guard (#1809).

    Of two requests racing on one token, whichever factor each presents,
    only the one whose DELETE removed the key goes on. A step written without
    a fingerprint (before #1809 shipped) is refused: sign in again. The loser
    deletes the pending token and nothing else: the terms key is left to the
    winner.

    Raises:
        AuthenticationError: The fingerprint is missing or another request took it.
    """
    if not _session_manager:
        raise AuthenticationError("Invalid or expired MFA session")
    cred_key = _MFA_PENDING_CRED_KEY.format(token=mfa_token)
    verified = _session_manager._redis.get(cred_key)
    taken = _session_manager._redis.delete(cred_key)
    if not isinstance(verified, str) or not verified or not taken:
        _session_manager._redis.delete(f"mfa_pending:{mfa_token}")
        raise AuthenticationError("Invalid or expired MFA session")
    return verified


def _refuse_second_factor(
    user_id: str, mfa_token: str, request: Request, attempt: int, message: str
) -> NoReturn:
    """Answer a second factor that was not accepted: a wrong (or used) code, or a passkey.

    The pending step is consumed. The attempt was taken from the account's
    sign-in budget — the one wrong passwords draw on — before the factor was
    checked (``_reserve_login_attempt``), so nothing is counted here. The
    attempt that spends the budget tells the owner, and only that one (its
    ``INCR`` result is the limit itself): unlike a wrong password, which
    anyone can send, a refused second factor was sent by someone who had the
    password.
    """
    if _session_manager:
        _session_manager._redis.delete(f"mfa_pending:{mfa_token}")
    if attempt == _MAX_LOGIN_ATTEMPTS:
        logger.warning("mfa_second_factor_locked", user_id=user_id)
        spawn_security_notification(
            user_id=user_id, event=SecurityEvent.SECOND_FACTOR_LOCKED, request=request
        )
    raise AuthenticationError(message)


async def _second_factor_plan(user: User) -> SignInPlan:
    """The second step a verified password sign-in stops at (#3162).

    An account with TOTP switched on stops at a pending step, as it always
    has; the step also accepts a passkey when the account has one. With
    ``REQUIRE_MFA_FOR_PASSWORD`` on, an account it covers whose only factor
    is a passkey stops at the passkey step, and one without a factor gets
    its session with ``enrolment_required`` (the gate holds it). See
    ``sign_in_policy.sign_in_plan`` for the table.

    With the mode ``off`` and no TOTP there is no step and no database read:
    the sign-in is exactly what it was. Otherwise one statement. Should the
    row be gone by then, an account that had TOTP still stops at the TOTP
    step (the next request finds no account and refuses).

    Raises:
        MemoryCloudException: 503 ``AUTH-304`` when that read fails, before
            any session or pending step is written (as the policy's other reads).
    """
    mode = enforcement_mode()
    had_totp = bool(user.totp_enabled and user.totp_secret)
    if mode == "off" and not had_totp:
        return SignInPlan([])
    try:
        async with asynccontextmanager(get_db)() as db:
            state = await load_account_state(db, user.user_id, mode)
    except Exception as exc:
        logger.error("sign_in_policy_read_failed", error_type=type(exc).__name__)
        raise policy_unavailable_error() from exc
    if state is None:
        return SignInPlan(["totp"] if had_totp else [])
    plan = sign_in_plan(mode, state)
    if had_totp and not plan.methods:
        # TOTP was switched off between the lookup and this read: keep the step.
        return SignInPlan(["totp"])
    return plan


async def _record_enrolment_required(user_id: str, request: Request) -> None:
    """Audit a password sign-in held for enrolment (#3162), in its own session.

    One ``mfa_enrolment_required`` row: the account was in scope of
    ``REQUIRE_MFA_FOR_PASSWORD`` without a second step when the sign-in plan
    ran. Not a list of the accounts held at the gate: sessions held later, or
    opened another way, write none (the ``mfa_gate_refused`` log covers
    them). A failed insert is logged and does not fail the sign-in: the gate
    holds the session either way.
    """
    try:
        async with asynccontextmanager(get_db)() as db:
            db.add(
                AuditLog(
                    action="mfa_enrolment_required",
                    resource="user:mfa",
                    user_id=user_id,
                    user_email="self-service",
                    ip_address=_login_client_ip(request),
                    user_agent=request.headers.get("user-agent"),
                )
            )
    except Exception as exc:
        logger.error("mfa_enrolment_audit_failed", user_id=user_id, error_type=type(exc).__name__)


async def _password_still_current(user_id: str, fingerprint: str | None) -> bool:
    """Is the password a sign-in verified still the committed one? (#1809)

    Run AFTER the sign-in has written its session: the read waits for a
    password write in progress (see ``password_unchanged``). Ends its
    transaction at once so the share lock does not outlive the answer. A
    database error propagates: the caller fails closed, but as an outage,
    not as a wrong password.
    """
    async for db in get_db():
        try:
            return await password_unchanged(db, user_id, fingerprint)
        finally:
            await db.rollback()
    return False


class _SignInDisplacedError(Exception):
    """The session a sign-in wrote was swept before the sign-in completed."""


async def _open_password_session(
    user: User, fingerprint: str | None, *, amr: SessionAmr, host_profile: str
) -> str:
    """Write the session for a verified password sign-in, then re-check the password.

    A password reset, set-up, change or removal signs the account out BEFORE
    it commits. A sign-in that verified the old hash and writes its session
    after that sweep would keep a session the new password never authorized,
    so the session is written first and the password re-read second: if it
    changed in between, the session is deleted and the sign-in fails like a
    wrong password (#1809).

    Only the new session exists while the password is re-read. The sweep of
    the account's other sessions, the personal workspace and ``last_login_at``
    wait for the answer (#1878): a sign-in that is refused here must not sign
    out the session a password change deliberately kept, nor record a login.
    Of two sign-ins that overlap, the first to finish keeps its session and
    the other is told to try again (see ``_complete_password_sign_in``).
    """
    session_id = await _create_password_session(
        user_id=user.user_id,
        email=user.email,
        name=user.name,
        role=user.role,
        amr=amr,
        host_profile=host_profile,
    )
    # One fail-closed path for both steps: without the re-check's answer, or
    # with the other sessions not swept, the new session cannot be kept. A
    # correct password is not a credential failure, so say "try again".
    step = "recheck"
    still_current = False
    try:
        still_current = await _password_still_current(user.user_id, fingerprint)
        if still_current:
            step = "completion"
            completed = await _complete_password_sign_in(
                user.user_id, user.email, session_id, host_profile=host_profile
            )
            if not completed:
                # The new session is already gone: an overlapping sign-in
                # won, or a password write swept it after the re-check. A
                # retry gets the right answer in both cases (signed in, or
                # wrong password).
                raise _SignInDisplacedError()
    except Exception as exc:
        if _session_manager:
            _session_manager.delete_session(session_id)
        if isinstance(exc, _SignInDisplacedError | SweepLeaseLostError):
            # Both are the race's expected outcome (#1918: a later sign-in
            # overtook this one's sweep), not a failure.
            logger.warning("password_login_displaced", user_id=user.user_id)
        else:
            logger.error(
                f"password_login_{step}_failed",
                user_id=user.user_id,
                error_type=type(exc).__name__,
            )
        raise HTTPException(
            status_code=503, detail="Sign-in is temporarily unavailable. Please try again."
        ) from exc
    if not still_current:
        if _session_manager:
            _session_manager.delete_session(session_id)
        logger.warning("password_login_superseded", user_id=user.user_id)
        raise InvalidCredentialsError()
    return session_id


class ProfileStartStep(BaseModel):
    """What a password sign-in answers when the account first has to confirm
    that it starts using the host profile (#3401). No route's response model."""

    success: bool = True
    mfa_required: bool = False
    profile_start_required: bool = True


#: The longest target a start ticket keeps; a longer one is left out.
_START_RETURN_TO_MAX = 8192


async def _answer_profile_start(
    request: Request,
    user: User,
    fingerprint: str | None,
    *,
    amr: Literal["pwd", "pwd+mfa"],
    method: ProofMethod,
    host_profile: str,
    return_to: str | None,
) -> Response:
    """Answer a proven identity that may start the host profile: a start ticket, no session (#3401).

    The ticket keeps ``return_to`` when the profile accepts it as it is, so
    that the confirmation can go on where the sign-in was to lead.

    The password is re-read first, as after a session write: at the second
    step ``user`` was read again, so only ``fingerprint`` says whether the
    password the first step verified is still the account's.
    """
    try:
        still_current = await _password_still_current(user.user_id, fingerprint)
    except Exception as exc:
        logger.error(
            "profile_start_recheck_failed", account_id=user.id, error_type=type(exc).__name__
        )
        raise SignupSessionUnavailableError(
            "Sign-in is temporarily unavailable. Please try again."
        ) from exc
    if not still_current:
        logger.warning("profile_start_superseded", account_id=user.id)
        await _record_superseded_password(request, user.user_id, method)
        raise InvalidCredentialsError()
    kept = (
        return_to
        if return_to
        and len(return_to) <= _START_RETURN_TO_MAX
        and _safe_redirect_url(return_to, host_profile=host_profile) == return_to
        else None
    )
    try:
        value = await issue_start_ticket(
            user, amr=amr, method=method, host_profile=host_profile, return_to=kept
        )
    except Exception as exc:
        logger.error(
            "profile_start_ticket_failed", account_id=user.id, error_type=type(exc).__name__
        )
        raise SignupSessionUnavailableError(
            "Sign-in is temporarily unavailable. Please try again."
        ) from exc
    response = Response(content=ProfileStartStep().model_dump_json(), media_type="application/json")
    set_start_cookie(response, value)
    logger.info("profile_start_ticket_issued", account_id=user.id)
    return response


async def _record_superseded_password(
    request: Request, user_id: str, method: sign_in_records.SignInMethod
) -> None:
    """Record a sign-in ``_open_password_session`` refused: the password changed (#3164)."""
    await sign_in_records.record_failure(
        request, method=method, reason="password_changed", user_id=user_id
    )


async def _record_profile_refusal(
    request: Request, user_id: str | None, method: sign_in_records.SignInMethod
) -> None:
    """Record a sign-in the host profile access decision refused (#3389)."""
    await sign_in_records.record_failure(
        request, method=method, reason="profile_not_allowed", user_id=user_id
    )


def _second_steps_offered(
    methods: list[SecondStepMethod], host_profile: str
) -> list[SecondStepMethod]:
    """The second steps this host profile can finish: no passkey step off the default one."""
    if host_profile == DEFAULT_PROFILE_ID:
        return methods
    return [method for method in methods if method != "passkey"]


def _require_pending_profile(mfa_token: str, *, host_profile: str) -> None:
    """Refuse a pending second step that another host profile issued, as an unknown token.

    Nothing is consumed and no attempt is counted. No Redis command while no
    host profile is configured.
    """
    redis = _session_manager._redis if _session_manager else None
    if redis is not None and not flow_profile_matches(
        redis, MFA_PENDING_PROFILE_KEY.format(token=mfa_token), host_profile=host_profile
    ):
        raise AuthenticationError("Invalid or expired MFA session")


async def _record_password_failure(
    request: Request, counted: int, *, user_id: str | None = None, identifier: str | None = None
) -> None:
    """Record a refused password (#3164); the one that spends the budget is a lockout too.

    ``counted`` is the budget's count after this failure
    (``_record_login_failure``): it reaches the limit once per lockout, as the
    next attempt is refused before a password is checked.
    """
    await sign_in_records.record_failure(
        request,
        method="password",
        reason="invalid_credentials",
        user_id=user_id,
        identifier=identifier,
    )
    if counted == _MAX_LOGIN_ATTEMPTS:
        await sign_in_records.record_lockout(
            request, method="password", user_id=user_id, identifier=identifier
        )


async def _record_password_login_disabled(request: Request, login_id: str) -> None:
    """Record a password step refused by ``PASSWORD_LOGIN_ENABLED=false`` (#3164).

    Nothing is looked up while the switch is off, so the row is anonymous,
    keyed by the typed identifier's hash and coalesced like any anonymous
    failure; a login id that cannot be hashed (#1718) counts in the shared
    anonymous row. No attempt budget is spent, so there is no lockout row.
    The second steps (a pending token only) and the emailed password links
    write no row: the account behind a pending token is not read either.
    """
    await sign_in_records.record_failure(
        request,
        method="password",
        reason="password_login_disabled",
        identifier=login_id if is_utf8_encodable(login_id) else None,
    )


async def record_second_factor_refusal(
    request: Request,
    user_id: str,
    attempt: int,
    *,
    method: sign_in_records.SignInMethod,
    reason: sign_in_records.FailureReason,
) -> None:
    """Record a refused second factor (#3164), and the lockout of the attempt that spent the budget.

    The same ``attempt == _MAX_LOGIN_ATTEMPTS`` rule as the owner's notice in
    ``_refuse_second_factor``. Never raises.
    """
    await sign_in_records.record_failure(request, method=method, reason=reason, user_id=user_id)
    if attempt == _MAX_LOGIN_ATTEMPTS:
        await sign_in_records.record_lockout(request, method=method, user_id=user_id)


@router.get("/config")
async def get_auth_config(request: Request):
    """Get authentication configuration (public).

    ``password_login_enabled`` is ``PASSWORD_LOGIN_ENABLED`` (#3162): the web
    UI hides the password form and the forgot-password link when it is false.
    ``turnstile_site_key`` (#3243) is set while Turnstile is on: the web UI
    then renders the widget on the password sign-in, password reset request
    and email sign-up forms and sends its token as ``turnstile_token``.
    On an additional host profile ``google_oauth_enabled`` says whether it has a
    Google client of its own, and ``github_oauth_enabled`` is false (#3389).
    """
    host_profile = request_profile_id(request)
    # #3389: a provider is offered only where its sign-in can start.
    offered = profile_surfaces.provider_sign_in_offered(host_profile)
    providers = configured_sign_in_providers()
    return AuthConfigResponse(
        password_login_enabled=password_login_enabled(),
        google_oauth_enabled=(
            "google" in providers
            if host_profile == DEFAULT_PROFILE_ID
            else profile_surfaces.google_sign_in_offered(host_profile)
        ),
        github_oauth_enabled=offered and "github" in providers,
        turnstile_site_key=turnstile_site_key(),
    )


@router.post("/login")
async def password_login(
    body: PasswordLoginRequest,
    request: Request,
    return_to: str | None = Query(None),
):
    """Authenticate with a login ID or a verified email, and a password.

    ``login_id`` carries either an admin login ID or (#1678) the verified
    email of an account that has a password — see
    ``resolve_password_login_user``. Every failure is the same generic 401;
    an unknown identifier costs the same bcrypt work as a wrong password.
    Failures count per resolved account, or per normalized identifier when
    nothing resolves.

    ``PASSWORD_LOGIN_ENABLED=false`` (#3162): 403 ``AUTH-312`` before any
    lookup, password check or attempt budget. The refusal is a
    ``sign_in_failed`` row with reason ``password_login_disabled`` (#3164),
    anonymous and keyed by the typed identifier's hash (no account is read).

    With Turnstile on (#3243) the body needs a ``turnstile_token`` for the
    action ``login``: 403 ``AUTH-314`` otherwise, after the attempt budget is
    read (a locked identifier answers 429 without a siteverify call) and
    before any password work. A refusal counts no attempt against the
    identifier, and none against the client address either (see
    ``_login_rate_key``): Turnstile never answers 429 here.

    The account's access to the request's host profile is decided once the
    password is verified, before the second step is planned or a pending step
    is written (#3389), and again when the session is written. A refusal is
    403 ``AUTH-315`` with a ``sign_in_failed`` row; neither it nor a decision
    that cannot be read (503 ``AUTH-304``) changes the attempt budget.
    """
    try:
        require_password_login()
    except PasswordLoginDisabledError:
        await _record_password_login_disabled(request, body.login_id)
        raise
    if not _session_manager:
        raise HTTPException(status_code=500, detail="Session manager not initialized")

    # #1718: a login id that cannot be UTF-8 encoded (a "\ud800" JSON escape)
    # matches no stored login id, and it would raise as a Redis key or a query
    # parameter. Same answer as an unknown login id, before either lookup.
    if not is_utf8_encodable(body.login_id):
        raise InvalidCredentialsError()

    user: User | None = None
    async for db in get_db():
        user = await resolve_password_login_user(db, body.login_id)
        break

    # Brute-force protection: one budget per account (see _login_rate_key).
    rate_key = _login_rate_key(body.login_id, user)
    _check_login_rate_limit(rate_key)

    # #3243: same answer whether or not the identifier resolved.
    await require_turnstile(body.turnstile_token, "login", _login_client_ip(request))

    # bcrypt is CPU-bound for ~100 ms+: run it off the event loop.
    if not user or not user.password_hash:
        dummy_hash = await asyncio.to_thread(_dummy_password_hash)
        await asyncio.to_thread(verify_password, body.password, dummy_hash)
        counted = _record_login_failure(rate_key)
        # #3164: the typed identifier is stored only as a keyed hash.
        await _record_password_failure(request, counted, identifier=body.login_id)
        raise InvalidCredentialsError()

    if not await asyncio.to_thread(verify_password, body.password, user.password_hash):
        counted = _record_login_failure(rate_key)
        await _record_password_failure(request, counted, user_id=user.user_id)
        raise InvalidCredentialsError()

    verified = credential_fingerprint(user.password_hash, getattr(user, "mfa_generation", None))

    host_profile = request_profile_id(request)
    access = await profile_access(user.user_id, host_profile=host_profile)
    if access == "unavailable":
        raise HostProfileAccessUnavailableError()
    if access not in ("allow", "start"):
        await _record_profile_refusal(request, user.user_id, "password")
        raise HostProfileAccessRefusedError()

    # MFA check. The budget is NOT cleared here: the second factor draws on it
    # (see ``_refuse_second_factor``), and a correct password must not refill
    # it — someone who has the password would otherwise get unlimited guesses.
    plan = await _second_factor_plan(user)
    methods = _second_steps_offered(plan.methods, host_profile)
    if plan.methods and not methods:
        # The account's only second step cannot be finished on this profile.
        await _record_profile_refusal(request, user.user_id, "password")
        raise HostProfileAccessRefusedError()
    if methods:
        mfa_token = secrets.token_urlsafe(32)
        # #3389: the step finishes only on the profile it was issued on.
        remember_flow_profile(
            _session_manager._redis,
            MFA_PENDING_PROFILE_KEY.format(token=mfa_token),
            300,
            host_profile=host_profile,
        )
        _session_manager._redis.setex(f"mfa_pending:{mfa_token}", 300, user.user_id)
        # #1809: the second step re-checks the password this step verified.
        _session_manager._redis.setex(_MFA_PENDING_CRED_KEY.format(token=mfa_token), 300, verified)
        # #1665: the acceptance waits beside the pending MFA step and is
        # recorded only once the second factor succeeds.
        _remember_mfa_accepted_terms(mfa_token, body.accepted_terms)

        return PasswordLoginStep(
            success=True, mfa_required=True, mfa_session_token=mfa_token, mfa_methods=methods
        )

    if access == "start":
        # #3401: the identity is proven; the account confirms the start of
        # the host profile before any session is written.
        response = await _answer_profile_start(
            request,
            user,
            verified,
            amr="pwd",
            method="password",
            host_profile=host_profile,
            return_to=return_to,
        )
        _clear_login_failures(rate_key)
        return response

    # No MFA — create session. The budget is cleared only once the sign-in
    # stands (a superseded password is refused above as a wrong one).
    try:
        session_id = await _open_password_session(
            user, verified, amr="pwd", host_profile=host_profile
        )
    except InvalidCredentialsError:
        await _record_superseded_password(request, user.user_id, "password")
        raise
    except HostProfileAccessRefusedError:
        await _record_profile_refusal(request, user.user_id, "password")
        raise
    _clear_login_failures(rate_key)
    if plan.enrolment_required:
        # #3162: the session opens and the gate holds it; the response says
        # nothing about the gate (``/auth/me`` is the one source).
        await _record_enrolment_required(user.user_id, request)
    # #3164: a held sign-in is still a sign-in.
    await sign_in_records.record_success(
        request, user_id=user.user_id, method="password", held=plan.enrolment_required
    )
    await _record_terms_acceptance(
        user_id=user.user_id,
        email=user.email,
        accepted_terms=body.accepted_terms,
        source="password",
        request=request,
    )

    response = Response(
        content=PasswordLoginResponse(
            success=True,
            mfa_required=False,
            redirect_url=_safe_redirect_url(return_to, host_profile=host_profile),
        ).model_dump_json(),
        media_type="application/json",
    )
    _set_session_cookie(response, session_id)
    # #1769: alert the owner when this browser has not signed in before.
    await note_browser_sign_in(request, response, user_id=user.user_id, sign_in_method="Password")

    # #3202: ``users.id``; ``user_id`` is the IdP sub of an OAuth-created account.
    logger.info("password_login_successful", account_id=user.id)
    return response


@router.post("/mfa/verify")
async def mfa_verify(
    body: MfaVerifyRequest,
    request: Request,
    return_to: str | None = Query(None),
):
    """Verify TOTP code and create session.

    ``PASSWORD_LOGIN_ENABLED=false`` (#3162): 403 ``AUTH-312`` first, so a
    pending step issued before the restart cannot finish.

    The step finishes only on the host profile that issued it; on another one
    the token is unknown. The account's access to that profile is decided
    again before the attempt is reserved (#3389): a refusal (403
    ``AUTH-315``) there consumes nothing.
    """
    require_password_login()
    if not _session_manager:
        raise HTTPException(status_code=500, detail="Session manager not initialized")

    # #1718: an unencodable token is refused in ``_pending_user_id``. A wrong
    # ``totp_code`` of that kind is handled by ``verify_totp`` (a wrong code,
    # so the pending token is deleted).
    user_id = _pending_user_id(body.mfa_session_token)
    host_profile = request_profile_id(request)
    _require_pending_profile(body.mfa_session_token, host_profile=host_profile)
    method: sign_in_records.SignInMethod = (
        "password_recovery_code" if is_recovery_code(body.totp_code) else "password_totp"
    )
    # #3389: decided again before the attempt is reserved. The pending step
    # lives five minutes; a refusal here consumes nothing.
    access = await profile_access(user_id, host_profile=host_profile)
    if access == "unavailable":
        raise HostProfileAccessUnavailableError()
    if access not in ("allow", "start"):
        await _record_profile_refusal(request, user_id, method)
        raise HostProfileAccessRefusedError()

    async for db in get_db():
        result = await db.execute(select(User).where(User.user_id == user_id))
        user = result.scalar_one_or_none()
        break

    if not user or not user.totp_secret:
        raise AuthenticationError("MFA not configured")

    # The second factor draws on the account's sign-in budget, the one wrong
    # passwords count against. The attempt is taken (one INCR) before the code
    # is checked, so concurrent requests on several workers cannot each guess
    # once past the limit. Spent, the step answers 429 before anything is
    # consumed: a pending token issued before the lockout expires with it.
    attempt = _reserve_login_attempt(_account_rate_key(user.user_id))

    try:
        totp_secret = get_encryptor().decrypt(user.totp_secret)
    except Exception as e:
        raise HTTPException(status_code=500, detail="Failed to decrypt MFA secret") from e

    # #1809: the password the first step verified, and the step's single-use
    # guard (shared with the passkey step, #3162). Taken FIRST, before the
    # TOTP check and the terms key, so the loser consumes nothing.
    verified = _take_pending_fingerprint(body.mfa_session_token)

    # #1665: single-use like the pending token itself — taken (and deleted) on
    # the success and the failure path alike.
    accepted_terms = _take_mfa_accepted_terms(body.mfa_session_token)

    # A wrong code, or a code this account already signed in with, consumes
    # the pending step and is answered 401 (the attempt is already counted).
    # The fingerprint key is already gone: the single-use guard above took it.
    claim: RecoveryClaim | None = None
    if is_recovery_code(body.totp_code):
        async with asynccontextmanager(get_db)() as db:
            claim = await claim_login_code(db, user.user_id, body.totp_code)
        accepted = claim is not None
    else:
        accepted = verify_totp(totp_secret, body.totp_code) and _claim_totp_code(
            user.user_id, body.totp_code
        )
    if not accepted:
        await record_second_factor_refusal(
            request, user.user_id, attempt, method=method, reason="invalid_code"
        )
        _refuse_second_factor(
            user.user_id,
            body.mfa_session_token,
            request,
            attempt,
            "Invalid TOTP code. Please login again.",
        )

    session_id: str | None = None
    try:
        _session_manager._redis.delete(f"mfa_pending:{body.mfa_session_token}")
        if access == "start":
            response = await _answer_profile_start(
                request,
                user,
                verified,
                amr="pwd+mfa",
                method=method,
                host_profile=host_profile,
                return_to=return_to,
            )
        else:
            try:
                session_id = await _open_password_session(
                    user, verified, amr="pwd+mfa", host_profile=host_profile
                )
            except InvalidCredentialsError:
                await _record_superseded_password(request, user.user_id, method)
                raise
            except HostProfileAccessRefusedError:
                await _record_profile_refusal(request, user.user_id, method)
                raise
            response = Response(
                content=PasswordLoginResponse(
                    success=True,
                    mfa_required=False,
                    redirect_url=_safe_redirect_url(return_to, host_profile=host_profile),
                ).model_dump_json(),
                media_type="application/json",
            )
            _set_session_cookie(response, session_id)
        if claim:
            audit = AuditLog(
                user_id=user.user_id,
                user_email="self-service",
                resource="user:mfa",
                action=SecurityEvent.RECOVERY_CODE_USED.value,
                ip_address=_login_client_ip(request),
                user_agent=request.headers.get("user-agent"),
            )
            async with asynccontextmanager(get_db)() as db:
                if not await settle_login_code(db, user.user_id, claim, audit=audit):
                    raise AuthenticationError(
                        "Recovery code expired or replaced. Please sign in again."
                    )
    except BaseException:
        try:
            if session_id:
                _session_manager.delete_session(session_id)
        finally:
            if claim:
                async with asynccontextmanager(get_db)() as db:
                    await settle_login_code(db, user.user_id, claim, audit=None)
        raise

    try:
        await asyncio.to_thread(_clear_login_failures, _account_rate_key(user.user_id))
    except RedisError:
        # The sign-in stands and a recovery code has already been consumed.
        logger.warning("mfa_sign_in_budget_clear_failed", user_id=user.user_id)
    if claim:
        spawn_security_notification(
            user_id=user.user_id, event=SecurityEvent.RECOVERY_CODE_USED, request=request
        )
    if access == "start":
        # #3401: no sign-in happened yet; the confirmation records it.
        return response
    await _record_terms_acceptance(
        user_id=user.user_id,
        email=user.email,
        accepted_terms=accepted_terms,
        source="password",
        request=request,
    )

    # #1769: the second factor passed — only now is this a sign-in to record.
    await note_browser_sign_in(request, response, user_id=user.user_id, sign_in_method="Password")
    await sign_in_records.record_success(request, user_id=user.user_id, method=method)

    logger.info(f"MFA verification successful: account={user.id}")
    return response


# Include subrouters
router.include_router(google_router)
router.include_router(github_router)
