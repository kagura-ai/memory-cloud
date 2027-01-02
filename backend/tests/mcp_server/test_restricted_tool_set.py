"""The fixed tool set of a credential issued on an additional host profile (#3417).

The verified credential of each request decides, not the URL and not the
session: such a credential lists six tools, calls them and no other, and gets
one fixed instructions text. The handlers are stand-ins here; the real ones run
in ``tests/integration/test_restricted_operations_db.py``.
"""

from __future__ import annotations

import json
import re
from contextlib import contextmanager
from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock, patch
from uuid import uuid4

import pytest
from mcp.types import TextContent

import mcp_server.auth as mcp_auth
import mcp_server.tools as tools_mod
from config.constants import MAX_OBSERVATIONS_PER_MEMORY
from mcp_server.auth import (
    ConnectorScopedCredential,
    ProfileCredential,
    set_mcp_connector_scope,
    set_mcp_profile_credential,
)
from mcp_server.tools import _build_registry, _capacity_gate, _slot_gate, execute_tool_call
from mcp_server.tools._errors import RETRY_AFTER_SECONDS
from mcp_server.tools._helpers import (
    _ContextNotFoundError,
    _mcp_charge_workspace,
    _mcp_tool_view_query,
    set_mcp_credential_default_context,
    set_mcp_key_workspace_scope,
    set_mcp_profile_context_unavailable,
)
from mcp_server.tools.restricted import RESTRICTED_INSTRUCTIONS, RESTRICTED_TOOLS
from mcp_server.tools.restricted._answers import MESSAGES
from mcp_server.tools.restricted._dispatch import CREDENTIAL_TOOL_ERROR_CODE
from mcp_server.tools.restricted._handlers import caller_scope_of, derived_summary
from mcp_server.tools.restricted._models import AppendRequest
from mcp_server.transport import build_instructions, handle_streamable_http_post
from mcp_server.transport_stateless import handle_stateless_post
from models.schemas import ObservationItem, RememberRequest
from utils.exceptions import (
    AuthorizationError,
    CapacityLockedError,
    ConflictError,
    ContentSizeExceededError,
    FeatureNotAvailableError,
    IdempotencyKeyReusedError,
    LockBusyError,
    NotFoundException,
    QuotaExceededError,
    WorkspaceSlotSuspendedError,
)

WS = uuid4()
CTX = uuid4()
MEMORY = uuid4()
CLIENT = "client-of-an-example-app"
QUERY = "zanzibar quokka"
MODERN = "2026-07-28"
NAMES = [
    "append_memory",
    "search_memories",
    "list_memories",
    "read_memory",
    "list_memory_tags",
    "set_memory_pin",
]
READS = ["search_memories", "list_memories", "read_memory", "list_memory_tags"]
WRITES = ["append_memory", "set_memory_pin"]
ARGUMENTS: dict[str, dict[str, Any]] = {
    "append_memory": {"content": QUERY, "idempotency_key": "k-1"},
    "search_memories": {"query": QUERY},
    "list_memories": {},
    "read_memory": {"memory_id": str(MEMORY)},
    "list_memory_tags": {},
    "set_memory_pin": {"memory_id": str(MEMORY), "pinned": True},
}
OUTSIDE = sorted(_build_registry())
URLS = [
    b"",
    b"profile=full",
    b"profile=google",
    b"tools=recall",
    b"tools=%%%",
    b"strict=1",
    b"tools=recall&strict=1",
    b"add_tools=forget",
    f"guardrails={CTX}".encode(),
    f"context={CTX}".encode(),
]
REFUSAL = {
    "status": "error",
    "error": "permission_denied",
    "message": "This tool is not available with this credential.",
    "error_code": "MCP-CRED-001",
}


@contextmanager
def restricted(
    *, workspace: Any = WS, default: Any = CTX, unavailable: bool = False, client: str = CLIENT
):
    """The request authenticated with a credential of an additional host profile."""
    set_mcp_profile_credential(ProfileCredential(host_profile="second", client_id=client))
    set_mcp_key_workspace_scope(workspace)
    set_mcp_credential_default_context(default)
    set_mcp_profile_context_unavailable(unavailable)
    try:
        yield
    finally:
        set_mcp_profile_credential(None)
        set_mcp_key_workspace_scope(None)
        set_mcp_credential_default_context(None)
        set_mcp_profile_context_unavailable(False)


@pytest.fixture
def dispatch(monkeypatch):
    """The real dispatcher over stand-in handlers; every per-call step observed."""
    seen = SimpleNamespace(handled=[], registry=[], args={}, raises=None)

    def handler_of(name: str):
        async def handler(args, _user_id):
            seen.handled.append(name)
            seen.args[name] = args
            seen.charged = _mcp_charge_workspace.get()
            if seen.raises is not None:
                raise seen.raises
            return [TextContent(type="text", text='{"status": "success"}')]

        return handler

    def registry_stub(name: str):
        async def handler(_args, _user_id, _workspace_id):
            seen.registry.append(name)
            return [TextContent(type="text", text='{"status": "success"}')]

        return handler

    async def charge(tool, args, _user_id, workspace_id):
        seen.charges.append((tool, dict(args)))
        return workspace_id

    seen.charges = []
    seen.rate = AsyncMock(return_value=(True, 1, 1000))
    seen.default = AsyncMock(side_effect=lambda _name, args: (args, None, None))
    seen.slot = AsyncMock(return_value=None)
    seen.capacity = AsyncMock(return_value=None)
    seen.usage = AsyncMock()
    monkeypatch.setattr(
        tools_mod, "_TOOL_REGISTRY", {n: registry_stub(n) for n in _build_registry()}
    )
    for name, tool in list(RESTRICTED_TOOLS.items()):
        monkeypatch.setitem(RESTRICTED_TOOLS, name, replace(tool, handler=handler_of(name)))
    monkeypatch.setattr(tools_mod, "_charge_workspace", charge)
    monkeypatch.setattr(tools_mod, "_check_rate_limit", seen.rate)
    monkeypatch.setattr(tools_mod, "_apply_default_context", seen.default)
    monkeypatch.setattr(_slot_gate, "slot_suspension_refusal", seen.slot)
    monkeypatch.setattr(_capacity_gate, "capacity_lock_refusal", seen.capacity)
    monkeypatch.setattr("mcp_server.tools._helpers._log_tool_usage", seen.usage)
    return seen


