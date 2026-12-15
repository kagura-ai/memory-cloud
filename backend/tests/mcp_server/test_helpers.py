"""Tests for MCP tool helper functions."""

import asyncio
import json
import time
from unittest.mock import AsyncMock, MagicMock, patch
from uuid import UUID, uuid4

import pytest

from mcp_server.tools._helpers import (
    _context_response_fields,
    _error_response,
    _log_tool_usage,
    _resolve_context_id,
    _success_response,
    _validate_memory_id,
    deferred_tool_usage,
    reset_mcp_charge_workspace,
    set_mcp_charge_workspace,
)


class TestSuccessResponse:
    """Test _success_response helper."""

    def test_basic_response(self):
        """Test basic success response format."""
        result = _success_response(message="ok")
        assert len(result) == 1
        data = json.loads(result[0].text)
        assert data["status"] == "success"
        assert data["message"] == "ok"

    def test_multiple_fields(self):
        """Test success response with multiple fields."""
        result = _success_response(memory_id="abc", count=5)
        data = json.loads(result[0].text)
        assert data["status"] == "success"
        assert data["memory_id"] == "abc"
        assert data["count"] == 5


class TestErrorResponse:
    """Test _error_response helper."""

    def test_basic_error(self):
        """Test basic error response format."""
        result = _error_response("not_found", "Memory not found")
        assert len(result) == 1
        data = json.loads(result[0].text)
        assert data["status"] == "error"
        assert data["error"] == "not_found"
        assert data["message"] == "Memory not found"

    def test_error_with_extra_fields(self):
        """Test error response with extra fields."""
        result = _error_response("invalid", "Bad input", help="Use recall() first")
        data = json.loads(result[0].text)
        assert data["help"] == "Use recall() first"


class TestContextResponseFields:
    """Test _context_response_fields helper."""

    def test_none_context(self):
        """Test with None context."""
        fields = _context_response_fields(None)
        assert fields["context_id"] is None
        assert fields["context_name"] is None

    def test_valid_context(self):
        """Test with valid context object."""
        ctx = type(
            "Ctx",
            (),
            {
                "id": uuid4(),
                "name": "test-ctx",
                "display_name": "Test Context",
                "is_private": False,
                "is_locked": False,
            },
        )()
        fields = _context_response_fields(ctx)
        assert fields["context_id"] == str(ctx.id)
        assert fields["context_name"] == "test-ctx"
        assert fields["context_display_name"] == "Test Context"
        assert fields["context_is_private"] is False
        assert fields["context_is_locked"] is False


class TestResolveContextId:
    """Test _resolve_context_id helper."""

    def test_valid_uuid(self):
        """Test with valid UUID string."""
        uid = str(uuid4())
        result = _resolve_context_id(uid)
        assert isinstance(result, UUID)
        assert str(result) == uid

    def test_invalid_uuid(self):
        """Test with invalid UUID string."""
        with pytest.raises(ValueError, match="Invalid context_id format"):
            _resolve_context_id("not-a-uuid")

    def test_empty_string(self):
        """Test with empty string."""
        with pytest.raises(ValueError, match="Invalid context_id format"):
            _resolve_context_id("")

    def test_none_value(self):
        """Test with None."""
        with pytest.raises(ValueError, match="Invalid context_id format"):
            _resolve_context_id(None)


class TestValidateMemoryId:
    """Test _validate_memory_id helper."""

    def test_valid_memory_id(self):
        """Test with valid memory_id."""
        uid = str(uuid4())
        result, error = _validate_memory_id({"memory_id": uid}, "reference")
        assert result == UUID(uid)
        assert error is None

    def test_missing_memory_id(self):
        """Test with missing memory_id."""
        result, error = _validate_memory_id({}, "reference")
        assert result is None
        assert error is not None
        data = json.loads(error[0].text)
        assert data["error"] == "memory_id_required"

    def test_invalid_memory_id(self):
        """Test with invalid memory_id format."""
        result, error = _validate_memory_id({"memory_id": "bad"}, "reference")
        assert result is None
        assert error is not None
        data = json.loads(error[0].text)
        assert data["error"] == "invalid_memory_id_format"


