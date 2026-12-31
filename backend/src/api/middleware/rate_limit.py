"""Request limits of web sessions, and the limit headers of every REST answer.

Issue #251. The rules, the counters and the callers are described in
``services.request_limits``. This middleware counts the requests of a web
session, from what the session middleware put on the request, and adds the
``X-RateLimit-*`` headers to the answer of any counted request, one the REST
dependencies counted included.

It is the innermost middleware (``api/main.py``): the session is resolved
before it runs, and a refusal passes through the CORS middleware, so the
browser can read it.
"""

import contextlib
from collections.abc import Callable

from fastapi import Request, Response
from fastapi.responses import JSONResponse
from starlette.middleware.base import BaseHTTPMiddleware

from auth.system_admin_mode import is_effective_session_admin
from config.rate_limits import should_rate_limit_path
from db.base import get_db
from services.request_limits import limit_session_request
from utils.exceptions import QuotaExceededError, RateLimitError
from utils.logger import get_logger

logger = get_logger(__name__)


class RateLimitMiddleware(BaseHTTPMiddleware):
    """Count the requests of web sessions and answer 429 over a limit.

    Example:
        >>> app.add_middleware(RateLimitMiddleware)
    """

    async def dispatch(self, request: Request, call_next: Callable) -> Response:
        """Count the request, run it, and add the ``X-RateLimit-*`` headers.

        A request without a session, a system admin's and an excluded path go
        on uncounted. The route runs exactly once, whatever the limits do.
        """
        if not should_rate_limit_path(request.scope["path"]):
            return await call_next(request)

        response = await self._refuse_session(request)
        if response is None:
            response = await call_next(request)
        for name, value in (getattr(request.state, "rate_limit_headers", None) or {}).items():
            response.headers[name] = value
        return response

    async def _refuse_session(self, request: Request) -> JSONResponse | None:
        """Count a session's request; the 429 when it is over a limit."""
        user_id = getattr(request.state, "user_id", None)
        if not user_id:
            return None
        if is_effective_session_admin(getattr(request.state, "user", None)):
            logger.debug("rate_limit_admin_bypass", user_id=user_id)
            return None
        try:
            # A session of its own, closed before the route runs.
            async with contextlib.aclosing(get_db()) as sessions:
                async for db in sessions:
                    await limit_session_request(request, db, user_id)
        except (RateLimitError, QuotaExceededError) as exc:
            return JSONResponse(
                status_code=exc.status_code,
                content={"error": exc.error_code, "message": exc.message, "details": exc.details},
                headers=exc.response_headers,
            )
        except Exception as exc:
            # Never the reason a request fails: it goes on uncounted.
            logger.error("rate_limit_middleware_unexpected_error", error=type(exc).__name__)
        return None