@pytest.fixture
def scopes():
    """The scopes of the request's OAuth token, as the authentication sets them."""
    mcp_auth._mcp_oauth_scopes.set(None)
    yield lambda *names: mcp_auth._mcp_oauth_scopes.set(frozenset(names))
    mcp_auth._mcp_oauth_scopes.set(None)


def assert_nothing_ran(seen) -> None:
    assert (seen.handled, seen.registry, seen.charges) == ([], [], [])
    for step in (seen.rate, seen.default, seen.slot, seen.capacity, seen.usage):
        step.assert_not_awaited()


def envelope(result) -> dict[str, Any]:
    return json.loads(result[0].text)


async def call(name: str, arguments: Any = None) -> dict[str, Any]:
    result = await execute_tool_call(
        name, ARGUMENTS[name] if arguments is None else arguments, "u1", WS
    )
    answer = envelope(result)
    assert (answer["status"] == "error") is (getattr(result, "is_error", False) is True)
    return answer


# ---------------------------------------------------------------------------
# The two transports
# ---------------------------------------------------------------------------


class _Recorder:
    def __init__(self) -> None:
        self.messages: list[dict] = []

    async def __call__(self, message: dict) -> None:
        self.messages.append(message)

    @property
    def status(self) -> int:
        return self.messages[0]["status"]

    @property
    def headers(self) -> dict[bytes, bytes]:
        return dict(self.messages[0]["headers"])

    @property
    def body(self) -> Any:
        return json.loads(b"".join(m.get("body", b"") for m in self.messages[1:]))


def _receive_for(payload: Any):
    parts = [{"type": "http.request", "body": json.dumps(payload).encode(), "more_body": False}]

    async def receive():
        return parts.pop() if parts else {"type": "http.disconnect"}

    return receive


async def _post(query: bytes, payload: Any, session: Any = None) -> _Recorder:
    scope = {"type": "http", "method": "POST", "path": "/mcp/", "query_string": query}
    session = session or SimpleNamespace(session_id="sess-1", user_id="u1", workspace_id=WS)
    send = _Recorder()
    token = _mcp_tool_view_query.set(query)
    try:
        await handle_streamable_http_post(scope, _receive_for(payload), send, session, {})
    finally:
        _mcp_tool_view_query.reset(token)
    return send


async def _session(query: bytes, method: str, **params: Any) -> _Recorder:
    return await _post(query, {"jsonrpc": "2.0", "id": 4, "method": method, "params": params})


async def _stateless(query: bytes, method: str, **params: Any) -> _Recorder:
    params["_meta"] = {
        "io.modelcontextprotocol/protocolVersion": MODERN,
        "io.modelcontextprotocol/clientCapabilities": {},
    }
    headers = {b"mcp-protocol-version": MODERN.encode(), b"mcp-method": method.encode()}
    if isinstance(params.get("name"), str):
        headers[b"mcp-name"] = params["name"].encode()
    send = _Recorder()
    token = _mcp_tool_view_query.set(query)
    try:
        await handle_stateless_post(
            send,
            {"jsonrpc": "2.0", "id": 4, "method": method, "params": params},
            headers,
            user_id="u1",
            workspace_id=WS,
            query_string=query,
        )
    finally:
        _mcp_tool_view_query.reset(token)
    return send


DRIVERS = pytest.mark.parametrize("drive", [_session, _stateless], ids=["session", "stateless"])


# ---------------------------------------------------------------------------
# Any other name
# ---------------------------------------------------------------------------


def test_the_set_and_the_registry_share_no_name() -> None:
    assert list(RESTRICTED_TOOLS) == NAMES
    assert not set(NAMES) & set(OUTSIDE)
    assert len(OUTSIDE) > 40


@pytest.mark.asyncio
async def test_every_other_name_gets_one_answer_before_anything_runs(dispatch) -> None:
    odd = ["no_such_tool", "", "Append_Memory", "append_memory "]
    texts = set()
    with patch("mcp_server.tools.restricted._dispatch.logger") as logger, restricted():
        for name in [*OUTSIDE, *odd]:
            result = await execute_tool_call(name, {"context_id": "not-a-uuid", "x": 1}, "u1", WS)
            assert getattr(result, "is_error", False) is True, name
            texts.add(result[0].text)
    assert [json.loads(text) for text in texts] == [REFUSAL]
    assert_nothing_ran(dispatch)
    lines = [(c.args[0], c.kwargs) for c in logger.warning.call_args_list]
    assert lines == [
        (
            "mcp_restricted_tool_refused",
            {"tool": name if name in OUTSIDE else "unknown", "profile": "second"},
        )
        for name in [*OUTSIDE, *odd]
    ]


