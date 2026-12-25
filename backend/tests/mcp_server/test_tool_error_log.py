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
            logs,
            tool="recall",
            error="context_id_required",
            argument="context_id",  # #3246
            profile="core",
            log_level="info",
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
# #3246: the name of the argument that failed validation, never its value
# ----------------------------------------------------------------------------


class TestTheFailingArgument:
    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        ("tool", "arguments", "argument"),
        [
            ("changes_since", {"since": _SECRET_QUERY}, "since"),
            ("changes_since", {"since": "7d", "until": _SECRET_QUERY}, "until"),
            ("changes_since", {}, "since"),
            ("list", {"filters": {"created_after": _SECRET_QUERY}}, "filters.created_after"),
            ("list", {"filters": {"event_before": _SECRET_QUERY}}, "filters.event_before"),
            ("bootstrap", {"since": _SECRET_QUERY}, "since"),
            ("changes_since", {"since": "0001-01-01T00:00:00+01:00"}, "since"),
            ("bootstrap", {"since": "7d", "include_turns": _SECRET_QUERY}, "include_turns"),
            ("changes_since", {"since": "7d", "limit": _SECRET_QUERY}, "limit"),
            ("list", {"cursor": _SECRET_QUERY}, "cursor"),
        ],
    )
    async def test_a_date_argument_is_named(self, tool, arguments, argument) -> None:
        with _view(b""), structlog.testing.capture_logs() as logs:
            result = await _legacy_call(tool, {"context_id": str(uuid4()), **arguments})

        assert result["isError"] is True
        code = json.loads(result["content"][0]["text"])["error"]
        _assert_one_line(
            logs, tool=tool, error=code, argument=argument, profile="core", log_level="info"
        )

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        ("arguments", "argument"),
        [
            ({"since": _SECRET_QUERY}, "since"),
            ({"since": "2026-10-01T00:00:00Z", "until": _SECRET_QUERY}, "until"),
        ],
    )
    async def test_a_rollback_session_date_is_named(self, arguments, argument) -> None:
        with _view(b"profile=full"), structlog.testing.capture_logs() as logs:
            result = await _legacy_call(
                "rollback_session", {"context_id": str(uuid4()), **arguments}
            )

        assert result["isError"] is True
        _assert_one_line(
            logs,
            tool="rollback_session",
            error="validation_error",
            argument=argument,
            profile="full",
            log_level="info",
        )

    @pytest.mark.asyncio
    async def test_a_missing_context_id_is_named(self) -> None:
        with _view(b""), structlog.testing.capture_logs() as logs:
            await _legacy_call("changes_since", {"since": "7d"})

        _assert_one_line(
            logs,
            tool="changes_since",
            error="context_id_required",
            argument="context_id",
            profile="core",
            log_level="info",
        )

    @pytest.mark.asyncio
    async def test_an_error_of_two_arguments_names_none(self) -> None:
        with _view(b""), structlog.testing.capture_logs() as logs:
            await _legacy_call(
                "changes_since", {"context_id": str(uuid4()), "since": "1d", "until": "7d"}
            )

        _assert_one_line(
            logs, tool="changes_since", error="validation_error", profile="core", log_level="info"
        )

    @pytest.mark.parametrize(
        "argument",
        [_SECRET_QUERY, "Since", "since value", "a.b.c", "x" * 65, 7, None, ["since"]],
    )
    def test_a_value_that_is_not_an_argument_name_is_left_out(self, argument) -> None:
        envelope = _error_response("validation_error", "x", argument=argument)
        with structlog.testing.capture_logs() as logs:
            log_tool_error("list", envelope, profile=None)

        _assert_one_line(logs, tool="list", error="validation_error", log_level="info")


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
            logs,
            tool="remember",
            error="context_id_required",
            argument="context_id",  # #3246
            profile="write",
            log_level="info",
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
            (b"profile=muse", "muse"),
            (b"profile=write&add_tools=recall", "write"),
            (b"tools=recall,remember", "tools"),
            (b"tools=recall&profile=full", "tools"),
            # A value the client made up is never logged.
            (b"profile=hunter2", None),
        ],
    )
    def test_labels(self, query, label) -> None:
        assert tool_profile_label(query) == label


# ----------------------------------------------------------------------------
# PR #3173 review: REST-family codes and aggregate envelopes
# ----------------------------------------------------------------------------


def _seat_cap_refusal() -> list[TextContent]:
    """The envelope ``setup_connector`` sends for the seat cap (``CONNECTOR-001``)."""
    from services.connector_provisioning import ConnectorProvisioningService
    from utils.exceptions import MemoryCloudException

    with pytest.raises(MemoryCloudException) as caught:
        ConnectorProvisioningService._raise_seat_cap(2, 2, "free")
    exc = caught.value
    return _error_response(exc.error_code, exc.message, **exc.details)


def _remember_batch_failed(*failures: BaseException | dict) -> list[TextContent]:
    """``remember_batch``'s ``batch_failed`` envelope: an exception is an item
    whose write raised it, a dict an item refused before the write."""
    from mcp_server.tools.batch import _envelope, _finish, item_error

    results = [
        _finish(i, failure if isinstance(failure, dict) else item_error(failure))
        for i, failure in enumerate(failures)
    ]
    return _envelope(results, {})


