"""One ``mcp_tool_error`` log line per error result (#3172).

Every ``tools/call`` result that leaves the server with ``isError: true``
writes exactly one structured line, at ``_tool_call_result`` (the one function
both authenticated eras and the public endpoint send results through). The
line carries the tool name, the envelope's error code and the URL's tool
profile; never arguments, messages, ids or other user data. Caller errors log
at info, server failures at warning.

The authenticated eras are driven through their handlers with a recording
``send``; the public endpoint is covered in ``public/test_public_transport.py``.
"""

from __future__ import annotations

import json
from collections.abc import Iterator
from contextlib import contextmanager
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock, MagicMock, patch
from uuid import uuid4

import pytest
import structlog
from mcp.types import TextContent

from mcp_server.tools import _build_registry
from mcp_server.tools import _capacity_gate as gate
from mcp_server.tools._errors import is_server_failure_code, log_tool_error
from mcp_server.tools._helpers import (
    _ContextNotFoundError,
    _dumps,
    _error_response,
    _mcp_tool_view_query,
)
from mcp_server.tools._profiles import tool_profile_label
from mcp_server.transport import _tool_call_result, handle_streamable_http_post
from mcp_server.transport_stateless import handle_stateless_post

# What must never reach the line: an argument value, an id, message text.
_SECRET_QUERY = "my-private-query-hunter2"


class _Recorder:
    def __init__(self) -> None:
        self.messages: list[dict] = []

    async def __call__(self, message: dict) -> None:
        self.messages.append(message)

    @property
    def body(self) -> dict:
        raw = b"".join(m.get("body", b"") for m in self.messages[1:])
        return json.loads(raw)


def _receive_for(payload: dict):
    body = json.dumps(payload).encode()
    sent = False

    async def receive():
        nonlocal sent
        if not sent:
            sent = True
            return {"type": "http.request", "body": body, "more_body": False}
        return {"type": "http.disconnect"}

    return receive


async def _legacy_call(name: str, arguments: dict | None = None, workspace_id=None) -> dict:
    """``tools/call`` on the session (pre-2026-07-28) era; returns the JSON-RPC result."""
    params: dict[str, Any] = {"name": name}
    if arguments is not None:
        params["arguments"] = arguments
    send = _Recorder()
    await handle_streamable_http_post(
        {"type": "http", "method": "POST", "path": "/mcp", "query_string": b""},
        _receive_for({"jsonrpc": "2.0", "id": 1, "method": "tools/call", "params": params}),
        send,
        SimpleNamespace(session_id="sess-1", user_id="user-1", workspace_id=workspace_id),
        {},
    )
    return send.body["result"]


async def _stateless_call(name: str, arguments: dict | None = None) -> dict:
    """``tools/call`` on the 2026-07-28 era; returns the JSON-RPC result."""
    meta = {
        "io.modelcontextprotocol/protocolVersion": "2026-07-28",
        "io.modelcontextprotocol/clientInfo": {"name": "ExampleClient", "version": "1.0.0"},
        "io.modelcontextprotocol/clientCapabilities": {},
    }
    params: dict[str, Any] = {"name": name, "_meta": meta}
    if arguments is not None:
        params["arguments"] = arguments
    body = {"jsonrpc": "2.0", "id": 1, "method": "tools/call", "params": params}
    headers = {
        b"mcp-protocol-version": b"2026-07-28",
        b"mcp-method": b"tools/call",
        b"mcp-name": name.encode(),
    }
    send = _Recorder()
    await handle_stateless_post(
        send, body, headers, user_id="user-1", workspace_id=None, query_string=b""
    )
    return send.body["result"]


@contextmanager
def _view(query: bytes | None) -> Iterator[None]:
    """The URL query the auth seam stores for the request (``set_mcp_tool_view_query``)."""
    token = _mcp_tool_view_query.set(query)
    try:
        yield
    finally:
        _mcp_tool_view_query.reset(token)


