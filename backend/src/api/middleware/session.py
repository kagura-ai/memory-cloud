"""Session middleware for extracting authenticated user from cookies.

Issue #650 - Google OAuth2 Web Login & API Key Management
Issue #115 - Cookie name changed from 'session_id' to 'kagura_session'

Extracts kagura_session from HttpOnly cookie, validates session in Redis,
and injects user info into request.state for downstream handlers.

Example:
    from fastapi import FastAPI, Request, Depends
    from kagura.api.middleware.session import SessionMiddleware

    app = FastAPI()
    app.add_middleware(SessionMiddleware, session_manager=session_manager)

    @app.get("/protected")
    async def protected(request: Request):
        if not hasattr(request.state, "user"):
            raise HTTPException(401, "Not authenticated")
        return {"user": request.state.user}
"""

import logging
from collections.abc import Callable

from fastapi import Request, Response
from starlette.middleware.base import BaseHTTPMiddleware

from auth.host_profile import request_profile_id
from auth.profile_route_scope import session_route_in_scope
from auth.session import SESSION_COOKIE_NAME, SessionManager
from auth.session_grant import (
    PROFILE_GATE_EXEMPT,
    RequestAccess,
    hand_on_request_access,
    profile_access_in_force,
    request_profile_access,
    session_account_id,
)
from auth.sign_in_policy import RequestCheck, check_request, unavailable_check, verdict_needed

logger = logging.getLogger(__name__)


class SessionMiddleware(BaseHTTPMiddleware):
    """Extract and validate session from cookies.

    Middleware that:
    1. Extracts kagura_session from cookie (Issue #115)
    2. Validates session in Redis (via SessionManager)
    3. Injects user info into request.state.user
    4. Renews the session's lifetime, for admitted requests only (#3366)
    5. Accepts and renews a session only on a request of the host profile it
       was created under (#3374)
    6. Asks the host profile access decision once per request while a profile
       is listed, and holds a session that is not allowed (#3390)

    Args:
        app: FastAPI application
        session_manager: SessionManager instance

    Example:
        >>> app.add_middleware(
        ...     SessionMiddleware,
        ...     session_manager=session_manager
        ... )
    """

    # Paths that don't require authentication
    PUBLIC_PATHS = {
        "/",
        "/health",
        "/api/v1/health",
        "/api/v1/system/info",
        "/api/v1/auth/google/login",
        "/api/v1/auth/google/callback",
        "/api/v1/auth/github/login",
        "/api/v1/auth/github/callback",
        "/api/v1/auth/login",
        "/api/v1/auth/passkeys/authenticate/options",
        "/api/v1/auth/passkeys/authenticate/verify",
        "/api/v1/auth/mfa/verify",
        # #3162: the passkey second step; the pending token is the credential.
        "/api/v1/auth/passkeys/mfa/options",
        "/api/v1/auth/passkeys/mfa/verify",
        # Issue #1678: the emailed link is the credential.
        "/api/v1/auth/password/reset-request",
        "/api/v1/auth/password/reset",
        "/api/v1/auth/password/setup",
        "/api/v1/auth/config",
        "/api/v1/auth/providers",
        "/docs",
        "/openapi.json",
        "/redoc",
    }

    def __init__(self, app, session_manager: SessionManager):
        """Initialize middleware.

        Args:
            app: FastAPI application
            session_manager: SessionManager instance
        """
        super().__init__(app)
        self.session_manager = session_manager

    async def dispatch(self, request: Request, call_next: Callable) -> Response:
        """Process request and inject user session.

        Args:
            request: FastAPI request
            call_next: Next middleware in chain

        Returns:
            Response from downstream handler

        Note:
            If session is valid, request.state.user will contain:
            {
                "sub": "user_id",
                "email": "user@example.com",
                "name": "User Name",
                "role": "admin"
            }
        """
        # Skip auth for public paths
        if request.url.path in self.PUBLIC_PATHS or request.url.path.startswith("/static/"):
            return await call_next(request)

        # Extract session_id from cookie (Issue #115: renamed from session_id to kagura_session)
        session_id = request.cookies.get(SESSION_COOKIE_NAME)

        if session_id:
            # Validate session. With REQUIRE_MFA_FOR_PASSWORD off, password
            # sign-in on and no host profile listed, every session is admitted:
            # settings reads only, and one read that also renews the lifetime.
            # Otherwise the host profile access decision (#3390) or the
            # sign-in policy (#3162) may hold this session, and the lifetime is
            # renewed only once the request is admitted (#3366). Every read
            # compares the record's host profile with the request's (#3374).
            host_profile = request_profile_id(request)
            # #3402: on an additional host profile a web session is a
            # credential on the routes of ``auth.profile_route_scope`` only.
            # Elsewhere the cookie is not read: nothing is fetched, decided,
            # renewed or handed on, and the request goes on without a user,
            # as one without a session. The path the router matches, as for
            # the hold below.
            if not session_route_in_scope(host_profile, request.method, request.scope["path"]):
                logger.debug(
                    "Session cookie not read outside the route scope: %s %s",
                    request.method,
                    request.url.path,
                )
                return await call_next(request)
            policy_gated = verdict_needed()
            profile_gated = profile_access_in_force()
            if policy_gated or profile_gated:
                session_data = self.session_manager.get_session(
                    session_id, update_access=False, expected_profile=host_profile
                )
            else:
                session_data = self.session_manager.get_session(
                    session_id, expected_profile=host_profile
                )

            if session_data:
                # The read above did not renew whenever something may hold the
                # session; the lifetime is renewed once the request is admitted.
                renew = policy_gated or profile_gated
                held: str | None = None
                if profile_gated:
                    try:
                        outcome = await request_profile_access(
                            session_data, host_profile=host_profile
                        )
                    except Exception as exc:
                        logger.error("host_profile_gate_check_failed: %s", type(exc).__name__)
                        outcome = "unavailable"
                    # The MCP endpoint reads the cookie itself and takes this
                    # outcome instead of asking again.
                    hand_on_request_access(
                        request.scope,
                        RequestAccess(
                            session_id, session_account_id(session_data), host_profile, outcome
                        ),
                    )
                    # The path the router matches: ``request.url`` is parsed again
                    # and drops a tab or line break in it (which keeps the log line
                    # below one line).
                    held, may_renew = _profile_hold(request.method, request.scope["path"], outcome)
                    renew = renew and may_renew
                    if held is not None:
                        logger.info(
                            "host_profile_session_held: outcome=%s method=%s path=%s",
                            outcome,
                            request.method,
                            request.url.path,
                        )
                if held is not None:
                    # Held: a request without a session, plus the reason. No
                    # user id either, so it is no usage of the account.
                    request.state.profile_gate = held
                else:
                    # Inject user into request state, unless the policy holds it.
                    if not policy_gated:
                        admitted = True
                    else:
                        check = await _policy_check(request, session_data)
                        request.state.mfa_check = check
                        if check.gate is not None:
                            request.state.mfa_gate = check.gate
                        admitted = check.admitted
                    if admitted:
                        if renew:
                            self.session_manager.renew_session(
                                session_id, expected_profile=host_profile
                            )
                        request.state.user = session_data

                    # Set user_id for RequestLoggingMiddleware (Issue #93-1)
                    request.state.user_id = (
                        session_data.get("user_id")
                        or session_data.get("sub")
                        or session_data.get("email")
                    )

                    logger.debug(f"Authenticated request (role={session_data.get('role')})")
            else:
                logger.warning(f"Invalid session: {session_id[:8]}...")
        else:
            logger.debug(f"No session cookie: {request.url.path}")

        # Continue to next middleware/handler
        response = await call_next(request)

        return response


