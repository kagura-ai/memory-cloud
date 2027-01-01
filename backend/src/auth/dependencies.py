"""FastAPI dependencies for authentication and authorization.

Based on: kagura-ai/src/kagura/api/dependencies.py
Issue #82: Context-based multi-collection support
"""

from typing import TYPE_CHECKING, Annotated, Literal
from uuid import UUID

from fastapi import Depends, Header, HTTPException, Request
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from auth.api_keys import VerifiedKey
from auth.host_profile import request_profile_id
from auth.oauth2_bearer import is_oauth_bearer_token, verify_oauth_bearer_token
from auth.oauth_usage_observation import (
    clear_noted_oauth_token,
    observe_rest_oauth_accept,
    observe_wrong_namespace_bearer,
)
from auth.sign_in_policy import refuse_gated_request
from auth.single_authorization import sole_authorization
from auth.system_admin_mode import (
    OPERATOR_EMAIL_HEADER,
    build_operator_principal,
    is_operator_principal,
    normalize_operator_email,
    system_admin_mode,
    verify_service_credential,
)
from config.host_profiles import DEFAULT_PROFILE_ID
from db.base import get_db
from models.auth import User
from services.request_limits import limit_bearer_request
from services.workspace_side import id_in_scope
from services.workspace_slot_gate import SlotPolicy
from utils.exceptions import (
    AuthorizationError,
    OperatorPrincipalNotSupportedError,
    SystemAdminCredentialError,
)
from utils.logger import get_logger

if TYPE_CHECKING:
    from auth.share_keys import VerifiedShareKey
    from models.auth import Context

# HTTP method → required OAuth scope. GET/HEAD/OPTIONS → memory:read;
# mutating verbs → memory:write. Routes that need finer enforcement
# (admin-only, etc.) layer their own scope check on top.
_METHOD_REQUIRED_SCOPE: dict[str, str] = {
    "GET": "memory:read",
    "HEAD": "memory:read",
    "OPTIONS": "memory:read",
    "POST": "memory:write",
    "PUT": "memory:write",
    "PATCH": "memory:write",
    "DELETE": "memory:write",
}


def _required_scope_for_method(method: str) -> str:
    """Return the OAuth scope required for an HTTP method.

    Unknown methods fail closed to ``memory:write`` so a future verb
    cannot accidentally bypass enforcement.
    """
    return _METHOD_REQUIRED_SCOPE.get(method.upper(), "memory:write")


def _scope_granted(granted: str | None, required: str) -> bool:
    """Check whether ``required`` is present in a space-separated scope string.

    RFC 6749 §3.3: scope is a space-delimited list of case-sensitive
    strings. Membership test only — there is no hierarchy (``memory:admin``
    does NOT imply ``memory:write``); routes that want admin-level access
    must require ``memory:admin`` explicitly.
    """
    if not granted:
        return False
    return required in granted.split()


logger = get_logger(__name__)


# ============================================================================
# Context Helper (Issue #82)
# ============================================================================


# Issue #246: get_user_current_context_id() and _resolve_context_id() removed
# Context is now always None (must be explicit from API parameter or Frontend URL)


async def _get_user_workspace_id(
    user_id: str,
    db: AsyncSession,
) -> UUID | None:
    """Get user's current workspace ID.

    Issue #146: Workspace-scoped API keys support.

    Args:
        user_id: User ID (varchar, e.g., Google OAuth2 ID)
        db: Database session

    Returns:
        Workspace UUID or None if not set. None also for a workspace the
        request does not reach (``services.workspace_side``, #3423).
    """
    result = await db.execute(select(User.current_workspace_id).where(User.user_id == user_id))
    workspace_id = result.scalar_one_or_none()
    if workspace_id is not None and not await id_in_scope(db, workspace_id):
        return None
    return workspace_id


async def _session_workspace_id(request: Request, user_id: str, db: AsyncSession) -> UUID | None:
    """The current workspace of a web session: per account on the default profile,
    the profile workspace on an additional one (#3400)."""
    host_profile = request_profile_id(request)
    if host_profile == DEFAULT_PROFILE_ID:
        return await _get_user_workspace_id(user_id, db)
    from services.profile_workspace import owned_profile_workspace_id

    return await owned_profile_workspace_id(db, user_id, host_profile=host_profile)


# ============================================================================
# Session-based Authentication (OAuth2)
# ============================================================================


async def get_current_user(request: Request) -> dict:
    """Get current authenticated user from session.

    Dependency that extracts user from request.state (injected by SessionMiddleware).
    Authentication is always required.

    Args:
        request: FastAPI request (with SessionMiddleware applied)

    Returns:
        User info dict with email, user_id, role

    Raises:
        HTTPException: 401 if not authenticated

    Example:
        @app.get("/me")
        async def get_me(user: dict = Depends(get_current_user)):
            return user
    """
    # SessionMiddleware sets request.state.user if logged in
    return _session_user_or_401(request, getattr(request.state, "user", None))


def _session_user_or_401(request: Request, user: dict | None) -> dict:
    """The session principal, with the side effects every session gate needs.

    Shared by ``get_current_user`` and the ``session`` branch of
    ``require_admin`` so the two cannot drift (#2767).

    A session the sign-in policy holds (#3162) has no user here; the refusal
    then says why (``refuse_gated_request``): 403 ``AUTH-311`` (set up a
    second step), 401 ``AUTH-313`` (sign in again) or 503 ``AUTH-304``.

    A session held for its host profile (#3390) has no user here either: a
    refused one is answered like a request without a session, a decision that
    could not be read is 503 ``AUTH-304``. The middleware decided; nothing is
    asked again here.
    """
    # Issue #1281 item 3: symmetric agent-scope reset (mirrors the MCP transport
    # and get_user_from_api_key_or_session). Session auth never carries an agent
    # scope; make that explicit and stale-proof.
    from auth.agent_scope import set_agent_scope
    from auth.history_principal import set_history_principal

    set_agent_scope(None)
    set_history_principal()

    if user is None:
        refuse_gated_request(request)
        logger.warning("unauthorized_access_attempt", path=request.url.path)
        raise HTTPException(status_code=401, detail="Not authenticated")

    # #3165: a keyed ref of the browser session (never the cookie); while
    # access events for people are off the cookie is not even read.
    from services.memory_access_event_writer import people_level

    session_ref: str | None = None
    if people_level() != "off":
        from auth.session import SESSION_COOKIE_NAME
        from auth.session_ref import session_ref_for

        session_ref = session_ref_for(request.cookies.get(SESSION_COOKIE_NAME))
    set_history_principal("session", session_ref=session_ref)
    return user


