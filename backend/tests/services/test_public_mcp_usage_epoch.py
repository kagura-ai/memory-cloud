"""The usage export epoch: value, check interval and startup (#3060); no database."""

from __future__ import annotations

import asyncio
from datetime import UTC, datetime, timedelta
from unittest.mock import AsyncMock, patch

import pytest
import structlog
from sqlalchemy.exc import DBAPIError

from models.public_mcp_usage import PMU_EPOCH_FUNCTION_DDL, PMU_EPOCH_LOCK_KEY_SQL
from services import public_mcp_usage_epoch as epoch
from services.public_mcp_usage_epoch import (
    EpochState,
    RaiseResult,
    epoch_microseconds,
    next_epoch,
)
from services.public_mcp_usage_events import UsageCursor

pytestmark = pytest.mark.asyncio(loop_scope="session")


@pytest.fixture(autouse=True)
def _fresh_state():
    epoch.reset_epoch_check_state()
    yield
    epoch.reset_epoch_check_state()


def test_the_lock_key_is_the_one_the_default_function_takes():
    assert PMU_EPOCH_LOCK_KEY_SQL in PMU_EPOCH_FUNCTION_DDL
    assert PMU_EPOCH_LOCK_KEY_SQL in str(epoch._EXCLUSIVE_LOCK)
    assert "pg_advisory_xact_lock_shared" in PMU_EPOCH_FUNCTION_DDL
    assert "pg_advisory_xact_lock(" in str(epoch._EXCLUSIVE_LOCK)


def test_epoch_is_utc_microseconds():
    assert epoch_microseconds(datetime(1970, 1, 1, tzinfo=UTC)) == 0
    assert epoch_microseconds(datetime(1970, 1, 1, 0, 0, 1, 5)) == 1_000_005
    now = datetime(2026, 12, 1, 12, 0, tzinfo=UTC)
    assert epoch_microseconds(now) == int(now.timestamp()) * 1_000_000
    assert epoch_microseconds(now) < 2**63 - 1


def test_a_raise_lands_above_the_stored_epoch_and_any_older_raise():
    now = datetime(2026, 12, 1, 12, 0, tzinfo=UTC)
    # Restore from an older backup: the old server raised later than the
    # backup's epoch; the raise after the restore is above that raise.
    old_server_raise = next_epoch(0, now - timedelta(days=3))
    after_restore = next_epoch(0, now)
    assert after_restore > old_server_raise
    # A clock in the past: one more than the stored epoch.
    stored = epoch_microseconds(now)
    assert next_epoch(stored, now - timedelta(hours=1)) == stored + 1
    # Two raises one microsecond apart differ.
    assert next_epoch(0, now) != next_epoch(0, now + timedelta(microseconds=1))


def test_counter_behind_signal():
    mark = UsageCursor(0, 0, 0)
    assert EpochState(0, None, 100, 100, mark).counter_behind
    assert EpochState(0, None, 101, 100, mark).counter_behind
    assert not EpochState(0, None, 99, 100, mark).counter_behind
    assert not EpochState(0, None, 0, 3, mark).counter_behind


async def test_a_recent_success_skips_the_check_and_an_old_one_does_not():
    ensure = AsyncMock(return_value=None)
    with patch.object(epoch, "ensure_usage_epoch", ensure):
        await epoch.ensure_usage_epoch_recent(object())
        assert ensure.await_count == 1
    # ensure_usage_epoch records the success itself; the mock does not.
    epoch._record_success()
    with patch.object(epoch, "ensure_usage_epoch", ensure):
        await epoch.ensure_usage_epoch_recent(object())
        assert ensure.await_count == 1
        await epoch.ensure_usage_epoch_recent(object(), interval=0.0)
        assert ensure.await_count == 2


async def test_a_failed_check_records_no_success_and_logs_once():
    failing = AsyncMock(side_effect=ConnectionRefusedError())
    with (
        patch.object(epoch, "ensure_usage_epoch", failing),
        patch.object(epoch.logger, "warning") as warn,
    ):
        for _ in range(3):
            with pytest.raises(ConnectionRefusedError):
                await epoch.ensure_usage_epoch_recent(object())
    assert failing.await_count == 3
    assert epoch._last_success is None
    warn.assert_called_once_with(
        "public_mcp_usage_epoch_check_failed", error_type="ConnectionRefusedError"
    )


async def test_ensure_records_success_only_after_the_raise():
    state = EpochState(0, None, 10, 5, UsageCursor(0, 0, 0))
    raised = RaiseResult(True, 0, 7, "counter_behind")

    class _Session:
        async def __aenter__(self):
            return self

        async def __aexit__(self, *exc):
            return False

        async def rollback(self):
            return None

    with (
        patch.object(epoch, "read_epoch_state", AsyncMock(return_value=state)),
        patch.object(epoch, "raise_usage_epoch", AsyncMock(side_effect=TimeoutError())),
        pytest.raises(TimeoutError),
    ):
        await epoch.ensure_usage_epoch(_Session)
    assert epoch._last_success is None
    with (
        patch.object(epoch, "read_epoch_state", AsyncMock(return_value=state)),
        patch.object(epoch, "raise_usage_epoch", AsyncMock(return_value=raised)) as do_raise,
    ):
        assert await epoch.ensure_usage_epoch(_Session) == raised
    do_raise.assert_awaited_once()
    assert do_raise.await_args.kwargs["reason"] == "counter_behind"
    assert epoch._last_success is not None


