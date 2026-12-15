"""MCP faces of the one-deny-row-per-request claim (#3165).

- Each ``tools/call`` is its own operation: ``execute_tool_call`` frees the
  claim, so a refusal in one element of a 2025-03-26 JSON-RPC batch never
  hides the refusals of the elements after it.
- The claim survives ``execute_with_timeout``: the handler's service calls
  run in child tasks (``asyncio.wait_for``), and a claim taken in one is seen
  by the next, so a handler that makes several refused service calls writes
  one row.
- The MCP write pre-gate (``_resolve_context``) writes the deny row of a
  refused ``remember`` / ``update_memory`` / ``forget``: a context the caller
  cannot reach, another workspace than the key's, and the viewer refusal.

The recorder is mocked; ``test_mae_people_denies_db.py`` writes real rows.
"""

from __future__ import annotations

import json
import uuid
from contextlib import ExitStack
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import pytest

import mcp_server.tools as tools_mod
import mcp_server.transport as transport
from auth.history_principal import set_history_principal
from config.settings import get_settings
from mcp_server.session import MCPSessionManager
from mcp_server.tools._helpers import (
    _ContextNotFoundError,
    _resolve_context,
    _WriteRoleRefusedError,
    execute_with_timeout,
    set_mcp_key_workspace_scope,
)
from mcp_server.transport import mcp_asgi_app
from services.memory_access_event_writer import emit_request_deny, reset_request_deny_claim
from utils.exceptions import AuthorizationError, NotFoundException

WRITER = "services.memory_access_event_writer"


@pytest.fixture(autouse=True)
def _person_at_denies():
    set_history_principal("session", session_ref="s" * 32)
    set_mcp_key_workspace_scope(None)
    yield
    set_history_principal()
    set_mcp_key_workspace_scope(None)


def _recorder(stack: ExitStack) -> AsyncMock:
    recorder = AsyncMock()
    stack.enter_context(patch(f"{WRITER}.people_level", return_value="denies"))
    stack.enter_context(patch("auth.agent_scope.get_agent_scope", return_value=None))
    stack.enter_context(patch("api.correlation.get_correlation", return_value=None))
    stack.enter_context(patch(f"{WRITER}.record_memory_access_event", new=recorder))
    return recorder


def _requested(recorder: AsyncMock) -> list[str]:
    return [
        c.kwargs["event_metadata"].get("requested_memory_id")
        or c.kwargs["event_metadata"]["requested_context_id"]
        for c in recorder.await_args_list
    ]


# ---------------------------------------------------------------------------
# The claim across child tasks
# ---------------------------------------------------------------------------


class TestClaimAcrossTimeouts:
    @pytest.mark.asyncio
    async def test_refused_service_calls_under_timeouts_write_one_row(self):
        """``forget`` with several stale ``memory_ids``: one row, not one per id."""
        reset_request_deny_claim()
        ids = [uuid.uuid4() for _ in range(5)]
        with ExitStack() as stack:
            recorder = _recorder(stack)
            for mid in ids:
                await execute_with_timeout(
                    emit_request_deny("forget", "p", access="write", memory_id=mid),
                    timeout=5,
                )
        assert _requested(recorder) == [str(ids[0])]

    @pytest.mark.asyncio
    async def test_a_claim_in_the_handler_task_holds_in_child_tasks(self):
        reset_request_deny_claim()
        with ExitStack() as stack:
            recorder = _recorder(stack)
            await emit_request_deny("recall", "p", access="read", context_id=uuid.uuid4())
            await execute_with_timeout(
                emit_request_deny("reference", "p", access="read", memory_id=uuid.uuid4()),
                timeout=5,
            )
        assert recorder.await_count == 1


# ---------------------------------------------------------------------------
# One claim per tools/call
# ---------------------------------------------------------------------------


class TestClaimPerToolCall:
    @pytest.mark.asyncio
    async def test_each_tool_call_has_its_own_claim(self):
        """Two refused tool calls in one task (a batch) write two rows."""
        targets = [uuid.uuid4(), uuid.uuid4()]

        async def refused(tool_name, arguments, user_id, workspace_id=None):
            await emit_request_deny(
                tool_name, user_id, access="read", memory_id=arguments["memory_id"]
            )
            return [SimpleNamespace(type="text", text='{"status":"error"}')]

        reset_request_deny_claim()
        with ExitStack() as stack:
            recorder = _recorder(stack)
            stack.enter_context(patch.object(tools_mod, "_execute_tool_call", new=refused))
            for mid in targets:
                await tools_mod.execute_tool_call("reference", {"memory_id": str(mid)}, "p")
        assert _requested(recorder) == [str(m) for m in targets]


def _rpc(method: str, request_id: int | str | None = 1, **params) -> dict:
    body: dict = {"jsonrpc": "2.0", "method": method}
    if request_id is not None:
        body["id"] = request_id
    if params:
        body["params"] = params
    return body