async def get_current_user_optional(request: Request) -> dict | None:
    """Get current user or None if not authenticated.

    None also for a session that is held, by the sign-in policy (#3162) or for
    its host profile (#3390).

    Args:
        request: FastAPI request

    Returns:
        User info dict or None

    Example:
        @app.get("/public")
        async def public_endpoint(user: dict | None = Depends(get_current_user_optional)):
            if user:
                return {"message": f"Hello {user['email']}"}
            return {"message": "Hello anonymous"}
    """
    return getattr(request.state, "user", None)


async def require_admin(
    request: Request,
    session_user: dict | None = Depends(get_current_user_optional),
) -> dict:
    """The one gate of the system-admin surface; honours ``SYSTEM_ADMIN_MODE`` (#2767).

    - ``session`` (default): today's behaviour: 401 without a session, 403
      unless ``users.role`` is ``admin``.
    - ``off``: 404 with the body an unknown path gets, before any credential
      is read.
    - ``service``: client address allow-list (404), then the service
      credential (503 unset / 401), then ``X-Operator-Email`` (400); returns
      an operator principal. A session cookie is ignored.

    Depends on ``get_current_user_optional`` (never raises) so that ``off``
    and ``service`` are decided before anything about the session. Headers are
    read from ``request``, not declared as parameters, so the OpenAPI document
    of the admin routes is the same in every mode. Use ``require_admin_account``
    on routes that act on the caller's own account.

    Example:
        @app.delete("/admin/users/{user_id}")
        async def delete_user(user: dict = Depends(require_admin)):
            # Only admins can access
            ...
    """
    mode = system_admin_mode()
    if mode == "session":
        user = _session_user_or_401(request, session_user)
        if user.get("role") != "admin":
            logger.warning(
                "unauthorized_admin_access",
                user_role=user.get("role"),
                # #3202: the route template, not the URL path: an admin path
                # can carry a user_id, which is an OAuth account's IdP sub.
                route=getattr(request.scope.get("route"), "path", None),
            )
            raise HTTPException(status_code=403, detail="Admin role required")
        return user
    if mode == "service":
        return _require_service_operator(request)
    # "off", and any value the settings Literal should have refused: no
    # error path may fall through to the session branch.
    raise HTTPException(status_code=404, detail="Not Found")


def _require_service_operator(request: Request) -> dict:
    """``service`` branch of ``require_admin``: the operator principal or a refusal."""
    from auth.agent_scope import set_agent_scope
    from auth.history_principal import set_history_principal
    from auth.observation_credentials import client_in_networks
    from config.settings import get_settings

    set_agent_scope(None)
    set_history_principal()
    # R10: a relayed cookie must not bill usage or attribute anything to the
    # cookie's user; the operator principal is the only identity here.
    request.state.user = None
    request.state.user_id = None

    networks = get_settings().system_admin_service_allowed_networks
    if networks and not client_in_networks(request, networks):
        raise HTTPException(status_code=404, detail="Not Found")
    try:
        # #2801: two Authorization headers are a missing credential (401).
        slot = verify_service_credential(sole_authorization(request))
    except SystemAdminCredentialError:
        logger.warning(
            "system_admin_service_auth_failed",
            client_host=request.client.host if request.client else None,
            method=request.method,
            path=request.url.path,
        )
        raise
    if slot > 0:
        logger.warning("system_admin_service_token_previous_used", slot=slot)
    address = normalize_operator_email(request.headers.getlist(OPERATOR_EMAIL_HEADER))
    principal = build_operator_principal(address)
    set_history_principal("operator")
    logger.info(
        "system_admin_operator_request",
        operator=principal["user_id"],
        method=request.method,
        path=request.url.path,
    )
    return principal


async def require_admin_account(admin: dict = Depends(require_admin)) -> dict:
    """``require_admin`` for routes that act on the calling admin's own account.

    A service operator has no account (no contexts, no reports), so these
    routes refuse it with 403 ``SYSADMIN-004`` (#2767).
    """
    if is_operator_principal(admin):
        raise OperatorPrincipalNotSupportedError()
    return admin


# ============================================================================
# API Key Authentication (Bearer Token)
# ============================================================================


async def get_api_key(authorization: str | None = Header(None)) -> str | None:
    """Extract API key from Authorization header.

    Args:
        authorization: Authorization header value

    Returns:
        API key or None

    Example:
        Authorization: Bearer kagura_1234567890abcdef...
    """
    if not authorization:
        return None

    if not authorization.startswith("Bearer "):
        return None

    return authorization[7:]  # Remove "Bearer " prefix


