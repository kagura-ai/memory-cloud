"""Self-service account erasure endpoints (Issue #360) and multi-provider
account linking (Issue #517).

Routes that let an authenticated user request, confirm, cancel, and
inspect their own GDPR-Art.17 / APPI account-deletion flow. Admin force-
erase lives in `admin.py` and goes through the same service.

Two different kinds of "linking" live here, under two OpenAPI tags (#1807):

* **Sign-in providers** (``account-linking``, #517) — more ways to sign in to
  ONE account: ``link-provider`` initiates an OAuth round-trip to bind a new
  IdP identity, ``unlink-provider`` removes one, and ``providers`` lists them.
* **Identity links** (``identity-links``, #1784) — separate ACCOUNTS, each
  with its own sign-in, counted as one owner of their private contexts:
  ``identity-links`` lists the linked and the linkable accounts, links one,
  unlinks one, or leaves the set. A link is proved by the browser session
  holding both accounts, each with a credential proved within
  ``IDENTITY_LINK_SIGN_IN_WINDOW`` (#1803, #1818), never by an email match.

Auth model: every endpoint uses `SessionUser` (browser session only, no
API keys) — a leaked API key must never be enough to trigger account
self-deletion. This mirrors the discipline already used by `/users/me`
and the billing checkout endpoints.
"""

from __future__ import annotations

import secrets
from datetime import datetime
from typing import Literal
from uuid import UUID

from fastapi import APIRouter, BackgroundTasks, Depends, HTTPException, Request
from pydantic import BaseModel, Field
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

import auth.profile_surfaces as profile_surfaces
from api.routes import auth as auth_module
from api.routes.me_oauth import (
    INTENT_KEY,
    RETURN_TO_KEY,
    SESSION_KEY,
    STATE_TTL,
    USER_KEY,
    _build_authorization_url,
)
from api.routes.passkeys import Proof, _owner, _prove
from auth.dependencies import SessionUser
from auth.flow_profile import OAUTH_STATE_PROFILE_KEY, remember_flow_profile
from auth.host_profile import request_profile_id
from auth.session import SESSION_COOKIE_NAME
from auth.session_grant import profile_access, profile_access_in_force
from auth.sign_in_policy import SessionVerdict, session_verdict, verdict_needed
from config.constants import IDENTITY_LINK_SIGN_IN_WINDOW
from db.base import get_db
from models.api_base import TZAwareBaseModel
from models.auth import User, UserOAuthProvider
from services.account_erasure_service import AccountErasureService
from services.account_linking_service import AccountLinkingService
from services.identity_link_service import IdentityLinkService
from services.security_notification_service import (
    PROVIDER_SIGN_IN_LABELS,
    SecurityEvent,
    schedule_security_notification,
)
from utils.datetime import to_utc_iso
from utils.exceptions import (
    HostProfileAccessUnavailableError,
    IdentityLinkSignInRequiredError,
    NotFoundException,
    SurfaceSwitchedOffError,
)
from utils.logger import get_logger

logger = get_logger(__name__)

router = APIRouter(prefix="/me/account", tags=["account-erasure"])


# ---------------------------------------------------------------------------
# Schemas — kept inline (small + endpoint-specific). Mirrors the lightweight
# schema discipline used by routes/users.py.
# ---------------------------------------------------------------------------


class ErasureRequestCreateResponse(TZAwareBaseModel):
    """Returned after creating a self-service erasure request.

    The confirmation token is delivered through one of two channels
    depending on whether the account has a password (Issue #469; since #1678
    an OAuth account that added a password counts as a password user):

    - **Users with a password**: ``confirm_token`` is populated in this
      response. The user re-enters their password alongside this token at
      ``POST /me/account/erasure-confirm`` (the password is the second
      factor — the response token is the first).
    - **Users without a password**: ``confirm_token`` is ``None`` here. The token is
      delivered via email to the user's account address as a one-time
      confirm link. Email is the canonical second factor for OAuth, just
      as the password re-prompt is for password-auth users — keeping the
      raw token out of the response body removes a redundant copy that
      would otherwise widen the disclosure surface (proxy access logs,
      browser devtools, frontend error-reporters) once email actually
      delivers it.

    The raw token is stored in Redis under ``erasure_token:{token}`` with
    a 1-hour TTL and is single-use regardless of delivery channel. The
    Redis key maps token → ``request_id`` only — it is NOT session-bound.
    Confirmation additionally requires the authenticated session user to
    match the erasure request's ``user_id`` (enforced by
    ``confirm_self_service``), so a leaked token alone is insufficient
    without the matching session cookie.

    The frontend SHOULD treat this token as sensitive and not log it.
    """

    request_id: UUID
    status: str
    requested_at: datetime
    confirm_token: str | None = Field(
        default=None,
        description=(
            "One-time confirmation token, valid for 1 hour. **Populated only "
            "for users with a password** — they re-enter their password "
            "alongside this token at POST /me/account/erasure-confirm. **For "
            "users without a password this is null** and the token is "
            "delivered via email."
        ),
    )


