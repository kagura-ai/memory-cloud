"""The capacity-over lock at the MCP dispatcher (#1941, #1954).

The per-tool check after authorization (resolver- and service-gated tools) is
pinned in ``test_capacity_resolver_gate.py``.
"""

from __future__ import annotations

import json
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch
from uuid import uuid4

import pytest

from mcp_server.tools import _build_registry, execute_tool_call
from mcp_server.tools import _capacity_gate as gate
from mcp_server.tools._capacity_gate import (
    CAPACITY_LOCK_ALLOWED_TOOLS,
    CAPACITY_LOCK_BLOCKED_TOOLS,
)
from utils.exceptions import CapacityLockedError


def _locked(**over: object) -> CapacityLockedError:
    fields: dict = {
        "memory_count": 1012,
        "memory_limit": 1000,
        "over_memories": 12,
        "used_bytes": 0,
        "storage_limit_bytes": 100 * 1024 * 1024,
        "over_bytes": 0,
        "cleanup_url": "https://app.example.test/workspace/settings/plan",
    }
    fields.update(over)
    return CapacityLockedError(**fields)


class TestTheClassification:
    def test_the_two_sets_cover_exactly_the_registry(self) -> None:
        """A new tool cannot ship without deciding whether a locked workspace keeps it."""
        registry = set(_build_registry())
        assert CAPACITY_LOCK_BLOCKED_TOOLS.isdisjoint(CAPACITY_LOCK_ALLOWED_TOOLS)
        classified = CAPACITY_LOCK_BLOCKED_TOOLS | CAPACITY_LOCK_ALLOWED_TOOLS
        assert classified == registry, (
            f"unclassified: {sorted(registry - classified)}; stale: {sorted(classified - registry)}"
        )

    @pytest.mark.parametrize(
        "tool",
        [
            "list",
            "list_contexts",
            "forget",
            "delete_context",
            "delete_file",
            "get_usage",
            "load_guardrails",
        ],
    )
    def test_the_cleanup_surface_stays_allowed(self, tool: str) -> None:
        assert tool in CAPACITY_LOCK_ALLOWED_TOOLS

    @pytest.mark.parametrize(
        "tool",
        [
            "recall",
            "reference",
            "explore",
            "load_pinned",
            "remember",
            "remember_batch",
            "update_memory",
            "create_context",
            "init_file_upload",
        ],
    )
    def test_search_and_saving_are_blocked(self, tool: str) -> None:
        assert tool in CAPACITY_LOCK_BLOCKED_TOOLS


def _ws(ws_id=None):
    return SimpleNamespace(id=ws_id or uuid4())


def _fake_db(workspaces=()) -> MagicMock:
    db = MagicMock()
    db.scalars = AsyncMock(return_value=MagicMock(all=lambda: list(workspaces)))
    return db


def _patch_db(db: MagicMock):
    async def _gen():
        yield db

    return patch("db.base.get_db", lambda: _gen())


def _payload(result) -> dict:
    return json.loads(result[0].text)


def _lock_obj():
    from services.capacity_lock import CapacityLock

    return CapacityLock(
        memory_count=1012,
        memory_limit=1000,
        over_memories=12,
        used_bytes=0,
        storage_limit_bytes=100 * 1024 * 1024,
        over_bytes=0,
        cleanup_url="https://app.example.test/workspace/settings/plan",
    )


def _locked_state():
    return patch("services.capacity_lock.capacity_lock_state", AsyncMock(return_value=_lock_obj()))


@pytest.fixture(autouse=True)
def _fresh_candidate_cache():
    gate.invalidate_capacity_candidate_cache()
    yield
    gate.invalidate_capacity_candidate_cache()


class TestTheSplit:
    def test_service_gated_tools_are_blocked_tools(self) -> None:
        assert gate.CAPACITY_LOCK_SERVICE_GATED_TOOLS <= CAPACITY_LOCK_BLOCKED_TOOLS