def _forget_batch_failed(*rows: dict) -> list[TextContent]:
    """``forget(memory_ids=[...])``'s ``batch_failed`` envelope with these rows."""
    return _error_response(
        "batch_failed",
        "No id was deleted; see results.",
        results=list(rows),
        count=len(rows),
        succeeded=0,
        skipped=0,
        failed=len(rows),
    )


def _forget_server_failure_row() -> dict:
    from mcp_server.tools._errors import describe_tool_exception
    from mcp_server.tools.memory import _forget_error_row

    failure = describe_tool_exception("forget", RuntimeError(f"db down {_SECRET_QUERY}"))
    return _forget_error_row(uuid4(), failure)


def _forget_not_found_row() -> dict:
    return {
        "memory_id": str(uuid4()),
        "status": "error",
        "error": "memory_not_found",
        "message": f"Memory not found {_SECRET_QUERY}",
    }


class TestRestFamilyCodes:
    @pytest.mark.asyncio
    async def test_seat_cap_refusal_keeps_its_code_at_info(self) -> None:
        async def setup_connector(args, user_id, workspace_id):
            return _seat_cap_refusal()

        with (
            _handler("setup_connector", setup_connector),
            _view(b"profile=full"),
            structlog.testing.capture_logs() as logs,
        ):
            result = await _legacy_call(
                "setup_connector", {"connector_type": "slack", "resource_id": "team-a"}
            )

        assert result["isError"] is True
        assert json.loads(result["content"][0]["text"])["error"] == "CONNECTOR-001"
        _assert_one_line(
            logs, tool="setup_connector", error="CONNECTOR-001", profile="full", log_level="info"
        )

    @pytest.mark.parametrize(
        "code",
        ["CONNECTOR-001", "REQ-101", "WS-OWNER-DUAL-001", "SYNC-LOCKED", "AUTH-204", "VAL-001"],
    )
    def test_rest_family_caller_codes_are_logged_at_info(self, code: str) -> None:
        with structlog.testing.capture_logs() as logs:
            log_tool_error("setup_connector", _error_response(code, "x"), profile=None)

        _assert_one_line(logs, tool="setup_connector", error=code, log_level="info")

    @pytest.mark.parametrize(
        "code",
        [
            "CONNECTOR-002",
            "CONNECTOR-003",
            "DB-001",
            "DB-002",
            "EXT-001",
            "EXT-205",
            "INT-001",
            "CFG-001",
            "HTTP-503",
            "SYSADMIN-001",
            "WORKER-APP-004",
            "ERASURE-007",
            "DEPLOY-001",
            "SYNC_SETUP_UNAVAILABLE",
            "MemoryCloudException",
        ],
    )
    def test_rest_family_server_codes_are_warnings(self, code: str) -> None:
        with structlog.testing.capture_logs() as logs:
            log_tool_error("setup_connector", _error_response(code, "x"), profile=None)

        _assert_one_line(logs, tool="setup_connector", error=code, log_level="warning")

    @pytest.mark.parametrize(
        "code",
        ["Bad Code!", "CONNECTOR 001", "a1b2c3d4-e5f6-7890-abcd-ef1234567890", "X" * 65],
    )
    def test_text_that_is_not_a_code_is_still_unknown(self, code: str) -> None:
        with structlog.testing.capture_logs() as logs:
            log_tool_error("recall", _error_response(code, "x"), profile=None)

        _assert_one_line(logs, tool="recall", error="unknown", log_level="warning")