class ErasureConfirmRequest(BaseModel):
    """Payload for POST /me/account/erasure-confirm."""

    token: str
    password: str | None = Field(
        default=None,
        description="Required only for users with a password. Others omit.",
    )


class ErasureRequestStateResponse(TZAwareBaseModel):
    """Read-only view of an erasure request's lifecycle state."""

    request_id: UUID
    status: str
    is_self_service: bool
    requested_at: datetime
    confirmed_at: datetime | None = None
    scheduled_for: datetime | None = None
    started_at: datetime | None = None
    completed_at: datetime | None = None
    cancelled_at: datetime | None = None
    failure_reason: str | None = None


def _state_response(request) -> ErasureRequestStateResponse:
    """Project an ErasureRequest ORM row to the public response shape.

    The deleted_data_summary, ip_address, and user_agent fields are
    intentionally NOT exposed to the user — they are admin-only audit
    artifacts.
    """
    return ErasureRequestStateResponse(
        request_id=request.id,
        status=request.status,
        is_self_service=request.is_self_service,
        requested_at=request.requested_at,
        confirmed_at=request.confirmed_at,
        scheduled_for=request.scheduled_for,
        started_at=request.started_at,
        completed_at=request.completed_at,
        cancelled_at=request.cancelled_at,
        failure_reason=request.failure_reason,
    )


# ---------------------------------------------------------------------------
# Endpoints
# ---------------------------------------------------------------------------


@router.post(
    "/erasure-request",
    response_model=ErasureRequestCreateResponse,
    status_code=201,
)
async def create_erasure_request(
    request: Request,
    user: SessionUser,
    db: AsyncSession = Depends(get_db),
) -> ErasureRequestCreateResponse:
    """Create a pending erasure request and issue a one-time token.

    Returns 201 with the new request's state. The ``confirm_token`` field
    in the response is populated for password-auth users and ``null`` for
    OAuth users (Issue #469): OAuth users receive the token via email
    instead, keeping the raw secret out of the response surface.

    Other status codes:
        - 403: user is the protected initial admin
        - 409: an active erasure request already exists for this user
          (``ERASURE-006``), or the user owns a workspace with a running
          paid subscription (``BILLING-005``, Issue #1940)
        - 503: OAuth user but the confirmation email failed to dispatch
          (mapped from EmailDispatchError); the pending row is rolled back
          so the user can retry once the email backend recovers.

    The receipt notification (separate from the OAuth confirmation email)
    is dispatched post-commit and is fire-and-forget — it tells the user
    the request was received and is meant to be obvious to the human even
    if they don't click any confirm link.
    """
    service = AccountErasureService(db)
    record, response_token = await service.request_self_service_erasure(
        user_id=user["user_id"],
        ip_address=request.client.host if request.client else None,
        user_agent=request.headers.get("user-agent"),
    )
    return ErasureRequestCreateResponse(
        request_id=record.id,
        status=record.status,
        requested_at=record.requested_at,
        confirm_token=response_token,
    )


@router.post("/erasure-confirm", response_model=ErasureRequestStateResponse)
async def confirm_erasure_request(
    body: ErasureConfirmRequest,
    user: SessionUser,
    db: AsyncSession = Depends(get_db),
) -> ErasureRequestStateResponse:
    """Confirm a pending request and start the 7-day cooling-off period.

    Password-auth users must re-supply their password as a second factor.
    OAuth users rely on the email-link click + active session cookie.
    Returns 400 on invalid/expired token, 403 on password mismatch, 409
    ``BILLING-005`` when the user owns a workspace with a running paid
    subscription (Issue #1940).
    """
    service = AccountErasureService(db)
    record = await service.confirm_self_service(
        user_id=user["user_id"],
        token=body.token,
        password=body.password,
    )
    return _state_response(record)