class TestTheDispatcher:
    @pytest.mark.asyncio
    async def test_a_blocked_tool_on_the_locked_session_workspace_is_refused(self) -> None:
        ws = uuid4()
        handler = AsyncMock()
        with (
            _patch_db(_fake_db([_ws(ws)])),
            _locked_state(),
            patch("mcp_server.tools._TOOL_REGISTRY", {**_build_registry(), "recall": handler}),
            patch("mcp_server.tools._check_rate_limit", AsyncMock(return_value=(True, 0, 9))),
        ):
            result = await execute_tool_call("recall", {"query": "q"}, "u1", ws)

        handler.assert_not_awaited()
        body = _payload(result)
        assert body["error"] == "capacity_locked"
        assert body["gate"] == "capacity"
        assert body["over_memories"] == 12
        assert body["cleanup_url"] == "https://app.example.test/workspace/settings/plan"
        assert "12 memories" in body["help"]
        assert "forget" in body["help"]

    @pytest.mark.asyncio
    async def test_an_allowed_tool_never_touches_the_lock(self) -> None:
        db = _fake_db([_ws()])
        with _patch_db(db), _locked_state():
            assert await gate.capacity_lock_refusal("forget", {}, uuid4()) is None
        db.scalars.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_a_service_gated_tool_with_an_argument_target_is_left_to_the_service(
        self,
    ) -> None:
        """CSO F3: the post-authorization service check answers instead."""
        db = _fake_db([_ws()])
        with _patch_db(db), _locked_state():
            for tool in ("recall", "remember", "update_memory", "complete_file_upload"):
                args = (
                    {"file_id": str(uuid4())}
                    if tool == "complete_file_upload"
                    else {"context_id": str(uuid4())}
                )
                assert await gate.capacity_lock_refusal(tool, args, uuid4()) is None
        db.scalars.assert_not_awaited()

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        "tool",
        sorted(gate.CAPACITY_LOCK_SERVICE_GATED_TOOLS | gate.CAPACITY_LOCK_RESOLVER_GATED_TOOLS),
    )
    async def test_a_gated_tool_naming_its_target_opens_no_session(self, tool) -> None:
        """#1954: the check after authorization answers — a caller who may not
        reach the target gets the handler's not-found, never the lock."""
        opened = []

        def _get_db():
            opened.append(True)
            raise AssertionError("no session for a target named in the arguments")

        args = (
            {"file_id": str(uuid4())}
            if tool == "complete_file_upload"
            else {"workspace_id": str(uuid4())}
            if tool == "init_file_upload"
            else {"source_context_id": str(uuid4()), "target_context_id": str(uuid4())}
            if tool == "merge_contexts"
            else {"report_id": str(uuid4())}
            if tool in ("get_sleep_report", "rollback_sleep_run")
            else {"context_id": str(uuid4())}
        )
        with patch("db.base.get_db", _get_db):
            assert await gate.capacity_lock_refusal(tool, args, uuid4()) is None
        assert opened == []

    @pytest.mark.asyncio
    async def test_restore_memory_by_memory_id_is_left_to_the_service(self) -> None:
        """#3216: restore_memory without context_id restores the memory where
        it lives; its service checks that workspace after authorization, so a
        locked session workspace must not refuse it here."""

        opened = []

        def _get_db():
            # The gate fails open on an error, so record the call as well.
            opened.append(True)
            raise AssertionError("no session for a memory id restore_memory resolves")

        with patch("db.base.get_db", _get_db):
            args = {"memory_id": str(uuid4())}
            assert await gate.capacity_lock_refusal("restore_memory", args, uuid4()) is None
        assert opened == []

    @pytest.mark.asyncio
    @pytest.mark.parametrize("args", [{}, {"memory_id": "not-a-uuid"}])
    async def test_restore_memory_without_a_memory_id_checks_the_session(self, args) -> None:
        ws = uuid4()
        with _patch_db(_fake_db([_ws(ws)])), _locked_state():
            refusal = await gate.capacity_lock_refusal("restore_memory", args, ws)
        assert refusal is not None and _payload(refusal)["error"] == "capacity_locked"

    @pytest.mark.asyncio
    @pytest.mark.parametrize("tool", ["update_memory", "reference", "feedback"])
    async def test_a_memory_id_names_a_target_only_for_restore_memory(self, tool) -> None:
        """Other tools take memory_id inside a context they resolve; a memory
        id alone is no target for them."""
        ws = uuid4()
        with _patch_db(_fake_db([_ws(ws)])), _locked_state():
            refusal = await gate.capacity_lock_refusal(tool, {"memory_id": str(uuid4())}, ws)
        assert refusal is not None and _payload(refusal)["error"] == "capacity_locked"

    @pytest.mark.asyncio
    @pytest.mark.parametrize("locked_ws", [True, False])
    async def test_the_session_generator_is_closed_on_every_path(self, locked_ws) -> None:
        """Refusal (raise) and pass (return) both release the session at once."""
        closed = []

        async def _gen():
            try:
                yield _fake_db([_ws()])
            finally:
                closed.append(True)

        state = AsyncMock(return_value=_lock_obj() if locked_ws else None)
        with (
            patch("db.base.get_db", lambda: _gen()),
            patch("services.capacity_lock.capacity_lock_state", state),
        ):
            result = await gate.capacity_lock_refusal("recall", {}, uuid4())
        assert (result is not None) is locked_ws
        assert closed == [True]

    @pytest.mark.asyncio
    async def test_one_query_filtered_to_candidates(self) -> None:
        """Hot path: a paid session workspace costs one lookup and nothing else."""
        from sqlalchemy.dialects import postgresql

        ws = uuid4()
        db = _fake_db([])
        state = AsyncMock()
        with _patch_db(db), patch("services.capacity_lock.capacity_lock_state", state):
            assert await gate.capacity_lock_refusal("recall_series", {}, ws) is None
        db.scalars.assert_awaited_once()
        sql = str(db.scalars.await_args.args[0].compile(dialect=postgresql.dialect()))
        assert "workspaces.id =" in sql
        assert "workspaces.plan_name =" in sql
        assert "workspaces.entitlement_source =" in sql
        state.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_a_non_candidate_session_workspace_is_cached(self) -> None:
        """A paid session workspace opens no database session on the next call."""
        ws = uuid4()
        db = _fake_db([])
        opened = 0

        async def _gen():
            nonlocal opened
            opened += 1
            yield db

        with patch("db.base.get_db", lambda: _gen()):
            assert await gate.capacity_lock_refusal("recall", {}, ws) is None
            assert await gate.capacity_lock_refusal("remember", {}, ws) is None
        assert opened == 1

    @pytest.mark.asyncio
    async def test_the_cache_expires(self, monkeypatch) -> None:
        ws = uuid4()
        gate._remember_not_candidate(ws)
        assert gate._known_not_candidate(ws)
        monkeypatch.setattr(gate.time, "monotonic", lambda: 10**12)
        assert not gate._known_not_candidate(ws)

    @pytest.mark.asyncio
    async def test_an_infrastructure_error_fails_open(self) -> None:
        db = MagicMock()
        db.scalars = AsyncMock(side_effect=RuntimeError("db down"))
        with _patch_db(db):
            assert await gate.capacity_lock_refusal("recall", {}, uuid4()) is None


