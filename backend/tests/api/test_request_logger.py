"""When and what ``RequestLoggingMiddleware`` writes (#3397).

The usage row is written after the application has finished the request, with
the values of the moment the response started. The database is replaced here;
``tests/integration/test_3397_usage_logging_pool_db.py`` uses a real pool.
"""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator
from datetime import datetime, timedelta
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import httpx
import pytest
from fastapi import BackgroundTasks, Depends, FastAPI, Request
from starlette.responses import StreamingResponse
from starlette.types import ASGIApp, Receive, Scope, Send
from structlog.testing import capture_logs

import api.middleware.request_logger as request_logger
from api.middleware.correlation import CorrelationMiddleware
from api.middleware.request_logger import RequestLoggingMiddleware
from tests.utils._request_logging import http_scope
from utils.datetime import utcnow

START = {"type": "http.response.start", "status": 200, "headers": []}
END = {"type": "http.response.body", "body": b"ok", "more_body": False}


class Usage:
    """Stands in for the row writer; ``events`` is the order things happened in."""

    def __init__(self) -> None:
        self.events: list[str] = []
        self.rows: list[dict[str, Any]] = []
        self.gate: asyncio.Event | None = None

    async def log_usage(self, *, db: Any, **values: Any) -> bool:
        self.events.append("writing")
        if self.gate is not None:
            await self.gate.wait()
        self.rows.append(values)
        self.events.append("written")
        return True


@pytest.fixture
def usage(monkeypatch) -> Usage:
    fake = Usage()

    async def sessions() -> AsyncIterator[object]:
        yield object()

    monkeypatch.setattr(request_logger, "get_db", sessions)
    monkeypatch.setattr(request_logger, "log_usage", fake.log_usage)
    return fake


async def _receive() -> dict[str, Any]:
    """The client stays connected and sends nothing."""
    await asyncio.Event().wait()
    raise AssertionError("unreachable")


async def _run(app: ASGIApp, path: str = "/api/v1/probe", method: str = "GET") -> list[Any]:
    sent: list[Any] = []

    async def send(message: Any) -> None:
        sent.append(message)

    await RequestLoggingMiddleware(app)(http_scope(path, method), _receive, send)
    return sent


async def test_the_row_is_written_when_the_response_is_sent_and_the_session_closed(
    usage: Usage,
) -> None:
    app = FastAPI()

    async def session() -> AsyncIterator[None]:
        yield
        usage.events.append("session closed")

    @app.post("/api/v1/probe", status_code=201)
    async def probe(
        request: Request, tasks: BackgroundTasks, _db: None = Depends(session)
    ) -> dict[str, str]:
        request.state.user_id = "u-1"
        request.state.workspace_id = "ws-1"
        tasks.add_task(lambda: usage.events.append("background task"))
        return {}

    async def sending(scope: Scope, receive: Receive, send: Send) -> None:
        async def note(message: Any) -> None:
            await send(message)
            if message["type"] == "http.response.body" and not message.get("more_body"):
                usage.events.append("response sent")

        await RequestLoggingMiddleware(app)(scope, receive, note)

    before = utcnow()
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=sending), base_url="http://testserver"
    ) as client:
        response = await client.post("/api/v1/probe?q=1")

    assert response.status_code == 201
    assert usage.events[0] == "response sent"
    assert set(usage.events[1:3]) == {"background task", "session closed"}
    assert usage.events[3:] == ["writing", "written"]
    [row] = usage.rows
    assert before <= row.pop("created_at") <= utcnow()
    assert 0 <= row.pop("response_time_ms") < 5000
    assert row == {
        "user_id": "u-1",
        "workspace_id": "ws-1",
        "endpoint": "/api/v1/probe",
        "method": "POST",
        "status_code": 201,
    }


async def test_a_client_has_the_whole_response_while_the_row_is_being_written(
    usage: Usage,
) -> None:
    """Also behind the middleware that wraps this one in the application."""
    usage.gate = asyncio.Event()
    finished = asyncio.Event()

    async def app(scope: Scope, _receive: Receive, send: Send) -> None:
        scope["state"]["user_id"] = "u-1"
        await send(START)
        await send(END)

    async def send(message: Any) -> None:
        if message["type"] == "http.response.body" and not message.get("more_body"):
            finished.set()

    stack = CorrelationMiddleware(RequestLoggingMiddleware(app))
    request = asyncio.create_task(stack(http_scope("/api/v1/probe"), _receive, send))
    await asyncio.wait_for(finished.wait(), timeout=5)
    assert usage.rows == []
    usage.gate.set()
    await asyncio.wait_for(request, timeout=5)
    assert len(usage.rows) == 1


async def test_the_values_are_those_of_the_start_of_the_response(usage: Usage, monkeypatch) -> None:
    clock = {"now": datetime(2026, 1, 31, 23, 59, 59), "time": 100.0}
    monkeypatch.setattr(request_logger, "utcnow", lambda: clock["now"])
    monkeypatch.setattr(request_logger, "time", SimpleNamespace(time=lambda: clock["time"]))

    async def app(scope: Scope, receive: Receive, send: Send) -> None:
        state = scope["state"]
        state.update(user_id="u-1", workspace_id="ws-1")
        clock["time"] += 0.25

        async def chunks() -> AsyncIterator[bytes]:
            # A long stream that ends on the next day.
            yield b"a"
            clock["time"] += 60
            clock["now"] += timedelta(seconds=60)
            state.update(user_id=None, workspace_id="ws-2")
            # As the MCP route does on a copy, and routing on the scope itself.
            scope["path"] = "/changed"
            yield b"b"

        await StreamingResponse(chunks(), status_code=206)(scope, receive, send)

    sent = await _run(app)

    assert b"".join(m.get("body", b"") for m in sent) == b"ab"
    assert usage.rows == [
        {
            "user_id": "u-1",
            "workspace_id": "ws-1",
            "endpoint": "/api/v1/probe",
            "method": "GET",
            "status_code": 206,
            "response_time_ms": 250,
            "created_at": datetime(2026, 1, 31, 23, 59, 59),
        }
    ]