@router.delete("/erasure-request", response_model=ErasureRequestStateResponse)
async def cancel_erasure_request(
    user: SessionUser,
    db: AsyncSession = Depends(get_db),
) -> ErasureRequestStateResponse:
    """Cancel the user's own pending or cooling_off request before it executes.

    Returns 404 if there is no request the user can cancel: none is active,
    or the active one is an admin force-erase (it can be ``cooling_off`` while
    it waits for a vector-store retry, #2282). Returns 409 ``ERASURE-006`` if
    the request started running between the read and the cancel (the sweep
    claimed it), with the status it has now. A cancel that loses to a
    concurrent cancel of the same request (a double-click) answers 200 with
    the cancelled request, like the first one (#2306).
    """
    service = AccountErasureService(db)
    record = await service.cancel_self_service(user_id=user["user_id"])
    return _state_response(record)


@router.get("/erasure-request", response_model=ErasureRequestStateResponse | None)
async def get_active_erasure_request(
    user: SessionUser,
    db: AsyncSession = Depends(get_db),
) -> ErasureRequestStateResponse | None:
    """Return the user's active erasure request, or null if none.

    "Active" = pending OR cooling_off OR in_progress. Terminal states
    (complete / failed / cancelled) are not surfaced here — that's an
    admin-side audit concern, not user-facing UX.
    """
    service = AccountErasureService(db)
    record = await service.get_active_request_for_user(user["user_id"])
    if record is None:
        return None
    return _state_response(record)


# ---------------------------------------------------------------------------
# Multi-provider OAuth account linking (Issue #517)
# ---------------------------------------------------------------------------


class LinkProviderRequest(Proof):
    """Body for POST /me/account/link-provider.

    The fresh proof fields (``current_password``, or ``challenge`` +
    ``assertion`` from ``POST /auth/passkeys/proof/options?linking=<provider>``)
    are those of passkey registration; all may be omitted right after a
    verified sign-in."""

    provider: Literal["google", "github"]


class LinkProviderResponse(BaseModel):
    """Frontend redirects ``window.location`` to ``authorization_url``.

    The round trip binds the returned identity to the account; the fresh
    proof of the account itself is taken before it starts."""

    authorization_url: str
    state: str


class UnlinkProviderRequest(BaseModel):
    """Body for POST /me/account/unlink-provider."""

    provider: Literal["google", "github"]


class UnlinkProviderResponse(BaseModel):
    """Returned by POST /me/account/unlink-provider on success."""

    status: str


class LinkedProvider(BaseModel):
    """One linked OAuth identity, as surfaced to the profile UI.

    ``linked_at`` / ``last_used_at`` are pre-serialized to ISO 8601 strings
    with an explicit ``Z`` suffix via ``to_utc_iso`` (the source columns are
    naive UTC ``TIMESTAMP WITHOUT TIME ZONE``), so JS clients don't reparse
    them as local time."""

    provider: str
    linked_at: str | None = None
    last_used_at: str | None = None


class ProvidersListResponse(BaseModel):
    """All OAuth providers currently linked to the session user."""

    providers: list[LinkedProvider]