@pytest.mark.asyncio
@DRIVERS
async def test_the_refusal_on_the_wire(drive, dispatch) -> None:
    with restricted():
        for name in [*OUTSIDE, "no_such_tool", "Append_Memory"]:
            answer = await drive(b"profile=full", "tools/call", name=name, arguments={})
            assert answer.status == 200, name
            result = answer.body["result"]
            assert result["isError"] is True, name
            assert json.loads(result["content"][0]["text"]) == REFUSAL, name
        listed = await drive(b"", "tools/call", name="list_memories", arguments={})
    assert "isError" not in listed.body["result"]
    assert (dispatch.handled, dispatch.registry) == (["list_memories"], [])


@pytest.mark.asyncio
async def test_each_element_of_a_batch_is_checked_alone(dispatch) -> None:
    batch = [
        {
            "jsonrpc": "2.0",
            "id": number,
            "method": "tools/call",
            "params": {"name": name, "arguments": ARGUMENTS.get(name, {})},
        }
        for number, name in enumerate(["search_memories", *OUTSIDE[:3], "list_memories"])
    ]
    session = SimpleNamespace(
        session_id="sess-1", user_id="u1", workspace_id=WS, protocol_version="2025-03-26"
    )
    with restricted():
        answer = await _post(b"", batch, session)
    assert answer.status == 200
    results = [entry["result"] for entry in answer.body]
    assert [result.get("isError", False) for result in results] == [False, True, True, True, False]
    assert all(json.loads(r["content"][0]["text"]) == REFUSAL for r in results[1:4])
    assert (dispatch.handled, dispatch.registry) == (["search_memories", "list_memories"], [])


@pytest.mark.asyncio
async def test_without_a_workspace_all_six_are_refused(dispatch) -> None:
    with patch("mcp_server.tools.restricted._dispatch.logger") as logger:
        with restricted(workspace=None):
            for name in NAMES:
                assert await call(name) == REFUSAL
    assert_nothing_ran(dispatch)
    assert [c.kwargs for c in logger.warning.call_args_list] == [
        {"tool": name, "profile": "second", "reason": "no_workspace"} for name in NAMES
    ]


@pytest.mark.asyncio
@pytest.mark.parametrize("mode", ["enforce", "log"])
async def test_with_a_connector_key_both_rules_apply(dispatch, monkeypatch, mode) -> None:
    from config.settings import get_settings

    monkeypatch.setattr(get_settings(), "connector_key_scope", mode)
    set_mcp_connector_scope(
        ConnectorScopedCredential(key_prefix="kagura_conn", connector_id=None, workspace_id=WS)
    )
    try:
        with restricted():
            outside = envelope(await execute_tool_call("recall", {}, "u1", WS))
            inside = await call("list_memories")
    finally:
        set_mcp_connector_scope(None)
    assert outside == REFUSAL  # recall is a connector tool, but not one of the set
    if mode == "enforce":
        assert inside["error_code"] == "AUTH-204"
        assert dispatch.handled == []
    else:
        assert inside == {"status": "success"}
    assert dispatch.registry == []


@pytest.mark.asyncio
@DRIVERS
async def test_the_rule_follows_the_request_not_the_session(drive, dispatch) -> None:
    """The same session object: only the credential of each request differs."""
    query = {"context_id": str(CTX), "query": "q"}
    before = await drive(b"", "tools/call", name="recall", arguments=query)
    with restricted():
        during = await drive(b"", "tools/call", name="recall", arguments=query)
        listed = await drive(b"", "tools/list")
    after = await drive(b"", "tools/call", name="recall", arguments=query)
    assert "isError" not in before.body["result"]
    assert during.body["result"]["isError"] is True
    assert "isError" not in after.body["result"]
    assert [t["name"] for t in listed.body["result"]["tools"]] == NAMES
    assert dispatch.registry == ["recall", "recall"]
    assert [t["name"] for t in (await drive(b"", "tools/list")).body["result"]["tools"]] != NAMES


# ---------------------------------------------------------------------------
# tools/list and the instructions
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
@pytest.mark.parametrize("url", URLS, ids=[u.decode() or "none" for u in URLS])
@DRIVERS
async def test_the_list_is_the_six_whatever_the_url_says(drive, url) -> None:
    with restricted():
        answer = await drive(url, "tools/list")
        plain = await drive(b"", "tools/list")
    assert answer.status == 200
    result = answer.body["result"]
    assert result == plain.body["result"]
    assert result["tools"] == [tool.definition() for tool in RESTRICTED_TOOLS.values()]
    assert [tool["name"] for tool in result["tools"]] == NAMES
    if drive is _stateless:
        assert result["cacheScope"] == "private"
        assert result["ttlMs"] > 0


def test_the_hints_of_the_six() -> None:
    hints = {
        name: tuple(
            tool.annotations[key]
            for key in ("readOnlyHint", "destructiveHint", "idempotentHint", "openWorldHint")
        )
        for name, tool in RESTRICTED_TOOLS.items()
    }
    assert hints == {
        **dict.fromkeys(READS, (True, False, True, False)),
        "append_memory": (False, False, True, False),
        "set_memory_pin": (False, True, True, False),
    }
    for name, tool in RESTRICTED_TOOLS.items():
        definition = tool.definition()
        assert definition.get("readOnly") is (True if name in READS else None)
        assert set(definition) - {"readOnly"} == {
            "name",
            "title",
            "description",
            "inputSchema",
            "annotations",
        }
        assert (tool.scope == "memory:read") is (name in READS)
        assert tool.gate_name in _build_registry()


