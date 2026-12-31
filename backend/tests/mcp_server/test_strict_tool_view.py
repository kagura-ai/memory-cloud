"""``?strict=1``: ``tools/call`` refuses a tool the URL's view does not list (#3363).

Without the switch a tool profile is a view and ``tools/call`` never reads it.
With it, a call naming a tool outside the view the same URL selects, or a name
no tool has, is refused first in the dispatcher, where the connector key rule
is (#2929): before argument validation, the rate limit, the default context,
the slot and capacity gates and the handler, so it charges no rate limit unit
and writes no usage row. The refusal is a tool result, and the session stays
usable. The connector key rule answers first and keeps its behaviour.
"""

# ruff: noqa: F811  (the imported fixtures are used by name)

from __future__ import annotations

import json
from contextlib import contextmanager
from types import SimpleNamespace
from unittest.mock import patch

import pytest

import mcp_server.transport as transport
from auth.connector_key_scope import CONNECTOR_KEY_MCP_TOOLS
from mcp_server.tools import _RATE_LIMIT_EXEMPT_TOOLS, _build_registry, execute_tool_call
from mcp_server.tools._call_gate import STRICT_VIEW_ERROR_CODE, strict_view_excludes
from mcp_server.tools._google_profile import UNKNOWN_TOOL_HELP
from mcp_server.tools._helpers import set_mcp_tool_view_query
from mcp_server.tools._profiles import GOOGLE_EXCLUDED_TOOLS, tool_view_names
from mcp_server.tools._scopes import required_scope_for_tool
from mcp_server.transport import build_instructions, mcp_asgi_app
from tests.mcp_server.test_connector_key_scope_mcp import (  # noqa: F401  (fixtures)
    WS,
    _envelope,
    _schema_args,
    as_connector,
    dispatch,
    scope_mode,
)
from tests.mcp_server.test_transport_tool_profiles import (
    ERAS,
    _legacy,
    _legacy_request,
    _modern_headers,
    _modern_request,
    _receive_for,
    _Recorder,
    _stateless,
)

REGISTRY = sorted(_build_registry())
VIEWS = [
    b"strict=1",
    b"profile=write&strict=1",
    b"tools=recall,reference&strict=1",
    b"add_tools=get_usage&strict=1",
    b"profile=google&strict=1",
    b"profile=full&strict=1",
]
# ``tools/list`` fails on these URLs, so there is no view to hold a call against.
UNSERVED = [b"strict=yes", b"strict=", b"profile=typo&strict=1", b"tools=bogus&strict=1"]

ALL_VIEWS = pytest.mark.parametrize("query", VIEWS)


@pytest.fixture(autouse=True)
def _no_request_view():
    set_mcp_tool_view_query(None)
    yield
    set_mcp_tool_view_query(None)


@contextmanager
def view(query: bytes | None):
    """The request's URL query, as the transport stores it for the dispatcher."""
    set_mcp_tool_view_query(query)
    try:
        yield
    finally:
        set_mcp_tool_view_query(None)


def assert_strict_refusal(result, label: object = None) -> dict:
    envelope = _envelope(result)
    assert getattr(result, "is_error", False) is True, label
    assert envelope["status"] == "error", label
    assert envelope["error"] == "permission_denied", label
    assert envelope["error_code"] == STRICT_VIEW_ERROR_CODE == "MCP-STRICT-001", label
    return envelope


def assert_nothing_ran(dispatch) -> None:
    assert dispatch.handled == []
    for step in (dispatch.rate, dispatch.default, dispatch.slot, dispatch.capacity):
        step.assert_not_awaited()


# ---------------------------------------------------------------------------
# The dispatcher, over the whole registry
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "query",
    [None, b"", b"profile=core", b"tools=recall", b"strict=0", b"tools=recall&strict=0"],
)
async def test_without_the_switch_every_tool_is_dispatched(dispatch, query) -> None:
    with view(query):
        for tool in REGISTRY:
            result = await execute_tool_call(tool, _schema_args(tool), "u1", WS)
            assert _envelope(result) == {"status": "success"}, tool
        unknown = await execute_tool_call("no_such_tool", {}, "u1", WS)
    assert dispatch.handled == REGISTRY
    assert _envelope(unknown)["error"] == "unknown_tool"