class TestLogToolUsageAttribution:
    """#1228: cross-context recall bills ONE quota unit (the single
    UsageStats row under the primary context) but must record diagnostic
    read-attribution rows for every ADDITIONAL listed context in the
    separate context_read_attributions table — structurally invisible to
    every UsageStats row-count consumer (quota, workspace analytics)."""

    def _fake_db_env(self):
        session = AsyncMock()
        session.add = MagicMock()  # sync method on AsyncSession

        async def fake_get_db():
            yield session

        return session, fake_get_db

    @pytest.mark.asyncio
    async def test_attribution_rows_written_for_additional_contexts(self):
        session, fake_get_db = self._fake_db_env()
        primary, extra_1, extra_2 = uuid4(), uuid4(), uuid4()
        log_usage_mock = AsyncMock()

        with (
            patch("db.base.get_db", new=fake_get_db),
            patch("utils.usage_logger.log_usage", new=log_usage_mock),
        ):
            await _log_tool_usage(
                AsyncMock(),
                "user-1",
                "recall",
                time.time(),
                200,
                primary,
                None,
                attributed_context_ids=[extra_1, extra_2],
            )

        # Exactly ONE billable UsageStats row, under the primary context.
        log_usage_mock.assert_awaited_once()
        assert log_usage_mock.await_args.kwargs["context_id"] == str(primary)
        # One attribution row per ADDITIONAL context, none for the primary.
        added = [call.args[0] for call in session.add.call_args_list]
        assert len(added) == 2
        assert {row.context_id for row in added} == {extra_1, extra_2}
        assert all(row.endpoint == "mcp:recall" for row in added)
        assert all(row.user_id == "user-1" for row in added)
        session.commit.assert_awaited()

    @pytest.mark.asyncio
    async def test_no_attribution_rows_by_default(self):
        """Single-context calls (the overwhelming majority) are unchanged:
        one UsageStats row, zero attribution rows."""
        session, fake_get_db = self._fake_db_env()
        log_usage_mock = AsyncMock()

        with (
            patch("db.base.get_db", new=fake_get_db),
            patch("utils.usage_logger.log_usage", new=log_usage_mock),
        ):
            await _log_tool_usage(AsyncMock(), "user-1", "recall", time.time(), 200, uuid4(), None)

        log_usage_mock.assert_awaited_once()
        session.add.assert_not_called()

    @pytest.mark.asyncio
    async def test_no_attribution_when_billable_row_failed(self):
        """#1228 review: log_usage swallows its own insert failure — if the
        billable UsageStats row was NOT written, attribution rows must not
        be written either, or reads count on the secondaries while the
        primary's read is invisible (the mirror image of the false-WARN
        this table exists to fix)."""
        session, fake_get_db = self._fake_db_env()
        log_usage_mock = AsyncMock(return_value=False)

        with (
            patch("db.base.get_db", new=fake_get_db),
            patch("utils.usage_logger.log_usage", new=log_usage_mock),
        ):
            await _log_tool_usage(
                AsyncMock(),
                "user-1",
                "recall",
                time.time(),
                200,
                uuid4(),
                None,
                attributed_context_ids=[uuid4()],
            )

        log_usage_mock.assert_awaited_once()
        session.add.assert_not_called()