async def verify_api_key(api_key: str) -> VerifiedKey | None:
    """Verify API key and return a ``VerifiedKey`` view.

    Issue #169: ``workspace_id`` for workspace-scoped API keys.
    Issue #626: ``bound_context_id`` for public-bound API keys (REJECTED
    here — see below).
    Migration 034: Removed context_id (deprecated).

    Standalone function for MCP authentication (non-FastAPI context).
    This function does not use FastAPI dependencies, making it suitable
    for use in MCP server authentication flows. No REST route calls it:
    the REST dependencies call ``APIKeyManager.verify_key`` directly.

    A failed lookup propagates instead of reading as an invalid key
    (#1742, #1981): the MCP transport answers 503, so an outage (pool
    exhausted, database down) never tells the client that its credential
    is bad. Only ``None`` means "no such key".

    **Public-bound key rejection (#626)**: A key with
    ``bound_context_id != None`` is intended ONLY for the REST public
    endpoint (`/api/v1/public/{ctx}/*` via ``_resolve_public_attribution``)
    and MUST NOT authenticate any other surface. Returning ``None`` here
    treats such a key as "not authenticated" for MCP and any other
    consumer of this standalone function — preventing a public-bound
    key from being repurposed as a full-account API key (which would be
    a privilege escalation: the bound key carries the owner's
    workspace_id implicitly via the row, and downstream principal
    construction would otherwise grant it). The public endpoint reaches
    ``APIKeyManager.verify_key`` directly (not through this wrapper)
    and bypasses this guard.

    Args:
        api_key: API key to verify (e.g., "kagura_...")

    Returns:
        ``VerifiedKey`` if valid AND not public-bound; ``None`` if
        invalid/revoked/expired OR if the key is public-bound (#626).

    Example:
        result = await verify_api_key("kagura_1234567890abcdef...")
        if result:
            # API key is valid and not public-bound
            user_id = result.user_id
            ...
    """
    import contextlib

    from auth.api_keys import APIKeyManager
    from db.base import get_db

    # ``aclosing`` closes the ``get_db`` generator — and with it the session —
    # when this returns or raises, not whenever the generator is garbage
    # collected: a lookup that fails under pool pressure must hand its
    # connection back at once (same shape as ``_verify_oauth2_token``).
    async with contextlib.aclosing(get_db()) as sessions:
        async for db in sessions:
            manager = APIKeyManager(db)
            verified = await manager.verify_key(api_key)
            if verified is None:
                return None
            if verified.bound_context_id is not None:
                # Public-bound key (#626) — reject from non-public surfaces.
                # The public endpoint calls APIKeyManager.verify_key directly
                # (not this wrapper) and is unaffected.
                logger.warning(
                    "public_bound_key_rejected_outside_public_endpoint",
                    bound_context_id=str(verified.bound_context_id),
                )
                return None
            # #945: this wrapper consumes get_db() via `async for ... return`,
            # so the early return raises GeneratorExit at get_db's yield and its
            # post-yield `await session.commit()` never runs — the last_used_at
            # flushed by verify_key would be rolled back. Commit explicitly.
            # Isolated try/except: a commit failure must NOT fail auth
            # (last_used_at is non-critical metadata).
            try:
                await db.commit()
            except Exception as commit_err:
                logger.warning("api_key_last_used_commit_failed", error=str(commit_err))
            # Issue #1275: surface the verified agent binding (if any) to the
            # per-request scope so the context chokepoints can apply the
            # subtractive binding intersection. No-op (clears) for unbound keys.
            from auth.agent_scope import set_agent_scope_from_verified

            set_agent_scope_from_verified(verified)
            from auth.history_principal import set_history_principal

            set_history_principal(
                "api_key",
                credential_id=verified.public_id,
                key_prefix=verified.key_prefix,
                scope_workspace_id=verified.workspace_id,
            )
            return verified
    return None


async def _build_api_key_user_dict(
    user_id: str,
    api_key_workspace_id: UUID | None,
    db: AsyncSession,
    *,
    api_key_prefix: str | None = None,
) -> dict:
    """Build user info dict from verified API key data.

    Shared by verify_api_key_user and get_user_from_api_key_or_session.

    ``api_key_prefix`` (Issue #1164): the verified key's non-secret prefix
    (``VerifiedKey.key_prefix``), surfaced on the principal so audit trails for
    programmatic workspace-management actions can attribute the acting key
    without a second lookup. Safe to log (it is only the prefix, never the
    secret).

    Note (Issue #626): callers MUST reject public-bound keys
    (``VerifiedKey.bound_context_id is not None``) BEFORE invoking this
    helper. A public-bound key reaching this function would silently
    inherit the owner's ``current_workspace_id`` via
    ``_get_user_workspace_id``, granting the bound key full account
    access — a privilege escalation. The dependency wrappers above
    (``verify_api_key_user`` / ``get_user_from_api_key_or_session``)
    enforce this gate; the standalone ``verify_api_key`` returns ``None``
    for bound keys so MCP gets the same effective rejection.

    Args:
        user_id: Authenticated user ID
        api_key_workspace_id: Workspace UUID from API key scope (None for global keys)
        db: Database session

    Returns:
        User info dict compatible with get_current_user format
    """
    if api_key_workspace_id:
        current_workspace_id = api_key_workspace_id
    else:
        current_workspace_id = await _get_user_workspace_id(user_id, db)

    logger.info(
        "api_key_authenticated",
        user_id=user_id,
        workspace_id=str(current_workspace_id) if current_workspace_id else None,
    )

    return {
        "user_id": user_id,
        "email": f"{user_id}@api",
        "role": "user",
        "current_context_id": None,  # Issue #246: always None, must be explicit
        "current_workspace_id": current_workspace_id,
        "api_key_workspace_id": api_key_workspace_id,
        "api_key_prefix": api_key_prefix,  # Issue #1164: audit attribution
    }


async def _build_oauth_user_dict(
    user_id: str,
    granted_scope: str | None,
    db: AsyncSession,
) -> dict:
    """Build user info dict from a verified OAuth Bearer token.

    Mirrors the session-auth shape rather than the API-key shape: OAuth
    tokens are NOT workspace-bound (``OAuth2Token`` has no workspace_id
    column, and the workspace_id in the device-flow token response is
    point-in-time and explicitly not security-bearing per the comment
    in ``auth.oauth2_server``). Workspace gating is delegated downstream
    to ``PermissionService.check_workspace_access``, same as session
    auth. ``oauth_scope`` is attached so routes that want extra
    introspection (e.g. require ``memory:admin``) can layer it.
    """
    current_workspace_id = await _get_user_workspace_id(user_id, db)

    logger.info(
        "oauth_bearer_authenticated",
        user_id=user_id,
        workspace_id=str(current_workspace_id) if current_workspace_id else None,
        scope=granted_scope,
    )

    return {
        "user_id": user_id,
        "email": f"{user_id}@oauth",
        "role": "user",
        "current_context_id": None,
        "current_workspace_id": current_workspace_id,
        "oauth_scope": granted_scope,
    }