@pytest.mark.asyncio
@ALL_VIEWS
async def test_every_tool_outside_the_view_is_refused_before_anything_runs(
    dispatch,
    query,
) -> None:
    outside = [tool for tool in REGISTRY if tool not in tool_view_names(query)]
    assert bool(outside) is (query != b"profile=full&strict=1")
    with view(query):
        for tool in outside:
            result = await execute_tool_call(tool, _schema_args(tool), "u1", WS)
            envelope = assert_strict_refusal(result, tool)
            assert "url_error" not in envelope, tool
    assert_nothing_ran(dispatch)


@pytest.mark.asyncio
@ALL_VIEWS
async def test_every_tool_in_the_view_is_dispatched(dispatch, query) -> None:
    listed = sorted(tool_view_names(query))
    with view(query):
        for tool in listed:
            result = await execute_tool_call(tool, _schema_args(tool), "u1", WS)
            assert _envelope(result) == {"status": "success"}, tool
    assert dispatch.handled == listed
    assert dispatch.rate.await_count == len(set(listed) - _RATE_LIMIT_EXEMPT_TOOLS)


@pytest.mark.asyncio
@pytest.mark.parametrize("drive", [_legacy, _stateless], ids=["session", "stateless"])
@ALL_VIEWS
async def test_the_callable_tools_are_the_ones_tools_list_returns(
    dispatch,
    drive,
    query,
) -> None:
    listed = {tool["name"] for tool in (await drive(query)).body["result"]["tools"]}
    with view(query):
        for tool in REGISTRY:
            await execute_tool_call(tool, _schema_args(tool), "u1", WS)
    assert set(dispatch.handled) == listed


@pytest.mark.asyncio
@pytest.mark.parametrize("arguments", [{"no_such_argument": 1}, "x"])
async def test_the_check_runs_before_argument_validation(dispatch, arguments) -> None:
    with view(b"tools=recall&strict=1"):
        result = await execute_tool_call("remember", arguments, "u1", WS)
    assert "allowed_arguments" not in assert_strict_refusal(result)
    assert_nothing_ran(dispatch)


@pytest.mark.asyncio
@pytest.mark.parametrize("name", ["no_such_tool", "x" * 5000, ["recall"], None])
async def test_an_unknown_name_is_refused_like_an_unlisted_tool(dispatch, name) -> None:
    with view(b"strict=1"):
        result = await execute_tool_call(name, {}, "u1", WS)
        unlisted = await execute_tool_call("get_usage", {}, "u1", WS)
    # The same text for both: it never echoes the name.
    assert assert_strict_refusal(result) == assert_strict_refusal(unlisted)
    assert_nothing_ran(dispatch)


@pytest.mark.asyncio
@pytest.mark.parametrize("query", UNSERVED)
async def test_a_strict_url_that_cannot_be_served_refuses_every_call(
    dispatch,
    query,
) -> None:
    """A mistyped switch or selection does not leave the connection open."""
    error = (await _legacy(query)).body["error"]
    assert error["code"] == -32602
    with view(query):
        for tool in [*REGISTRY, "no_such_tool"]:
            result = await execute_tool_call(
                tool, _schema_args(tool) if tool in REGISTRY else {}, "u1", WS
            )
            assert assert_strict_refusal(result, tool)["url_error"] == error["message"]
    assert_nothing_ran(dispatch)


@pytest.mark.asyncio
async def test_the_google_view_gets_a_refusal_that_names_no_tool(dispatch) -> None:
    with view(b"profile=google&strict=1"):
        for tool in ("get_usage", *sorted(GOOGLE_EXCLUDED_TOOLS)):
            envelope = assert_strict_refusal(await execute_tool_call(tool, {}, "u1", WS), tool)
            assert envelope["help"] == UNKNOWN_TOOL_HELP
            assert not any(name in json.dumps(envelope) for name in REGISTRY if "_" in name)
    assert_nothing_ran(dispatch)


