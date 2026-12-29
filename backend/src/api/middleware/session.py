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
from auth.session import SESSION_COOKIE_NAME, SessionManager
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
            # Validate session. With REQUIRE_MFA_FOR_PASSWORD off and password
            # sign-in on, every session is admitted: settings reads only, and
            # one read that also renews the lifetime. Otherwise the sign-in
            # policy may hold this session (#3162), and the lifetime is
            # renewed only once the request is admitted (#3366). Every read
            # compares the record's host profile with the request's (#3374).
            host_profile = request_profile_id(request)
            gated = verdict_needed()
            if gated:
                session_data = self.session_manager.get_session(
                    session_id, update_access=False, expected_profile=host_profile
                )
            else:
                session_data = self.session_manager.get_session(
                    session_id, expected_profile=host_profile
                )

            if session_data:
                # Inject user into request state, unless the policy holds it.
                if not gated:
                    request.state.user = session_data
                else:
                    check = await _policy_check(request, session_data)
                    request.state.mfa_check = check
                    if check.gate is not None:
                        request.state.mfa_gate = check.gate
                    if check.admitted:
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