@pytest.mark.asyncio
async def test_a_legacy_batch_writes_one_row_per_refused_element(monkeypatch):
    """A refusal at a handler pre-gate in element 1 (in the transport's task)
    does not swallow the refusals of elements 2 and 3 (in child tasks)."""
    settings = get_settings()
    monkeypatch.setattr(settings, "mcp_allowed_origins", "")
    manager = MCPSessionManager()

    async def fake_auth(**_kwargs):
        reset_request_deny_claim()  # what authenticate_mcp_request does per POST
        return "user-1", None, None

    async def no_workspace(_user_id):
        return None

    async def refused(tool_name, arguments, user_id, workspace_id=None):
        if "context_id" in arguments:  # a pre-gate deny, in the caller's task
            await emit_request_deny(
                tool_name, user_id, access="read", context_id=arguments["context_id"]
            )
        else:  # a service deny, under the handler's timeout
            await execute_with_timeout(
                emit_request_deny(
                    tool_name, user_id, access="read", memory_id=arguments["memory_id"]
                ),
                timeout=5,
            )
        return [SimpleNamespace(type="text", text='{"status":"error"}')]

    monkeypatch.setattr(transport, "authenticate_mcp_request", fake_auth)
    monkeypatch.setattr(transport, "_get_user_workspace_id", no_workspace)
    monkeypatch.setattr(transport, "get_session_manager", lambda: manager)
    monkeypatch.setattr(tools_mod, "_execute_tool_call", refused)

    async def call(body, headers=None):
        raw = json.dumps(body).encode()

        async def receive():
            return {"type": "http.request", "body": raw, "more_body": False}

        sent: list[dict] = []

        async def send(message):
            sent.append(message)

        scope = {
            "type": "http",
            "method": "POST",
            "path": "/mcp/",
            "query_string": b"",
            "headers": list((headers or {}).items()),
        }
        await mcp_asgi_app(scope, receive, send)
        return sent

    opened = await call(_rpc("initialize", protocolVersion="2025-03-26"))
    session = {b"mcp-session-id": dict(opened[0]["headers"])[b"mcp-session-id"]}
    ctx, m1, m2 = str(uuid.uuid4()), str(uuid.uuid4()), str(uuid.uuid4())
    with ExitStack() as stack:
        recorder = _recorder(stack)
        sent = await call(
            [
                _rpc("tools/call", 1, name="recall", arguments={"context_id": ctx}),
                _rpc("tools/call", 2, name="reference", arguments={"memory_id": m1}),
                _rpc("tools/call", 3, name="reference", arguments={"memory_id": m2}),
            ],
            headers=session,
        )
    assert sent[0]["status"] == 200
    assert len(json.loads(sent[1]["body"])) == 3
    assert _requested(recorder) == [ctx, m1, m2]


# ---------------------------------------------------------------------------
# The MCP write pre-gate
# ---------------------------------------------------------------------------


def _context(workspace_id: uuid.UUID) -> SimpleNamespace:
    return SimpleNamespace(id=uuid.uuid4(), workspace_id=workspace_id)


class TestWritePreGateDenies:
    @pytest.mark.asyncio
    @pytest.mark.parametrize("operation", ["remember", "update", "forget"])
    @pytest.mark.parametrize("error", [NotFoundException("Context"), AuthorizationError("no")])
    async def test_unreachable_context_writes_one_row(self, operation, error):
        cid = uuid.uuid4()
        reset_request_deny_claim()
        with ExitStack() as stack:
            recorder = _recorder(stack)
            stack.enter_context(
                patch(
                    "services.context_service.ContextService.get_context",
                    new=AsyncMock(side_effect=error),
                )
            )
            with pytest.raises(_ContextNotFoundError):
                await _resolve_context(
                    AsyncMock(), "p", cid, operation=operation, write_role="create memories"
                )
        assert recorder.await_count == 1
        kw = recorder.await_args.kwargs
        assert kw["operation"] == operation
        assert kw["outcome"] == "denied"
        assert kw["event_metadata"] == {"requested_context_id": str(cid), "access": "write"}

    @pytest.mark.asyncio
    async def test_other_workspace_than_the_key_writes_one_row(self):
        cid = uuid.uuid4()
        set_history_principal("api_key", credential_id="akey_x", key_prefix="kagura_x")
        set_mcp_key_workspace_scope(uuid.uuid4())
        reset_request_deny_claim()
        with ExitStack() as stack:
            recorder = _recorder(stack)
            stack.enter_context(
                patch(
                    "services.context_service.ContextService.get_context",
                    new=AsyncMock(return_value=_context(uuid.uuid4())),
                )
            )
            with pytest.raises(_ContextNotFoundError):
                await _resolve_context(AsyncMock(), "p", cid, operation="remember")
        assert recorder.await_args.kwargs["event_metadata"] == {
            "requested_context_id": str(cid),
            "access": "write",
        }

    @pytest.mark.asyncio
    async def test_viewer_write_refusal_writes_one_row(self):
        cid = uuid.uuid4()
        reset_request_deny_claim()
        with ExitStack() as stack:
            recorder = _recorder(stack)
            stack.enter_context(
                patch(
                    "services.context_service.ContextService.get_context",
                    new=AsyncMock(return_value=_context(uuid.uuid4())),
                )
            )
            stack.enter_context(
                patch(
                    "mcp_server.tools._helpers._check_viewer_permission",
                    new=AsyncMock(return_value=[SimpleNamespace(type="text", text="{}")]),
                )
            )
            with pytest.raises(_WriteRoleRefusedError):
                await _resolve_context(
                    AsyncMock(), "p", cid, operation="update", write_role="update memories"
                )
        kw = recorder.await_args.kwargs
        assert kw["operation"] == "update"
        assert kw["event_metadata"] == {"requested_context_id": str(cid), "access": "write"}

    @pytest.mark.asyncio
    async def test_without_an_operation_nothing_is_written(self):
        """Edges, session rollback and sleep pass no MAE operation."""
        reset_request_deny_claim()
        with ExitStack() as stack:
            recorder = _recorder(stack)
            stack.enter_context(
                patch(
                    "services.context_service.ContextService.get_context",
                    new=AsyncMock(side_effect=NotFoundException("Context")),
                )
            )
            with pytest.raises(_ContextNotFoundError):
                await _resolve_context(AsyncMock(), "p", uuid.uuid4(), write_role="create edges")
        recorder.assert_not_awaited()