class TestAggregateEnvelopes:
    @pytest.mark.asyncio
    async def test_remember_batch_with_a_failed_write_is_a_warning(self) -> None:
        async def remember_batch(args, user_id, workspace_id):
            return _remember_batch_failed(
                RuntimeError(f"vector store down {_SECRET_QUERY}"), ValueError("bad")
            )

        with (
            _handler("remember_batch", remember_batch),
            _view(b"profile=full"),
            structlog.testing.capture_logs() as logs,
        ):
            result = await _legacy_call(
                "remember_batch", {"context_id": str(uuid4()), "items": [{"summary": "s"}]}
            )

        assert result["isError"] is True
        assert json.loads(result["content"][0]["text"])["error"] == "batch_failed"
        _assert_one_line(
            logs, tool="remember_batch", error="batch_failed", profile="full", log_level="warning"
        )

    @pytest.mark.asyncio
    async def test_remember_batch_of_caller_errors_only_stays_info(self) -> None:
        from utils.exceptions import NotFoundException

        async def remember_batch(args, user_id, workspace_id):
            return _remember_batch_failed(
                NotFoundException("Memory", _SECRET_QUERY),
                {"error": "validation_error", "message": "item must be an object"},
                {"error": "missing_fields", "message": "Missing: summary"},
            )

        with (
            _handler("remember_batch", remember_batch),
            _view(b"profile=full"),
            structlog.testing.capture_logs() as logs,
        ):
            await _legacy_call(
                "remember_batch", {"context_id": str(uuid4()), "items": [{"summary": "s"}]}
            )

        _assert_one_line(
            logs, tool="remember_batch", error="batch_failed", profile="full", log_level="info"
        )

    @pytest.mark.asyncio
    async def test_forget_batch_with_a_server_failure_row_is_a_warning(self) -> None:
        async def forget(args, user_id, workspace_id):
            return _forget_batch_failed(_forget_not_found_row(), _forget_server_failure_row())

        with (
            _handler("forget", forget),
            _view(b"profile=full"),
            structlog.testing.capture_logs() as logs,
        ):
            result = await _legacy_call(
                "forget", {"context_id": str(uuid4()), "memory_ids": [str(uuid4())]}
            )

        assert result["isError"] is True
        _assert_one_line(
            logs, tool="forget", error="batch_failed", profile="full", log_level="warning"
        )
        assert _SECRET_QUERY not in json.dumps(_error_lines(logs))

    def test_forget_batch_of_not_found_rows_stays_info(self) -> None:
        with structlog.testing.capture_logs() as logs:
            log_tool_error(
                "forget",
                _forget_batch_failed(_forget_not_found_row(), _forget_not_found_row()),
                profile=None,
            )

        _assert_one_line(logs, tool="forget", error="batch_failed", log_level="info")

    def test_forget_batch_with_not_attempted_rows_is_a_warning(self) -> None:
        from mcp_server.tools.memory import _FORGET_NOT_ATTEMPTED_GATE, _forget_not_attempted

        with structlog.testing.capture_logs() as logs:
            log_tool_error(
                "forget",
                _forget_batch_failed(_forget_not_attempted(uuid4(), _FORGET_NOT_ATTEMPTED_GATE)),
                profile=None,
            )

        _assert_one_line(logs, tool="forget", error="batch_failed", log_level="warning")

    @pytest.mark.asyncio
    async def test_partial_rollback_after_a_failed_undo_is_a_warning(self) -> None:
        async def rollback_sleep_run(args, user_id, workspace_id):
            return _error_response(
                "partial_rollback",
                "Rollback completed with 1 error(s).",
                retryable=False,
                report_id=str(uuid4()),
                rollback_summary={"errors": ["Action 1 (merge) failed: internal_error"]},
                correlation_id="0123456789abcdef",
            )

        with (
            _handler("rollback_sleep_run", rollback_sleep_run),
            _view(b"profile=full"),
            structlog.testing.capture_logs() as logs,
        ):
            result = await _legacy_call("rollback_sleep_run", {"report_id": str(uuid4())})

        assert result["isError"] is True
        _assert_one_line(
            logs,
            tool="rollback_sleep_run",
            error="partial_rollback",
            profile="full",
            log_level="warning",
        )

    def test_partial_rollback_without_a_failure_stays_info(self) -> None:
        """An unreversible merge (a later writer changed the edge) is no server failure."""
        result = _error_response(
            "partial_rollback",
            "Rollback completed with 1 error(s).",
            retryable=False,
            rollback_summary={"merges_unreversible": 1, "errors": ["shadow merge not reversed"]},
        )
        with structlog.testing.capture_logs() as logs:
            log_tool_error("rollback_sleep_run", result, profile=None)

        _assert_one_line(
            logs, tool="rollback_sleep_run", error="partial_rollback", log_level="info"
        )

    def test_an_item_with_a_server_cause_is_a_warning(self) -> None:
        result = _forget_batch_failed(
            {"memory_id": "m", "status": "error", "error": "forget_error", "cause": "timeout"}
        )
        with structlog.testing.capture_logs() as logs:
            log_tool_error("forget", result, profile=None)

        _assert_one_line(logs, tool="forget", error="batch_failed", log_level="warning")


class TestTheLogCallNeverRaises:
    @pytest.mark.parametrize(
        "fields",
        [
            {"cause": {"not": "hashable"}},
            {"cause": ["internal_error"]},
            {"results": [{"error": ["x"], "cause": {"a": 1}}, "not a row", None]},
            {"results": "not a list"},
            {"items": [{"correlation_id": None, "error": 3}]},
        ],
    )
    def test_odd_shapes_still_write_one_line(self, fields: dict) -> None:
        with structlog.testing.capture_logs() as logs:
            log_tool_error(
                "recall", _error_response("invalid_argument", "x", **fields), profile=None
            )

        (line,) = _error_lines(logs)
        assert line["tool"] == "recall"
        assert line["error"] == "invalid_argument"

    def test_a_failing_logger_does_not_reach_the_reply(self) -> None:
        with patch("mcp_server.tools._errors.logger") as broken:
            broken.info.side_effect = RuntimeError("log sink down")
            broken.warning.side_effect = RuntimeError("log sink down")
            log_tool_error("recall", _error_response("invalid_argument", "x"), profile=None)

    def test_a_result_whose_flag_cannot_be_read_does_not_raise(self) -> None:
        class Odd(list):
            @property
            def is_error(self) -> bool:
                raise RuntimeError("boom")

        log_tool_error("recall", Odd(), profile=None)
