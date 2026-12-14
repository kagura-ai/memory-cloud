"""The ``denies`` level of the access-event writer (#3165, PR 1b).

One deny row per refused request (the request claim), the per-account deny
cap with its marker row, and the shape of :func:`emit_request_deny` rows.
The recorder is mocked; the integration tests write real rows.
"""

from __future__ import annotations

import asyncio
import uuid
from contextlib import ExitStack
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import pytest

from auth.history_principal import set_history_principal
from services import memory_access_event_writer as writer
from services.memory_access_event_writer import (
    DENY_CAP_PER_WINDOW,
    emit_memory_access_event,
    emit_request_deny,
    reset_request_deny_claim,
)

WRITER = "services.memory_access_event_writer"
WS = uuid.uuid4()
AGENT_ID = uuid.uuid4()


@pytest.fixture(autouse=True)
def _clean_principal():
    set_history_principal()
    yield
    set_history_principal()


def _patches(stack: ExitStack, *, level: str = "denies", scope=None) -> AsyncMock:
    recorder = AsyncMock()
    stack.enter_context(patch(f"{WRITER}.people_level", return_value=level))
    stack.enter_context(patch("auth.agent_scope.get_agent_scope", return_value=scope))
    stack.enter_context(patch("api.correlation.get_correlation", return_value=None))
    stack.enter_context(patch(f"{WRITER}.record_memory_access_event", new=recorder))
    return recorder


def _agent_scope():
    return SimpleNamespace(agent_id=AGENT_ID, workspace_id=WS, key_prefix="kagura_ab")


class TestDeniesLevel:
    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        "operation,outcome,written",
        [
            ("recall", "success", False),
            ("reference", "success", False),
            ("list", "partial", False),
            ("reference", "denied", True),
            ("forget", "denied", True),
            ("export", "success", True),
            ("export", "denied", True),
        ],
    )
    async def test_only_refusals_and_exports(self, operation, outcome, written):
        set_history_principal("session", session_ref="s" * 32)
        with ExitStack() as stack:
            recorder = _patches(stack)
            await emit_memory_access_event(
                operation=operation,
                outcome=outcome,
                workspace_id=WS,
                user_id="person-1",
                attribute_to_caller=outcome == "denied",
            )
        assert recorder.await_count == (1 if written else 0)