@router.post("/link-provider", response_model=LinkProviderResponse, tags=["account-linking"])
async def link_provider(
    body: LinkProviderRequest,
    request: Request,
    user: SessionUser,
    db: AsyncSession = Depends(get_db),
) -> LinkProviderResponse:
    """Attach a sign-in provider to the current account: start a link-mode
    OAuth round-trip. This adds a way to sign in to ONE account; counting two
    accounts as one owner is an identity link (``/identity-links``).

    The account is proved first, with the policy of passkey registration
    (``passkeys._prove``): the current password, a passkey whose challenge
    was issued for ``link:<provider>`` in this browser session, or a verified
    sign-in of this session within the last five minutes. Only then is the
    ``state`` written; it lives ``STATE_TTL`` seconds and carries the proof to
    the callback. The existing ``/auth/{provider}/callback`` reads
    ``oauth2_state_intent:{state}`` == ``"link"`` (deleting every link key on
    first read) and binds the returned identity to
    ``oauth2_state_user:{state}`` via ``AccountLinkingService`` — only when
    the callback arrives with the session cookie pinned under
    ``oauth2_state_session:{state}`` here, so the ``authorization_url`` is of
    no use to any other browser.

    Returns:
        JSON with ``authorization_url`` (frontend redirects to it) and the
        CSRF ``state`` token.

    Raises:
        HTTPException(401): no session cookie on the request (``SessionUser``
            is browser-session only, so this is a contradiction).
        AuthenticationError(401): the passkey challenge is unknown, expired,
            already used or issued for another purpose, or the assertion is
            invalid.
        AuthorizationError(403): no fresh proof (wrong or missing password,
            no passkey, no recent verified sign-in).
        RateLimitError(429): too many password proofs.
        HTTPException(500): auth managers not initialised, OAuth2 manager
            missing, or a required env var (GOOGLE_REDIRECT_URI /
            GITHUB_CLIENT_ID) is missing.
        SurfaceSwitchedOffError(404): the request's host profile offers no
            provider sign-in (#3389).
    """
    host_profile = request_profile_id(request)
    if not profile_surfaces.provider_sign_in_offered(host_profile):
        raise SurfaceSwitchedOffError()

    if not auth_module._session_manager:
        raise HTTPException(status_code=500, detail="Auth managers not initialized")

    user_id = user["user_id"]
    provider = body.provider
    # The browser session the link belongs to; refused before any state is
    # written when the request carries none.
    session_id = _session_id(request)
    # Fresh proof of the account before any state is written.
    account = await _owner(db, user_id)
    await _prove(db, account, request, body, f"link:{provider}")

    # Resolve config + compose the URL BEFORE writing any Redis state so a
    # missing env var 500s without orphaning five state keys for 5 minutes
    # (shares me_oauth._build_authorization_url with refresh_oauth).
    state = secrets.token_urlsafe(32)
    authorization_url = _build_authorization_url(provider, state)

    redis = auth_module._session_manager._redis
    # #3389: the profile first, so the state never lives without it.
    remember_flow_profile(
        redis,
        OAUTH_STATE_PROFILE_KEY.format(state=state),
        STATE_TTL,
        host_profile=host_profile,
    )
    redis.setex(f"oauth2_state:{state}", STATE_TTL, "pending")
    redis.setex(INTENT_KEY.format(state=state), STATE_TTL, "link")
    # Pin the originating user so the callback binds the returned identity
    # to THIS account, and the originating browser session so the callback
    # honours the link only from the browser that started it: possession of
    # the state (or of the authorization URL) is not authority.
    redis.setex(USER_KEY.format(state=state), STATE_TTL, user_id)
    redis.setex(SESSION_KEY.format(state=state), STATE_TTL, session_id)
    redis.setex(RETURN_TO_KEY.format(state=state), STATE_TTL, "/profile?linked=1")

    logger.info("link_provider_initiated", user_id=user_id, provider=provider)

    return LinkProviderResponse(authorization_url=authorization_url, state=state)


@router.post("/unlink-provider", response_model=UnlinkProviderResponse, tags=["account-linking"])
async def unlink_provider(
    body: UnlinkProviderRequest,
    request: Request,
    background_tasks: BackgroundTasks,
    user: SessionUser,
    db: AsyncSession = Depends(get_db),
) -> UnlinkProviderResponse:
    """Detach a sign-in provider (a linked OAuth identity) from the current account.

    Returns ``{"status": "ok"}`` on success. The service guards the
    invariants and raises, which the global ``memory_cloud_exception_handler``
    maps to HTTP:

        - 404 (NotFoundException): the provider is not linked to this account.
        - 409 (ConflictError): removing it would leave zero sign-in methods.

    On success the owner is emailed a security notice (Issue #1752).
    """
    service = AccountLinkingService(db)
    await service.unlink(
        user_id=user["user_id"],
        provider=body.provider,
        ip_address=request.client.host if request.client else None,
        user_agent=request.headers.get("user-agent"),
    )
    schedule_security_notification(
        background_tasks,
        user_id=user["user_id"],
        event=SecurityEvent.SIGN_IN_METHOD_REMOVED,
        request=request,
        sign_in_method=PROVIDER_SIGN_IN_LABELS.get(body.provider, body.provider),
    )
    return UnlinkProviderResponse(status="ok")