def _bounds(model: Any, name: str) -> dict[str, Any]:
    """What the model's own JSON schema says of one argument, without wording."""
    schema = model.model_json_schema()
    prop = schema["properties"][name]
    prop = next((p for p in prop.get("anyOf", []) if p.get("type") != "null"), prop)
    if "$ref" in prop:
        prop = schema["$defs"][prop["$ref"].rsplit("/", 1)[1]]
    return _plain(prop)


def _plain(prop: dict[str, Any]) -> dict[str, Any]:
    keys = (
        "type",
        "format",
        "minLength",
        "maxLength",
        "pattern",
        "minimum",
        "maximum",
        "minItems",
        "maxItems",
    )
    plain = {key: prop[key] for key in keys if key in prop}
    if prop.get("type") == "array" and "$ref" not in prop["items"]:
        items = _plain(prop["items"])
        if items.get("type") != "object":
            plain["items"] = items
    return plain


def _objects(schema: Any):
    if isinstance(schema, dict):
        if schema.get("type") == "object":
            yield schema
        for value in schema.values():
            yield from _objects(value)


@pytest.mark.parametrize("name", NAMES)
def test_the_listed_schema_is_closed_and_agrees_with_the_model(name) -> None:
    tool = RESTRICTED_TOOLS[name]
    schema, model = tool.schema, tool.model
    for level in _objects(schema):
        assert level["additionalProperties"] is False
    assert list(schema["properties"]) == list(model.model_fields)
    assert set(schema["required"]) == {
        field for field, info in model.model_fields.items() if info.is_required()
    }
    for field, prop in schema["properties"].items():
        assert _plain(prop) == _bounds(model, field), field
        if "default" in prop:
            assert prop["default"] == model.model_fields[field].default
        assert prop["description"]


def test_the_errors_page_names_the_refusal_of_the_set() -> None:
    page = Path(__file__).resolve().parents[3] / "docs" / "mcp-tools.md"
    [row] = [
        line
        for line in page.read_text(encoding="utf-8").splitlines()
        if line.startswith("| `permission_denied` |")
    ]
    _, _, meaning, next_step, _ = row.split("|")
    assert CREDENTIAL_TOOL_ERROR_CODE in meaning
    assert CREDENTIAL_TOOL_ERROR_CODE in next_step


def test_the_listed_observation_is_the_stored_one() -> None:
    item = RESTRICTED_TOOLS["append_memory"].schema["properties"]["observations"]
    assert item["maxItems"] == MAX_OBSERVATIONS_PER_MEMORY
    assert list(item["items"]["properties"]) == list(ObservationItem.model_fields)
    assert set(item["items"]["required"]) == {
        name for name, info in ObservationItem.model_fields.items() if info.is_required()
    }


@pytest.mark.asyncio
@pytest.mark.parametrize("era", ["legacy", "stateless"])
async def test_the_instructions_are_one_text_without_a_read(era) -> None:
    unused = AsyncMock(side_effect=AssertionError)
    with (
        restricted(),
        patch("mcp_server.transport._read_digest", new=unused),
        patch("mcp_server.transport._read_default_context_name", new=unused),
        patch("mcp_server.transport.get_settings", side_effect=AssertionError),
        patch("db.base.get_db", side_effect=AssertionError),
    ):
        answers = {
            await build_instructions(user_id="u1", query_string=url, key_workspace_id=WS, era=era)
            for url in URLS
        }
    assert answers == {(RESTRICTED_INSTRUCTIONS, True)}
    assert len(RESTRICTED_INSTRUCTIONS) <= 512


@pytest.mark.asyncio
async def test_a_call_answers_the_same_on_a_url_that_rewrites_replies(dispatch) -> None:
    with (
        restricted(),
        patch("mcp_server.tools._google_profile.scrub_google_reply", side_effect=AssertionError),
    ):
        plain = await _session(b"", "tools/call", name="list_memories", arguments={})
        rewritten = await _session(
            b"profile=google", "tools/call", name="list_memories", arguments={}
        )
    assert plain.body == rewritten.body


# ---------------------------------------------------------------------------
# Scopes
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
@pytest.mark.parametrize("url", [b"", b"tools=recall&strict=1"])
@DRIVERS
async def test_a_read_only_token(drive, url, dispatch, scopes) -> None:
    scopes("memory:read")
    with restricted():
        for name in READS:
            answer = await drive(url, "tools/call", name=name, arguments=ARGUMENTS[name])
            assert answer.status == 200, name
        assert dispatch.handled == READS
        for name in WRITES:
            answer = await drive(url, "tools/call", name=name, arguments=ARGUMENTS[name])
            assert answer.status == 403, name
            assert b'error="insufficient_scope"' in answer.headers[b"www-authenticate"]
            error = answer.body["error"]
            assert error["data"]["required_scope"] == "memory:write"
            assert name in error["message"]
            assert_own_words(json.dumps(error))
        for name in ["recall", "remember", "no_such_tool"]:
            answer = await drive(url, "tools/call", name=name, arguments={})
            assert answer.status == 200, name
            assert b"www-authenticate" not in answer.headers
            assert json.loads(answer.body["result"]["content"][0]["text"]) == REFUSAL
    assert dispatch.handled == READS
    assert dispatch.registry == []