class TestOneDenyPerRequest:
    @pytest.mark.asyncio
    async def test_person_second_deny_in_a_request_is_not_written(self):
        set_history_principal("api_key", credential_id="akey_x")
        with ExitStack() as stack:
            recorder = _patches(stack)
            await emit_request_deny("reference", "person-1", access="read", memory_id=uuid.uuid4())
            await emit_request_deny("reference", "person-1", access="read", memory_id=uuid.uuid4())
        assert recorder.await_count == 1

    @pytest.mark.asyncio
    async def test_agent_gate_then_operation_site_writes_one_row(self):
        with ExitStack() as stack:
            recorder = _patches(stack, scope=_agent_scope())
            await emit_request_deny("update", "u", access="write", memory_id=uuid.uuid4())
            await emit_request_deny("update", "u", access="write", memory_id=uuid.uuid4())
        assert recorder.await_count == 1

    @pytest.mark.asyncio
    async def test_success_rows_do_not_take_the_claim(self):
        set_history_principal("session")
        with ExitStack() as stack:
            recorder = _patches(stack)
            await emit_memory_access_event(
                operation="export", outcome="success", workspace_id=WS, user_id="p"
            )
            await emit_request_deny("export", "p", access="read", context_id=uuid.uuid4())
        assert recorder.await_count == 2

    @pytest.mark.asyncio
    async def test_each_request_has_its_own_claim(self):
        set_history_principal("session")
        with ExitStack() as stack:
            recorder = _patches(stack)

            async def _request():
                reset_request_deny_claim()  # what the middleware / MCP auth does
                await emit_request_deny("reference", "p", access="read", memory_id=uuid.uuid4())

            await asyncio.create_task(_request())
            await asyncio.create_task(_request())
        assert recorder.await_count == 2

    @pytest.mark.asyncio
    async def test_the_claim_is_shared_with_child_tasks(self):
        # asyncio.wait_for runs its coroutine in a task with a copy of the
        # context (Python 3.11): a claim taken there still holds for the
        # request, in the parent and in the next child.
        set_history_principal("session")
        reset_request_deny_claim()
        with ExitStack() as stack:
            recorder = _patches(stack)
            for _ in range(3):
                await asyncio.wait_for(
                    emit_request_deny("forget", "p", access="write", memory_id=uuid.uuid4()),
                    timeout=5,
                )
            await emit_request_deny("forget", "p", access="write", memory_id=uuid.uuid4())
        assert recorder.await_count == 1
        assert writer._claim_request_deny() is False

    @pytest.mark.asyncio
    async def test_reset_frees_the_claim(self):
        set_history_principal("session")
        with ExitStack() as stack:
            recorder = _patches(stack)
            await emit_request_deny("reference", "p", access="read", memory_id=uuid.uuid4())
            reset_request_deny_claim()
            await emit_request_deny("reference", "p", access="read", memory_id=uuid.uuid4())
        assert recorder.await_count == 2

    @pytest.mark.asyncio
    async def test_off_takes_no_claim(self):
        # At ``off`` a person's refusal returns before the claim: nothing to undo.
        set_history_principal("session")
        with ExitStack() as stack:
            recorder = _patches(stack, level="off")
            await emit_request_deny("reference", "p", access="read", memory_id=uuid.uuid4())
        recorder.assert_not_awaited()
        assert writer._claim_request_deny() is True


class TestDenyCap:
    async def _refusals(self, n: int, user_id: str = "p") -> None:
        for _ in range(n):
            reset_request_deny_claim()
            await emit_request_deny("reference", user_id, access="read", memory_id=uuid.uuid4())

    @pytest.mark.asyncio
    async def test_marker_row_then_nothing(self):
        set_history_principal("session")
        with ExitStack() as stack:
            recorder = _patches(stack)
            await self._refusals(DENY_CAP_PER_WINDOW + 5)
        assert recorder.await_count == DENY_CAP_PER_WINDOW + 1
        rows = [c.kwargs["event_metadata"] for c in recorder.await_args_list]
        assert not any("deny_rows_capped" in m for m in rows[:-1])
        assert rows[-1]["deny_rows_capped"] is True
        assert "requested_memory_id" in rows[-1]

    @pytest.mark.asyncio
    async def test_cap_is_per_account(self):
        set_history_principal("session")
        with ExitStack() as stack:
            recorder = _patches(stack)
            await self._refusals(DENY_CAP_PER_WINDOW + 3, user_id="p1")
            before = recorder.await_count
            await self._refusals(2, user_id="p2")
        assert recorder.await_count == before + 2

    @pytest.mark.asyncio
    async def test_window_slides(self):
        set_history_principal("session")
        clock = [1000.0]
        with ExitStack() as stack:
            recorder = _patches(stack)
            stack.enter_context(patch(f"{WRITER}.time.monotonic", side_effect=lambda: clock[0]))
            await self._refusals(DENY_CAP_PER_WINDOW + 3)
            assert recorder.await_count == DENY_CAP_PER_WINDOW + 1
            clock[0] += writer.DENY_CAP_WINDOW_S + 1
            await self._refusals(1)
        assert recorder.await_count == DENY_CAP_PER_WINDOW + 2
        assert "deny_rows_capped" not in recorder.await_args.kwargs["event_metadata"]

    @pytest.mark.asyncio
    async def test_one_marker_per_window_under_a_sustained_flood(self):
        # One refusal a second for a minute, then a flood: every 60 s window
        # holds at most DENY_CAP_PER_WINDOW rows plus one marker row.
        set_history_principal("session")
        clock = [1000.0]
        times: list[tuple[float, bool]] = []
        with ExitStack() as stack:
            recorder = _patches(stack)
            stack.enter_context(patch(f"{WRITER}.time.monotonic", side_effect=lambda: clock[0]))

            async def _record(**kw):
                times.append((clock[0], "deny_rows_capped" in (kw["event_metadata"] or {})))

            recorder.side_effect = _record
            for _ in range(60):
                await self._refusals(1)
                clock[0] += 1.0
            for _ in range(240 * 20):
                await self._refusals(1)
                clock[0] += 0.05
        end = clock[0]
        start = 1000.0
        while start + writer.DENY_CAP_WINDOW_S <= end:
            in_window = [m for t, m in times if start <= t < start + writer.DENY_CAP_WINDOW_S]
            assert len(in_window) <= DENY_CAP_PER_WINDOW + 1, start
            assert sum(in_window) <= 1, start
            start += 5.0
        # The flood is still answered: rows keep coming, one marker a minute.
        flood_minutes = [(t, m) for t, m in times if t >= 1060.0 + writer.DENY_CAP_WINDOW_S]
        assert flood_minutes and any(m for _, m in flood_minutes)

    @pytest.mark.asyncio
    async def test_agents_are_capped_per_agent(self):
        with ExitStack() as stack:
            recorder = _patches(stack, scope=_agent_scope())
            await self._refusals(DENY_CAP_PER_WINDOW + 4, user_id="u")
        assert recorder.await_count == DENY_CAP_PER_WINDOW + 1
        assert recorder.await_args.kwargs["event_metadata"]["deny_rows_capped"] is True