async def test_a_request_cancelled_while_streaming_keeps_its_row(usage: Usage) -> None:
    streaming = asyncio.Event()

    async def app(scope: Scope, _receive: Receive, send: Send) -> None:
        scope["state"]["user_id"] = "u-1"
        await send(START)
        streaming.set()
        await asyncio.Event().wait()

    request = asyncio.create_task(_run(app))
    await asyncio.wait_for(streaming.wait(), timeout=5)
    request.cancel()
    with pytest.raises(asyncio.CancelledError):
        await request
    await request_logger.stop_usage_writes(timeout=5)
    assert [row["user_id"] for row in usage.rows] == ["u-1"]


async def test_a_request_cancelled_while_the_row_is_written_keeps_its_row(usage: Usage) -> None:
    usage.gate = asyncio.Event()

    async def app(scope: Scope, _receive: Receive, send: Send) -> None:
        scope["state"]["user_id"] = "u-1"
        await send(START)
        await send(END)

    request = asyncio.create_task(_run(app))
    while not usage.events:
        await asyncio.sleep(0)
    request.cancel()
    with pytest.raises(asyncio.CancelledError):
        await request
    assert usage.rows == []
    usage.gate.set()
    await request_logger.stop_usage_writes(timeout=5)
    assert len(usage.rows) == 1


async def test_a_failure_after_the_response_started_is_raised_and_logged_as_usage(
    usage: Usage,
) -> None:
    async def app(scope: Scope, _receive: Receive, send: Send) -> None:
        scope["state"]["user_id"] = "u-1"
        await send(START)
        await send(END)
        raise RuntimeError("background task failed")

    with pytest.raises(RuntimeError, match="background task failed"):
        await _run(app)
    assert len(usage.rows) == 1


async def test_a_failure_without_a_response_writes_no_row(usage: Usage) -> None:
    async def app(scope: Scope, _receive: Receive, _send: Send) -> None:
        scope["state"]["user_id"] = "u-1"
        raise RuntimeError("route failed")

    with pytest.raises(RuntimeError, match="route failed"):
        await _run(app)
    assert usage.events == []


async def test_a_failure_to_write_the_row_does_not_change_the_response(monkeypatch) -> None:
    async def no_sessions() -> AsyncIterator[object]:
        raise ConnectionError("no database")
        yield

    monkeypatch.setattr(request_logger, "get_db", no_sessions)

    async def app(scope: Scope, _receive: Receive, send: Send) -> None:
        scope["state"]["user_id"] = "u-1"
        await send(START)
        await send(END)

    with capture_logs() as logs:
        assert await _run(app) == [START, END]
    assert [(e["event"], e["user_id"]) for e in logs if e["log_level"] == "error"] == [
        ("request_logging_middleware_failed", "u-1")
    ]


@pytest.mark.parametrize(
    ("path", "user_id"),
    [
        ("/health", "u-1"),
        ("/", "u-1"),
        ("/docs", "u-1"),
        ("/openapi.json", "u-1"),
        ("/static/app.js", "u-1"),
        ("/api/v1/probe", None),
    ],
)
async def test_what_is_not_logged(usage: Usage, path: str, user_id: str | None) -> None:
    async def app(scope: Scope, _receive: Receive, send: Send) -> None:
        scope.setdefault("state", {})["user_id"] = user_id
        await send(START)
        await send(END)

    assert await _run(app, path) == [START, END]
    assert usage.events == []


@pytest.mark.parametrize("kind", ["lifespan", "websocket"])
async def test_other_scopes_pass_through(usage: Usage, kind: str) -> None:
    seen: list[Any] = []

    async def app(scope: Scope, receive: Receive, send: Send) -> None:
        seen.append((scope, receive, send))

    async def send(_message: Any) -> None:
        return None

    scope = {"type": kind}
    await RequestLoggingMiddleware(app)(scope, _receive, send)
    assert seen == [(scope, _receive, send)]
    assert scope == {"type": kind}


async def test_shutdown_gives_up_on_a_row_that_does_not_finish(usage: Usage) -> None:
    usage.gate = asyncio.Event()

    async def app(scope: Scope, _receive: Receive, send: Send) -> None:
        scope["state"]["user_id"] = "u-1"
        await send(START)
        await send(END)

    request = asyncio.create_task(_run(app))
    while not usage.events:
        await asyncio.sleep(0)
    with capture_logs() as logs:
        await request_logger.stop_usage_writes(timeout=0.05)
    assert [(e["event"], e["cancelled"]) for e in logs] == [("usage_rows_cancelled_on_shutdown", 1)]
    with pytest.raises(asyncio.CancelledError):
        await request
    assert usage.rows == []
    assert not request_logger._pending


def test_the_api_waits_for_the_rows_before_the_database_closes() -> None:
    source = (Path(__file__).parents[2] / "src" / "api" / "main.py").read_text()
    waited = source.index("await stop_usage_writes(")
    assert waited < source.index("await close_db()")