# ---------------------------------------------------------------------------
# Arguments
# ---------------------------------------------------------------------------

UNKNOWN = (
    "The call has an argument that is not known here. accepted_arguments names the known ones."
)


@pytest.mark.asyncio
@pytest.mark.parametrize("name", NAMES)
async def test_an_unknown_argument_is_refused_and_not_repeated(dispatch, name) -> None:
    with restricted():
        answer = await call(name, {**ARGUMENTS[name], "zzz_extra": QUERY})
    assert answer == {
        "status": "error",
        "error": "invalid_argument",
        "message": UNKNOWN,
        "accepted_arguments": list(RESTRICTED_TOOLS[name].model.model_fields),
    }
    assert_nothing_ran(dispatch)


@pytest.mark.asyncio
async def test_an_unknown_key_of_an_observation_is_refused(dispatch) -> None:
    observations = [{"metric": "weight", "value": 1, "zzz_extra": 1}]
    with restricted():
        answer = await call(
            "append_memory", {**ARGUMENTS["append_memory"], "observations": observations}
        )
    assert (answer["error"], answer["message"]) == ("invalid_argument", UNKNOWN)
    assert answer["accepted_arguments"] == ["metric", "value", "unit", "measured_at"]
    assert_nothing_ran(dispatch)


APPEND = ARGUMENTS["append_memory"]
WRONG: list[tuple[str, Any]] = [
    ("append_memory", {"content": "text"}),
    ("append_memory", {"idempotency_key": "k"}),
    ("append_memory", {**APPEND, "idempotency_key": None}),
    ("append_memory", {**APPEND, "idempotency_key": ""}),
    ("append_memory", {**APPEND, "idempotency_key": "with space"}),
    ("append_memory", {**APPEND, "idempotency_key": "k\n"}),
    ("append_memory", {**APPEND, "idempotency_key": "k" * 129}),
    ("append_memory", {**APPEND, "content": ""}),
    ("append_memory", {**APPEND, "content": " \n "}),
    ("append_memory", {**APPEND, "content": "a\x00b"}),
    ("append_memory", {**APPEND, "content": 5}),
    ("append_memory", {**APPEND, "summary": ""}),
    ("append_memory", {**APPEND, "summary": "  "}),
    ("append_memory", {**APPEND, "summary": "s" * 501}),
    ("append_memory", {**APPEND, "tags": ["t"] * 51}),
    ("append_memory", {**APPEND, "tags": ["t" * 101]}),
    ("append_memory", {**APPEND, "tags": [""]}),
    ("append_memory", {**APPEND, "tags": "plain"}),
    ("append_memory", {**APPEND, "observed_at": "yesterday"}),
    ("append_memory", {**APPEND, "observed_at": "2026-01-01" + " " * 31}),
    ("append_memory", {**APPEND, "observations": [{"metric": "m"}]}),
    ("append_memory", {**APPEND, "observations": [{"metric": "m", "value": True}]}),
    ("append_memory", {**APPEND, "observations": [{"metric": "m", "value": "10"}]}),
    ("append_memory", {**APPEND, "observations": '[{"metric": "m", "value": "10"}]'}),
    ("append_memory", {**APPEND, "observations": [{"metric": "m", "value": 1}] * 51}),
    ("search_memories", {}),
    ("search_memories", {"query": ""}),
    ("search_memories", {"query": "q" * 8001}),
    ("search_memories", {"query": "q", "k": True}),
    ("search_memories", {"query": "q", "k": "10"}),
    ("search_memories", {"query": "q", "k": 1.5}),
    ("search_memories", {"query": "q", "k": 0}),
    ("search_memories", {"query": "q", "k": 51}),
    ("search_memories", {"query": "q", "tags": [1]}),
    ("search_memories", {"query": "q", "tag_groups": []}),
    ("search_memories", {"query": "q", "tag_groups": ["a"]}),
    ("search_memories", {"query": "q", "tag_groups": [["a"], []]}),
    ("search_memories", {"query": "q", "tag_groups": [["a"]], "tags": []}),
    ("list_memories", {"tag_groups": "[["}),
    ("list_memories", {"tag_groups": "[" * 200_000}),
    ("search_memories", {"query": "q", "tag_groups": "[" * 200_000}),
    ("list_memories", {"tag_groups": {"a": "b"}}),
    ("list_memories", {"tag_groups": [[" "]]}),
    ("list_memories", {"tag_groups": [[1]]}),
    ("list_memories", {"tag_groups": [[["a"]]]}),
    ("list_memories", {"tag_groups": [["a\x00"]]}),
    ("list_memories", {"tag_groups": [["a"]] * 11}),
    ("list_memories", {"tag_groups": [["a"] * 51]}),
    ("list_memories", {"tag_groups": [["a" * 101]]}),
    ("list_memories", {"tag_groups": [["a"]], "tags": ["a"]}),
    ("list_memories", {"limit": "10"}),
    ("list_memories", {"limit": True}),
    ("list_memories", {"limit": 101}),
    ("list_memories", {"limit": 0}),
    ("list_memories", {"cursor": "abc"}),
    ("list_memories", {"cursor": "-1"}),
    ("list_memories", {"cursor": "9" * 19}),
    ("list_memories", {"pinned": 1}),
    ("list_memories", {"pinned": "maybe"}),
    ("read_memory", {}),
    ("read_memory", {"memory_id": str(MEMORY), "content_offset": -1}),
    ("read_memory", {"memory_id": str(MEMORY), "content_offset": True}),
    ("set_memory_pin", {"memory_id": str(MEMORY)}),
    ("set_memory_pin", {"memory_id": str(MEMORY), "pinned": None}),
    ("set_memory_pin", {"memory_id": str(MEMORY), "pinned": 1}),
    ("list_memory_tags", ["not", "an", "object"]),
]