def _apply_connector_key_scope(request: Request, verified: VerifiedKey) -> None:
    """Refuse a connector key on a REST route that does not accept one (#2929).

    Runs where a verified API key becomes a REST principal, after the key is
    verified (an unknown, revoked or paused key keeps its 401) and after the
    public-bound refusal, before the agent scope and the principal. The
    decision reads the route template FastAPI matched, not the URL. In
    ``CONNECTOR_KEY_SCOPE=log`` it logs and returns.

    Raises:
        ConnectorKeyScopeError: 403 ``AUTH-204``.
    """
    if not verified.connector_scoped:
        return
    from auth.connector_key_scope import (
        check_connector_key_scope,
        connector_key_rest_allowed,
        matched_route_template,
        rest_target,
    )

    template = matched_route_template(request.scope)
    check_connector_key_scope(
        surface="rest",
        target=rest_target(request.method, template),
        allowed=connector_key_rest_allowed(request.method, template),
        key_prefix=verified.key_prefix,
        connector_id=verified.connector_id,
        workspace_id=verified.workspace_id,
    )


async def _commit_key_verification(db: AsyncSession) -> None:
    """End the transaction that verified an accepted API key, before the route runs.

    ``APIKeyManager.verify_key`` writes the throttled ``last_used_at`` (and an
    agent key's ``last_seen_at``) in the request's session. Left open until the
    request's final commit, that write would keep the key row locked through
    the whole route. A key rotation locks the key's workspace row ``FOR KEY
    SHARE`` before the key (#3052, ``lock_key_rotation``); a route that then
    locks the workspace row ``FOR UPDATE`` (the memory quota check, a context
    creation) would wait on the rotation while the rotation waits on its key
    row. Committed here, as ``verify_api_key`` (MCP) and the public search
    already do, the request holds no key row past authentication, and
    concurrent requests with the same key do not queue behind its stamp.

    Called only once every check has accepted the key: a refused key raises
    before this point and the request's rollback drops what the verification
    wrote. ``expire_on_commit=False`` keeps the loaded rows usable. A failed
    commit loses only that metadata and does not fail the authentication: it
    is rolled back and logged.
    """
    try:
        await db.commit()
    except Exception as commit_err:
        logger.warning("api_key_last_used_commit_failed", error_type=type(commit_err).__name__)
        await db.rollback()


async def _record_rejected(
    request: Request, kind: Literal["api_key", "oauth_bearer"], credential: str
) -> None:
    """A ``credential_rejected`` row when ``AUDIT_REJECTED_CREDENTIALS`` is on (#3164)."""
    from services.sign_in_records import record_rejected_credential

    await record_rejected_credential(request, kind=kind, credential=credential, surface="rest")


def _api_keys_accepted(request: Request) -> bool:
    """Whether an API key is a credential on the host profile of this request (#3402).

    On the default profile only: a key stands for the workspaces of its
    owner, not for the workspace of one host profile. Settings only, no I/O;
    the request is not read while no profile is enabled.
    """
    return request_profile_id(request) == DEFAULT_PROFILE_ID


async def verify_api_key_user(
    request: Request,
    api_key: str | None = Depends(get_api_key),
    db: AsyncSession = Depends(get_db),
) -> dict:
    """Verify API key and return user info. Raises 401 if missing/invalid.

    401 for an API key on an additional host profile too (#3402). 429 over a
    request limit of the account (``services.request_limits``).

    #2929: a connector key is accepted only on the routes
    ``auth.connector_key_scope`` lists (the REST list is empty): elsewhere 403
    ``AUTH-204``.

    Example:
        @app.get("/api/v1/memories")
        async def list_memories(user: dict = Depends(verify_api_key_user)):
            ...
    """
    if not api_key:
        raise HTTPException(status_code=401, detail="API key required")

    from auth.api_keys import APIKeyManager

    manager = APIKeyManager(db)
    # #3402: no lookup on an additional host profile; the key is answered
    # as an unknown one.
    result = await manager.verify_key(api_key) if _api_keys_accepted(request) else None

    if not result:
        logger.warning("invalid_api_key_attempt", key_prefix=api_key[:16] if api_key else None)
        await _record_rejected(request, "api_key", api_key)
        raise HTTPException(status_code=401, detail="Invalid or expired API key")

    # Issue #626: public-bound keys MUST NOT authenticate outside the
    # /api/v1/public/* attribution flow. Without this gate, a bound key
    # would inherit the owner's workspace_id via _build_api_key_user_dict
    # and grant full account access — privilege escalation.
    if result.bound_context_id is not None:
        logger.warning(
            "public_bound_key_rejected_outside_public_endpoint",
            bound_context_id=str(result.bound_context_id),
        )
        raise HTTPException(
            status_code=403,
            detail=(
                "Public-bound API keys cannot authenticate here; "
                "they are only valid on /api/v1/public/{context_id}/* endpoints"
            ),
        )

    # #2929: a connector key only where a connector key is accepted.
    _apply_connector_key_scope(request, result)
    # The key is accepted: the request keeps no lock on its key row (#3052).
    await _commit_key_verification(db)

    # Issue #1275: record the verified agent binding for the chokepoints.
    from auth.agent_scope import set_agent_scope_from_verified

    set_agent_scope_from_verified(result)
    from auth.history_principal import set_history_principal

    set_history_principal(
        "api_key",
        credential_id=result.public_id,
        key_prefix=result.key_prefix,
        scope_workspace_id=result.workspace_id,
    )

    user = await _build_api_key_user_dict(
        result.user_id, result.workspace_id, db, api_key_prefix=result.key_prefix
    )
    await limit_bearer_request(request, db, user, "api_key")
    return user