@contextmanager
def _handler(name: str, handler) -> Iterator[None]:
    with patch("mcp_server.tools._TOOL_REGISTRY", {**_build_registry(), name: handler}):
        yield


def _error_lines(logs: list[dict]) -> list[dict]:
    return [entry for entry in logs if entry["event"] == "mcp_tool_error"]


def _assert_one_line(logs: list[dict], **expected: Any) -> None:
    """Exactly one line, and exactly these fields: nothing else can hold user data."""
    (line,) = _error_lines(logs)
    assert line == {"event": "mcp_tool_error", **expected}
    assert _SECRET_QUERY not in json.dumps(line)


@pytest.fixture(autouse=True)
def _fresh_candidate_cache():
    gate.invalidate_capacity_candidate_cache()
    yield
    gate.invalidate_capacity_candidate_cache()


# ----------------------------------------------------------------------------
# Every error path of the dispatcher, on the session era
# ----------------------------------------------------------------------------


class TestEachErrorPathLogsOnce:
    @pytest.mark.asyncio
    async def test_context_id_required(self) -> None:
        with _view(b""), structlog.testing.capture_logs() as logs:
            result = await _legacy_call("recall", {"query": _SECRET_QUERY})

        assert result["isError"] is True
        _assert_one_line(
            logs, tool="recall", error="context_id_required", profile="core", log_level="info"
        )

    @pytest.mark.asyncio
    async def test_invalid_context_id_format(self) -> None:
        with _view(b"profile=full"), structlog.testing.capture_logs() as logs:
            result = await _legacy_call(
                "recall", {"context_id": "not-a-uuid-hunter2", "query": _SECRET_QUERY}
            )

        assert result["isError"] is True
        _assert_one_line(
            logs,
            tool="recall",
            error="invalid_context_id_format",
            profile="full",
            log_level="info",
        )
        assert "not-a-uuid" not in json.dumps(_error_lines(logs))

    @pytest.mark.asyncio
    async def test_context_not_found(self) -> None:
        context_id = uuid4()

        async def missing(args, user_id, workspace_id):
            raise _ContextNotFoundError(context_id, f"Context {context_id} not found")

        with _handler("recall", missing), _view(b""), structlog.testing.capture_logs() as logs:
            result = await _legacy_call(
                "recall", {"context_id": str(context_id), "query": _SECRET_QUERY}
            )

        assert result["isError"] is True
        _assert_one_line(
            logs, tool="recall", error="context_not_found", profile="core", log_level="info"
        )
        assert str(context_id) not in json.dumps(_error_lines(logs))

    @pytest.mark.asyncio
    async def test_capacity_lock_refusal(self) -> None:
        from services.capacity_lock import CapacityLock

        ws = uuid4()
        db = MagicMock()
        db.scalars = AsyncMock(return_value=MagicMock(all=lambda: [SimpleNamespace(id=ws)]))

        async def sessions():
            yield db

        lock = CapacityLock(
            memory_count=1012,
            memory_limit=1000,
            over_memories=12,
            used_bytes=0,
            storage_limit_bytes=100 * 1024 * 1024,
            over_bytes=0,
            cleanup_url="https://app.example.test/workspace/settings/plan",
        )
        handler = AsyncMock()
        with (
            patch("db.base.get_db", lambda: sessions()),
            patch("services.capacity_lock.capacity_lock_state", AsyncMock(return_value=lock)),
            patch("mcp_server.tools._check_rate_limit", AsyncMock(return_value=(True, 0, 9))),
            _handler("recall", handler),
            _view(b""),
            structlog.testing.capture_logs() as logs,
        ):
            result = await _legacy_call("recall", {"query": _SECRET_QUERY}, workspace_id=ws)

        handler.assert_not_awaited()
        assert json.loads(result["content"][0]["text"])["error"] == "capacity_locked"
        _assert_one_line(
            logs, tool="recall", error="capacity_locked", profile="core", log_level="info"
        )
        # The refusal's own line stays.
        assert [e["event"] for e in logs].count("mcp_tool_refused") == 1
        assert str(ws) not in json.dumps(_error_lines(logs))

    @pytest.mark.asyncio
    async def test_a_handler_built_error_response(self) -> None:
        memory_id = uuid4()

        async def not_found(args, user_id, workspace_id):
            return _error_response(
                "memory_not_found", f"Memory {memory_id} not found", memory_id=str(memory_id)
            )

        with _handler("reference", not_found), _view(b""), structlog.testing.capture_logs() as logs:
            result = await _legacy_call(
                "reference", {"context_id": str(uuid4()), "memory_id": str(memory_id)}
            )

        assert result["isError"] is True
        _assert_one_line(
            logs, tool="reference", error="memory_not_found", profile="core", log_level="info"
        )
        assert str(memory_id) not in json.dumps(_error_lines(logs))

    @pytest.mark.asyncio
    async def test_a_raised_exception_mapped_by_describe_tool_exception(self) -> None:
        async def broken(args, user_id, workspace_id):
            raise RuntimeError(f"connection to postgresql://u:{_SECRET_QUERY}@db failed")

        with _handler("recall", broken), _view(b""), structlog.testing.capture_logs() as logs:
            result = await _legacy_call(
                "recall", {"context_id": str(uuid4()), "query": _SECRET_QUERY}
            )

        assert result["isError"] is True
        _assert_one_line(
            logs, tool="recall", error="internal_error", profile="core", log_level="warning"
        )
        # The failure's own line (with the exception, under a correlation id) stays.
        assert [e["event"] for e in logs].count("mcp_tool_failed") == 1

    @pytest.mark.asyncio
    async def test_a_raised_refusal_mapped_by_describe_tool_exception(self) -> None:
        async def refused(args, user_id, workspace_id):
            raise PermissionError("no access to context")

        with _handler("recall", refused), _view(b""), structlog.testing.capture_logs() as logs:
            await _legacy_call("recall", {"context_id": str(uuid4()), "query": _SECRET_QUERY})

        _assert_one_line(
            logs, tool="recall", error="permission_denied", profile="core", log_level="info"
        )
        assert [e["event"] for e in logs].count("mcp_tool_refused") == 1

    @pytest.mark.asyncio
    async def test_an_unknown_tool_name_is_not_logged_verbatim(self) -> None:
        with _view(b""), structlog.testing.capture_logs() as logs:
            result = await _legacy_call(f"tool_{_SECRET_QUERY}", {})

        assert result["isError"] is True
        _assert_one_line(
            logs, tool="unknown", error="unknown_tool", profile="core", log_level="info"
        )

    @pytest.mark.asyncio
    async def test_a_success_writes_no_line(self) -> None:
        async def ok(args, user_id, workspace_id):
            return [TextContent(type="text", text=_dumps({"status": "success"}))]

        with _handler("recall", ok), _view(b""), structlog.testing.capture_logs() as logs:
            result = await _legacy_call(
                "recall", {"context_id": str(uuid4()), "query": _SECRET_QUERY}
            )

        assert "isError" not in result
        assert _error_lines(logs) == []