def _profile_hold(method: str, path: str, outcome: str) -> tuple[str | None, bool]:
    """What the access decision means for one request (#3390).

    Args:
        method: The request method.
        path: The request path as the router sees it (``scope["path"]``),
            compared exactly.
        outcome: The answer of the access decision.

    Returns:
        The value of ``request.state.profile_gate`` (None when the session is
        not held) and whether the session's lifetime may be renewed. ``start``
        and anything unknown count as ``refuse``.
    """
    if outcome == "allow":
        return None, True
    if outcome == "unavailable":
        return "unavailable", False
    if (method, path) in PROFILE_GATE_EXEMPT:
        # The account list and the account switch: a way out of a session
        # whose active account is refused. Reached, never renewed.
        return None, False
    return "refused", False


async def _policy_check(request: Request, session_data: dict) -> RequestCheck:
    """The sign-in policy's verdict on the active identity, for this request (#3162).

    Only the user is withheld: ``request.state.user`` stays unassigned for a
    session held at the gate (``mfa_gate`` "enrol" off the allow-list) or
    asked to sign in again ("reauth"), and the routes that need a user answer
    with the typed refusal. The middleware never answers itself: it runs
    outside CORS, so the browser could not read its response. For the same
    reason nothing may escape from here: a failure is "unavailable" (503
    ``AUTH-304`` where a user is needed). The verdict's database session is
    closed before this returns. The session record is neither deleted nor
    rewritten (it may hold other accounts), and a request that is not admitted
    does not renew its lifetime (#3366).
    """
    try:
        return await check_request(request.method, request.url.path, session_data)
    except Exception as exc:
        logger.error("mfa_gate_check_failed: %s", type(exc).__name__)
        return unavailable_check(session_data)


def get_session_user(request: Request) -> dict | None:
    """FastAPI dependency to get current authenticated user.

    Args:
        request: FastAPI request

    Returns:
        User session data or None if not authenticated

    Example:
        from fastapi import Depends

        @router.get("/protected")
        async def protected(user: dict = Depends(get_session_user)):
            if not user:
                raise HTTPException(401)
            return {"email": user["email"]}
    """
    return getattr(request.state, "user", None)