@pytest.mark.asyncio
@pytest.mark.parametrize(("name", "arguments"), WRONG)
async def test_wrong_arguments_are_refused_before_the_charge(dispatch, name, arguments) -> None:
    with restricted():
        answer = await call(name, arguments)
    assert set(answer) == {"status", "error", "message"}
    assert answer["error"] == "invalid_argument"
    assert QUERY not in answer["message"]
    assert_own_words(json.dumps(answer))
    assert not re.search(r"\b(dict|dictionary|list|UUID|class|pydantic)\b", answer["message"])
    assert_nothing_ran(dispatch)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("name", "arguments", "code"),
    [
        ("read_memory", {"memory_id": "abc"}, "invalid_memory_id_format"),
        ("set_memory_pin", {"memory_id": "abc", "pinned": True}, "invalid_memory_id_format"),
        ("list_memories", {"context_id": "abc"}, "invalid_context_id_format"),
        ("append_memory", {**APPEND, "context_id": "abc"}, "invalid_context_id_format"),
        ("read_memory", {"memory_id": 5}, "invalid_memory_id_format"),
    ],
)
async def test_an_id_that_is_not_a_uuid(dispatch, name, arguments, code) -> None:
    with restricted():
        answer = await call(name, arguments)
    assert answer == {
        "status": "error",
        "error": code,
        "message": "The id is not a valid UUID.",
    }
    assert_nothing_ran(dispatch)


@pytest.mark.asyncio
async def test_what_is_put_right_before_validation(dispatch) -> None:
    with restricted():
        await call(
            "append_memory",
            {
                **APPEND,
                "_meta": {"progressToken": 1},
                "tags": '["a", "b"]',
                "observations": '[{"metric": "weight", "value": 1.5}]',
                "summary": None,
                "observed_at": None,
                "context_id": None,
            },
        )
        await call("list_memories", {"pinned": "false", "cursor": None, "limit": None})
        await call("set_memory_pin", {"memory_id": str(MEMORY), "pinned": "true"})
    append = dispatch.args["append_memory"]
    assert append.tags == ["a", "b"]
    assert [(o.metric, o.value) for o in append.observations] == [("weight", 1.5)]
    assert (append.summary, append.observed_at, append.context_id) == (None, None, CTX)
    listed = dispatch.args["list_memories"]
    assert (listed.pinned, listed.cursor, listed.limit) == (False, None, 50)
    assert dispatch.args["set_memory_pin"].pinned is True


@pytest.mark.asyncio
@pytest.mark.parametrize("name", ["search_memories", "list_memories"])
async def test_the_tag_groups_of_a_read(dispatch, name) -> None:
    sent: list[tuple[dict[str, Any], Any]] = [
        ({"tag_groups": [["a", "b", "a"], ["b"]]}, [["a", "b"], ["b"]]),
        ({"tag_groups": '[["a,b"], ["c"]]', "tags": None}, [["a,b"], ["c"]]),
        ({"tag_groups": [["x" * 100] * 5] * 10}, [["x" * 100]] * 10),
        ({"tag_groups": None, "tags": ["a"]}, None),
        ({}, None),
    ]
    with restricted():
        for args, groups in sent:
            await call(name, {**ARGUMENTS[name], **args})
            assert dispatch.args.pop(name).tag_groups == groups
    for owner, tool in RESTRICTED_TOOLS.items():
        assert ("tag_groups" in tool.model.model_fields) is (
            owner in ("search_memories", "list_memories")
        )


@pytest.mark.asyncio
async def test_empty_lists_are_accepted(dispatch) -> None:
    with restricted():
        await call("append_memory", {**APPEND, "tags": [], "observations": []})
        await call("search_memories", {"query": "q", "tags": []})
        # No arguments at all.
        result = await execute_tool_call("list_memory_tags", None, "u1", WS)  # type: ignore[arg-type]
    assert envelope(result) == {"status": "success"}
    assert dispatch.args["append_memory"].observations == []
    assert dispatch.handled == ["append_memory", "search_memories", "list_memory_tags"]


# ---------------------------------------------------------------------------
# The steps before the handler
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_each_tool_takes_the_class_of_its_registry_tool(dispatch) -> None:
    before = _mcp_charge_workspace.get()
    with restricted():
        for name in NAMES:
            assert await call(name) == {"status": "success"}
    gates = [RESTRICTED_TOOLS[name].gate_name for name in NAMES]
    assert gates == ["remember", "recall", "list", "reference", "list_tags", "update_memory"]
    memory = {"memory_id": str(MEMORY)}
    context = {"context_id": str(CTX)}
    assert dispatch.charges == [
        (gate, memory if gate in ("reference", "update_memory") else {}) for gate in gates
    ]
    targets = [memory if gate in ("reference", "update_memory") else context for gate in gates]
    assert [c.args for c in dispatch.slot.await_args_list] == [
        (gate, target, "u1", WS) for gate, target in zip(gates, targets, strict=True)
    ]
    assert [c.args for c in dispatch.capacity.await_args_list] == [
        (gate, target, WS) for gate, target in zip(gates, targets, strict=True)
    ]
    # The listing and the tags are exempt, like the tools whose class they take.
    assert dispatch.rate.await_count == 4
    assert dispatch.charged == WS
    dispatch.default.assert_not_awaited()
    # Nothing of the call is left for the next one.
    assert _mcp_charge_workspace.get() is before