async def require_session_auth(
    request: Request,
    api_key: str | None = Depends(get_api_key),
    db: AsyncSession = Depends(get_db),
) -> dict:
    """Require session authentication only (no API keys).

    Issue #252: For Web UI endpoints that should only be accessed via browser sessions,
    not programmatic API keys. This is a security enhancement to separate concerns:
    - Web UI endpoints: Session-only (this dependency)
    - MCP endpoints: API Key + Session (get_user_from_api_key_or_session)

    Args:
        request: FastAPI request
        api_key: API key from Authorization header (should be None)
        db: Database session

    Returns:
        User info dict from session with current_workspace_id

    Raises:
        HTTPException:
            - 401 if not authenticated
            - 401 for an API key on an additional host profile (#3402)
            - 403 if an API key or OAuth access token is provided (not accepted for Web UI)

    Example:
        @router.get("/contexts")
        async def list_contexts(user: dict = Depends(require_session_auth)):
            # Only accessible via browser session
            ...
    """
    # Web UI endpoints reject every Bearer credential — both ``kagura_*``
    # API keys and OAuth device-flow tokens carry programmatic / CLI
    # semantics, and UI-only flows (billing checkout, MFA) must require
    # a real browser session. The event key stays ``api_key_rejected_for_web_ui``
    # for dashboard continuity since #252; OAuth-vs-API-key is surfaced
    # via the ``token_kind`` field instead of a new event name.
    if api_key:
        oauth_bearer = is_oauth_bearer_token(api_key)
        if not oauth_bearer and not _api_keys_accepted(request):
            # #3402: an API key is no credential on an additional host
            # profile, on a session-only route either: the answer of an
            # unknown key.
            logger.warning("invalid_api_key_attempt", key_prefix=api_key[:16])
            await _record_rejected(request, "api_key", api_key)
            raise HTTPException(status_code=401, detail="Invalid or expired API key")
        log_fields = {
            "path": request.url.path,
            "token_kind": "oauth" if oauth_bearer else "api_key",
        }
        if not oauth_bearer:
            log_fields["token_prefix"] = api_key[:8]
        logger.warning("api_key_rejected_for_web_ui", **log_fields)
        raise HTTPException(
            status_code=403,
            # No "bearer" / "authorization" / "api_key=" in this message:
            # the SDK workspace clients drop a message containing them and
            # show an owner-API-key hint, which is wrong here (#1719).
            detail=(
                "API keys and OAuth access tokens are not accepted on Web UI endpoints. "
                "Sign in with a browser session."
            ),
        )

    # Require session authentication
    user = await get_current_user(request)

    # Add current workspace ID for session users
    if user.get("user_id"):
        current_workspace_id = await _session_workspace_id(request, user["user_id"], db)
        user["current_workspace_id"] = current_workspace_id

    return user


async def get_user_from_api_key_or_session(
    request: Request,
    api_key: str | None = Depends(get_api_key),
    db: AsyncSession = Depends(get_db),
) -> dict[str, str | UUID | None]:
    """Get user from API key (priority) or session authentication.

    This dependency tries API key authentication first. If no API key is provided,
    it falls back to session-based authentication (OAuth2).

    Issue #82: Now includes current_context_id for context-based multi-collection support.

    Args:
        request: FastAPI request
        api_key: API key from Authorization header (optional)
        db: Database session

    Returns:
        User info dict with:
        - user_id: User ID
        - email: User email
        - role: User role
        - current_context_id: Current context UUID or None (Issue #82)

    Raises:
        HTTPException: 401 if not authenticated, and 401 for an API key on an
            additional host profile (#3402)
        RateLimitError, QuotaExceededError: 429 for an API key or access token
            over a request limit (``services.request_limits``); a web session
            is counted by the middleware

    Example:
        @app.post("/api/v1/memory/remember")
        async def remember(user: dict = Depends(get_user_from_api_key_or_session)):
            context_id = user.get("current_context_id")
            return await save_memory(user["user_id"], context_id, ...)
    """
    # Issue #1281 item 3: reset the per-request agent scope up-front, symmetric
    # with the MCP transport (mcp_server/auth.py sets it None before auth). ASGI
    # already isolates the contextvar per request, so this is defense-in-depth —
    # it guarantees a non-agent credential (OAuth/session/global key) never
    # observes a stale scope even if that isolation assumption breaks. The
    # agent-key branch below re-sets it via set_agent_scope_from_verified.
    from auth.agent_scope import set_agent_scope
    from auth.history_principal import set_history_principal

    set_agent_scope(None)
    set_history_principal()

    # Priority 0: OAuth Bearer. The prefix check skips the OAuth DB
    # lookup for ``kagura_*`` API keys (and vice versa), so each Bearer
    # request hits only one of the two stores.
    if api_key and is_oauth_bearer_token(api_key):
        clear_noted_oauth_token()
        result = await verify_oauth_bearer_token(
            api_key, db, host_profile=request_profile_id(request)
        )
        if result is None:
            logger.warning("invalid_oauth_bearer_attempt")
            observe_wrong_namespace_bearer("rest", api_key)
            await _record_rejected(request, "oauth_bearer", api_key)
            raise HTTPException(status_code=401, detail="Invalid or expired Bearer token")

        user_id, granted_scope = result

        # Scope enforcement (RFC 6750 §3): map HTTP method → required scope,
        # 403 with ``WWW-Authenticate: Bearer error="insufficient_scope"``
        # on miss so SDK clients can recover via the upgrade flow.
        required = _required_scope_for_method(request.method)
        if not _scope_granted(granted_scope, required):
            logger.warning(
                "oauth_bearer_insufficient_scope",
                user_id=user_id,
                required=required,
                granted=granted_scope,
                method=request.method,
                path=request.url.path,
            )
            raise HTTPException(
                status_code=403,
                detail=f"Insufficient scope: '{required}' required",
                headers={
                    "WWW-Authenticate": f'Bearer error="insufficient_scope", scope="{required}"'
                },
            )

        oauth_user = await _build_oauth_user_dict(user_id, granted_scope, db)
        await limit_bearer_request(request, db, oauth_user, "oauth_bearer")
        # #3356: the request is accepted; count it (no I/O, never raises).
        observe_rest_oauth_accept(granted_scope)
        return oauth_user

    # Priority 1: API Key authentication
    if api_key:
        from auth.api_keys import APIKeyManager

        manager = APIKeyManager(db)
        # #3402: no lookup on an additional host profile; the key is answered
        # as an unknown one.
        result = await manager.verify_key(api_key) if _api_keys_accepted(request) else None

        if result:
            # Issue #626: reject public-bound keys here too — same rationale
            # as verify_api_key_user above. The public endpoint reaches
            # APIKeyManager.verify_key directly and bypasses this gate.
            if result.bound_context_id is not None:
                logger.warning(
                    "public_bound_key_rejected_outside_public_endpoint",
                    bound_context_id=str(result.bound_context_id),
                )
                raise HTTPException(
                    status_code=403,
                    detail=(
                        "Public-bound API keys cannot authenticate here; "
                        "they are only valid on /api/v1/public/{context_id}/* endpoints"
                    ),
                )
            # #2929: a connector key only where a connector key is accepted. A
            # refusal raises here: the session branch below is never reached.
            _apply_connector_key_scope(request, result)
            # The key is accepted: the request keeps no lock on its key row (#3052).
            await _commit_key_verification(db)
            # Issue #1275: record the verified agent binding for the chokepoints.
            from auth.agent_scope import set_agent_scope_from_verified

            set_agent_scope_from_verified(result)
            set_history_principal(
                "api_key",
                credential_id=result.public_id,
                key_prefix=result.key_prefix,
                scope_workspace_id=result.workspace_id,
            )

            key_user = await _build_api_key_user_dict(
                result.user_id, result.workspace_id, db, api_key_prefix=result.key_prefix
            )
            await limit_bearer_request(request, db, key_user, "api_key")
            return key_user

        logger.warning("invalid_api_key_attempt", key_prefix=api_key[:16])
        await _record_rejected(request, "api_key", api_key)
        raise HTTPException(status_code=401, detail="Invalid or expired API key")

    # Priority 2: Session-based authentication (OAuth2)
    user = await get_current_user(request)

    # Issue #146: Add current workspace ID for session users
    # Issue #246: current_context_id removed (always None, must be explicit from Frontend)
    if user.get("user_id"):
        current_workspace_id = await _session_workspace_id(request, user["user_id"], db)
        user["current_workspace_id"] = current_workspace_id

    return user


