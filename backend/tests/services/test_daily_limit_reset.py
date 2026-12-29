"""Daily creation limit resets (#3260): eligibility (the owner's window and
count), today's allowance and the refusal fields, without a database. The settings are in
``tests/config/test_daily_limit_reset_settings.py``.

The use route, its atomicity and the day boundary against PostgreSQL are in
``tests/integration/test_daily_limit_reset_db.py``.
"""

from __future__ import annotations

from datetime import datetime, timedelta
from types import SimpleNamespace
from typing import NoReturn
from unittest.mock import AsyncMock, MagicMock, patch
from uuid import uuid4

import pytest

from config.settings import get_settings
from services import daily_limit_reset
from services.quota_service import QuotaService
from utils.exceptions import DailyLimitResetRefusedError, QuotaExceededError

NOW = datetime(2026, 9, 18, 12, 0, 0)
TODAY = NOW.date()


@pytest.fixture
def resets_on(monkeypatch: pytest.MonkeyPatch):
    """3 resets of 20 for 7 days on the lowest tier (placeholder values)."""
    settings = get_settings()
    monkeypatch.setattr(settings, "daily_limit_reset_count", 3)
    monkeypatch.setattr(settings, "daily_limit_reset_amount", 20)
    monkeypatch.setattr(settings, "daily_limit_reset_days", 7)
    monkeypatch.setattr(settings, "daily_limit_reset_plans", "free")
    return settings


@pytest.fixture
def resets_off(monkeypatch: pytest.MonkeyPatch):
    settings = get_settings()
    monkeypatch.setattr(settings, "daily_limit_reset_count", 0)
    return settings


def _workspace(**overrides) -> SimpleNamespace:
    values = {
        "id": uuid4(),
        "owner_user_id": "owner-1",
        "plan_name": "free",
        "host_profile_id": None,
        "effective_memories_per_day": 50,
        "addon_memories_per_day_bonus": 0,
        # A workspace far older than the window: only the owner's
        # registration decides it.
        "created_at": NOW - timedelta(days=400),
        "daily_limit_reset_extra": 0,
        "daily_limit_reset_last_used_at": None,
    }
    values.update(overrides)
    return SimpleNamespace(**values)


def _owner(*, used: int = 0, age: timedelta = timedelta(days=1)) -> daily_limit_reset.OwnerResets:
    return daily_limit_reset.OwnerResets(user_id="owner-1", registered_at=NOW - age, used=used)


def _status(workspace, owner=None):
    return daily_limit_reset.reset_status(  # type: ignore[arg-type]
        workspace, owner if owner is not None else _owner(), NOW
    )


def _db_owner(owner: daily_limit_reset.OwnerResets | None) -> MagicMock:
    """A session whose only statement is the owner's ``SELECT``."""
    db = MagicMock()
    result = MagicMock()
    result.one_or_none.return_value = None if owner is None else (owner.registered_at, owner.used)
    db.execute = AsyncMock(return_value=result)
    return db


async def _details(workspace, owner=None, *, used_today: int) -> dict:
    db = _db_owner(owner if owner is not None else _owner())
    return await daily_limit_reset.refusal_details(  # type: ignore[arg-type]
        db, workspace, NOW, used_today=used_today
    )


def _not_read(name: str) -> property:
    def read(_self: object) -> NoReturn:
        raise AssertionError(f"read {name} while daily limit resets are off")

    return property(read)


class _NoResetColumns:
    """A workspace whose reset columns must not be read (the feature is off).

    Reading one fails the test; any other attribute it does not set is
    missing (``AttributeError``), as on any object."""

    daily_limit_reset_extra = _not_read("daily_limit_reset_extra")
    daily_limit_reset_last_used_at = _not_read("daily_limit_reset_last_used_at")
    owner_user_id = _not_read("owner_user_id")

    def __init__(self, limit: int) -> None:
        self.id = uuid4()
        self.plan_name = "free"
        self.effective_memories_per_day = limit
        self.addon_memories_per_day_bonus = 0


# --- eligibility ------------------------------------------------------------------


