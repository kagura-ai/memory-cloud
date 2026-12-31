"""Request Logging Middleware for API usage tracking.

Logs all API requests to usage_stats table for quota management and billing.
Issue #48 - Usage Statistics - Plan Limits & Usage Tracking

The row is written on a database session of its own, after the application
has finished the request (#3397): the response is sent, its background tasks
ran and the request's own session is closed. A request therefore never waits
for a second pooled connection while it holds one. The values of the row are
the ones at the start of the response.
"""

import asyncio
import time
from contextlib import aclosing
from dataclasses import dataclass
from datetime import datetime

from starlette.requests import Request
from starlette.types import ASGIApp, Message, Receive, Scope, Send

from db.base import get_db
from utils.datetime import utcnow
from utils.logger import get_logger
from utils.url_redact import redact_invite_tokens
from utils.usage_logger import log_usage

logger = get_logger(__name__)

# Not logged: health check, root and API documentation.
_SKIPPED_PATHS = frozenset({"/health", "/", "/docs", "/openapi.json"})

# The rows being written; the API's shutdown waits for them.
_pending: set[asyncio.Task[None]] = set()


@dataclass(frozen=True)
class _UsageRow:
    """The values of one usage row, read when the response starts."""

    user_id: str
    workspace_id: str | None
    endpoint: str
    method: str
    status_code: int
    response_time_ms: int
    created_at: datetime


class RequestLoggingMiddleware:
    """Log the API requests of authenticated users for usage tracking.

    A pure ASGI middleware: ``await self.app(...)`` returns once the response
    is sent and the dependencies of the route are torn down, which is when the
    row is written.
    """

    def __init__(self, app: ASGIApp) -> None:
        """Wrap ``app``.

        Args:
            app: The application.
        """
        self.app = app

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return

        request = Request(scope)
        # Read before the application runs: routing may change the scope.
        path = request.url.path
        method = request.method
        if path in _SKIPPED_PATHS or path.startswith("/static"):
            await self.app(scope, receive, send)
            return

        # Creates the state in this scope when the server gave none, so that
        # what the inner middlewares set is seen here.
        state = request.state
        start_time = time.time()
        row: _UsageRow | None = None

        async def send_and_note(message: Message) -> None:
            nonlocal row
            if message["type"] == "http.response.start":
                # Set by the session middleware; absent for an anonymous request.
                user_id = getattr(state, "user_id", None)
                if user_id:
                    row = _UsageRow(
                        user_id=user_id,
                        # Issue #50: the workspace on the request state, if any.
                        workspace_id=getattr(state, "workspace_id", None),
                        # #1581: this PERSISTS the path. The public invite
                        # preview carries its plaintext token in the path, and
                        # a signed-in caller opening a /join link reaches it
                        # with a session — without this a live, account-granting
                        # token would rest in usage_stats. Only that shape is
                        # rewritten; every other path is stored verbatim (the
                        # usage readers LIKE-match concrete paths).
                        endpoint=redact_invite_tokens(path),
                        method=method,
                        status_code=message["status"],
                        response_time_ms=int((time.time() - start_time) * 1000),
                        created_at=utcnow(),
                    )
            await send(message)

        try:
            await self.app(scope, receive, send_and_note)
        finally:
            # Also when the client left or the application failed after the
            # response had started. No response: nothing to log.
            if row is not None:
                task = asyncio.create_task(_write_row(row))
                _pending.add(task)
                task.add_done_callback(_pending.discard)
                # A cancelled request does not take its row with it.
                await asyncio.shield(task)


async def _write_row(row: _UsageRow) -> None:
    """Write one usage row on a session of its own; logs and never raises."""
    try:
        async with aclosing(get_db()) as sessions:
            db = await anext(sessions)
            await log_usage(
                db=db,
                user_id=row.user_id,
                endpoint=row.endpoint,
                method=row.method,
                status_code=row.status_code,
                response_time_ms=row.response_time_ms,
                workspace_id=row.workspace_id,
                created_at=row.created_at,
            )
    except Exception as e:
        logger.error(
            "request_logging_middleware_failed",
            error=str(e),
            user_id=row.user_id,
        )


async def stop_usage_writes(timeout: float = 5.0) -> None:
    """Wait up to ``timeout`` seconds for this process's pending usage rows; cancel the rest.

    For the API's shutdown, before the database closes. The server normally
    waits for the requests themselves, rows included; this covers requests it
    cancelled at its own shutdown limit.

    Args:
        timeout: Seconds to wait.
    """
    tasks = [task for task in _pending if not task.done()]
    if not tasks:
        return
    _, late = await asyncio.wait(tasks, timeout=timeout)
    if not late:
        return
    for task in late:
        task.cancel()
    # Let the cancellations land (a connection being given back), briefly.
    await asyncio.wait(late, timeout=1.0)
    logger.warning("usage_rows_cancelled_on_shutdown", cancelled=len(late))