# ============================================================================
# BYOK feature gate (Issue #1167)
# ============================================================================


async def require_byok_enabled() -> None:
    """Reject with 404 when the deployment disables the BYOK surface (#1167).

    404 (not 403) is deliberate: feature-not-present semantics matching the
    plan_page flag (#1145) — a 403 would read as a permission problem and
    leak the feature's existence. The dependency is parameterless so it can
    be listed BEFORE auth/role dependencies and every caller (anonymous,
    member, owner) sees the same uniform 404.

    Raises:
        HTTPException: 404 when ``ENABLE_BYOK`` is false.
    """
    from config.settings import get_settings

    if not get_settings().enable_byok:
        raise HTTPException(status_code=404, detail="Not Found")


# ============================================================================
# Cost display feature gate (Issue #1571)
# ============================================================================


async def require_cost_display_enabled() -> None:
    """Reject with 404 when the deployment hides money from workspace users (#1571).

    Mirrors :func:`require_byok_enabled` — parameterless, listed before the
    auth/role dependencies, uniform 404 for every caller. Only the workspace
    cost dashboard route carries it; ``/admin/cost-aggregation`` stays
    reachable for system admins regardless of the flag.

    Raises:
        HTTPException: 404 when ``ENABLE_COST_DISPLAY`` is false.
    """
    from config.settings import get_settings

    if not get_settings().enable_cost_display:
        raise HTTPException(status_code=404, detail="Not Found")


# ============================================================================
# Workspace slot management gate (Issue #2918)
# ============================================================================


async def require_workspace_slots_enabled() -> None:
    """Reject with 404 unless workspace slot suspension is enforced (#2918).

    The account routes under ``/api/v1/me/workspace-slots`` exist only while
    ``WORKSPACE_SLOT_SUSPENSION=enforce``; in ``off`` and ``shadow`` every route
    of the surface answers 404 ``HTTP-404`` "Not Found". Like
    :func:`require_byok_enabled` it is parameterless and listed before the auth
    dependency, so every caller (anonymous or signed in) sees the same 404, and
    it reads only the setting: no statement runs.

    Raises:
        HTTPException: 404 when the mode is not ``enforce``.
    """
    from services.workspace_slots import workspace_slots_enforced

    if not workspace_slots_enforced():
        raise HTTPException(status_code=404, detail="Not Found")


# ============================================================================
# Workspace Owner (API Key + Session)
# ============================================================================


async def require_workspace_owner_for_revocation(
    user: dict = Depends(get_user_from_api_key_or_session),
    db: AsyncSession = Depends(get_db),
) -> tuple[str, UUID]:
    """``require_workspace_owner`` for a route that only revokes a credential.

    #2918: revoking access is never blocked by a slot suspension
    (``SlotPolicy.REVOCATION``); the owner check itself is unchanged. Use it
    only on a route that deactivates a credential and returns no workspace
    data (pinned by ``tests/api/test_slot_suspension_route_table.py``).
    """
    return await _require_workspace_owner(user, db, slot=SlotPolicy.REVOCATION)


async def require_workspace_owner(
    user: dict = Depends(get_user_from_api_key_or_session),
    db: AsyncSession = Depends(get_db),
) -> tuple[str, UUID]:
    """Verify user is workspace owner and return (user_id, workspace_id).

    See ``_require_workspace_owner``.
    """
    return await _require_workspace_owner(user, db)