class TestRequestDenyShape:
    @pytest.mark.asyncio
    async def test_memory_deny_holds_the_memory_id_and_access_only(self):
        set_history_principal(
            "api_key", credential_id="akey_y", key_prefix="kagura_p", scope_workspace_id=WS
        )
        mid = uuid.uuid4()
        with ExitStack() as stack:
            recorder = _patches(stack)
            await emit_request_deny(
                "update", "p", access="write", memory_id=mid, context_id=uuid.uuid4()
            )
        kw = recorder.await_args.kwargs
        assert kw["event_metadata"] == {"requested_memory_id": str(mid), "access": "write"}
        assert kw["outcome"] == "denied"
        assert kw["policy_decision"] == "rbac_denied"
        assert kw["context_id"] is None and kw["memory_id"] is None
        assert kw["workspace_id"] is None  # the caller's scope, never the target's
        assert kw["caller_scope_workspace_id"] == WS

    @pytest.mark.asyncio
    async def test_context_deny_holds_the_named_context(self):
        set_history_principal("oauth", client_id="client-1")
        cid = uuid.uuid4()
        with ExitStack() as stack:
            recorder = _patches(stack)
            await emit_request_deny("recall", "p", access="read", context_id=cid)
        kw = recorder.await_args.kwargs
        assert kw["event_metadata"] == {"requested_context_id": str(cid), "access": "read"}
        assert kw["principal_type"] == "oauth"

    @pytest.mark.asyncio
    async def test_agent_deny_is_in_the_key_workspace(self):
        mid = uuid.uuid4()
        with ExitStack() as stack:
            recorder = _patches(stack, scope=_agent_scope())
            await emit_request_deny("reference", "u", access="read", memory_id=mid)
        kw = recorder.await_args.kwargs
        assert kw["workspace_id"] == WS
        assert kw["agent_id"] == AGENT_ID
        assert kw["event_metadata"] == {"requested_memory_id": str(mid), "access": "read"}

    @pytest.mark.asyncio
    async def test_never_raises(self):
        with patch(f"{WRITER}.emit_memory_access_event", side_effect=RuntimeError("boom")):
            await emit_request_deny("reference", "p", access="read", memory_id=uuid.uuid4())