@pytest.mark.asyncio
async def test_a_failing_rate_check_does_not_stop_the_call(dispatch) -> None:
    dispatch.rate.side_effect = ConnectionError("down")
    with restricted():
        assert await call("search_memories") == {"status": "success"}


@pytest.mark.asyncio
async def test_the_context_is_the_credentials_and_never_the_urls(dispatch) -> None:
    """What a call names reaches the handler, which refuses another one
    (``tests/integration/test_restricted_operations_db.py``)."""
    other = uuid4()
    url = f"context={other}".encode()
    with restricted():
        await _session(url, "tools/call", name="list_memories", arguments={})
        assert dispatch.args["list_memories"].context_id == CTX
        named = {"context_id": str(other)}
        await _session(url, "tools/call", name="list_memories", arguments=named)
        assert dispatch.args["list_memories"].context_id == other


NO_CONTEXT = {
    "context_not_prepared": (
        "The storage of this account is not prepared yet. Signing in again on the website "
        "completes it; then repeat the call."
    ),
    "context_unavailable": (
        "The storage of this account is not available. Only an administrator can restore it."
    ),
}


@pytest.mark.asyncio
@pytest.mark.parametrize("code", list(NO_CONTEXT))
async def test_without_a_context_all_six_are_refused(dispatch, code: str) -> None:
    """Whatever the call names: no other context is used, and none is asked for."""
    url = f"context={uuid4()}".encode()
    with restricted(default=None, unavailable=code == "context_unavailable"):
        for name in NAMES:
            sent = [ARGUMENTS[name]]
            if RESTRICTED_TOOLS[name].takes_context:
                sent.append({**ARGUMENTS[name], "context_id": str(uuid4())})
            for arguments in sent:
                answer = await _session(url, "tools/call", name=name, arguments=arguments)
                assert json.loads(answer.body["result"]["content"][0]["text"]) == {
                    "status": "error",
                    "error": code,
                    "message": NO_CONTEXT[code],
                }
    assert dispatch.handled == []
    assert "context_id" not in NO_CONTEXT[code]


# ---------------------------------------------------------------------------
# Failure answers
# ---------------------------------------------------------------------------

_FOREIGN = re.compile(
    r"(?<![A-Za-z0-9_])(" + "|".join(map(re.escape, OUTSIDE)) + r")(?![A-Za-z0-9_])"
)
_URL_PARAMETER = re.compile(r"\?[A-Za-z_]+=")


def assert_own_words(text: str) -> None:
    """No other tool, no parameter of the endpoint's URL."""
    assert _FOREIGN.findall(text) == []
    assert _URL_PARAMETER.findall(text) == []


BUSY_FIELDS = {"retryable": True, "retry_after_seconds": RETRY_AFTER_SECONDS}
BUSY = "The service is busy. Send the same call again."
CLOSED = "The workspace does not accept this call at the moment."
#: An exception of a service to ``(code, message, further fields)``.
FAILURES: dict[str, tuple[Exception, str, str, dict[str, Any]]] = {
    "context": (
        _ContextNotFoundError(CTX, "Context 'x' not found"),
        "context_not_found",
        "Not found.",
        {},
    ),
    "memory": (NotFoundException("Memory", str(MEMORY)), "not_found", "Not found.", {}),
    "role": (
        AuthorizationError("Viewers cannot do this; ask for forget()"),
        "permission_denied",
        "This is not allowed with this credential.",
        {},
    ),
    "quota": (
        QuotaExceededError("Upgrade to save more", quota_type="memories"),
        "quota_exceeded",
        "The storage or daily limit of the workspace is reached.",
        {},
    ),
    "size": (
        ContentSizeExceededError(actual=2, limit=1),
        "payload_too_large",
        "The content is too large.",
        {},
    ),
    "key": (
        IdempotencyKeyReusedError(),
        "idempotency_key_reused",
        "The key was already used with other content. Nothing was written; send a new key.",
        {},
    ),
    "capacity": (CapacityLockedError.for_outsider(), "capacity_locked", CLOSED, {}),
    "slot": (WorkspaceSlotSuspendedError("Suspended"), "workspace_suspended", CLOSED, {}),
    "feature": (
        FeatureNotAvailableError("Not on this plan", feature="x"),
        "feature_not_available",
        CLOSED,
        {},
    ),
    "value": (
        ValueError("remember() needs more"),
        "validation_error",
        "An argument is not valid.",
        {},
    ),
    "conflict": (ConflictError("Changed", reason="x"), "conflict", "The call failed.", {}),
    "busy": (LockBusyError("recall is running"), "conflict", BUSY, BUSY_FIELDS),
    "timeout": (TimeoutError(), "timeout", BUSY, BUSY_FIELDS),
    "dependency": (ConnectionError("down"), "service_unavailable", BUSY, BUSY_FIELDS),
    "bug": (
        RuntimeError(f"unexpected {CLIENT}"),
        "internal_error",
        "The call failed.",
        {"retryable": True},
    ),
}