@pytest.mark.asyncio
async def test_a_refusal_logs_one_event_without_the_callers_text(dispatch) -> None:
    with patch("mcp_server.tools._call_gate.logger") as logger, view(b"strict=1"):
        await execute_tool_call("get_usage", {}, "u1", WS)
        await execute_tool_call("made-up-by-the-client", {}, "u1", WS)
        await execute_tool_call("list_contexts", {}, "u1", WS)
    calls = [(c.args, c.kwargs) for c in logger.info.call_args_list]
    assert calls == [
        (("mcp_strict_view_refused",), {"tool": "get_usage"}),
        (("mcp_strict_view_refused",), {"tool": "unknown"}),
    ]


def test_the_decision_alone_logs_nothing() -> None:
    """The scope check asks the same question as the dispatcher, one step earlier."""
    with (
        patch("mcp_server.tools._call_gate.logger") as gate,
        patch("mcp_server.tools._profiles.logger") as profiles,
        view(b"tools=recall,no_such_tool&add_tools=x&strict=1"),
    ):
        assert strict_view_excludes("recall") is False
        assert strict_view_excludes("remember") is True
    assert gate.mock_calls == profiles.mock_calls == []


# ---------------------------------------------------------------------------
# The connector key rule (#2929)
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
@pytest.mark.parametrize("query", [b"", b"strict=1", b"profile=full&strict=1"])
async def test_a_connector_key_keeps_its_own_refusal(dispatch, scope_mode, query) -> None:
    tool = "setup_connector"
    assert tool not in CONNECTOR_KEY_MCP_TOOLS
    with patch("auth.connector_key_scope.logger") as logger, as_connector(), view(query):
        result = await execute_tool_call(tool, _schema_args(tool), "u1", WS)
    assert _envelope(result)["error_code"] == "AUTH-204"
    assert [c.args[0] for c in logger.warning.call_args_list] == ["connector_key_scope_refused"]
    assert_nothing_ran(dispatch)


@pytest.mark.asyncio
async def test_a_connector_key_is_held_to_the_strict_view_too(dispatch, scope_mode) -> None:
    assert {"recall", "remember"} <= CONNECTOR_KEY_MCP_TOOLS
    with as_connector(), view(b"tools=recall&strict=1"):
        refused = await execute_tool_call("remember", _schema_args("remember"), "u1", WS)
        await execute_tool_call("recall", _schema_args("recall"), "u1", WS)
    assert_strict_refusal(refused)
    assert dispatch.handled == ["recall"]


@pytest.mark.asyncio
async def test_a_connector_key_in_log_mode_still_logs_and_is_then_held_to_the_view(
    dispatch,
    scope_mode,
) -> None:
    scope_mode("log")
    tool = "setup_connector"
    with patch("auth.connector_key_scope.logger") as logger, as_connector():
        with view(b"strict=1"):
            refused = await execute_tool_call(tool, _schema_args(tool), "u1", WS)
        with view(b"profile=full&strict=1"):
            await execute_tool_call(tool, _schema_args(tool), "u1", WS)
    assert_strict_refusal(refused)
    assert dispatch.handled == [tool]
    assert [c.args[0] for c in logger.warning.call_args_list] == [
        "connector_key_scope_would_refuse"
    ] * 2


# ---------------------------------------------------------------------------
# Through the app, on both eras
# ---------------------------------------------------------------------------


@pytest.fixture
def app(monkeypatch, dispatch):
    """``mcp_asgi_app`` over the real dispatcher; ``app.scopes`` are an OAuth token's."""
    state = SimpleNamespace(scopes=None, handled=dispatch.handled, dispatch=dispatch)
    session = SimpleNamespace(
        session_id="sess-1", user_id="u1", workspace_id=WS, protocol_version="2025-03-26"
    )

    class _Sessions:
        async def get_owned_session(self, *_args, **_kwargs):
            return "owned", session

    async def fake_auth(**_kwargs):
        return "u1", WS, None

    async def no_workspace(_user_id):
        return None

    monkeypatch.setattr(transport, "authenticate_mcp_request", fake_auth)
    monkeypatch.setattr(transport, "_get_user_workspace_id", no_workspace)
    monkeypatch.setattr(transport, "get_session_manager", _Sessions)
    monkeypatch.setattr(transport, "get_mcp_oauth_scopes", lambda: state.scopes)

    async def call(era: str, query: bytes, name: object, arguments: object = None) -> _Recorder:
        params = {"name": name, "arguments": {} if arguments is None else arguments}
        if era == "session":
            body = _legacy_request("tools/call", **params)
            headers = {b"mcp-session-id": b"sess-1"}
        else:
            body = _modern_request("tools/call", **params)
            headers = _modern_headers(body)
        send = _Recorder()
        scope = {
            "type": "http",
            "method": "POST",
            "path": "/mcp/",
            "query_string": query,
            "headers": list(headers.items()),
        }
        await mcp_asgi_app(scope, _receive_for(body), send)
        return send

    state.call = call
    return state