# ----------------------------------------------------------------------------
# The 2026-07-28 era sends through the same function
# ----------------------------------------------------------------------------


class TestStatelessEra:
    @pytest.mark.asyncio
    async def test_context_id_required(self) -> None:
        with _view(b"profile=write"), structlog.testing.capture_logs() as logs:
            result = await _stateless_call("remember", {"content": _SECRET_QUERY})

        assert result["isError"] is True
        _assert_one_line(
            logs, tool="remember", error="context_id_required", profile="write", log_level="info"
        )

    @pytest.mark.asyncio
    async def test_a_success_writes_no_line(self) -> None:
        with _view(b""), structlog.testing.capture_logs() as logs:
            result = await _stateless_call("guide", {})

        assert "isError" not in result
        assert _error_lines(logs) == []


# ----------------------------------------------------------------------------
# The pieces
# ----------------------------------------------------------------------------


class TestTheLine:
    def test_tool_call_result_requires_the_tool_name(self) -> None:
        """A new caller cannot send a result without naming the tool."""
        with pytest.raises(TypeError):
            _tool_call_result(_error_response("invalid_argument", "x"))  # type: ignore[call-arg]

    def test_profile_is_left_out_when_no_request_named_one(self) -> None:
        with structlog.testing.capture_logs() as logs:
            log_tool_error("recall", _error_response("invalid_argument", "x"), profile=None)

        _assert_one_line(logs, tool="recall", error="invalid_argument", log_level="info")

    def test_an_explicit_profile_wins(self) -> None:
        with _view(b"profile=full"), structlog.testing.capture_logs() as logs:
            _tool_call_result(
                _error_response("invalid_argument", "x"), tool="recall", profile="public"
            )

        _assert_one_line(
            logs, tool="recall", error="invalid_argument", profile="public", log_level="info"
        )

    @pytest.mark.parametrize(
        "content",
        [
            [TextContent(type="text", text="not json")],
            [TextContent(type="text", text=_dumps({"status": "error"}))],
            [TextContent(type="text", text=_dumps({"status": "error", "error": "Bad Code!"}))],
            [],
        ],
    )
    def test_an_unreadable_code_is_unknown_and_a_warning(self, content) -> None:
        from mcp_server.tools._helpers import ToolErrorContent

        with structlog.testing.capture_logs() as logs:
            log_tool_error("recall", ToolErrorContent(content), profile=None)

        _assert_one_line(logs, tool="recall", error="unknown", log_level="warning")

    def test_a_success_result_writes_nothing(self) -> None:
        with structlog.testing.capture_logs() as logs:
            log_tool_error(
                "recall", [TextContent(type="text", text=_dumps({"error": "x"}))], profile=None
            )

        assert logs == []

    def test_a_handler_legacy_code_with_a_server_cause_is_a_warning(self) -> None:
        result = _error_response(
            "secret_put_error", "x", cause="timeout", correlation_id="abc", retryable=False
        )
        with structlog.testing.capture_logs() as logs:
            log_tool_error("secret_put", result, profile=None)

        _assert_one_line(logs, tool="secret_put", error="secret_put_error", log_level="warning")