class TestDeferredToolUsage:
    """#3190: inside a tool call the usage row is written after the handler
    returns, so the call never holds its handler's connection while it waits
    for the logging one."""

    def _fake_db_env(self):
        session = AsyncMock()
        session.add = MagicMock()
        opened: list[AsyncMock] = []

        async def fake_get_db():
            opened.append(session)
            yield session

        return session, opened, fake_get_db

    @pytest.mark.asyncio
    async def test_row_waits_for_the_end_of_the_call(self):
        _, opened, fake_get_db = self._fake_db_env()
        log_usage_mock = AsyncMock(return_value=True)
        ctx = uuid4()

        with (
            patch("db.base.get_db", new=fake_get_db),
            patch("utils.usage_logger.log_usage", new=log_usage_mock),
        ):
            async with deferred_tool_usage():
                await _log_tool_usage(AsyncMock(), "user-1", "list", time.time(), 200, ctx, None)
                # Still in the handler: no second session, no row.
                assert opened == []
                log_usage_mock.assert_not_awaited()

        assert len(opened) == 1
        log_usage_mock.assert_awaited_once()
        kwargs = log_usage_mock.await_args.kwargs
        assert kwargs["endpoint"] == "mcp:list"
        assert kwargs["status_code"] == 200
        assert kwargs["context_id"] == str(ctx)

    @pytest.mark.asyncio
    async def test_values_are_fixed_when_logged(self):
        """The charged workspace is reset when the call ends; the deferred row
        keeps the one in effect when the handler logged, and its latency."""
        _, _, fake_get_db = self._fake_db_env()
        log_usage_mock = AsyncMock(return_value=True)
        charged = uuid4()

        with (
            patch("db.base.get_db", new=fake_get_db),
            patch("utils.usage_logger.log_usage", new=log_usage_mock),
        ):
            async with deferred_tool_usage():
                token = set_mcp_charge_workspace(charged)
                try:
                    await _log_tool_usage(
                        AsyncMock(), "user-1", "list", time.time() - 2.0, 200, None, uuid4()
                    )
                finally:
                    reset_mcp_charge_workspace(token)
                await asyncio.sleep(0.5)

        kwargs = log_usage_mock.await_args.kwargs
        assert kwargs["workspace_id"] == str(charged)
        assert 2000 <= kwargs["response_time_ms"] < 2500

    @pytest.mark.asyncio
    async def test_rows_written_when_the_call_raises(self):
        session, opened, fake_get_db = self._fake_db_env()
        log_usage_mock = AsyncMock(return_value=True)

        with (
            patch("db.base.get_db", new=fake_get_db),
            patch("utils.usage_logger.log_usage", new=log_usage_mock),
            pytest.raises(RuntimeError),
        ):
            async with deferred_tool_usage():
                await _log_tool_usage(AsyncMock(), "user-1", "list", time.time(), 500)
                await _log_tool_usage(AsyncMock(), "user-1", "list", time.time(), 200)
                raise RuntimeError("handler failed")

        # Both rows, on one session.
        assert len(opened) == 1
        assert [c.kwargs["status_code"] for c in log_usage_mock.await_args_list] == [500, 200]

    @pytest.mark.asyncio
    async def test_one_failed_row_does_not_drop_the_next(self):
        session, _, fake_get_db = self._fake_db_env()
        log_usage_mock = AsyncMock(side_effect=[RuntimeError("boom"), True])

        with (
            patch("db.base.get_db", new=fake_get_db),
            patch("utils.usage_logger.log_usage", new=log_usage_mock),
        ):
            async with deferred_tool_usage():
                await _log_tool_usage(AsyncMock(), "user-1", "a", time.time(), 200)
                await _log_tool_usage(AsyncMock(), "user-1", "b", time.time(), 200)

        assert log_usage_mock.await_count == 2
        session.rollback.assert_awaited()

    @pytest.mark.asyncio
    async def test_child_task_rows_join_the_call(self):
        """``execute_with_timeout`` runs handler work in a child task on
        Python 3.11; its rows still wait for the end of the call."""
        _, opened, fake_get_db = self._fake_db_env()
        log_usage_mock = AsyncMock(return_value=True)

        with (
            patch("db.base.get_db", new=fake_get_db),
            patch("utils.usage_logger.log_usage", new=log_usage_mock),
        ):
            async with deferred_tool_usage():
                await asyncio.create_task(
                    _log_tool_usage(AsyncMock(), "user-1", "list", time.time(), 200)
                )
                assert opened == []

        log_usage_mock.assert_awaited_once()

    @pytest.mark.asyncio
    async def test_row_after_the_call_is_written_at_once(self):
        """A task the handler left running logs after the call ended: written
        at once rather than into a list nobody writes any more."""
        _, opened, fake_get_db = self._fake_db_env()
        log_usage_mock = AsyncMock(return_value=True)
        release = asyncio.Event()

        async def late() -> None:
            await release.wait()
            await _log_tool_usage(AsyncMock(), "user-1", "late", time.time(), 200)

        with (
            patch("db.base.get_db", new=fake_get_db),
            patch("utils.usage_logger.log_usage", new=log_usage_mock),
        ):
            async with deferred_tool_usage():
                task = asyncio.create_task(late())
            release.set()
            await task

        assert len(opened) == 1
        assert log_usage_mock.await_args.kwargs["endpoint"] == "mcp:late"

    @pytest.mark.asyncio
    async def test_outside_a_call_written_at_once(self):
        _, opened, fake_get_db = self._fake_db_env()
        log_usage_mock = AsyncMock(return_value=True)

        with (
            patch("db.base.get_db", new=fake_get_db),
            patch("utils.usage_logger.log_usage", new=log_usage_mock),
        ):
            await _log_tool_usage(AsyncMock(), "user-1", "list", time.time(), 200)
            assert len(opened) == 1
            log_usage_mock.assert_awaited_once()