@pytest.mark.asyncio
@pytest.mark.parametrize("name", NAMES)
@pytest.mark.parametrize("case", list(FAILURES))
async def test_a_failure_is_rebuilt_from_its_code(dispatch, name, case) -> None:
    dispatch.raises, code, message, fields = FAILURES[case]
    with restricted():
        answer = await call(name)
    correlation_id = answer.pop("correlation_id", None)
    assert (correlation_id is not None) is (case in ("timeout", "dependency", "bug"))
    assert answer == {"status": "error", "error": code, "message": message, **fields}
    assert_own_words(json.dumps(answer))
    assert dispatch.handled == [name]


@pytest.mark.asyncio
async def test_the_failures_before_the_handler(dispatch) -> None:
    dispatch.rate.return_value = (False, 7, 7)
    with restricted():
        assert await call("search_memories") == {
            "status": "error",
            "error": "rate_limit_exceeded",
            "message": "The daily call limit is reached. It resets at midnight UTC.",
            "used_today": 7,
            "daily_limit": 7,
        }
        dispatch.rate.return_value = (True, 1, 7)
        for step, case in ((dispatch.slot, "slot"), (dispatch.capacity, "capacity")):
            from mcp_server.tools._errors import _tool_exception_response

            error, code, message, _fields = FAILURES[case]
            step.return_value = _tool_exception_response("recall", error)
            assert await call("search_memories") == {
                "status": "error",
                "error": code,
                "message": message,
            }
            step.return_value = None
        # An answer without a code: nothing of it is passed on.
        for text in ('{"message": "recall"}', "[]", "recall", '{"error": 5}'):
            dispatch.capacity.return_value = [TextContent(type="text", text=text)]
            answer = await call("search_memories")
            assert (answer["error"], answer["message"]) == ("internal_error", "The call failed.")
            assert_own_words(json.dumps(answer))
    assert dispatch.handled == []


def test_every_text_is_reached_by_a_case_above() -> None:
    here = {code for _exc, code, _message, _fields in FAILURES.values()}
    here |= {
        "rate_limit_exceeded",
        "invalid_argument",
        "context_not_prepared",
        "context_unavailable",
        "invalid_context_id_format",
        "invalid_memory_id_format",
    }
    assert set(MESSAGES) <= here


def test_the_definitions_and_the_instructions_name_only_the_six() -> None:
    assert_own_words(RESTRICTED_INSTRUCTIONS)
    for name in NAMES:
        assert name in RESTRICTED_INSTRUCTIONS
        assert_own_words(json.dumps(RESTRICTED_TOOLS[name].definition()))


@pytest.mark.asyncio
@DRIVERS
async def test_the_error_line_names_the_tool_and_nothing_of_the_call(
    drive, dispatch, capsys, caplog
) -> None:
    dispatch.raises = NotFoundException("Memory", "x")
    with patch("mcp_server.tools._errors.logger") as logger, restricted():
        await drive(b"", "tools/call", name="search_memories", arguments={"query": QUERY})
        await drive(b"", "tools/call", name="append_memory", arguments={"content": QUERY})
        await drive(b"", "tools/call", name="recall", arguments={"query": QUERY})
    lines = repr(logger.mock_calls)
    tools = [c.kwargs["tool"] for c in logger.info.call_args_list if c.args == ("mcp_tool_error",)]
    assert tools == ["search_memories", "append_memory", "recall"]
    printed = capsys.readouterr()
    for text in (lines, caplog.text, printed.out, printed.err):
        assert QUERY not in text
        assert CLIENT not in text


# ---------------------------------------------------------------------------
# What an append is made of
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("content", "summary"),
    [
        ("Buy milk", "Buy milk"),
        ("鍵", "鍵"),
        ("  \n Buy milk \n", "Buy milk"),
        ("x" * 500, "x" * 500),
        ("x" * 501, "x" * 499 + "…"),
        # Cut after the last sentence that fits.
        ("The key hangs in the hall. " * 30, ("The key hangs in the hall. " * 18).strip()),
        ("青い扉の鍵は玄関に掛かっています。" * 40, "青い扉の鍵は玄関に掛かっています。" * 29),
        # No sentence end: cut after the last word that fits.
        ("alpha beta gamma " * 40, "alpha beta gamma " * 28 + "alpha beta gamma…"),
        ("鍵" * 600, "鍵" * 499 + "…"),
    ],
)
def test_the_summary_made_from_the_content(content, summary) -> None:
    """Recorded results. They must not change: see ``derived_summary``."""
    assert derived_summary(content) == summary
    assert 1 <= len(summary) <= 500


def test_the_caller_scope_of_a_client() -> None:
    """Recorded: another value would separate a client from its earlier keys."""
    assert caller_scope_of("client-1") == "oc:5704de18fc6045e4d08c3a2611627956"


def test_the_append_request_differs_in_the_shortest_summary_only() -> None:
    fields = {"content": "c", "type": "note"}
    assert AppendRequest(summary="s", **fields).summary == "s"
    with pytest.raises(ValueError):
        RememberRequest(summary="s", **fields)
    with pytest.raises(ValueError):
        AppendRequest(summary="", **fields)
    ours, theirs = AppendRequest.model_json_schema(), RememberRequest.model_json_schema()
    assert ours["required"] == theirs["required"]
    changed = {k for k, v in ours["properties"].items() if v != theirs["properties"][k]}
    assert (set(ours["properties"]), changed) == (set(theirs["properties"]), {"summary"})