@router.get("/providers", response_model=ProvidersListResponse, tags=["account-linking"])
async def list_providers(
    user: SessionUser,
    db: AsyncSession = Depends(get_db),
) -> ProvidersListResponse:
    """List the sign-in providers (OAuth identities) attached to the session user."""
    service = AccountLinkingService(db)
    rows = await service.list_providers(user["user_id"])
    return ProvidersListResponse(
        providers=[
            LinkedProvider(
                provider=row.provider,
                linked_at=to_utc_iso(row.linked_at),
                last_used_at=to_utc_iso(row.last_used_at),
            )
            for row in rows
        ]
    )


# ---------------------------------------------------------------------------
# Identity links (Issue #1784)
# ---------------------------------------------------------------------------


class IdentityLinkTarget(BaseModel):
    """Body for linking or unlinking an account."""

    user_id: str = Field(min_length=1, max_length=255)


class LinkedIdentityItem(BaseModel):
    """An account counted as the same owner as the session user.

    ``linked_at`` is an ISO 8601 string with an explicit ``Z`` (``to_utc_iso``).
    """

    user_id: str
    email: str | None = None
    name: str | None = None
    linked_at: str | None = None


class LinkableIdentityItem(BaseModel):
    """An account signed in on this browser session that is not linked yet.

    ``signed_in_recently``: it proved its credential here within the link
    window (#1818: a password sign-in, or a Google sign-in with a recent
    ``auth_time``), so it can be linked now. An OAuth sign-in alone does not
    count unless the operator allows it.
    """

    user_id: str
    email: str | None = None
    name: str | None = None
    signed_in_recently: bool = False
    # #1833: how this account can sign in ("google", "github", "password"), so
    # the page offers "Confirm with Google" only where a Google sign-in can
    # prove something. Empty when nothing is known about the account.
    providers: list[str] = []
    # #3162: REQUIRE_MFA_FOR_PASSWORD holds this account at the set-up page
    # (it has no second step yet), so it cannot be linked until someone
    # switches to it and sets one up. False while the setting is off.
    second_step_required: bool = False


