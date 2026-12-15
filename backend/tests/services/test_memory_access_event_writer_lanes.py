"""The ``all`` level and the read-lane rows of the access-event writer (#3165, PR 2).

:func:`emit_read_success` writes a lane's success row for people at ``all``
and for agent-bound traffic only with ``MEMORY_ACCESS_EVENTS_AGENT_READ_LANES``
(D10). :func:`emit_memory_access_event` with ``more_contexts`` writes one row
per searched context of a cross-context recall in one write. The recorder is
mocked here; the integration tests write real rows.
"""

from __future__ import annotations

import uuid
from contextlib import ExitStack
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import pytest

from auth.history_principal import set_history_principal
from services.memory_access_event_writer import (
    ContextRow,
    emit_memory_access_event,
    emit_read_success,
)

WRITER = "services.memory_access_event_writer"
WS = uuid.uuid4()
CTX = uuid.uuid4()
AGENT_ID = uuid.uuid4()


@pytest.fixture(autouse=True)
def _clean_principal():
    set_history_principal()
    yield
    set_history_principal()


def _patches(stack: ExitStack, *, level: str = "all", scope=None, lanes: bool = False) -> AsyncMock:
    recorder = AsyncMock()
    stack.enter_context(patch(f"{WRITER}.people_level", return_value=level))
    stack.enter_context(patch(f"{WRITER}.agent_read_lanes_on", return_value=lanes))
    stack.enter_context(patch("auth.agent_scope.get_agent_scope", return_value=scope))
    stack.enter_context(patch("api.correlation.get_correlation", return_value=None))
    stack.enter_context(patch(f"{WRITER}.record_memory_access_event", new=recorder))
    return recorder


def _agent_scope():
    return SimpleNamespace(agent_id=AGENT_ID, workspace_id=WS, key_prefix="kagura_ab")


async def _list_row(**kw) -> None:
    await emit_read_success(
        "list",
        workspace_id=WS,
        user_id="person-1",
        context_id=CTX,
        result_count=3,
        latency_ms=7,
        **kw,
    )


class TestPeopleLevels:
    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        ("level", "written"), [("off", False), ("denies", False), ("all", True)]
    )
    async def test_a_lane_row_is_written_at_all_only(self, level, written):
        set_history_principal("session", session_ref="s" * 32)
        with ExitStack() as stack:
            recorder = _patches(stack, level=level)
            await _list_row(lane="memory_list")
        assert recorder.await_count == (1 if written else 0)

    @pytest.mark.asyncio
    async def test_the_agent_lane_setting_does_not_gate_people(self):
        set_history_principal("oauth", client_id="client-x")
        with ExitStack() as stack:
            recorder = _patches(stack, level="all", lanes=False)
            await _list_row()
        assert recorder.await_count == 1

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        "operation",
        [
            "recall",
            "reference",
            "remember",
            "update",
            "forget",
            "load_pinned",
            "load_guardrails",
            "feedback",
            "bootstrap",
            "export",
        ],
    )
    async def test_all_writes_every_existing_operation(self, operation):
        """D3: ``all`` records every operation of the vocabulary, writes too."""
        set_history_principal("api_key", credential_id="akey_1", key_prefix="kagura_p1")
        with ExitStack() as stack:
            recorder = _patches(stack, level="all")
            await emit_memory_access_event(
                operation=operation,
                outcome="success",
                workspace_id=WS,
                user_id="person-1",
                context_id=CTX,
            )
        recorder.assert_awaited_once()
        kw = recorder.await_args.kwargs
        assert kw["operation"] == operation
        assert kw["workspace_id"] == WS
        assert kw["credential_id"] == "akey_1"
        assert kw["require_live_user"] is True

    @pytest.mark.asyncio
    async def test_row_fields(self):
        set_history_principal("session", session_ref="r" * 32)
        with ExitStack() as stack:
            recorder = _patches(stack)
            await _list_row(lane="memory_list", extra={"has_q": True}, context_private=False)
        kw = recorder.await_args.kwargs
        assert kw["operation"] == "list"
        assert kw["outcome"] == "success"
        assert kw["workspace_id"] == WS
        assert kw["context_id"] == CTX
        assert kw["result_count"] == 3
        assert kw["latency_ms"] == 7
        assert kw["context_private"] is False
        assert kw["principal_type"] == "session"
        assert kw["auth_session_ref"] == "r" * 32
        assert kw["event_metadata"] == {"lane": "memory_list", "has_q": True}
        assert kw["query_hash"] is None

    @pytest.mark.asyncio
    async def test_no_lane_no_metadata(self):
        set_history_principal("session", session_ref="r" * 32)
        with ExitStack() as stack:
            recorder = _patches(stack)
            await _list_row()
        assert recorder.await_args.kwargs["event_metadata"] is None

    @pytest.mark.asyncio
    async def test_partial_outcome(self):
        set_history_principal("session", session_ref="r" * 32)
        with ExitStack() as stack:
            recorder = _patches(stack)
            await emit_read_success(
                "bootstrap",
                workspace_id=WS,
                user_id="person-1",
                context_id=CTX,
                result_count=0,
                outcome="partial",
            )
        assert recorder.await_args.kwargs["outcome"] == "partial"

    @pytest.mark.asyncio
    async def test_caller_scope_row(self):
        """The list across every context: no context, the caller's scope."""
        scope_ws = uuid.uuid4()
        set_history_principal("api_key", credential_id="akey_2", scope_workspace_id=scope_ws)
        with ExitStack() as stack:
            recorder = _patches(stack)
            await emit_read_success(
                "list",
                workspace_id=None,
                user_id="person-1",
                context_id=None,
                result_count=0,
                lane="memory_list_all",
                attribute_to_caller=True,
            )
        kw = recorder.await_args.kwargs
        assert kw["workspace_id"] is None
        assert kw["caller_scope_workspace_id"] == scope_ws
        assert kw["context_id"] is None

    @pytest.mark.asyncio
    @pytest.mark.parametrize("agent", [False, True])
    async def test_more_contexts_ride_the_lane_row(self, agent):
        """A lane row over several contexts of one workspace writes them together."""
        other = ContextRow(
            context_id=uuid.uuid4(), result_count=2, event_metadata={"lane": "memory_list_all"}
        )
        set_history_principal("session", session_ref="r" * 32)
        with ExitStack() as stack:
            recorder = _patches(stack, scope=_agent_scope() if agent else None, lanes=True)
            await emit_read_success(
                "list",
                workspace_id=WS,
                user_id="person-1",
                context_id=CTX,
                result_count=1,
                lane="memory_list_all",
                more_contexts=(other,),
            )
        kw = recorder.await_args.kwargs
        assert (kw["workspace_id"], kw["context_id"], kw["result_count"]) == (WS, CTX, 1)
        assert kw["more_contexts"] == (other,)