async def _require_workspace_owner(
    user: dict, db: AsyncSession, *, slot: SlotPolicy = SlotPolicy.BLOCKED
) -> tuple[str, UUID]:
    """Verify user is workspace owner and return (user_id, workspace_id).

    Issue #276: DRY principle - consolidated workspace owner verification.
    Accepts both session auth and API key auth (for SDK/CI automation).

    Args:
        user: Current authenticated user (session or API key)
        db: Database session

    Returns:
        Tuple of (user_id, workspace_id)

    Raises:
        HTTPException: 400 if no workspace selected
        HTTPException: 403 if not workspace owner
    """
    user_id = user.get("user_id")
    if not user_id:
        raise HTTPException(status_code=401, detail="Not authenticated")

    workspace_id = user.get("current_workspace_id")
    if not workspace_id:
        raise HTTPException(
            status_code=400, detail="No workspace selected. Please select a workspace first."
        )

    # Check owner permission
    from services.permission_service import PermissionService

    perm_service = PermissionService(db)
    try:
        await perm_service.check_workspace_owner(user_id, workspace_id, slot=slot)
    except AuthorizationError as exc:
        # WARN on deny so audit pipelines can surface workspace-owner violations
        # (#389 gate1 review). The structured ``reason`` (workspace_deleted /
        # not_a_member / role_too_low) is the actionable classification —
        # exc.message is the uniform "Insufficient permissions" string by
        # CWE-639 design, so logging it adds no signal.
        logger.warning(
            "workspace_owner_denied",
            user_id=user_id,
            workspace_id=str(workspace_id),
            status_code=exc.status_code,
            reason=exc.reason,
        )
        raise

    logger.info("workspace_owner_verified", user_id=user_id, workspace_id=str(workspace_id))

    return user_id, workspace_id


async def require_workspace_admin_session(
    user: dict = Depends(require_session_auth),
    db: AsyncSession = Depends(get_db),
) -> dict:
    """Verify user is workspace admin or owner — session auth only.

    Issue #398: billing checkout/portal use this variant so a leaked API key
    cannot initiate Stripe checkout sessions on behalf of an admin/owner.
    Mirrors require_workspace_admin but rejects API-key auth at the door
    (require_session_auth raises 403 for any Bearer token).

    Args:
        user: Current authenticated user (session only)
        db: Database session

    Returns:
        User info dict (full dict, like require_workspace_member)

    Raises:
        HTTPException: 400 if no workspace selected
        HTTPException: 403 if API key was provided OR if viewer/member
    """
    user_id = user.get("user_id")
    if not user_id:
        raise HTTPException(status_code=401, detail="Not authenticated")

    workspace_id = user.get("current_workspace_id")
    if not workspace_id:
        raise HTTPException(
            status_code=400, detail="No workspace selected. Please select a workspace first."
        )

    from services.permission_service import PermissionService

    perm_service = PermissionService(db)
    try:
        await perm_service.check_workspace_admin(user_id, workspace_id)
    except AuthorizationError as exc:
        logger.warning(
            "workspace_admin_session_denied",
            user_id=user_id,
            workspace_id=str(workspace_id),
            status_code=exc.status_code,
            reason=exc.reason,
        )
        raise

    logger.info("workspace_admin_session_verified", user_id=user_id, workspace_id=str(workspace_id))

    return user


async def require_workspace_admin(
    user: dict = Depends(get_user_from_api_key_or_session),
    db: AsyncSession = Depends(get_db),
) -> dict:
    """Verify user is workspace admin or owner.

    Issue #398: admin-level operations that can be invoked via session OR API
    key. For UI-only actions where API-key auth would be inappropriate (e.g.
    billing checkout), use require_workspace_admin_session instead.
    Mirrors require_workspace_owner but also accepts the 'admin' role.
    Accepts both session auth and API key auth.

    Args:
        user: Current authenticated user (session or API key)
        db: Database session

    Returns:
        User info dict (full dict, like require_workspace_member)

    Raises:
        HTTPException: 400 if no workspace selected
        HTTPException: 403 if viewer/member (not admin or owner)
    """
    user_id = user.get("user_id")
    if not user_id:
        raise HTTPException(status_code=401, detail="Not authenticated")

    workspace_id = user.get("current_workspace_id")
    if not workspace_id:
        raise HTTPException(
            status_code=400, detail="No workspace selected. Please select a workspace first."
        )

    from services.permission_service import PermissionService

    perm_service = PermissionService(db)
    try:
        await perm_service.check_workspace_admin(user_id, workspace_id)
    except AuthorizationError as exc:
        # WARN on deny so audit pipelines can surface workspace-admin violations
        # (same audit-log pattern as require_workspace_owner — Issue #389 gate1).
        logger.warning(
            "workspace_admin_denied",
            user_id=user_id,
            workspace_id=str(workspace_id),
            status_code=exc.status_code,
            reason=exc.reason,
        )
        raise

    logger.info("workspace_admin_verified", user_id=user_id, workspace_id=str(workspace_id))

    return user


async def require_workspace_member(
    user: dict = Depends(get_user_from_api_key_or_session),
    db: AsyncSession = Depends(get_db),
) -> dict:
    """Verify user has at least member role (excludes viewers).

    Issue #59: Viewers should not access certain workspace features.
    Accepts both session auth and API key auth.
    Returns the full user dict (unlike WorkspaceOwner which returns a tuple).

    Args:
        user: Current authenticated user (session or API key)
        db: Database session

    Returns:
        User info dict (same as APIKeyOrSessionUser)

    Raises:
        HTTPException: 400 if no workspace selected
        HTTPException: 403 if viewer or not a member
    """
    user_id = user.get("user_id")
    if not user_id:
        raise HTTPException(status_code=401, detail="Not authenticated")

    workspace_id = user.get("current_workspace_id")
    if not workspace_id:
        raise HTTPException(
            status_code=400, detail="No workspace selected. Please select a workspace first."
        )

    from services.permission_service import PermissionService

    perm_service = PermissionService(db)
    await perm_service.check_workspace_access(user_id, workspace_id, required_role="member")

    return user


# ============================================================================
# Share Key Authentication (Issue #1027) — read-only, context-confined surface
# ============================================================================


def _share_key_refused() -> HTTPException:
    """The one answer of every share-key refusal: 401, one message (#1027, #2930)."""
    return HTTPException(status_code=401, detail="Invalid or missing share key")