async def test_startup_check_failure_is_logged_and_never_raises():
    with (
        patch.object(epoch, "ensure_usage_epoch", AsyncMock(side_effect=ConnectionRefusedError())),
        patch.object(epoch.logger, "warning") as warn,
    ):
        assert await epoch.check_usage_epoch_at_startup(timeout=1) is False
    warn.assert_called_once_with(
        "public_mcp_usage_epoch_check_failed", error_type="ConnectionRefusedError"
    )
    with patch.object(epoch, "ensure_usage_epoch", AsyncMock(return_value=None)):
        assert await epoch.check_usage_epoch_at_startup() is True


def test_the_raise_bounds_are_below_the_outer_bound():
    def seconds(value: str) -> float:
        assert value.endswith("s")
        return float(value[:-1])

    assert seconds(epoch.RAISE_LOCK_TIMEOUT) < seconds(epoch.RAISE_STATEMENT_TIMEOUT)
    assert seconds(epoch.RAISE_STATEMENT_TIMEOUT) < epoch.EPOCH_CHECK_TIMEOUT_SECONDS


async def test_a_caller_that_gives_up_does_not_end_the_raise():
    """The raise runs to its own end (its server-side bounds); a caller's
    timeout stops the wait, and a later caller waits for the same raise."""
    state = EpochState(0, None, 10, 5, UsageCursor(0, 0, 0))
    release = asyncio.Event()
    raised = RaiseResult(True, 0, 7, "counter_behind")
    finished: list[RaiseResult] = []

    async def slow_raise(factory, *, reason):
        await release.wait()
        finished.append(raised)
        return raised

    class _Session:
        async def __aenter__(self):
            return self

        async def __aexit__(self, *exc):
            return False

        async def rollback(self):
            return None

    do_raise = AsyncMock(side_effect=slow_raise)
    with (
        patch.object(epoch, "read_epoch_state", AsyncMock(return_value=state)),
        patch.object(epoch, "raise_usage_epoch", do_raise),
    ):
        with pytest.raises(TimeoutError):
            await asyncio.wait_for(epoch.ensure_usage_epoch(_Session), 0.05)
        assert epoch._last_success is None
        waiting = asyncio.ensure_future(epoch.ensure_usage_epoch(_Session))
        await asyncio.sleep(0.05)
        assert not waiting.done()
        release.set()
        assert await asyncio.wait_for(waiting, 1) == raised
    assert do_raise.await_count == 1  # one raise in flight per process
    assert finished == [raised]
    assert epoch._last_success is not None


class _LockNotAvailable(Exception):
    sqlstate = "55P03"


async def test_a_raise_that_fails_after_its_callers_gave_up_logs_its_own_error():
    """Every caller times out first and logs its TimeoutError; the raise then
    ends with a server error, which is logged on its own, once a minute."""
    state = EpochState(0, None, 10, 5, UsageCursor(0, 0, 0))
    release = asyncio.Event()

    async def refused_raise(factory, *, reason):
        await release.wait()
        raise DBAPIError("SELECT pg_advisory_xact_lock(...)", None, _LockNotAvailable())

    class _Session:
        async def __aenter__(self):
            return self

        async def __aexit__(self, *exc):
            return False

        async def rollback(self):
            return None

    with (
        patch.object(epoch, "read_epoch_state", AsyncMock(return_value=state)),
        patch.object(epoch, "raise_usage_epoch", AsyncMock(side_effect=refused_raise)),
        structlog.testing.capture_logs() as logs,
    ):
        for _ in range(2):
            release.clear()
            with pytest.raises(TimeoutError):
                await epoch.ensure_usage_epoch_recent(_Session, timeout=0.05)
            in_flight = epoch._raise_in_flight
            assert in_flight is not None and not in_flight.done()
            release.set()
            await asyncio.wait({in_flight})
            await asyncio.sleep(0)  # the done callbacks
    warned = [
        (e["event"], e["error_type"], e.get("sqlstate"))
        for e in logs
        if e["log_level"] == "warning"
    ]
    assert warned == [
        ("public_mcp_usage_epoch_check_failed", "TimeoutError", None),
        ("public_mcp_usage_epoch_raise_failed", "DBAPIError", "55P03"),
    ]
    assert epoch._last_success is None


async def test_a_raise_that_succeeds_logs_no_failure():
    state = EpochState(0, None, 10, 5, UsageCursor(0, 0, 0))
    raised = RaiseResult(True, 0, 7, "counter_behind")

    class _Session:
        async def __aenter__(self):
            return self

        async def __aexit__(self, *exc):
            return False

        async def rollback(self):
            return None

    with (
        patch.object(epoch, "read_epoch_state", AsyncMock(return_value=state)),
        patch.object(epoch, "raise_usage_epoch", AsyncMock(return_value=raised)),
        structlog.testing.capture_logs() as logs,
    ):
        assert await epoch.ensure_usage_epoch(_Session) == raised
        await asyncio.sleep(0)
    assert [e for e in logs if e["event"] == "public_mcp_usage_epoch_raise_failed"] == []