def assert_refused_on_the_wire(send: _Recorder, label: object = None) -> dict:
    assert send.status == 200, (label, send.raw)
    assert b"www-authenticate" not in send.headers, label
    result = send.body["result"]
    assert result["isError"] is True, label
    envelope = json.loads(result["content"][0]["text"])
    assert envelope["error_code"] == STRICT_VIEW_ERROR_CODE, label
    return envelope


@pytest.mark.asyncio
@ERAS
async def test_a_refused_call_is_a_tool_result_and_the_session_stays_usable(app, era) -> None:
    query = b"tools=recall&strict=1"
    refused = await app.call(era, query, "remember", _schema_args("remember"))
    allowed = await app.call(era, query, "recall", _schema_args("recall"))

    assert assert_refused_on_the_wire(refused)["error"] == "permission_denied"
    assert allowed.status == 200
    assert "isError" not in allowed.body["result"]
    assert app.handled == ["recall"]
    session_header = refused.headers.get(b"mcp-session-id")
    assert session_header == allowed.headers.get(b"mcp-session-id")
    assert session_header == (b"sess-1" if era == "session" else None)


@pytest.mark.asyncio
@ERAS
async def test_malformed_params_are_answered_as_without_the_switch(app, era) -> None:
    """The transports' own check of ``params`` comes before the dispatcher."""
    for name, arguments in (("remember", "x"), ("", {})):
        strict = await app.call(era, b"tools=recall&strict=1", name, arguments)
        plain = await app.call(era, b"tools=recall", name, arguments)
        assert strict.status == plain.status
        assert strict.body == plain.body
        assert strict.body["error"]["code"] == -32602
    assert_nothing_ran(app.dispatch)


@pytest.mark.asyncio
@ERAS
@ALL_VIEWS
async def test_a_missing_scope_is_challenged_only_for_a_listed_tool(app, era, query) -> None:
    """The scope check and the dispatcher agree: a call the strict rule refuses
    gets no ``insufficient_scope`` challenge, and none of these calls runs."""
    app.scopes = {"memory:read"}
    listed = tool_view_names(query)
    unscoped = [t for t in REGISTRY if required_scope_for_tool(t) not in app.scopes]
    assert unscoped
    for tool in unscoped:
        send = await app.call(era, query, tool, _schema_args(tool))
        if tool in listed:
            assert send.status == 403, tool
            assert b'error="insufficient_scope"' in send.headers[b"www-authenticate"], tool
        else:
            assert_refused_on_the_wire(send, tool)
    assert_nothing_ran(app.dispatch)


@pytest.mark.asyncio
@ERAS
@pytest.mark.parametrize("query", UNSERVED)
async def test_a_strict_url_that_cannot_be_served_is_never_a_scope_challenge(
    app, era, query
) -> None:
    app.scopes = {"memory:read"}
    for tool in REGISTRY:
        send = await app.call(era, query, tool, _schema_args(tool))
        assert assert_refused_on_the_wire(send, tool)["url_error"]
    assert_nothing_ran(app.dispatch)


# ---------------------------------------------------------------------------
# What the switch leaves alone
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
@pytest.mark.parametrize("era", ["legacy", "stateless"])
@pytest.mark.parametrize("query", [b"guardrails=off", b"profile=write&guardrails=off"])
async def test_the_instructions_do_not_depend_on_the_switch(era, query) -> None:
    async def text(q: bytes):
        return await build_instructions(user_id="u1", query_string=q, key_workspace_id=WS, era=era)

    assert await text(query + b"&strict=1") == await text(query)