async def _honoured_share_context(db: AsyncSession, verified: "VerifiedShareKey") -> "Context":
    """The bound context of a verified share key, once every rule holds (#2930).

    In order: the context is live and so is its workspace; the key's creator
    can share the context (``auth.share_keys.creator_can_share``: the role
    decision's own refusals are the uniform 401; any other failure of it
    propagates as a server error and never accepts); the workspace is not
    slot-suspended (#2918, the redacted outsider form, since a share-key
    reader is never a member).

    Raises:
        HTTPException: the uniform 401 of ``_share_key_refused``.
        WorkspaceSlotSuspendedError: 403 ``SLOT-001`` (outsider form).
    """
    from auth.share_keys import creator_can_share
    from models.auth import Context, Workspace
    from services.workspace_slot_gate import ensure_slot_active

    # Effective workspace = the BOUND CONTEXT's workspace (never owner's current).
    context = (
        await db.execute(
            select(Context)
            .join(Workspace, Workspace.id == Context.workspace_id)
            .where(
                Context.id == verified.context_id,
                Context.deleted_at.is_(None),
                Workspace.deleted_at.is_(None),
            )
        )
    ).scalar_one_or_none()
    if context is None:
        # A context that is gone, or one of a deleted workspace: invalid.
        raise _share_key_refused()

    # #2930: the creator must be able to share the bound context.
    if not await creator_can_share(db, verified.user_id, context.id):
        logger.info(
            "share_key_refused_creator_cannot_share",
            share_key_id=verified.id,
            context_id=str(context.id),
        )
        raise _share_key_refused()

    await ensure_slot_active(db, context.workspace_id, user_id=None, outsider=True)
    return context


async def get_share_key_principal(
    authorization: str | None = Header(None),
    db: AsyncSession = Depends(get_db),
) -> dict:
    """Authenticate a context-scoped share key for the share-recall surface.

    This dependency is used ONLY by the dedicated share-recall endpoint
    (#1027). A share key (``kagura_sk_...``) is structurally rejected
    everywhere else because every other endpoint authenticates against the
    ``api_keys`` table (a separate store) — this is the fail-closed allow-list:
    a share key is honored on exactly one read surface, never on a write.

    Confinement (the CSO gate-1 invariants for #1027):
      - The effective workspace is derived from the BOUND CONTEXT's workspace,
        never the owner's current workspace — so a share key cannot be
        repurposed to reach the owner's other workspaces (mirrors the #626
        public-bound-key privilege-escalation guard).
      - ``current_context_id`` is forced to the bound context; the endpoint
        confines recall to exactly this context (#963/#150 non-regression).

    #2930: a share key never outlives its creator's right to share the
    context. On every request, after the key and its live context are
    verified and before the slot gate, the creator must hold
    OWNER-level access to the bound context under the role decision the mint
    route applies (``auth.share_keys.creator_can_share``). A creator who left
    the workspace, lost the context from their access list, lost the OWNER
    role or has no plan seat ends every key they created for it at once; any
    other failure of that check is a server error, never an accept. A key
    bound to a context of a deleted workspace is refused like one of a deleted
    context. Nothing is cached, and a refused request writes nothing: the
    last-used stamp is written only once every rule held.

    Raises:
        HTTPException: 401 if the bearer is absent, is not a share key, fails
            verification (not found / revoked / expired), the bound context or
            its workspace is deleted, or its creator cannot share it. The
            answer is uniform so a holder cannot probe which gate failed.
    """
    from auth.share_keys import SHARE_KEY_PREFIX, SHARE_KEY_SCOPE, ShareKeyManager

    token = None
    if authorization and authorization.startswith("Bearer "):
        token = authorization[7:]

    if not token or not token.startswith(SHARE_KEY_PREFIX):
        raise _share_key_refused()

    manager = ShareKeyManager(db)
    # #2930: verify reads only; a refused request writes nothing.
    verified = await manager.verify_key(token, stamp=False)
    if verified is None:
        raise _share_key_refused()

    context = await _honoured_share_context(db, verified)

    # Every rule held: record the use (throttled, one guarded UPDATE). A
    # failure here is non-critical metadata loss and must not fail auth.
    try:
        await manager.stamp_last_used(verified)
        await db.commit()
    except Exception as commit_err:  # pragma: no cover - defensive
        logger.warning("share_key_last_used_commit_failed", error_type=type(commit_err).__name__)
        await db.rollback()

    return {
        "user_id": verified.user_id,
        "email": f"{verified.user_id}@share",
        "role": "share-key",
        "current_context_id": verified.context_id,
        "current_workspace_id": context.workspace_id,
        "api_key_workspace_id": None,
        "share_key_id": verified.id,
        "share_key_context_id": verified.context_id,
        "scope": SHARE_KEY_SCOPE,
    }


# ============================================================================
# Type Aliases
# ============================================================================

CurrentUser = Annotated[dict, Depends(get_current_user)]
CurrentUserOptional = Annotated[dict | None, Depends(get_current_user_optional)]
AdminUser = Annotated[dict, Depends(require_admin)]
# #2767: admin routes that act on the caller's own account (refuse operators).
AdminAccountUser = Annotated[dict, Depends(require_admin_account)]
APIKeyUser = Annotated[dict, Depends(verify_api_key_user)]
APIKeyOrSessionUser = Annotated[dict, Depends(get_user_from_api_key_or_session)]
SessionUser = Annotated[dict, Depends(require_session_auth)]  # Issue #252
WorkspaceOwner = Annotated[tuple[str, UUID], Depends(require_workspace_owner)]  # Issue #276
# #2918: a route that only revokes a credential (never blocked by a slot suspension).
WorkspaceOwnerRevocation = Annotated[
    tuple[str, UUID], Depends(require_workspace_owner_for_revocation)
]
ShareKeyUser = Annotated[dict, Depends(get_share_key_principal)]  # Issue #1027
WorkspaceAdmin = Annotated[dict, Depends(require_workspace_admin)]  # Issue #398
WorkspaceAdminSession = Annotated[dict, Depends(require_workspace_admin_session)]  # Issue #398
WorkspaceMember = Annotated[dict, Depends(require_workspace_member)]  # Issue #59