class IdentityLinksResponse(BaseModel):
    """The session user's link set, and what this session could add to it.

    ``signed_in_recently``: the session user itself proved its credential here
    within the link window (#1818), as for a linkable account.
    """

    linked: list[LinkedIdentityItem]
    linkable: list[LinkableIdentityItem]
    # #1803: whether the session user itself signed in within the window, and
    # the window, so the page can say what to do before a link.
    signed_in_recently: bool = False
    sign_in_window_minutes: int = int(IDENTITY_LINK_SIGN_IN_WINDOW.total_seconds() // 60)
    # #1833: the session user's own sign-in methods, as for a linkable row.
    providers: list[str] = []


async def _sign_in_providers(db: AsyncSession, user_ids: list[str]) -> dict[str, list[str]]:
    """How each of ``user_ids`` can sign in (#1833).

    The OAuth providers attached to the account — every usable OAuth sign-in is
    a ``user_oauth_providers`` row since #938; ``users.auth_provider`` is only a
    denormalised pointer and is not consulted — and ``"password"`` when a
    password is set. Accounts with nothing known get an empty list, never a
    missing key.
    """
    found: dict[str, set[str]] = {user_id: set() for user_id in user_ids}
    rows = await db.execute(
        select(UserOAuthProvider.user_id, UserOAuthProvider.provider).where(
            UserOAuthProvider.user_id.in_(user_ids)
        )
    )
    for user_id, provider in rows:
        found[user_id].add(provider)
    rows = await db.execute(
        select(User.user_id).where(User.user_id.in_(user_ids), User.password_hash.isnot(None))
    )
    for (user_id,) in rows:
        found[user_id].add("password")
    return {user_id: sorted(providers) for user_id, providers in found.items()}


class IdentityLinkStatusResponse(BaseModel):
    """Returned by the link and unlink endpoints on success."""

    status: str


def _session_id(request: Request) -> str:
    """The caller's session id, or 401 — ``SessionUser`` has already
    established a session, so a missing cookie is a contradiction."""
    session_id = request.cookies.get(SESSION_COOKIE_NAME)
    if not auth_module._session_manager or not session_id:
        raise HTTPException(status_code=401, detail="Not authenticated")
    return session_id


@router.get("/identity-links", response_model=IdentityLinksResponse, tags=["identity-links"])
async def list_identity_links(
    request: Request,
    user: SessionUser,
    db: AsyncSession = Depends(get_db),
) -> IdentityLinksResponse:
    """List the identity links of the session user, and the linkable accounts.

    Identity-linked accounts (separate accounts, not sign-in providers) own
    the same private contexts and the memories in them (roles and workspace
    membership stay per account). Linkable accounts are the other accounts
    signed in on this browser session.
    """
    user_id = user["user_id"]
    linked = await IdentityLinkService(db).list_linked(user_id)
    linked_ids = {item.user_id for item in linked}
    session_id = _session_id(request)
    accounts = auth_module._session_manager.list_accounts(session_id)
    linkable_accounts = [
        (account_id, account)
        for account in accounts
        if (account_id := account.get("user_id") or account.get("sub"))
        and account_id != user_id
        and account_id not in linked_ids
    ]
    providers = await _sign_in_providers(
        db, [user_id, *(account_id for account_id, _ in linkable_accounts)]
    )
    # #3402: the request was admitted for the caller; each other account is
    # decided on its own for this host profile. One that may not use it is
    # not offered; one whose rows could not be read cannot be linked now.
    # Asked only while a profile is listed, each read in a SAVEPOINT.
    unreadable: set[str] = set()
    if profile_access_in_force():
        host_profile = request_profile_id(request)
        offered = []
        for account_id, account in linkable_accounts:
            outcome = await profile_access(account_id, host_profile=host_profile, db=db)
            if outcome == "unavailable":
                unreadable.add(account_id)
            elif outcome != "allow":
                continue
            offered.append((account_id, account))
        linkable_accounts = offered
    # #3162: an account the sign-in policy does not take as full cannot be
    # linked now. Taken after the reads above, each in a SAVEPOINT: one failed
    # read marks that account only ("unavailable": neither flag), and the list
    # still answers. Nothing is read while the setting is off.
    verdicts: dict[str, SessionVerdict] = {}
    if verdict_needed():
        for account_id, _account in linkable_accounts:
            verdicts[account_id] = await session_verdict(
                auth_module._session_manager.account_identity(session_id, account_id), db
            )
    linkable = [
        LinkableIdentityItem(
            user_id=account_id,
            email=account.get("email"),
            name=account.get("name"),
            signed_in_recently=account_id not in unreadable
            and (account_id not in verdicts or verdicts[account_id].full)
            and auth_module._session_manager.proven_within(
                session_id, account_id, IDENTITY_LINK_SIGN_IN_WINDOW
            ),
            providers=providers.get(account_id, []),
            second_step_required=(
                account_id in verdicts and verdicts[account_id].verdict == "enrol"
            ),
        )
        for account_id, account in linkable_accounts
    ]
    return IdentityLinksResponse(
        linked=[
            LinkedIdentityItem(
                user_id=item.user_id,
                email=item.email,
                name=item.name,
                linked_at=to_utc_iso(item.linked_at),
            )
            for item in linked
        ],
        linkable=linkable,
        signed_in_recently=auth_module._session_manager.proven_within(
            session_id, user_id, IDENTITY_LINK_SIGN_IN_WINDOW
        ),
        providers=providers.get(user_id, []),
    )


@router.post("/identity-links", response_model=IdentityLinkStatusResponse, tags=["identity-links"])
async def link_identity(
    body: IdentityLinkTarget,
    request: Request,
    background_tasks: BackgroundTasks,
    user: SessionUser,
    db: AsyncSession = Depends(get_db),
) -> IdentityLinkStatusResponse:
    """Create an identity link: count another account as the same owner as
    the session user. (A sign-in provider is attached with ``link-provider``.)

    The proof is this browser session: the target must be one of the accounts
    signed in on it, which each entered through its own sign-in, and both the
    session user and the target must have proved their credential here within
    ``IDENTITY_LINK_SIGN_IN_WINDOW`` (#1803, #1818) — a link is symmetric, so a stale
    sign-in on either side would let whoever holds an old session hand that
    account's private contexts to another. Nothing is ever linked by an email
    match (#481). An id that is not in the session answers 404 whether or not
    such an account exists; freshness is checked only after that.

    Either account may already be in a link set; the sets then merge, and
    every account of both is audited and sent the ``ACCOUNT_LINKED`` notice
    (#1875), not only the two named here.

    Raises (via the global handler): 422 for the caller's own id, 404 for an
    account not signed in here, 403 (``AUTH-305``) when either account has not
    signed in within the window, 409 when the set would exceed its size cap.
    """
    user_id = user["user_id"]
    session_id = _session_id(request)
    manager = auth_module._session_manager
    if body.user_id != user_id:
        if not manager.session_holds_user(session_id, body.user_id):
            raise NotFoundException("Account")
        # #3402: the request was admitted for the caller; the target is
        # another account of the session and is decided on its own. One that
        # may not use this host profile is answered like one that is not
        # signed in here. Asked only while a profile is listed.
        if profile_access_in_force():
            host_profile = request_profile_id(request)
            outcome = await profile_access(body.user_id, host_profile=host_profile, db=db)
            if outcome == "unavailable":
                raise HostProfileAccessUnavailableError()
            if outcome != "allow":
                logger.warning("host_profile_identity_link_refused", outcome=outcome)
                raise NotFoundException("Account")
        # #3162: the caller is full (the middleware let it through), but the
        # target is another identity of this session and is judged on its
        # own: held at the gate, asked to sign in again, a failed read, or
        # gone from the session, and it is not linked.
        if verdict_needed():
            target = manager.account_identity(session_id, body.user_id)
            if not (await session_verdict(target, db)).full:
                logger.warning(
                    "mfa_link_refused_gated_identity", user_id=user_id, target=body.user_id
                )
                raise IdentityLinkSignInRequiredError()
        if not all(
            manager.proven_within(session_id, account, IDENTITY_LINK_SIGN_IN_WINDOW)
            for account in (user_id, body.user_id)
        ):
            raise IdentityLinkSignInRequiredError()
    affected = await IdentityLinkService(db).link(
        user_id,
        body.user_id,
        ip_address=request.client.host if request.client else None,
        user_agent=request.headers.get("user-agent"),
    )
    # A repeat of an existing link changed nothing (empty): no second notice.
    # Otherwise the two named accounts first, then the rest of both sets —
    # they gained co-owners of their private contexts too (#1875).
    named = [account for account in (user_id, body.user_id) if account in affected]
    for account in (*named, *sorted(affected - set(named))):
        schedule_security_notification(
            background_tasks,
            user_id=account,
            event=SecurityEvent.ACCOUNT_LINKED,
            request=request,
        )
    return IdentityLinkStatusResponse(status="ok")


@router.post(
    "/identity-links/unlink", response_model=IdentityLinkStatusResponse, tags=["identity-links"]
)
async def unlink_identity(
    body: IdentityLinkTarget,
    request: Request,
    background_tasks: BackgroundTasks,
    user: SessionUser,
    db: AsyncSession = Depends(get_db),
) -> IdentityLinkStatusResponse:
    """Remove an identity link: stop counting another account as the same
    owner as the session user.

    Either side can cut the link from its own session; the other account
    does not have to be signed in. 404 when the account is not linked.
    """
    former = await IdentityLinkService(db).unlink(
        user["user_id"],
        body.user_id,
        ip_address=request.client.host if request.client else None,
        user_agent=request.headers.get("user-agent"),
    )
    # In a larger set every remaining account loses ``body.user_id`` too.
    for account in (user["user_id"], body.user_id, *sorted(former - {user["user_id"]})):
        schedule_security_notification(
            background_tasks,
            user_id=account,
            event=SecurityEvent.ACCOUNT_UNLINKED,
            request=request,
        )
    return IdentityLinkStatusResponse(status="ok")


@router.post(
    "/identity-links/leave", response_model=IdentityLinkStatusResponse, tags=["identity-links"]
)
async def leave_identity_links(
    request: Request,
    background_tasks: BackgroundTasks,
    user: SessionUser,
    db: AsyncSession = Depends(get_db),
) -> IdentityLinkStatusResponse:
    """Leave the identity-link set: take the session user out of it; the other
    accounts stay linked to each other (#1807).

    ``unlink`` names one account to take out of the caller's set; ``leave``
    takes the caller out. Every account of the former set is notified.
    404 when the session user is not linked to any account.
    """
    former = await IdentityLinkService(db).leave(
        user["user_id"],
        ip_address=request.client.host if request.client else None,
        user_agent=request.headers.get("user-agent"),
    )
    for account in (user["user_id"], *sorted(former)):
        schedule_security_notification(
            background_tasks,
            user_id=account,
            event=SecurityEvent.ACCOUNT_UNLINKED,
            request=request,
        )
    return IdentityLinkStatusResponse(status="ok")