class TestTheLevelRule:
    @pytest.mark.parametrize(
        "code",
        [
            "internal_error",
            "timeout",
            "service_unavailable",
            "server_error",
            "db_error",
            "temporarily_unavailable",
            "dedupe_unavailable",
            "usage_budget_unavailable",
            "unknown",
        ],
    )
    def test_server_failures(self, code: str) -> None:
        assert is_server_failure_code(code, cause=None)

    @pytest.mark.parametrize(
        "code",
        [
            "invalid_argument",
            "validation_error",
            "context_id_required",
            "invalid_context_id_format",
            "context_not_found",
            "context_not_available",
            "memory_not_found",
            "permission_denied",
            "capacity_locked",
            "rate_limit_exceeded",
            "quota_exceeded",
            "unknown_tool",
            "secret_put_error",
        ],
    )
    def test_caller_errors(self, code: str) -> None:
        assert not is_server_failure_code(code, cause=None)

    def test_a_server_cause_makes_any_code_a_server_failure(self) -> None:
        assert is_server_failure_code("recall_error", cause="internal_error")


class TestTheProfileLabel:
    @pytest.mark.parametrize(
        ("query", "label"),
        [
            (None, None),
            (b"", "core"),
            (b"context=abc", "core"),
            (b"profile=full", "full"),
            (b"profile=%20google%20", "google"),
            (b"profile=microsoft", "microsoft"),
            (b"profile=write&add_tools=recall", "write"),
            (b"tools=recall,remember", "tools"),
            (b"tools=recall&profile=full", "tools"),
            # A value the client made up is never logged.
            (b"profile=hunter2", None),
        ],
    )
    def test_labels(self, query, label) -> None:
        assert tool_profile_label(query) == label