class TestTheServiceRefusalKeepsTheCode:
    def test_a_handler_legacy_code_does_not_hide_the_lock(self) -> None:
        from mcp_server.tools._errors import describe_tool_exception

        failure = describe_tool_exception("remember", _locked(), error="remember_error")
        body = json.loads(failure.response()[0].text)
        assert body["error"] == "capacity_locked"
        assert body["gate"] == "capacity"


class TestArgumentNames:
    def test_every_target_arg_name_is_in_a_blocked_tools_schema(self) -> None:
        """No dead or misnamed argument in the gate's vocabulary."""
        from mcp_server.tools._definitions import get_tool_definitions

        props = {
            d["name"]: set(d["inputSchema"].get("properties", {}))
            for d in get_tool_definitions()
            if d["name"] in CAPACITY_LOCK_BLOCKED_TOOLS
        }
        names = (
            gate._CONTEXT_ARGS
            + gate._CONTEXT_LIST_ARGS
            + gate._WORKSPACE_ARGS
            + gate._FILE_ARGS
            + gate._REPORT_ARGS
        )
        for name in names:
            assert any(name in p for p in props.values()), name

    def test_every_context_argument_of_a_blocked_tool_is_read(self) -> None:
        """A context-naming argument the gate ignored would skip the target."""
        from mcp_server.tools._definitions import get_tool_definitions

        known = set(gate._CONTEXT_ARGS + gate._CONTEXT_LIST_ARGS)
        for d in get_tool_definitions():
            if d["name"] not in CAPACITY_LOCK_BLOCKED_TOOLS:
                continue
            for prop in d["inputSchema"].get("properties", {}):
                if prop.endswith(("context_id", "context_ids")):
                    assert prop in known, (d["name"], prop)

    def test_a_memory_id_target_tool_is_service_gated_and_takes_the_argument(self) -> None:
        """A memory id skips both dispatcher gates, so the service must check
        the memory's own workspace (lock and slot) after authorization."""
        from mcp_server.tools._definitions import get_tool_definitions

        props = {
            d["name"]: set(d["inputSchema"].get("properties", {})) for d in get_tool_definitions()
        }
        assert gate._MEMORY_TARGET_TOOLS <= gate.CAPACITY_LOCK_SERVICE_GATED_TOOLS
        for tool in gate._MEMORY_TARGET_TOOLS:
            assert set(gate._MEMORY_ARGS) <= props[tool], tool

    def test_edge_endpoints_are_memory_ids_not_contexts(self) -> None:
        ctx = uuid4()
        targets, _, _ = gate._argument_targets(
            {"context_id": str(ctx), "source_id": str(uuid4()), "target_id": str(uuid4())}
        )
        assert targets == {ctx}

    def test_merge_contexts_names_both_contexts(self) -> None:
        a, b = uuid4(), uuid4()
        targets, _, _ = gate._argument_targets(
            {"source_context_id": str(a), "target_context_id": str(b)}
        )
        assert targets == {a, b}