class TestAgentReadLanes:
    @pytest.mark.asyncio
    @pytest.mark.parametrize(("lanes", "written"), [(False, False), (True, True)])
    @pytest.mark.parametrize("level", ["off", "all"])
    async def test_agent_lane_row_follows_the_lane_setting(self, lanes, written, level):
        set_history_principal("api_key", credential_id="akey_a", key_prefix="kagura_ab")
        with ExitStack() as stack:
            recorder = _patches(stack, level=level, scope=_agent_scope(), lanes=lanes)
            await _list_row(lane="memory_list")
        assert recorder.await_count == (1 if written else 0)
        if written:
            kw = recorder.await_args.kwargs
            assert kw["agent_id"] == AGENT_ID
            assert kw["event_metadata"] == {"lane": "memory_list"}

    @pytest.mark.asyncio
    async def test_agent_lane_settings_read_once_per_row_and_not_for_people_at_off(self):
        """At ``off`` a person's lane row costs no lane-setting read."""
        set_history_principal("session", session_ref="s" * 32)
        with ExitStack() as stack:
            recorder = _patches(stack, level="off")
            lanes = stack.enter_context(
                patch(f"{WRITER}.agent_read_lanes_on", side_effect=AssertionError("read"))
            )
            await _list_row()
        recorder.assert_not_awaited()
        lanes.assert_not_called()

    @pytest.mark.asyncio
    async def test_existing_agent_rows_ignore_the_lane_setting(self):
        """recall, reference, load_pinned ... are written for agents as before."""
        with ExitStack() as stack:
            recorder = _patches(stack, level="off", scope=_agent_scope(), lanes=False)
            await emit_memory_access_event(
                operation="recall",
                outcome="success",
                workspace_id=WS,
                user_id="owner-1",
                context_id=CTX,
            )
        recorder.assert_awaited_once()


class TestNeverRaises:
    @pytest.mark.asyncio
    async def test_a_failing_emit_is_logged_not_raised(self):
        set_history_principal("session", session_ref="s" * 32)
        with (
            patch(f"{WRITER}.people_level", return_value="all"),
            patch(f"{WRITER}.emit_memory_access_event", AsyncMock(side_effect=RuntimeError)),
            patch(f"{WRITER}.logger.error") as error,
        ):
            await _list_row()
        assert error.call_args.args[0] == "memory_access_event_write_failed"
        assert error.call_args.kwargs["error_type"] == "RuntimeError"


class TestMoreContexts:
    @pytest.mark.asyncio
    @pytest.mark.parametrize("who", ["person", "agent"])
    async def test_rows_of_the_other_contexts_ride_the_same_write(self, who):
        other = uuid.uuid4()
        set_history_principal("api_key", credential_id="akey_x", key_prefix="kagura_ab")
        scope = _agent_scope() if who == "agent" else None
        more = (ContextRow(context_id=other, result_count=1, event_metadata={"x": 1}),)
        with ExitStack() as stack:
            recorder = _patches(stack, level="all", scope=scope)
            await emit_memory_access_event(
                operation="recall",
                outcome="success",
                workspace_id=WS,
                user_id="u-1",
                context_id=CTX,
                result_count=2,
                query="what",
                more_contexts=more,
            )
        recorder.assert_awaited_once()
        kw = recorder.await_args.kwargs
        assert kw["context_id"] == CTX
        assert kw["more_contexts"] == more