class TestResetStatus:
    async def test_off_means_no_status_no_column_read_and_no_statement(self, resets_off) -> None:
        ws = _NoResetColumns(50)
        db = _db_owner(_owner())
        assert daily_limit_reset.reset_status(ws, _owner(), NOW) is None  # type: ignore[arg-type]
        assert await daily_limit_reset.status_for(db, ws, NOW) is None  # type: ignore[arg-type]
        assert daily_limit_reset.extra_today(ws, TODAY) == 0  # type: ignore[arg-type]
        assert daily_limit_reset.memories_per_day_today(ws, TODAY) == 50  # type: ignore[arg-type]
        assert await daily_limit_reset.refusal_details(db, ws, NOW, used_today=50) == {}  # type: ignore[arg-type]
        assert db.execute.await_count == 0

    def test_a_new_owner_on_a_listed_plan_has_every_reset(self, resets_on) -> None:
        owner = _owner()
        status = _status(_workspace(), owner)
        assert status is not None
        assert (status.total, status.used, status.left, status.amount) == (3, 0, 3, 20)
        assert status.window_open and status.available
        # The owner's registration, not the workspace's creation: the last
        # second of the UTC day on which the 7 days end.
        assert status.expires_at == datetime(2026, 9, 24, 23, 59, 59)
        assert (status.daily_limit, status.extra_today) == (50, 0)

    def test_a_plan_not_listed_has_none(self, resets_on) -> None:
        assert _status(_workspace(plan_name="pro")) is None

    def test_an_owner_not_found_has_none(self, resets_on) -> None:
        assert daily_limit_reset.reset_status(_workspace(), None, NOW) is None  # type: ignore[arg-type]

    async def test_a_plan_not_listed_reads_no_owner(self, resets_on) -> None:
        db = _db_owner(_owner())
        assert await daily_limit_reset.status_for(db, _workspace(plan_name="pro"), NOW) is None  # type: ignore[arg-type]
        assert db.execute.await_count == 0

    def test_a_workspace_of_a_host_profile_has_none(self, resets_on) -> None:
        """#3383: the resets belong to the account's standard workspaces."""
        assert _status(_workspace(host_profile_id="second")) is None

    async def test_a_workspace_of_a_host_profile_reads_no_owner(self, resets_on) -> None:
        ws = _workspace(host_profile_id="second")
        db = _db_owner(_owner())
        assert await daily_limit_reset.status_for(db, ws, NOW) is None  # type: ignore[arg-type]
        assert await daily_limit_reset.refusal_details(db, ws, NOW, used_today=50) == {}  # type: ignore[arg-type]
        assert db.execute.await_count == 0

    def test_a_tier_that_cannot_create_gets_none(self, resets_on) -> None:
        ws = _workspace(effective_memories_per_day=0)
        assert _status(ws) is None
        assert daily_limit_reset.memories_per_day_today(ws, TODAY) == 0  # type: ignore[arg-type]

    def test_the_window_ends_with_the_utc_day_on_which_the_configured_days_end(
        self, resets_on
    ) -> None:
        # NOW is 12:00: 7 days and 12 hours ago the 7 days end at today's
        # start, so today is the window's last day; a microsecond earlier they
        # ended yesterday.
        inside = _owner(age=timedelta(days=7, hours=12))
        edge = _owner(age=timedelta(days=7, hours=12, microseconds=1))
        # A workspace created just now does not reopen the owner's window.
        fresh = _workspace(created_at=NOW)
        open_status = _status(fresh, inside)
        closed = _status(fresh, edge)
        assert open_status is not None and open_status.window_open and open_status.left == 3
        assert closed is not None and not closed.window_open and closed.left == 0
        assert not closed.available

    def test_the_end_does_not_reveal_the_time_of_day_of_the_registration(self, resets_on) -> None:
        """Every member reads ``expires_at``: owners registered at any time
        of one UTC day share one end, the last second of a UTC day."""
        day_start = datetime(2026, 9, 15)
        ends = {
            _status(_workspace(), _owner(age=NOW - (day_start + offset))).expires_at  # type: ignore[union-attr]
            for offset in (
                timedelta(0),
                timedelta(hours=9, minutes=41, seconds=7, microseconds=123),
                timedelta(days=1) - timedelta(microseconds=1),
            )
        }
        assert ends == {datetime(2026, 9, 22, 23, 59, 59)}

    def test_a_reset_shown_as_usable_is_usable_until_the_day_ends(self, resets_on) -> None:
        """The check uses the shown end: still open in its last second."""
        owner = daily_limit_reset.OwnerResets(
            user_id="owner-1", registered_at=datetime(2026, 9, 11, 18, 30), used=0
        )
        last_second = daily_limit_reset.reset_status(  # type: ignore[arg-type]
            _workspace(), owner, datetime(2026, 9, 18, 23, 59, 59, 999_999)
        )
        next_day = daily_limit_reset.reset_status(  # type: ignore[arg-type]
            _workspace(), owner, datetime(2026, 9, 19)
        )
        assert last_second is not None and last_second.window_open and last_second.left == 3
        assert last_second.expires_at == datetime(2026, 9, 18, 23, 59, 59)
        assert next_day is not None and not next_day.window_open and next_day.left == 0

    def test_used_resets_count_down_and_never_below_zero(self, resets_on) -> None:
        for used, left in ((1, 2), (3, 0), (5, 0)):
            status = _status(_workspace(), _owner(used=used))
            assert status is not None and status.left == left, used

    def test_todays_extra_applies_on_its_day_only(self, resets_on) -> None:
        today = _workspace(daily_limit_reset_extra=40, daily_limit_reset_last_used_at=NOW)
        yesterday = _workspace(
            daily_limit_reset_extra=40, daily_limit_reset_last_used_at=NOW - timedelta(days=1)
        )
        assert daily_limit_reset.memories_per_day_today(today, TODAY) == 90  # type: ignore[arg-type]
        assert daily_limit_reset.memories_per_day_today(yesterday, TODAY) == 50  # type: ignore[arg-type]
        status = _status(today)
        assert status is not None and (status.daily_limit, status.extra_today) == (90, 40)

    async def test_the_longest_window_and_largest_amount_do_not_overflow(
        self, resets_on, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """At the settings' ceilings the window's end is a valid date, so the
        readouts and the refusal fields are built without an error."""
        settings = get_settings()
        monkeypatch.setattr(settings, "daily_limit_reset_days", 36_500)
        monkeypatch.setattr(settings, "daily_limit_reset_amount", 1_000_000)
        status = _status(_workspace())
        assert status is not None and status.window_open
        end_day = (NOW - timedelta(days=1) + timedelta(days=36_500)).date()
        assert status.expires_at == datetime.combine(end_day, datetime.max.time()).replace(
            microsecond=0
        )
        details = await _details(_workspace(), used_today=50)
        assert details["resets_left"] == 3

    def test_window_ended_refusal_names_the_end_in_utc(self, resets_on) -> None:
        status = _status(_workspace(), _owner(age=timedelta(days=8)))
        assert status is not None
        with pytest.raises(DailyLimitResetRefusedError) as caught:
            daily_limit_reset._refuse_unless_usable(status)
        assert caught.value.details["expires_at"] == "2026-09-17T23:59:59Z"


class TestUsableAt:
    """A reset is usable only at the limit: reached, and less than one amount
    above it, so it is never wasted (allowance 50, amount 20)."""

    @pytest.mark.parametrize(
        ("used_today", "usable"),
        [(49, False), (50, True), (69, True), (70, False), (120, False)],
    )
    def test_the_count_must_be_at_the_limit(self, resets_on, used_today, usable) -> None:
        status = _status(_workspace())
        assert status is not None
        assert daily_limit_reset.usable_at(status, used_today) is usable

    @pytest.mark.parametrize(("memory_count", "at_limit"), [(99, False), (100, True), (101, True)])
    def test_the_total_memory_limit(self, memory_count, at_limit) -> None:
        assert daily_limit_reset.at_memory_limit(memory_count, 100) is at_limit

    def test_none_left_is_never_usable(self, resets_on) -> None:
        status = _status(_workspace(), _owner(used=3))
        assert status is not None and not daily_limit_reset.usable_at(status, 50)


# --- refusal fields -------------------------------------------------------------


class TestRefusalDetails:
    async def test_resets_left_and_how_to_use_one(self, resets_on) -> None:
        ws = _workspace()
        details = await _details(ws, _owner(used=1), used_today=50)
        assert details["resets_left"] == 2
        hint = details["reset_hint"]
        assert hint.startswith("2 daily limit reset(s) left")
        # A signed-in person's action, on the dashboard's Usage tab.
        assert "signed in to the web app" in hint
        assert "Usage tab of the dashboard" in hint
        assert f"/api/v1/workspaces/{ws.id}/daily-limit-resets in that session" in hint

    async def test_below_the_limit_the_hint_does_not_offer_a_use(self, resets_on) -> None:
        """A batch crossing the allowance is refused below it: the use route
        would answer not_at_limit, so the hint says when a reset is usable."""
        ws = _workspace()
        details = await _details(ws, used_today=40)
        assert details["resets_left"] == 3
        hint = details["reset_hint"]
        assert "once today's creations reach the limit (50)" in hint
        assert "10 creation(s) remain today" in hint
        assert "/daily-limit-resets" not in hint and "Usage tab" not in hint

    async def test_far_above_the_limit_the_hint_does_not_offer_a_use(self, resets_on) -> None:
        details = await _details(_workspace(), used_today=120)
        assert details["resets_left"] == 3
        assert "would not help today" in details["reset_hint"]
        assert "/daily-limit-resets" not in details["reset_hint"]

    async def test_none_left(self, resets_on) -> None:
        details = await _details(_workspace(), _owner(used=3), used_today=50)
        assert details == {
            "resets_left": 0,
            "reset_hint": "The workspace owner has no daily limit resets left.",
        }

    @pytest.mark.parametrize(
        ("workspace", "owner"),
        [
            (_workspace(plan_name="pro"), _owner()),
            (_workspace(created_at=NOW), _owner(age=timedelta(days=8))),
            (_workspace(effective_memories_per_day=0), _owner()),
        ],
        ids=["plan-not-listed", "owner-window-ended", "zero-floor"],
    )
    async def test_nothing_when_the_feature_does_not_apply(
        self, resets_on, workspace, owner
    ) -> None:
        assert await _details(workspace, owner, used_today=50) == {}

    async def test_nothing_when_the_owner_is_not_found(self, resets_on) -> None:
        db = _db_owner(None)
        assert await daily_limit_reset.refusal_details(db, _workspace(), NOW, used_today=50) == {}  # type: ignore[arg-type]


# --- the write gate ----------------------------------------------------------------


def _db_returning(workspace, owner: daily_limit_reset.OwnerResets | None = None) -> MagicMock:
    """The gate's workspace ``SELECT``, then (on a refusal only) the owner's."""
    db = MagicMock()
    result = MagicMock()
    result.scalar_one_or_none.return_value = workspace
    owner = owner if owner is not None else _owner()
    result.one_or_none.return_value = (owner.registered_at, owner.used)
    db.execute = AsyncMock(return_value=result)
    return db


@pytest.fixture
def frozen_clock():
    with (
        patch("services.quota_service.utcnow", return_value=NOW),
        patch("services.daily_limit_reset.utcnow", return_value=NOW),
    ):
        yield


class TestWriteGate:
    async def test_off_reads_no_reset_column_and_runs_one_statement(
        self, resets_off, frozen_clock
    ) -> None:
        ws = _NoResetColumns(50)
        db = _db_returning(ws)
        with patch("services.quota_service.incrby_counter", new=AsyncMock(return_value=51)):
            with pytest.raises(QuotaExceededError) as caught:
                await QuotaService(db).check_memories_per_day(ws.id, raise_on_exceeded=True)
        assert db.execute.await_count == 1
        assert "resets_left" not in caught.value.details
        assert "reset_hint" not in caught.value.details

    async def test_todays_extra_raises_the_gate(self, resets_on, frozen_clock) -> None:
        """An allowed write runs no new statement: the extra is on the
        workspace row the gate already reads, and the owner is not read."""
        ws = _workspace(daily_limit_reset_extra=20, daily_limit_reset_last_used_at=NOW)
        db = _db_returning(ws)
        with patch("services.quota_service.incrby_counter", new=AsyncMock(return_value=70)):
            allowed, error = await QuotaService(db).check_memories_per_day(ws.id)
        assert (allowed, error) == (True, None)
        assert db.execute.await_count == 1

    async def test_yesterdays_extra_does_not_carry_over(self, resets_on, frozen_clock) -> None:
        ws = _workspace(
            daily_limit_reset_extra=20,
            daily_limit_reset_last_used_at=NOW - timedelta(days=1),
        )
        db = _db_returning(ws)
        incrby = AsyncMock(side_effect=[51, 50])
        with patch("services.quota_service.incrby_counter", new=incrby):
            with pytest.raises(QuotaExceededError) as caught:
                await QuotaService(db).check_memories_per_day(ws.id, raise_on_exceeded=True)
        assert caught.value.details["limit"] == 50

    async def test_the_refusal_names_the_resets_left(self, resets_on, frozen_clock) -> None:
        ws = _workspace()
        db = _db_returning(ws, _owner(used=1))
        incrby = AsyncMock(side_effect=[51, 50])
        with patch("services.quota_service.incrby_counter", new=incrby):
            with pytest.raises(QuotaExceededError) as caught:
                await QuotaService(db).check_memories_per_day(ws.id, raise_on_exceeded=True)
        details = caught.value.details
        # The existing refusal is unchanged ...
        assert caught.value.error_code == "QUOTA-001"
        assert caught.value.message.startswith("Daily memory-creation quota exceeded.")
        assert (details["quota_type"], details["limit"], details["used_today"]) == (
            "memories_per_day",
            50,
            50,
        )
        # ... and gains the two keys, for one more statement: the owner's row.
        assert details["resets_left"] == 2
        assert "/daily-limit-resets" in details["reset_hint"]
        assert db.execute.await_count == 2

    async def test_a_refusal_on_a_plan_not_listed_reads_no_owner(
        self, resets_on, frozen_clock
    ) -> None:
        ws = _workspace(plan_name="pro")
        db = _db_returning(ws)
        incrby = AsyncMock(side_effect=[51, 50])
        with patch("services.quota_service.incrby_counter", new=incrby):
            with pytest.raises(QuotaExceededError) as caught:
                await QuotaService(db).check_memories_per_day(ws.id, raise_on_exceeded=True)
        assert "resets_left" not in caught.value.details
        assert db.execute.await_count == 1

    async def test_a_batch_crossing_the_limit_is_not_told_to_use_a_reset(
        self, resets_on, frozen_clock
    ) -> None:
        """40 created, a batch of 20 against 50: refused below the allowance,
        where the use route refuses a reset, so the hint does not offer one."""
        ws = _workspace()
        db = _db_returning(ws)
        incrby = AsyncMock(side_effect=[60, 40])
        with patch("services.quota_service.incrby_counter", new=incrby):
            with pytest.raises(QuotaExceededError) as caught:
                await QuotaService(db).check_memories_per_day(ws.id, 20, raise_on_exceeded=True)
        details = caught.value.details
        assert (details["used_today"], details["requested"], details["resets_left"]) == (40, 20, 3)
        assert "/daily-limit-resets" not in details["reset_hint"]
        assert "10 creation(s) remain today" in details["reset_hint"]

    async def test_turns_keep_their_own_limit(self, resets_on, frozen_clock) -> None:
        ws = _workspace(
            effective_turns_per_day=50,
            daily_limit_reset_extra=20,
            daily_limit_reset_last_used_at=NOW,
        )
        db = _db_returning(ws)
        incrby = AsyncMock(side_effect=[51, 50])
        with patch("services.quota_service.incrby_counter", new=incrby):
            with pytest.raises(QuotaExceededError) as caught:
                await QuotaService(db).check_turns_per_day(ws.id, raise_on_exceeded=True)
        assert caught.value.details["limit"] == 50
        assert "resets_left" not in caught.value.details
