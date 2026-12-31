"""One request through ``RequestLoggingMiddleware``, without an application."""

from __future__ import annotations

from typing import Any

from starlette.responses import Response
from starlette.types import Receive, Scope, Send

from api.middleware.request_logger import RequestLoggingMiddleware


def http_scope(path: str, method: str = "GET") -> dict[str, Any]:
    """An HTTP scope for ``path``, without a server-given ``state``."""
    return {
        "type": "http",
        "http_version": "1.1",
        "method": method,
        "scheme": "http",
        "server": ("testserver", 80),
        "client": ("127.0.0.1", 50000),
        "root_path": "",
        "path": path,
        "raw_path": path.encode(),
        "query_string": b"",
        "headers": [(b"host", b"testserver")],
    }


async def log_request(path: str, *, method: str = "GET", status: int = 200) -> None:
    """Answer ``status`` to a request of the signed-in user ``user_1``."""

    async def app(scope: Scope, receive: Receive, send: Send) -> None:
        scope["state"].update(user_id="user_1", workspace_id=None)
        await Response(status_code=status)(scope, receive, send)

    async def receive() -> dict[str, Any]:
        return {"type": "http.request", "body": b"", "more_body": False}

    async def send(_message: Any) -> None:
        return None

    await RequestLoggingMiddleware(app)(http_scope(path, method), receive, send)
